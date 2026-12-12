"""Setup checks and the read-only self-test (track D, Claude AI, 2026-12-11).

`compute_findings` looks at the setup and returns plain-Danish findings (id, severity, one line, optional one-tap fix).
`self_test` is a quick read-only walk-through of chargers, cars, prices, the house meter and the fuse settings.

Safety rules (CLAUDE.md, Ladesikkerhed):
- Nothing here ever sends a start/stop/current command to a charger. A fix changes settings only. The one exception is
  raising the car's own charge limit, which goes through the existing vehicle command path (the governor) as ONE command.
- The self-test only reads. It never sends a charge command and never wakes a car.
- A fix can be undone for two minutes: the old value is kept on the server (`kv_archive`, key `checks_undo`).
- A hidden finding comes back when the values behind it change (its `sig`).

The functions that decide are pure (they take a context dict) so they are easy to test.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import statistics
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Europe/Copenhagen")
UNDO_SECONDS = 120
HIDDEN_KEY = "checks_hidden"
UNDO_KEY = "checks_undo"

CAR_DATA_OLD_H = 3.0        # a plugged-in car whose data is older than this gets a warning
CHARGER_DATA_OLD_S = 180.0  # the engine refreshes charger data every few seconds
PRICE_OLD_H = 4.0           # prices fetched longer ago than this are called old
TOMORROW_AFTER_HOUR = 15    # tomorrow's prices are normally out at 13-14; warn from 15
NO_CHECK_MODES = ("off", "pause", "manual")


def _num(x: Any) -> float | None:
    try:
        if x is None or x == "":
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def _iso(x: Any) -> datetime | None:
    if not x:
        return None
    try:
        d = datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _truthy(x: Any) -> bool:
    return str(x).strip().lower() in ("1", "true", "yes", "on")


def _hours(h: float) -> str:
    if h < 1.5:
        return f"{max(1, round(h * 60))} min."
    if h < 48:
        return f"{h:.0f} timer".replace(".", ",")
    return f"{h / 24:.0f} dage"


def finding(fid: str, severity: str, text: str, sig: str, fix: dict[str, Any] | None = None,
            link: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"id": fid, "severity": severity, "text": text, "sig": sig}
    if fix:
        out["fix"] = fix
    if link:
        out["link"] = link
    return out


# ---------------------------------------------------------------------------------------------- implied battery size
def implied_capacity_kwh(sessions: list[dict[str, Any]], vehicle_id: str) -> tuple[float | None, int]:
    """The battery size the charging sessions point to (median), and how many sessions it rests on.

    kWh from the wall is about 90 % of what ends up in the battery; only sessions that moved the battery at least
    20 percentage points count, short ones are too imprecise."""
    vals: list[float] = []
    for s in sessions:
        if s.get("vehicle_id") != vehicle_id:
            continue
        a, b, kwh = _num(s.get("start_soc")), _num(s.get("end_soc")), _num(s.get("kwh"))
        if a is None or b is None or kwh is None or b - a < 20 or kwh <= 1:
            continue
        vals.append(kwh * 0.90 / ((b - a) / 100.0))
    if len(vals) < 3:
        return None, len(vals)
    return statistics.median(vals), len(vals)


# ---------------------------------------------------------------------------------------------- the checks
def _notify_ok(ctx: dict[str, Any]) -> bool:
    """Does a message reach anyone: the engine's own answer (Home Assistant or a phone with EV Ledger messages on)."""
    ok = ctx.get("notify_ok")
    return bool(str((ctx.get("settings") or {}).get("notify_targets") or "").strip()) if ok is None else bool(ok)


