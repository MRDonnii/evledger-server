"""'Fyld op når det er billigt': a suggestion (never automatic) to charge more on a cheap night.

The commute advisor gives each coming day's use (kWh). Normally the car is charged to its target every night it is
needed. The suggestion compares that with filling to a higher level on one cheap night and then skipping (or charging
less on) the following nights. Only nights tonight and tomorrow night count as "cheap night", and only with REAL known
prices; the comparison nights may use estimated prices, and then the text says "skønnet".

This only ever ADDS charging for one night (a one-time target via session_target_soc); it never lowers a target and
never touches how the plan starts and stops (CLAUDE.md, "Ladesikkerhed").
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from . import plan as plan_core

EFF = 0.90               # wall -> battery, like the rest of the planner
NIGHT_FROM = time(18, 0)  # a "night" is this evening -> the next morning's ready-by time
APPLY_FROM = time(12, 0)  # an accepted fill is applied from noon on the day of the cheap night
DAYS_DA = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"]
FILL_LEVELS = (90.0, 95.0, 100.0)


def _dk(x: float, dec: int = 2) -> str:
    return f"{x:.{dec}f}".replace(".", ",")


def _join_da(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " og " + names[-1]


def night_window(day: date, ready_by: time, now_local: datetime) -> tuple[datetime, datetime]:
    tz = now_local.tzinfo
    start = datetime.combine(day, NIGHT_FROM, tz)
    end = datetime.combine(day + timedelta(days=1), ready_by, tz)
    return max(start, now_local), end


def _cheapest_cost(kwh: float, slots: list[Any], power_kw: float) -> tuple[float, list[Any]] | None:
    """Cost of kwh (from the wall) in the cheapest quarters of slots; None when they cannot hold it."""
    if kwh <= 0.01:
        return 0.0, []
    left, cost, used = kwh, 0.0, []
    for s in sorted(slots, key=lambda x: x.price):
        hours = max(0.0, (s.end - s.start).total_seconds() / 3600.0)
        take = min(left, power_kw * hours)
        if take <= 0:
            continue
        cost += take * float(s.price)
        used.append(s)
        left -= take
        if left <= 1e-6:
            return cost, used
    return None


def suggest(vehicle: dict[str, Any], days: list[dict[str, Any]], slots: list[Any], now_local: datetime,
            normal_target: float, min_kr: float = 10.0, min_pct: float = 20.0,
            power_kw: float = 11.0) -> dict[str, Any] | None:
    """The best cheap-fill suggestion for tonight or tomorrow night, or None."""
    try:
        cap = max(10.0, float(vehicle.get("capacity_kwh") or 60.0))
        soc_now = float(vehicle.get("soc"))
        base_t = float(vehicle.get("target_soc") or 80.0)
    except (TypeError, ValueError):
        return None
    if not days or len(days) < 3:
        return None
    power_kw = max(1.4, float(power_kw or 11.0))
    today = now_local.date()

    def ready_on(day: date) -> time:
        return plan_core.day_clock(vehicle, day.weekday())

    drops = [max(0.0, float(d.get("kwh_day") or 0.0)) / cap * 100.0 for d in days]  # % used on day k (k=0 today)
    n_days = len(drops)
    targets = [max(base_t, float(normal_target))] + [base_t] * (n_days - 1)  # night k charges to targets[k]

    # the battery-friendly top: LFP 100 %; NMC up to the upper limit the car has (bonus), 100 % only if the
    # departure after the cheap night needs it
    chem = str(vehicle.get("chemistry") or "nmc").lower()
    min_soc = float(vehicle.get("min_soc") or 20.0)
    bonus = vehicle.get("bonus_soc")
    nmc_cap = float(bonus) if bonus not in (None, "") and float(bonus) > base_t else 90.0

    def night_slots(k: int, real_only: bool) -> list[Any]:
        w0, w1 = night_window(today + timedelta(days=k), ready_on(today + timedelta(days=k + 1)), now_local)
        return [s for s in slots if s.start >= w0 - timedelta(minutes=14) and s.end <= w1 and s.end > now_local
                and (not real_only or not getattr(s, "estimated", False))]

    def simulate(fill_night: int | None, fill_to: float) -> list[tuple[float, float]]:
        """[(soc before night k, % charged night k)] for k = 0 .. n_days-2."""
        soc, out = soc_now, []
        for k in range(n_days - 1):
            soc = max(0.0, soc - drops[k])
            to = fill_to if k == fill_night else targets[k]
            add = max(0.0, to - soc)
            out.append((soc, add))
            soc += add
        return out

    best: dict[str, Any] | None = None
    for n in (0, 1):
        tgt_n = targets[n]
        base = simulate(None, 0.0)
        real = night_slots(n, real_only=True)
        if not real:
            continue  # no real prices for that night: no suggestion on estimates
        levels = []
        for f in FILL_LEVELS:
            if f <= tgt_n + 0.5:
                continue
            if chem != "lfp" and f > nmc_cap:
                need_after = drops[n + 1] if n + 1 < n_days else 0.0
                if not (f >= 100.0 and nmc_cap - need_after < min_soc + 5.0):
                    continue
            levels.append(f)
        for f in levels:
            fill = simulate(n, f)
            # the cheap night: the normal charge and the fill, both on real prices
            base_kwh_n = base[n][1] / 100.0 * cap / EFF
            fill_kwh_n = fill[n][1] / 100.0 * cap / EFF
            c_base = _cheapest_cost(base_kwh_n, real, power_kw)
            c_fill = _cheapest_cost(fill_kwh_n, real, power_kw)
            if c_base is None or c_fill is None or fill_kwh_n - base_kwh_n < 0.5:
                continue
            extra_cost = c_fill[0] - c_base[0]
            extra_kwh = fill_kwh_n - base_kwh_n
            p_fill = extra_cost / extra_kwh
            saved_cost, displaced_kwh, estimated, skipped = 0.0, 0.0, False, []
            for k in range(n + 1, n_days - 1):
                b_kwh = base[k][1] / 100.0 * cap / EFF
                f_kwh = fill[k][1] / 100.0 * cap / EFF
                if b_kwh - f_kwh < 0.05:
                    continue
                sl = night_slots(k, real_only=False)
                cb, cf = _cheapest_cost(b_kwh, sl, power_kw), _cheapest_cost(f_kwh, sl, power_kw)
                if cb is None or cf is None:
                    break  # no prices that far: the rest is not counted
                estimated = estimated or any(getattr(s, "estimated", False) for s in cb[1])
                saved_cost += cb[0] - cf[0]
                displaced_kwh += b_kwh - f_kwh
                if b_kwh > 0.3 and f_kwh < 0.3:
                    skipped.append(k)
            if displaced_kwh < 0.5:
                continue
            # energy bought now but not used within the known days is neither a saving nor a loss
            saving = saved_cost - p_fill * displaced_kwh
            pct = 100.0 * saving / saved_cost if saved_cost > 0 else 0.0
            if saving < min_kr or pct < min_pct:
                continue
            if best is None or saving > best["saving_kr"] + 1.0:
                used = c_fill[1]
                best = {
                    "night": (today + timedelta(days=n)).isoformat(), "tonight": n == 0, "target_soc": round(f),
                    "normal_target_soc": round(tgt_n), "saving_kr": round(saving, 1), "saving_pct": round(pct),
                    "price": round(sum(float(s.price) for s in used) / len(used), 2) if used else round(p_fill, 2),
                    "extra_kwh": round(extra_kwh, 1), "estimated": estimated,
                    "skip_days": [(today + timedelta(days=k)).isoformat() for k in skipped],
                    "skip_names": [DAYS_DA[(today + timedelta(days=k)).weekday()] for k in skipped],
                    "window_start": min(s.start for s in used).astimezone(now_local.tzinfo).isoformat() if used else None,
                    "until": datetime.combine(today + timedelta(days=n + 1), ready_on(today + timedelta(days=n + 1)), now_local.tzinfo).isoformat(),
                }
    if best is None:
        return None
    best["text"] = suggestion_text(vehicle, best)
    return best


def suggestion_text(vehicle: dict[str, Any], s: dict[str, Any]) -> str:
    car = vehicle.get("name") or "Bilen"
    night_day = date.fromisoformat(s["night"]) + timedelta(days=1)
    night = f"natten til {DAYS_DA[night_day.weekday()]}"
    price = f"{_dk(s['price'])} kr/kWh"
    skip = f" og spring {_join_da(s['skip_names'])} over" if s.get("skip_names") else " og lad mindre de næste dage"
    sav = f"sparer skønnet ca. {round(s['saving_kr'])} kr" if s.get("estimated") else f"sparer ca. {round(s['saving_kr'])} kr"
    rest = f"Lad op til {s['target_soc']} %{skip} – {sav}."
    if vehicle.get("plugged"):
        return f"{night[0].upper()}{night[1:]} er meget billig ({price}). {rest}"
    when = "i aften" if s.get("tonight") else "i morgen aften"
    return f"Sæt {car} til {when} – {night} er meget billig ({price}). {rest}"


def apply_from(night_iso: str, tz: Any) -> datetime:
    return datetime.combine(date.fromisoformat(night_iso), APPLY_FROM, tz)
