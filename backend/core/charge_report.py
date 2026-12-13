""""Bilen er færdig": the report of a finished charge.

It is shown under the car while the cable is still in, and for ten minutes after the cable is taken out, so the user
can see how the charge went: when it charged, how much, what it cost and what waiting for cheap power saved.
Display only: nothing here may ever steer the charger.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Iterable

SHOW_AFTER_UNPLUG_S = 600   # the report stays this long after the cable is taken out
MIN_KWH = 0.3               # smaller "charges" are noise (a top-up of a few watt-hours)
QUARTER = timedelta(minutes=15)


def parse_dt(val: Any) -> datetime | None:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=UTC)
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt else None


def _num(val: Any) -> float | None:
    try:
        return None if val is None else float(val)
    except (TypeError, ValueError):
        return None


def cost_if_now(plug_at: datetime | None, kwh: float, kw: float,
                slots: Iterable[tuple[datetime, datetime, float]]) -> float | None:
    """What the same energy would have cost charged at once from the plug-in, at the speed the car really charged.

    None when a part of that time has no known price (then there is nothing honest to compare with)."""
    if plug_at is None or kwh <= 0 or kw <= 0.5:
        return None
    t0 = plug_at.astimezone(UTC)
    t1 = t0 + timedelta(hours=kwh / kw)
    covered = 0.0
    cost = 0.0
    for start, end, price in sorted(slots, key=lambda s: s[0]):
        a, b = max(start, t0), min(end, t1)
        if b > a:
            hours = (b - a).total_seconds() / 3600.0
            covered += hours
            cost += hours * kw * float(price)
    if covered < (t1 - t0).total_seconds() / 3600.0 - 1 / 60:  # more than a minute without a price
        return None
    return round(cost, 2)


def build_periods(quarters: list[dict[str, Any]], started: datetime | None, finished: datetime | None
                  ) -> list[dict[str, Any]]:
    """Charging periods from the quarters that got energy: quarters that follow each other are one period."""
    periods: list[dict[str, Any]] = []
    for q in quarters:
        t = q["t_dt"]
        if periods and t - periods[-1]["_last"] <= QUARTER:
            p = periods[-1]
            p["_last"] = t
            p["kwh"] += q["kwh"]
            p["cost"] += q["cost"]
        else:
            periods.append({"_first": t, "_last": t, "kwh": q["kwh"], "cost": q["cost"]})
    out = []
    for i, p in enumerate(periods):
        start, end = p["_first"], p["_last"] + QUARTER
        if i == 0 and started and start <= started < end:
            start = started  # the first quarter began before the car did
        if i == len(periods) - 1 and finished and start < finished < end:
            end = finished   # and the last one ended before the quarter did
        out.append({"start": _iso(start), "end": _iso(end), "kwh": round(p["kwh"], 2), "cost": round(p["cost"], 2)})
    return out


def build_report(*, session: dict[str, Any] | None, quarters: list[dict[str, Any]], vehicle_name: str,
                 plugged: bool, charging: bool, done: bool, plug_at: datetime | None,
                 unplug: dict[str, Any] | None, now: datetime, target_soc: float | None,
                 deadline: datetime | None, price_slots: Iterable[tuple[datetime, datetime, float]] = (),
                 currency: str = "DKK") -> dict[str, Any] | None:
    """The report, or None when nothing should be shown.

    Shown while the cable is in and the charge is done (target reached / car full), and for SHOW_AFTER_UNPLUG_S after
    the cable was taken out. Only the charge of this plug-in counts, never one from an earlier plug-in."""
    if not session or float(session.get("kwh") or 0.0) < MIN_KWH:
        return None
    s_start = parse_dt(session.get("started_at"))
    s_end = parse_dt(session.get("ended_at")) or s_start
    if s_start is None:
        return None
    slack = timedelta(minutes=2)
    unplugged_at = None
    hide_at = None
    if plugged:
        if charging or not done:
            return None
        if plug_at is not None and s_start < plug_at - slack:
            return None  # the last charge belongs to an earlier plug-in; this one has not charged yet
        if plug_at is None and s_end and now - s_end > timedelta(hours=24):
            return None
        phase = "plugged"
    else:
        unplugged_at = parse_dt((unplug or {}).get("at"))
        if unplugged_at is None:
            return None
        age = (now - unplugged_at).total_seconds()
        if age > SHOW_AFTER_UNPLUG_S or age < -60:
            return None
        u_plug = parse_dt((unplug or {}).get("plug"))
        if (u_plug is not None and s_start < u_plug - slack) or s_start > unplugged_at:
            return None
        plug_at = plug_at or u_plug
        phase = "unplugged"
        hide_at = unplugged_at + timedelta(seconds=SHOW_AFTER_UNPLUG_S)

    qs = []
    for q in quarters:
        t = parse_dt(q.get("t") or q.get("bucket"))
        kwh = float(q.get("kwh") or 0.0)
        if t is None or kwh <= 0.0005:
            continue
        cost = float(q.get("cost") or 0.0)
        qs.append({"t_dt": t, "kwh": kwh, "cost": cost})
    qs.sort(key=lambda q: q["t_dt"])

    kwh = round(float(session.get("kwh") or 0.0), 2)
    cost = round(float(session.get("cost") or 0.0), 2)
    periods = build_periods(qs, s_start, s_end) if qs else [
        {"start": _iso(s_start), "end": _iso(s_end), "kwh": kwh, "cost": cost}]
    hours = sum(max(0.0, (parse_dt(p["end"]) - parse_dt(p["start"])).total_seconds()) for p in periods) / 3600.0
    max_kw = max((q["kwh"] * 4.0 for q in qs), default=0.0)
    avg_kw = kwh / hours if hours > 0.05 else max_kw
    max_kw = max(max_kw, avg_kw)

    soc_start, soc_end = _num(session.get("start_soc")), _num(session.get("end_soc"))
    reached = (soc_end >= target_soc - 1.0) if (soc_end is not None and target_soc) else bool(done)
    margin = round((deadline - s_end).total_seconds() / 60.0) if (deadline and s_end) else None
    solar = round(float(session.get("solar_share_pct") or 0.0), 1)
    co2_g = _num(session.get("avg_co2_g"))

    cost_now = None
    if plug_at is not None and plug_at <= s_start + slack and solar < 5.0:
        cost_now = cost_if_now(plug_at, kwh, max_kw, price_slots)
    saved = round(cost_now - cost, 2) if cost_now is not None else None

    return {
        "session_id": session.get("id"),
        "phase": phase,
        "hide_at": _iso(hide_at),
        "vehicle_name": vehicle_name,
        "plugged_at": _iso(plug_at),
        "started_at": periods[0]["start"],
        "finished_at": _iso(s_end),
        "unplugged_at": _iso(unplugged_at),
        "soc_start": soc_start,
        "soc_end": soc_end,
        "target_soc": target_soc,
        "reached": reached,
        "kwh": kwh,
        "cost": cost,
        "avg_price": round(cost / kwh, 2) if kwh > 0 else None,
        "currency": currency or "DKK",
        "solar_share_pct": solar,
        "co2_kg": round(co2_g * kwh / 1000.0, 1) if co2_g else None,
        "deadline": _iso(deadline),
        "margin_min": margin,
        "starts": len(periods),
        "periods": periods,
        "max_kw": round(max_kw, 1),
        "avg_kw": round(avg_kw, 1),
        "cost_now": cost_now,
        "saved": saved,
        "quarters": [{"t": _iso(q["t_dt"]), "kwh": round(q["kwh"], 3), "cost": round(q["cost"], 3),
                      "price": round(q["cost"] / q["kwh"], 3)} for q in qs],
    }