def compute_findings(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """ctx: now (UTC), settings, vehicles, chargers (rows merged with live values), site, prices, sessions, state_at."""
    now: datetime = ctx["now"]
    settings: dict[str, Any] = ctx.get("settings") or {}
    out: list[dict[str, Any]] = []

    # --- notify target
    if not _notify_ok(ctx):
        out.append(finding("notify_target", "warning",
                           "Ingen modtager til beskeder er sat op – du får ikke besked, hvis ladningen fejler. "
                           "Slå dem til på telefonen under Indstillinger → Beskeder.",
                           "none", link="settings:beskeder"))

    # --- prices
    pr = ctx.get("prices") or {}
    slots = pr.get("slots") or []
    if not slots:
        out.append(finding("prices_missing", "error",
                           "Elpriserne mangler – planen kan ikke finde de billigste timer.", "none",
                           fix={"action": "refresh_prices", "label": "Hent priser nu", "undoable": False}))
    else:
        last_fetch = pr.get("last_fetch")
        age_h = (now - last_fetch).total_seconds() / 3600 if last_fetch else None
        last_end = max(s["end"] for s in slots)
        if last_end < now:
            out.append(finding("prices_old", "error",
                               "Elpriserne er udløbet – de nyeste priser er ikke hentet.",
                               f"end={last_end:%Y%m%d%H}",
                               fix={"action": "refresh_prices", "label": "Hent priser nu", "undoable": False}))
        elif age_h is not None and age_h > PRICE_OLD_H:
            out.append(finding("prices_old", "warning",
                               f"Elpriserne blev sidst hentet for {_hours(age_h)} siden.",
                               f"age={int(age_h)}",
                               fix={"action": "refresh_prices", "label": "Hent priser nu", "undoable": False}))
        else:
            local = now.astimezone(LOCAL_TZ)
            if local.hour >= TOMORROW_AFTER_HOUR:
                tomorrow_start = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                if last_end.astimezone(LOCAL_TZ) < tomorrow_start + timedelta(hours=6):
                    out.append(finding("prices_tomorrow", "warning",
                                       "Priserne for i morgen er ikke kommet endnu – nattens plan bruger skønnede priser.",
                                       f"day={local:%Y%m%d}",
                                       fix={"action": "refresh_prices", "label": "Hent priser nu", "undoable": False}))

    # --- chargers
    state_at = ctx.get("state_at")
    for ch in ctx.get("chargers") or []:
        if not ch.get("enabled", True):
            continue
        cid, name = ch["id"], ch.get("name") or "Laderen"
        if ch.get("online") is False:
            out.append(finding(f"charger_offline:{cid}", "error",
                               f"{name} er ikke på nettet. Der sendes ingen kommandoer, før den er tilbage.", "offline"))
        elif state_at is not None and (now - state_at).total_seconds() > CHARGER_DATA_OLD_S:
            mins = (now - state_at).total_seconds() / 60
            out.append(finding(f"charger_old:{cid}", "warning",
                               f"Data fra {name} er {_hours(mins / 60)} gamle.", f"age={int(mins // 5)}"))
        mx, mn, fuse = _num(ch.get("max_current")), _num(ch.get("min_current")), _num(ch.get("main_fuse_a"))
        if mx is not None and mn is not None and mn > mx:
            out.append(finding(f"fuse_minmax:{cid}", "warning",
                               f"{name}: mindste ladestrøm ({mn:g} A) er større end den største ({mx:g} A).",
                               f"{mn:g}/{mx:g}", link="devices"))
        if mx is not None and fuse is not None and mx > fuse:
            out.append(finding(f"fuse_charger:{cid}", "warning",
                               f"{name} må trække {mx:g} A, men hovedsikringen er sat til {fuse:g} A.",
                               f"{mx:g}/{fuse:g}", link="devices"))

    # --- house meter vs. fuse protection
    site = ctx.get("site") or {}
    if _truthy(settings.get("fuse_protection_enabled")) and (site.get("online") is False or site.get("grid_w") is None):
        out.append(finding("fuse_no_meter", "warning",
                           "Beskyttelse af hovedsikringen er slået til, men der er ingen husmåler – den kan ikke virke.",
                           "on", fix={"action": "fuse_protection_off", "label": "Slå fra", "undoable": True},
                           link="settings"))

    # --- cars
    for v in ctx.get("vehicles") or []:
        vid, name = v["id"], v.get("name") or "Bilen"
        mode = str(v.get("charge_mode") or "smart")
        plugged = bool(v.get("plugged")) or bool(v.get("charging"))
        tel = v.get("telemetry") or {}

        # car's own limit below the target
        lim = _num(tel.get("charge_limit_soc"))
        tgt = _num(v.get("effective_target_soc")) or _num(v.get("target_soc"))
        if plugged and mode not in NO_CHECK_MODES and lim is not None and tgt is not None and lim < tgt - 0.5:
            fix = None
            if v.get("supports_commands"):
                fix = {"action": "raise_car_limit", "label": f"Sæt til {round(tgt)} %", "undoable": True}
            out.append(finding(f"car_limit:{vid}", "warning",
                               f"{name}: bilens egen ladegrænse er {round(lim)} %, men målet er {round(tgt)} % – "
                               f"bilen stopper før målet.", f"{round(lim)}/{round(tgt)}", fix=fix))

        # old car data
        if plugged and v.get("api_driver", "manual") not in ("manual", "", None):
            synced = _iso(v.get("last_api_sync"))
            age_h = (now - synced).total_seconds() / 3600 if synced else None
            if age_h is None or age_h > CAR_DATA_OLD_H:
                txt = (f"{name}: der er ikke hentet data fra bilen endnu." if age_h is None
                       else f"Data fra {name} er {_hours(age_h)} gamle – ladeplanen kan være forkert.")
                fix = {"action": "sync_vehicle", "label": "Hent nu", "undoable": False}
                out.append(finding(f"car_old:{vid}", "warning", txt, f"age={int((age_h or 99) // 3)}", fix=fix))

        # battery size looks wrong
        cap = _num(v.get("capacity_kwh"))
        implied, n = implied_capacity_kwh(ctx.get("sessions") or [], vid)
        if cap and implied and abs(implied - cap) / cap > 0.30:
            new_cap = round(implied)
            out.append(finding(f"battery_size:{vid}", "warning",
                               f"{name}: batteristørrelsen er sat til {cap:g} kWh, men dine ladninger tyder på ca. {new_cap} kWh.",
                               f"{cap:g}/{new_cap}",
                               fix={"action": "set_capacity", "label": f"Sæt til {new_cap} kWh", "undoable": True}))

        # week plan off while smart
        wp = v.get("week_plan") if isinstance(v.get("week_plan"), dict) else {}
        wp_days = [d for d in wp.values() if isinstance(d, dict) and d.get("enabled")]
        if mode == "smart" and not v.get("week_plan_enabled") and wp_days:
            out.append(finding(f"week_plan_off:{vid}", "warning",
                               f"{name}: du har lavet en ugeplan, men den er slået fra. Bilen følger kun det faste klokkeslæt.",
                               f"days={len(wp_days)}",
                               fix={"action": "enable_week_plan", "label": "Slå ugeplan til", "undoable": True}))
    return out


def apply_hidden(findings: list[dict[str, Any]], hidden: dict[str, str]) -> tuple[list[dict[str, Any]], int]:
    """Drop the findings the user hid, as long as their values are unchanged."""
    shown = [f for f in findings if hidden.get(f["id"]) != f["sig"]]
    return shown, len(findings) - len(shown)


# ---------------------------------------------------------------------------------------------- context
def build_context(engine: Any) -> dict[str, Any]:
    db = engine.db
    live = engine.live_state or {}
    now = datetime.now(UTC)
    live_v = live.get("vehicles") or {}
    live_c = live.get("chargers") or {}
    vehicles = []
    for row in db.list_rows("vehicles"):
        merged = {**db.mask_row(row), **(live_v.get(row["id"]) or {})}
        if "telemetry" not in merged or not merged["telemetry"]:
            merged["telemetry"] = dict(db.get_archive(f"veh_tel_{row['id']}") or {})
        merged.setdefault("supports_commands", bool(getattr(engine.vehicle_drivers.get(row["id"]), "supports_commands", False)))
        vehicles.append(merged)
    chargers = [{**db.mask_row(row), **(live_c.get(row["id"]) or {})} for row in db.list_rows("chargers")]
    prices = engine.prices
    return {
        "now": now,
        "settings": db.get_settings(),
        "notify_ok": engine._notify_configured(),
        "vehicles": vehicles,
        "chargers": chargers,
        "site": live.get("site") or {},
        "state_at": _iso(live.get("updated_at")),
        "prices": {
            "slots": [{"start": s.start, "end": s.end} for s in prices.slots],
            "last_fetch": prices.last_fetch,
            "last_source": prices.last_source,
            "last_error": getattr(prices, "last_error", None),
        },
        "sessions": db.list_sessions(limit=300),
    }


def list_checks(engine: Any) -> dict[str, Any]:
    all_f = compute_findings(build_context(engine))
    hidden = engine.db.get_archive(HIDDEN_KEY) or {}
    shown, n_hidden = apply_hidden(all_f, hidden if isinstance(hidden, dict) else {})
    return {"findings": shown, "hidden_count": n_hidden}


def hide(db: Any, fid: str, sig: str) -> None:
    hidden = db.get_archive(HIDDEN_KEY)
    hidden = dict(hidden) if isinstance(hidden, dict) else {}
    hidden[fid] = sig
    db.set_archive(HIDDEN_KEY, hidden)


def unhide_all(db: Any) -> None:
    db.set_archive(HIDDEN_KEY, {})


# ---------------------------------------------------------------------------------------------- fixes + undo
def _undo_store(db: Any) -> dict[str, Any]:
    raw = db.get_archive(UNDO_KEY)
    raw = dict(raw) if isinstance(raw, dict) else {}
    t = time.time()
    return {k: v for k, v in raw.items() if isinstance(v, dict) and float(v.get("until") or 0) > t}


def _remember_undo(db: Any, entry: dict[str, Any]) -> tuple[str, float]:
    store = _undo_store(db)
    token = secrets.token_urlsafe(8)
    until = time.time() + UNDO_SECONDS
    store[token] = {**entry, "until": until}
    db.set_archive(UNDO_KEY, store)
    return token, until


def _vid(fid: str) -> str:
    return fid.split(":", 1)[1] if ":" in fid else ""


async def apply_fix(engine: Any, fid: str) -> dict[str, Any]:
    """Run the one-tap fix of finding `fid`. Settings only, except raising the car's own limit (one vehicle command)."""
    db = engine.db
    found = next((f for f in compute_findings(build_context(engine)) if f["id"] == fid), None)
    if not found:
        return {"ok": False, "error": "Det er allerede rettet."}
    fix = found.get("fix")
    if not fix:
        return {"ok": False, "error": "Det kan ikke rettes med ét tryk."}
    action = fix["action"]
    ctx = build_context(engine)
    vid = _vid(fid)
    veh = next((v for v in ctx["vehicles"] if v["id"] == vid), None)
    undo: dict[str, Any] | None = None
    text = "Rettet."

    if action == "refresh_prices":
        await engine.prices.refresh_if_due(db.get_settings(), force=True)
        text = "Priserne er hentet igen."
    elif action == "sync_vehicle":
        await engine.sync_vehicle(vid, force_wake=False)
        text = "Data fra bilen er hentet."
    elif action == "raise_car_limit" and veh:
        tgt = int(round(_num(veh.get("effective_target_soc")) or _num(veh.get("target_soc")) or 80))
        old = _num((veh.get("telemetry") or {}).get("charge_limit_soc"))
        res = await engine.send_vehicle_command(vid, "set_charge_limit", {"percent": tgt}, source="opsaetningstjek",
                                                reason="Ret: bilens ladegrænse")
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or "Bilen tog ikke imod ændringen."}
        text = f"Bilens ladegrænse er sat til {tgt} %."
        if old is not None:
            undo = {"action": "set_car_limit", "vehicle_id": vid, "percent": int(round(old))}
    elif action == "enable_week_plan" and veh:
        db.save_vehicle({"week_plan_enabled": True}, vehicle_id=vid)
        undo = {"action": "set_week_plan", "vehicle_id": vid, "value": False}
        text = "Ugeplanen er slået til."
    elif action == "set_capacity" and veh:
        implied, _ = implied_capacity_kwh(ctx["sessions"], vid)
        if not implied:
            return {"ok": False, "error": "Der er ikke nok ladninger at regne på."}
        old = _num(veh.get("capacity_kwh"))
        db.save_vehicle({"capacity_kwh": float(round(implied))}, vehicle_id=vid)
        undo = {"action": "set_capacity", "vehicle_id": vid, "value": old}
        text = f"Batteristørrelsen er sat til {round(implied)} kWh."
    elif action == "fuse_protection_off":
        db.set_settings({"fuse_protection_enabled": "0"})
        undo = {"action": "set_setting", "key": "fuse_protection_enabled", "value": "1"}
        text = "Beskyttelse af hovedsikringen er slået fra."
    else:
        return {"ok": False, "error": "Ukendt rettelse."}

    out: dict[str, Any] = {"ok": True, "text": text}
    if undo:
        token, until = _remember_undo(db, undo)
        out.update({"undo_token": token, "undo_until": until, "undo_seconds": UNDO_SECONDS})
    return out


