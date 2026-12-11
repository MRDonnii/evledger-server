"""Skrivebeskyttet adgang for AI-agenter (Antigravity, Codex, Claude m.fl.).

Adgang gives kun via en API-nøgle med rollen ``agent`` (oprettes af en administrator under
Indstillinger). Nøglen kan KUN læse ``/api/agent/*``, ``/api/health`` og ``/api/auth/me`` — alt
andet (styring, indstillinger, tokens, backup) afvises i middleware'en i ``app.py``.
Svarene her er whitelistet, så hemmeligheder (Tesla-tokens, HA-token, API-nøgler) aldrig udleveres.
"""
from __future__ import annotations

import logging
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any, Callable

from fastapi import Depends, HTTPException

VEHICLE_KEYS = (
    "id", "name", "model_key", "chemistry", "soc", "range_km", "plugged", "charging", "charge_mode",
    "charge_status", "target_soc", "effective_target_soc", "session_target_soc", "min_soc", "ready_by",
    "plan_strategy", "week_plan_enabled", "default_charge_mode", "one_time_active", "one_time_deadline", "one_time_target_soc",
    "planned_kwh", "planned_cost", "blocks", "last_api_sync", "api_driver", "supports_commands",
    "active_schedule_label", "lfp_calibration_due",
)
TELEMETRY_KEYS = (
    "awake", "shift_state", "speed_kmh", "charging_state", "charger_power_kw", "locked", "climate_on",
    "defrost_on", "sentry_mode", "odometer_km", "inside_temp_c", "outside_temp_c", "charge_limit_soc",
    "latitude", "longitude", "is_home", "at_home",
)
CHARGER_KEYS = ("id", "name", "state", "status", "status_explain", "power_w", "current_a", "active_phases",
                "active_vehicle_id", "fuse_throttled", "fuse_limit_a", "shadow_action")
SESSION_KEYS = ("id", "vehicle_id", "vehicle_name", "charger_name", "kind", "location_name", "started_at",
                "ended_at", "kwh", "cost", "currency", "solar_share_pct", "start_soc", "end_soc", "note")


class RingLogHandler(logging.Handler):
    """Gemmer de seneste advarsler/fejl i hukommelsen, så agenter kan læse dem uden Docker-adgang."""

    def __init__(self, capacity: int = 300) -> None:
        super().__init__(level=logging.WARNING)
        self.records: deque[dict[str, Any]] = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append({
                "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage()[:600],
            })
        except Exception:  # pragma: no cover - logging må aldrig vælte appen
            pass


def _pick(src: dict[str, Any] | None, keys: tuple[str, ...]) -> dict[str, Any]:
    src = src or {}
    return {k: src[k] for k in keys if k in src}


def _parse(ts: str | None) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(ts))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except Exception:
        return None


def build_overview(engine: Any, db: Any, version: str, session_limit: int = 5) -> dict[str, Any]:
    st = engine.live_state or {}
    vehicles = []
    for v in (st.get("vehicles") or {}).values():
        item = _pick(v, VEHICLE_KEYS)
        item["telemetry"] = _pick(v.get("telemetry"), TELEMETRY_KEYS)
        vehicles.append(item)
    return {
        "version": version,
        "generated_at": datetime.now(UTC).isoformat(),
        "state_updated_at": st.get("updated_at"),
        "price_now": st.get("price_now"),
        "price_source": st.get("price_source"),
        "dry_run": st.get("dry_run"),
        "ha_connected": bool((st.get("ha") or {}).get("connected")),
        "site": st.get("site"),
        "vehicles": vehicles,
        "chargers": [_pick(c, CHARGER_KEYS) for c in (st.get("chargers") or {}).values()],
        "recent_sessions": [_pick(s, SESSION_KEYS) for s in db.list_sessions(session_limit)],
    }