async def undo_fix(engine: Any, token: str) -> dict[str, Any]:
    db = engine.db
    store = _undo_store(db)
    entry = store.pop(token, None)
    db.set_archive(UNDO_KEY, store)
    if not entry:
        return {"ok": False, "error": "Fortrydelsen er udløbet (den gælder i 2 minutter)."}
    a = entry["action"]
    if a == "set_car_limit":
        res = await engine.send_vehicle_command(entry["vehicle_id"], "set_charge_limit", {"percent": entry["percent"]},
                                                source="opsaetningstjek", reason="Fortryd: bilens ladegrænse")
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or "Bilen tog ikke imod ændringen."}
    elif a == "set_week_plan":
        db.save_vehicle({"week_plan_enabled": bool(entry["value"])}, vehicle_id=entry["vehicle_id"])
    elif a == "set_capacity" and entry.get("value"):
        db.save_vehicle({"capacity_kwh": float(entry["value"])}, vehicle_id=entry["vehicle_id"])
    elif a == "set_setting":
        db.set_settings({entry["key"]: str(entry["value"])})
    else:
        return {"ok": False, "error": "Kan ikke fortrydes."}
    return {"ok": True, "text": "Rettelsen er fortrudt."}


# ---------------------------------------------------------------------------------------------- self-test
def _line(area: str, name: str, status: str, text: str) -> dict[str, str]:
    return {"area": area, "name": name, "status": status, "text": text}