def build_diagnostics(engine: Any, db: Any) -> dict[str, Any]:
    """Hurtige selvtjek, der fanger de fejl vi tidligere har set i drift."""
    now = datetime.now(UTC)
    st = engine.live_state or {}
    findings: list[dict[str, str]] = []

    def add(level: str, code: str, text: str) -> None:
        findings.append({"level": level, "code": code, "text": text})

    for v in (st.get("vehicles") or {}).values():
        name = v.get("name") or v.get("id")
        tel = v.get("telemetry") or {}
        shift = str(tel.get("shift_state") or "").upper()
        if shift in ("D", "R", "N") and (v.get("plugged") or v.get("charging")):
            add("error", "stale_driving", f"{name}: står som kørende ({shift}), men er tilsluttet/lader.")
        if tel.get("awake") is False and tel.get("climate_on"):
            add("warn", "stale_climate", f"{name}: sover, men klima står som tændt.")
        synced = _parse(v.get("last_api_sync"))
        if synced and now - synced > timedelta(hours=6):
            add("info", "old_sync", f"{name}: sidste API-synk er {int((now - synced).total_seconds() // 3600)} t gammel (bilen sover muligvis).")
        if v.get("soc") is None:
            add("warn", "no_soc", f"{name}: ingen batteriprocent kendt.")
        if v.get("plugged") and not v.get("charging") and str(v.get("charge_status") or "") in ("", "unknown"):
            add("warn", "plugged_no_plan", f"{name}: tilsluttet, men ingen ladestatus/plan.")
    sessions = db.list_sessions(30)
    missing = [s for s in sessions if s.get("kind") == "home" and (s.get("start_soc") is None or s.get("end_soc") is None)]
    if missing:
        add("warn", "sessions_missing_soc", f"{len(missing)} af de seneste {len(sessions)} sessioner mangler batteriprocent (start/slut).")
    solar_false = [s for s in sessions if float(s.get("solar_share_pct") or 0) > 0 and not (st.get("site") or {}).get("has_solar")]
    if solar_false:
        add("warn", "false_solar", f"{len(solar_false)} sessioner har solandel > 0 %, men der er ingen solceller.")
    if st.get("dry_run"):
        add("warn", "dry_run", "Prøvekørsel (dry-run) er aktiv — der sendes ingen ladekommandoer.")
    updated = _parse(st.get("updated_at"))
    if not updated or now - updated > timedelta(minutes=3):
        add("error", "engine_stale", "Ladeservicens tilstand er ikke opdateret de seneste 3 minutter.")
    return {"generated_at": now.isoformat(), "ok": not any(f["level"] == "error" for f in findings), "findings": findings}


def register_agent_routes(app: Any, engine: Any, db: Any, version: str, current_user: Callable, log_handler: RingLogHandler) -> None:
    def agent_user(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if user.get("role") not in ("admin", "agent"):
            raise HTTPException(status_code=403, detail="Kræver administrator eller agent-nøgle")
        return user

    @app.get("/api/agent/overview")
    def agent_overview(limit: int = 5, _: dict = Depends(agent_user)) -> dict[str, Any]:
        return build_overview(engine, db, version, min(max(limit, 0), 50))

    @app.get("/api/agent/sessions")
    def agent_sessions(limit: int = 20, _: dict = Depends(agent_user)) -> list[dict[str, Any]]:
        return [_pick(s, SESSION_KEYS) for s in db.list_sessions(min(max(limit, 1), 200))]

    @app.get("/api/agent/diagnostics")
    def agent_diagnostics(_: dict = Depends(agent_user)) -> dict[str, Any]:
        return build_diagnostics(engine, db)

    @app.get("/api/agent/logs")
    def agent_logs(limit: int = 100, level: str = "WARNING", _: dict = Depends(agent_user)) -> dict[str, Any]:
        rank = {"WARNING": 30, "ERROR": 40, "CRITICAL": 50}
        floor = rank.get(level.upper(), 30)
        rows = [r for r in log_handler.records if rank.get(r["level"], 30) >= floor]
        return {"count": len(rows), "entries": rows[-min(max(limit, 1), 300):]}