def self_test_lines(ctx: dict[str, Any], polls: dict[str, Any]) -> list[dict[str, str]]:
    """Pure part of the self-test. `polls` maps charger id -> a fresh read ("ok"/"error" with detail) or is empty."""
    now: datetime = ctx["now"]
    lines: list[dict[str, str]] = []
    state_at = ctx.get("state_at")

    chs = [c for c in ctx.get("chargers") or [] if c.get("enabled", True)]
    if not chs:
        lines.append(_line("Ladere", "Lader", "error", "Ingen lader er sat op."))
    for ch in chs:
        name = ch.get("name") or "Laderen"
        poll = polls.get(ch["id"])
        if poll and poll.get("error"):
            lines.append(_line("Ladere", name, "error", f"Laderen svarer ikke ({poll['error']})."))
        elif ch.get("online") is False or (poll and poll.get("online") is False):
            lines.append(_line("Ladere", name, "error", "Laderen er ikke på nettet."))
        elif state_at is not None and (now - state_at).total_seconds() > CHARGER_DATA_OLD_S:
            lines.append(_line("Ladere", name, "warning", "Laderen svarer, men dens data er gamle."))
        else:
            lines.append(_line("Ladere", name, "ok", "Laderen er på nettet, og data er friske."))

    veh = ctx.get("vehicles") or []
    if not veh:
        lines.append(_line("Biler", "Bil", "error", "Ingen bil er sat op."))
    for v in veh:
        name = v.get("name") or "Bilen"
        tel = v.get("telemetry") or {}
        driver_manual = v.get("api_driver", "manual") in ("manual", "", None)
        synced = _iso(v.get("last_api_sync"))
        if driver_manual:
            lines.append(_line("Biler", name, "warning", "Bilen er ikke koblet på – batteriprocenten skal tastes ind."))
        elif synced is None:
            lines.append(_line("Biler", name, "warning", "Der er ikke hentet data fra bilen endnu."))
        else:
            age_h = (now - synced).total_seconds() / 3600
            if age_h > CAR_DATA_OLD_H:
                lines.append(_line("Biler", name, "warning", f"Data fra bilen er {_hours(age_h)} gamle."))
            else:
                lines.append(_line("Biler", name, "ok", "Data fra bilen er friske."))
        soc = _num(v.get("soc"))
        lines.append(_line("Biler", f"{name} · batteri", "ok" if soc is not None else "warning",
                           f"Batteriet er på {round(soc)} %." if soc is not None else "Batteriprocenten er ukendt."))
        lim = _num(tel.get("charge_limit_soc"))
        tgt = _num(v.get("effective_target_soc")) or _num(v.get("target_soc"))
        if lim is None:
            lines.append(_line("Biler", f"{name} · ladegrænse", "warning" if not driver_manual else "ok",
                               "Bilens egen ladegrænse kendes ikke." if not driver_manual else "Ikke relevant uden bilforbindelse."))
        elif tgt is not None and lim < tgt - 0.5:
            lines.append(_line("Biler", f"{name} · ladegrænse", "warning",
                               f"Bilens ladegrænse er {round(lim)} %, men målet er {round(tgt)} %."))
        else:
            lines.append(_line("Biler", f"{name} · ladegrænse", "ok", f"Bilens ladegrænse er {round(lim)} %."))

    pr = ctx.get("prices") or {}
    slots = pr.get("slots") or []
    if not slots:
        lines.append(_line("Elpriser", "I dag", "error", "Elpriserne mangler."))
        lines.append(_line("Elpriser", "I morgen", "error", "Elpriserne mangler."))
    else:
        local = now.astimezone(LOCAL_TZ)
        today0 = local.replace(hour=0, minute=0, second=0, microsecond=0)
        tom0 = today0 + timedelta(days=1)
        def covers(a: datetime, b: datetime) -> int:
            return sum(1 for s in slots if s["start"].astimezone(LOCAL_TZ) >= a and s["start"].astimezone(LOCAL_TZ) < b)
        lines.append(_line("Elpriser", "I dag", "ok" if covers(today0, tom0) else "error",
                           "Priserne for i dag er hentet." if covers(today0, tom0) else "Priserne for i dag mangler."))
        if covers(tom0, tom0 + timedelta(days=1)):
            lines.append(_line("Elpriser", "I morgen", "ok", "Priserne for i morgen er hentet."))
        elif local.hour >= TOMORROW_AFTER_HOUR:
            lines.append(_line("Elpriser", "I morgen", "warning", "Priserne for i morgen er ikke kommet endnu."))
        else:
            lines.append(_line("Elpriser", "I morgen", "ok", "Priserne for i morgen kommer først i eftermiddag."))
        last_fetch = pr.get("last_fetch")
        if last_fetch and (now - last_fetch).total_seconds() / 3600 > PRICE_OLD_H:
            lines.append(_line("Elpriser", "Hentet", "warning",
                               f"Priserne blev sidst hentet for {_hours((now - last_fetch).total_seconds() / 3600)} siden."))
        if pr.get("last_error"):
            lines.append(_line("Elpriser", "Seneste fejl", "warning", "Den seneste hentning af priser gav en fejl."))

    site = ctx.get("site") or {}
    if site.get("online") is False:
        lines.append(_line("Husmåler", "Måler", "error", "Husmåleren svarer ikke."))
    elif site.get("grid_w") is None and site.get("house_w") is None:
        lines.append(_line("Husmåler", "Måler", "warning", "Der er ingen husmåler sat op."))
    else:
        lines.append(_line("Husmåler", "Måler", "ok", "Husmåleren svarer."))

    prot = _truthy((ctx.get("settings") or {}).get("fuse_protection_enabled"))
    bad = [f for f in compute_findings({**ctx, "vehicles": [], "prices": {"slots": [{"start": now, "end": now + timedelta(days=2)}],
                                                                           "last_fetch": now}, "notify_ok": True})
           if f["id"].startswith("fuse_")]
    if bad:
        for f in bad:
            lines.append(_line("Sikring", "Indstillinger", "warning", f["text"]))
    else:
        lines.append(_line("Sikring", "Indstillinger", "ok",
                           "Beskyttelse af hovedsikringen er slået til og ser rigtig ud." if prot
                           else "Sikringsindstillingerne ser rigtige ud (beskyttelsen er slået fra)."))

    if _notify_ok(ctx):
        lines.append(_line("Beskeder", "Modtagere", "ok", "Der er sat modtagere til beskeder."))
    else:
        lines.append(_line("Beskeder", "Modtagere", "warning", "Ingen modtager til beskeder er sat op."))
    return lines


async def self_test(engine: Any, timeout_s: float = 6.0) -> dict[str, Any]:
    """Read-only. Chargers are asked for a fresh reading (a plain read, never a command); cars are not woken."""
    ctx = build_context(engine)
    polls: dict[str, Any] = {}

    async def one(cid: str, drv: Any) -> None:
        try:
            tel = await asyncio.wait_for(drv.poll(), timeout_s)
            polls[cid] = {"online": getattr(tel, "online", True)}
        except Exception as exc:
            polls[cid] = {"error": "ingen forbindelse" if isinstance(exc, asyncio.TimeoutError) else exc.__class__.__name__}

    await asyncio.gather(*[one(c["id"], engine.charger_drivers[c["id"]]) for c in ctx["chargers"]
                           if c.get("enabled", True) and c["id"] in engine.charger_drivers])
    lines = self_test_lines(ctx, polls)
    worst = "error" if any(l["status"] == "error" for l in lines) else ("warning" if any(l["status"] == "warning" for l in lines) else "ok")
    summary = {"ok": "Alt ser fint ud.", "warning": "Der er et par ting at se på.", "error": "Der er noget, der skal rettes."}[worst]
    return {"status": worst, "summary": summary, "lines": lines, "at": datetime.now(UTC).isoformat()}
