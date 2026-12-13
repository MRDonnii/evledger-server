"""SQLite persistence (WAL mode) and multi-brand EV catalog for EV Ledger – Smart Charge."""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from backend.catalog import load_ev_models
from backend.crypto import SecretBox

DEFAULT_DB_PATH = Path(os.environ.get("EVLEDGER_DB_PATH", "/data/evledger.db"))

# Expanded multi-brand EV catalog (Tesla, Mercedes-Benz, VW, Skoda, Hyundai, Kia, Polestar, Volvo, BMW, etc.)
VEHICLE_CATALOG: list[dict[str, Any]] = [
    {"key": "model3_2021_rwd", "brand": "Tesla", "name": "Model 3 RWD LFP (2021–2023)", "capacity_kwh": 57.5, "wh_per_km": 144, "chemistry": "lfp", "max_ac_kw": 11.0, "phases": 3},
    {"key": "model3_2023_rwd", "brand": "Tesla", "name": "Model 3 RWD Highland LFP (2024+)", "capacity_kwh": 57.5, "wh_per_km": 137, "chemistry": "lfp", "max_ac_kw": 11.0, "phases": 3},
    {"key": "model3_2017_lr_awd", "brand": "Tesla", "name": "Model 3 Long Range AWD (2019–2023)", "capacity_kwh": 75.0, "wh_per_km": 158, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "model3_2023_lr_awd", "brand": "Tesla", "name": "Model 3 Long Range AWD Highland (2024+)", "capacity_kwh": 75.0, "wh_per_km": 142, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "modely_2020_rwd", "brand": "Tesla", "name": "Model Y RWD LFP (2022–2024)", "capacity_kwh": 60.0, "wh_per_km": 153, "chemistry": "lfp", "max_ac_kw": 11.0, "phases": 3},
    {"key": "modely_2020_lr_awd", "brand": "Tesla", "name": "Model Y Long Range AWD (2020–2024)", "capacity_kwh": 75.0, "wh_per_km": 163, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "eqa_250", "brand": "Mercedes-Benz", "name": "EQA 250 / 300 / 350 4MATIC (2021–2023)", "capacity_kwh": 66.5, "wh_per_km": 175, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "eqa_250_plus", "brand": "Mercedes-Benz", "name": "EQA 250+ / 350 4MATIC (2023+)", "capacity_kwh": 70.5, "wh_per_km": 165, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "eqb_250_plus", "brand": "Mercedes-Benz", "name": "EQB 250+ (2023+)", "capacity_kwh": 70.5, "wh_per_km": 172, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "vw_id4_pro", "brand": "Volkswagen", "name": "ID.4 Pro (77 kWh)", "capacity_kwh": 77.0, "wh_per_km": 168, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "skoda_enyaq_85", "brand": "Skoda", "name": "Enyaq 85 (77 kWh)", "capacity_kwh": 77.0, "wh_per_km": 162, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "hyundai_ioniq5_lr", "brand": "Hyundai", "name": "IONIQ 5 Long Range (77.4 kWh)", "capacity_kwh": 74.0, "wh_per_km": 170, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "kia_ev6_lr", "brand": "Kia", "name": "EV6 Long Range (77.4 kWh)", "capacity_kwh": 74.0, "wh_per_km": 165, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "polestar_2_lr", "brand": "Polestar", "name": "Polestar 2 Long Range (79 kWh)", "capacity_kwh": 79.0, "wh_per_km": 159, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "volvo_ex30_sr", "brand": "Volvo", "name": "EX30 Single Motor LFP (49 kWh)", "capacity_kwh": 49.0, "wh_per_km": 167, "chemistry": "lfp", "max_ac_kw": 11.0, "phases": 3},
    {"key": "volvo_ex30_er", "brand": "Volvo", "name": "EX30 Extended Range NMC (64 kWh)", "capacity_kwh": 64.0, "wh_per_km": 165, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "bmw_i4_edrive40", "brand": "BMW", "name": "i4 eDrive40 (80.7 kWh)", "capacity_kwh": 80.7, "wh_per_km": 161, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
    {"key": "custom", "brand": "Anden bil", "name": "Brugerdefineret elbil", "capacity_kwh": 60.0, "wh_per_km": 165, "chemistry": "nmc", "max_ac_kw": 11.0, "phases": 3},
]

CATALOG_BY_KEY = {v["key"]: v for v in VEHICLE_CATALOG}


def lookup_ev_model(model_key: str) -> dict[str, Any]:
    if not model_key:
        return {}
    if model_key in CATALOG_BY_KEY:
        return CATALOG_BY_KEY[model_key]
    for m in load_ev_models():
        if m["id"] == model_key:
            return {
                "key": m["id"],
                "brand": m["brand"],
                "name": m["model"],
                "capacity_kwh": m["battery_kwh"],
                "chemistry": m["chemistry"].lower(),
                "max_ac_kw": m["ac_kw"],
                "phases": m["ac_phases"],
                "api_template": m.get("api_template", ""),
                "lfp_calibration_days": m.get("lfp_calibration_days", 0),
                "recommended_daily_pct": m.get("recommended_daily_pct", 80),
            }
    return {}


def _smart_days(value: Any) -> dict[str, str]:
    """Own ready-by times per weekday ("0" = Monday): {"5": "08:00"}. Days without one use ready_by; bad entries go."""
    out: dict[str, str] = {}
    for day, clock in (value.items() if isinstance(value, dict) else ()):
        text = _hhmm(clock) if clock else ""
        if str(day) in "0123456" and len(str(day)) == 1 and len(text) == 5 and text[2] == ":" and (text[:2] + text[3:]).isdigit():
            out[str(day)] = text
    return out


def _hhmm(value: Any) -> str:
    """A ready-by time stored as HH:MM: Home Assistant's time entities send "05:40:00"."""
    parts = str(value or "").strip().split(":")
    try:
        hour, minute = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
    except (TypeError, ValueError, IndexError):
        pass
    return str(value or "07:00")
# A car's normal charge mode (vehicles.default_charge_mode) and the one-time modes that go back to it on unplug.
DEFAULT_CHARGE_MODES = ("smart", "now", "price_cap", "cheapest", "fixed", "solar", "solar_cheapest", "off")
ONE_TIME_CHARGE_MODES = ("now", "manual", "pause")


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


LOCAL_TZ = ZoneInfo("Europe/Copenhagen")  # the household's day: "today" and "this month" are Danish local time (with DST)


class _ClosingConnection(sqlite3.Connection):
    """Close the SQLite connection when leaving a ``with db.connect():`` block so FDs never leak."""

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


class Database:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path or DEFAULT_DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.secrets = SecretBox(self.path.parent / ".secret_key")
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15.0, factory=_ClosingConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'family',
                    display_name TEXT NOT NULL DEFAULT '',
                    rfid_tag TEXT,
                    created_at TEXT NOT NULL,
                    last_login TEXT
                );
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS api_keys (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    key_hash TEXT UNIQUE NOT NULL,
                    prefix TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'admin',
                    created_at TEXT NOT NULL,
                    last_used TEXT
                );
                CREATE TABLE IF NOT EXISTS mfa_recovery_codes (
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    code_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, code_hash)
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS vehicles (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    model_key TEXT NOT NULL DEFAULT 'custom',
                    capacity_kwh REAL NOT NULL DEFAULT 60.0,
                    chemistry TEXT NOT NULL DEFAULT 'nmc',
                    charge_mode TEXT NOT NULL DEFAULT 'smart',
                    target_soc REAL NOT NULL DEFAULT 80.0,
                    min_soc REAL NOT NULL DEFAULT 20.0,
                    ready_by TEXT NOT NULL DEFAULT '07:00',
                    price_cap REAL NOT NULL DEFAULT 2.0,
                    nmc_top_up INTEGER NOT NULL DEFAULT 1,
                    top_up_soc REAL NOT NULL DEFAULT 80.0,
                    top_up_window_h REAL NOT NULL DEFAULT 3.0,
                    lfp_calibration_days INTEGER NOT NULL DEFAULT 0,
                    last_full_at TEXT,
                    soc REAL,
                    plugged INTEGER NOT NULL DEFAULT 0,
                    charging INTEGER NOT NULL DEFAULT 0,
                    rfid_tag TEXT,
                    owner_user_id TEXT,
                    ha_config TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chargers (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    driver TEXT NOT NULL DEFAULT 'simulator',
                    config TEXT NOT NULL DEFAULT '{}',
                    max_current REAL NOT NULL DEFAULT 16.0,
                    min_current REAL NOT NULL DEFAULT 6.0,
                    phases INTEGER NOT NULL DEFAULT 3,
                    supports_phase_switch INTEGER NOT NULL DEFAULT 0,
                    main_fuse_a REAL NOT NULL DEFAULT 25.0,
                    active_vehicle_id TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS solar_sites (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    driver TEXT NOT NULL DEFAULT 'simulator',
                    config TEXT NOT NULL DEFAULT '{}',
                    battery_priority TEXT NOT NULL DEFAULT 'car_first',
                    export_price REAL NOT NULL DEFAULT 0.30,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS charge_energy (
                    session_id TEXT NOT NULL,
                    vehicle_id TEXT,
                    bucket TEXT NOT NULL,
                    kwh REAL NOT NULL DEFAULT 0,
                    cost REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (session_id, bucket)
                );
                CREATE TABLE IF NOT EXISTS charge_sessions (
                    id TEXT PRIMARY KEY,
                    vehicle_id TEXT,
                    vehicle_name TEXT NOT NULL DEFAULT '',
                    charger_id TEXT,
                    charger_name TEXT NOT NULL DEFAULT '',
                    user_id TEXT,
                    rfid_tag TEXT,
                    kind TEXT NOT NULL DEFAULT 'home',
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    kwh REAL NOT NULL DEFAULT 0.0,
                    cost REAL NOT NULL DEFAULT 0.0,
                    currency TEXT NOT NULL DEFAULT 'DKK',
                    solar_share_pct REAL NOT NULL DEFAULT 0.0,
                    avg_co2_g REAL,
                    note TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS circuits (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    max_current_a REAL NOT NULL DEFAULT 25.0,
                    max_power_w REAL NOT NULL DEFAULT 17250.0,
                    parent_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trips (
                    id TEXT PRIMARY KEY,
                    vehicle_id TEXT,
                    vehicle_name TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    distance_km REAL NOT NULL DEFAULT 0.0,
                    start_odometer_km REAL,
                    end_odometer_km REAL,
                    start_soc REAL,
                    end_soc REAL,
                    outside_temp_c REAL
                );
                CREATE TABLE IF NOT EXISTS kv_archive (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_charge_sessions_started ON charge_sessions(started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_charge_sessions_vehicle ON charge_sessions(vehicle_id, started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_trips_started ON trips(started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires ON auth_sessions(expires_at);
            """)
            # Lightweight idempotent column migrations for v0.2.0 - v0.7.0
            migrations = [
                ("vehicles", "api_driver", "TEXT NOT NULL DEFAULT 'manual'"),
                ("vehicles", "api_template", "TEXT NOT NULL DEFAULT ''"),
                ("vehicles", "api_config", "TEXT NOT NULL DEFAULT ''"),
                ("vehicles", "vin", "TEXT NOT NULL DEFAULT ''"),
                ("vehicles", "range_km", "REAL"),
                ("vehicles", "last_api_sync", "TEXT"),
                ("vehicles", "color", "TEXT NOT NULL DEFAULT '#e2e8f0'"),
                ("vehicles", "body_style", "TEXT NOT NULL DEFAULT 'sedan'"),
                ("vehicles", "image_url", "TEXT NOT NULL DEFAULT ''"),
                ("vehicles", "week_plan_enabled", "INTEGER NOT NULL DEFAULT 0"),
                ("vehicles", "week_plan", "TEXT NOT NULL DEFAULT '{}'"),
                ("vehicles", "smart_days", "TEXT NOT NULL DEFAULT '{}'"),
                ("vehicles", "commute_config", "TEXT NOT NULL DEFAULT '{}'"),
                ("vehicles", "plan_strategy", "TEXT NOT NULL DEFAULT 'daily'"),
                ("vehicles", "cheap_price_limit", "REAL"),
                ("vehicles", "one_time_deadline", "TEXT NOT NULL DEFAULT ''"),
                ("vehicles", "one_time_target_soc", "REAL"),
                ("vehicles", "bonus_soc", "REAL"),
                ("vehicles", "priority", "INTEGER NOT NULL DEFAULT 1"),
                ("vehicles", "session_target_soc", "REAL"),
                ("vehicles", "notify_morning_receipt", "INTEGER NOT NULL DEFAULT 1"),
                ("vehicles", "notify_evening_warning", "INTEGER NOT NULL DEFAULT 1"),
                ("vehicles", "notify_cheap_fill", "INTEGER NOT NULL DEFAULT 1"),
                ("vehicles", "default_charge_mode", "TEXT NOT NULL DEFAULT ''"),
                ("chargers", "template_id", "TEXT NOT NULL DEFAULT ''"),
                ("chargers", "circuit_id", "TEXT"),
                ("chargers", "priority", "INTEGER NOT NULL DEFAULT 1"),
                ("solar_sites", "template_id", "TEXT NOT NULL DEFAULT ''"),
                ("solar_sites", "battery_grid_lock", "INTEGER NOT NULL DEFAULT 1"),
                ("solar_sites", "cloud_buffer_s", "INTEGER NOT NULL DEFAULT 180"),
                ("charge_sessions", "start_soc", "REAL"),
                ("charge_sessions", "end_soc", "REAL"),
                ("charge_sessions", "operator", "TEXT NOT NULL DEFAULT ''"),
                ("trips", "start_lat", "REAL"),
                ("trips", "start_lon", "REAL"),
                ("trips", "end_lat", "REAL"),
                ("trips", "end_lon", "REAL"),
                ("trips", "route_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("trips", "start_label", "TEXT NOT NULL DEFAULT ''"),
                ("trips", "end_label", "TEXT NOT NULL DEFAULT ''"),
                ("trips", "is_business", "INTEGER NOT NULL DEFAULT 0"),
                ("trips", "business_purpose", "TEXT NOT NULL DEFAULT ''"),
                ("trips", "employer", "TEXT NOT NULL DEFAULT ''"),
                ("trips", "reimbursement_rate_kr", "REAL"),
                ("trips", "reimbursement_kr", "REAL"),
                ("trips", "trip_cost_kr", "REAL"),
                ("trips", "note", "TEXT NOT NULL DEFAULT ''"),
                ("trips", "is_manual", "INTEGER NOT NULL DEFAULT 0"),
                ("charge_sessions", "location_name", "TEXT NOT NULL DEFAULT ''"),
                # Tofaktor (backend/twofactor.py): hemmeligheden ligger krypteret (SecretBox).
                ("users", "totp_secret", "TEXT NOT NULL DEFAULT ''"),
                ("users", "totp_pending", "TEXT NOT NULL DEFAULT ''"),
                ("users", "totp_last_counter", "INTEGER"),
                ("users", "totp_enabled_at", "TEXT"),
                ("auth_sessions", "mfa", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for tbl, col, ddl in migrations:
                cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if col not in cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
            # A car's normal charge mode (the star in the app; "Lad nu"/"Manuel"/"Pause" are one-time and go back to
            # it on unplug). Existing cars keep a regular mode they run in; a car in a one-time mode gets smart.
            conn.execute("UPDATE vehicles SET default_charge_mode = CASE WHEN charge_mode IN ('now', 'manual', 'pause') "
                         "THEN 'smart' ELSE charge_mode END WHERE default_charge_mode = ''")
            # Default global settings
            defaults = {
                "price_area": "DK1",
                "currency": "DKK",
                "vat_rate": "0.25",
                "tariff_dkk": "0.90",
                "price_source": "energidataservice",
                "ha_url": "",
                "ha_token": "",
                "ocpp_port": "8887",
                "site_name": "EV Ledger",
                "phase_switch_enabled": "1",
                "fuse_protection_enabled": "0",
                "auto_restart_charger_fault": "0",  # "Genstart laderen automatisk ved laderfejl" (CLAUDE.md, Ladesikkerhed 12)
                "plan_merge_gap_min": "60",
                "plan_merge_max_kr": "10",
                # "Fyld op når det er billigt": suggested only when it saves at least this much (kr and %)
                "cheap_fill_min_kr": "10",
                "cheap_fill_min_pct": "20",
                # Plan stability: a new plan replaces the one already made only when it saves more than both (0 = off).
                "plan_keep_min_kr": "0.50",
                "plan_keep_min_pct": "2",
                "phase_switch_delay_s": "180",
                "battery_grid_lock": "1",
                "solar_cloud_buffer_s": "180",
                "stromligning_postal": "",
                "stromligning_lat": "",
                "stromligning_lon": "",
                "stromligning_supplier": "",
                "stromligning_company_id": "",
                "stromligning_company_name": "",
                "stromligning_forecasts": "1",
                "stromligning_api_key": "",
                "business_rate_kr": "3.81",
                "business_cutoff_day": "0",
                "refund_enabled": "0",
                "refund_rate_kr": "0.89",
                # "1" = brugere uden tofaktor kan ikke logge ind udefra (Indstillinger -> Sikkerhed). Standard fra.
                "require_2fa_external": "0",
            }
            for k, v in defaults.items():
                conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    # --- Settings ---
    def get_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            raw = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
        if raw.get("ha_token"):
            raw["ha_token"] = self.secrets.decrypt_str(raw["ha_token"])
        if raw.get("stromligning_api_key"):
            raw["stromligning_api_key"] = self.secrets.decrypt_str(raw["stromligning_api_key"])
        return raw

    def set_settings(self, updates: dict[str, Any]) -> None:
        with self.connect() as conn:
            for k, v in updates.items():
                val = str(v)
                if k in ("ha_token", "stromligning_api_key") and val and not val.startswith("enc:v1:"):
                    if val == "••••••••":
                        continue
                    val = self.secrets.encrypt_str(val)
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, val))

    def mask_row(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        for col in ("config", "api_config", "ha_config"):
            if isinstance(out.get(col), dict):
                out[col] = self.secrets.mask_config(out[col])
        return out

    # --- Generic helpers ---
    def list_rows(self, table: str, order_by: str = "created_at ASC") -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY {order_by}").fetchall()
            return [self._decode_row(dict(r)) for r in rows]

    def get_row(self, table: str, row_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
            return self._decode_row(dict(row)) if row else None

    def delete_row(self, table: str, row_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
            return cur.rowcount > 0

    def _decode_row(self, row: dict[str, Any]) -> dict[str, Any]:
        for json_col in ("config", "ha_config", "api_config", "week_plan", "smart_days", "commute_config"):
            if json_col in row and isinstance(row[json_col], str):
                raw_val = row[json_col]
                if raw_val.startswith("enc:v1:"):
                    row[json_col] = self.secrets.decrypt_dict(raw_val)
                elif raw_val:
                    try:
                        row[json_col] = json.loads(raw_val)
                    except json.JSONDecodeError:
                        row[json_col] = {}
                else:
                    row[json_col] = {}
        for bool_col in ("nmc_top_up", "plugged", "charging", "supports_phase_switch", "enabled", "battery_grid_lock", "week_plan_enabled", "notify_morning_receipt", "notify_evening_warning", "notify_cheap_fill"):
            if bool_col in row:
                row[bool_col] = bool(row[bool_col])
        return row

    # --- Vehicles ---
    def save_vehicle(self, data: dict[str, Any], vehicle_id: str | None = None) -> dict[str, Any]:
        vid = vehicle_id or data.get("id") or uuid.uuid4().hex[:12]
        existing = self.get_row("vehicles", vid)
        cat = lookup_ev_model(data.get("model_key", ""))
        existing_api_cfg = existing.get("api_config", {}) if existing else {}
        incoming_api_cfg = data.get("api_config")
        merged_api_cfg = (
            self.secrets.merge_masked_update(existing_api_cfg, incoming_api_cfg)
            if isinstance(incoming_api_cfg, dict)
            else existing_api_cfg
        )
        # The week plan is only switched on or off when week_plan_enabled is sent. Setting the mode to smart (HA's select,
        # the default plan coming back after "Lad nu") used to switch it off silently, and the car was planned for the
        # daily 07:00 instead of the week plan's 05:30 (Claude AI, 2026-12-11).
        wp_enabled_val = int(bool(data.get("week_plan_enabled", existing.get("week_plan_enabled", False) if existing else False)))

        # default_charge_mode: the car's normal mode. Given explicitly (the star), or it follows a regular mode the user
        # picks; the one-time modes (now/manual/pause) never become the default by themselves.
        charge_mode_new = data.get("charge_mode", existing["charge_mode"] if existing else "smart")
        if charge_mode_new == "pv_only":  # the app's button "Kun sol" sent a name the engine does not know
            charge_mode_new = "solar"
        default_mode = str(data.get("default_charge_mode") or "")
        if default_mode not in DEFAULT_CHARGE_MODES:
            if "charge_mode" in data and charge_mode_new in DEFAULT_CHARGE_MODES and charge_mode_new not in ONE_TIME_CHARGE_MODES:
                default_mode = charge_mode_new
            elif existing and existing.get("default_charge_mode") in DEFAULT_CHARGE_MODES:
                default_mode = existing["default_charge_mode"]
            else:
                default_mode = charge_mode_new if (charge_mode_new in DEFAULT_CHARGE_MODES and charge_mode_new not in ONE_TIME_CHARGE_MODES) else "smart"

        row = {
            "id": vid,
            "name": data.get("name") or (existing["name"] if existing else "Elbil"),
            "model_key": data.get("model_key", existing["model_key"] if existing else "custom"),
            "capacity_kwh": float(data.get("capacity_kwh", existing["capacity_kwh"] if existing else cat.get("capacity_kwh", 60.0))),
            "chemistry": data.get("chemistry", existing["chemistry"] if existing else cat.get("chemistry", "nmc")),
            "charge_mode": charge_mode_new,
            "target_soc": float(data.get("target_soc", existing["target_soc"] if existing else cat.get("recommended_daily_pct", 80.0))),
            "min_soc": float(data.get("min_soc", existing["min_soc"] if existing else 20.0)),
            "ready_by": _hhmm(data.get("ready_by", existing["ready_by"] if existing else "07:00")),
            "price_cap": float(data.get("price_cap", existing["price_cap"] if existing else 2.0)),
            "nmc_top_up": int(bool(data.get("nmc_top_up", existing["nmc_top_up"] if existing else (cat.get("chemistry") == "nmc")))),
            "top_up_soc": float(data.get("top_up_soc", existing["top_up_soc"] if existing else 80.0)),
            "top_up_window_h": float(data.get("top_up_window_h", existing["top_up_window_h"] if existing else 3.0)),
            "lfp_calibration_days": int(data.get("lfp_calibration_days", existing["lfp_calibration_days"] if existing else (cat.get("lfp_calibration_days") or (7 if cat.get("chemistry") == "lfp" else 0)))),
            "last_full_at": data.get("last_full_at", existing["last_full_at"] if existing else None),
            "soc": data.get("soc", existing["soc"] if existing else 50.0),
            "plugged": int(bool(data.get("plugged", existing["plugged"] if existing else False))),
            "charging": int(bool(data.get("charging", existing["charging"] if existing else False))),
            "rfid_tag": data.get("rfid_tag", existing["rfid_tag"] if existing else None),
            "owner_user_id": data.get("owner_user_id", existing["owner_user_id"] if existing else None),
            "ha_config": json.dumps(data.get("ha_config", existing["ha_config"] if existing else {})),
            "api_driver": data.get("api_driver", existing.get("api_driver", "manual") if existing else "manual"),
            "api_template": data.get("api_template", existing.get("api_template", "") if existing else cat.get("api_template", "")),
            "api_config": self.secrets.encrypt_dict(merged_api_cfg),
            "vin": data.get("vin", existing.get("vin", "") if existing else ""),
            "range_km": data.get("range_km", existing.get("range_km") if existing else None),
            "last_api_sync": data.get("last_api_sync", existing.get("last_api_sync") if existing else None),
            "color": data.get("color", existing.get("color", "#e2e8f0") if existing else "#e2e8f0"),
            "body_style": data.get("body_style", existing.get("body_style") if existing else self._guess_body_style(data.get("name", "") + " " + data.get("model_key", ""))),
            "image_url": data.get("image_url", existing.get("image_url", "") if existing else ""),
            "week_plan_enabled": wp_enabled_val,
            "week_plan": json.dumps(data.get("week_plan", existing.get("week_plan", {}) if existing else {})),
            "smart_days": json.dumps(_smart_days(data.get("smart_days", existing.get("smart_days") if existing else {}))),
            "commute_config": json.dumps(data.get("commute_config", existing.get("commute_config", {}) if existing else {})),
            "plan_strategy": (
                str(data.get("plan_strategy") or (existing.get("plan_strategy") if existing else "daily"))
                if str(data.get("plan_strategy") or (existing.get("plan_strategy") if existing else "daily")) in ("daily", "week_safe", "week_cheapest")
                else "daily"
            ),
            "cheap_price_limit": (
                None if ("cheap_price_limit" in data and data["cheap_price_limit"] in ("", None))
                else (float(data["cheap_price_limit"]) if "cheap_price_limit" in data else (existing.get("cheap_price_limit") if existing else None))
            ),
            "one_time_deadline": (
                str(data["one_time_deadline"] or "") if "one_time_deadline" in data
                else str(existing.get("one_time_deadline", "") if existing else "")
            ),
            "one_time_target_soc": (
                None if ("one_time_target_soc" in data and data["one_time_target_soc"] in ("", None))
                else (float(data["one_time_target_soc"]) if "one_time_target_soc" in data else (existing.get("one_time_target_soc") if existing else None))
            ),
            "bonus_soc": (
                None if ("bonus_soc" in data and data["bonus_soc"] in ("", None))
                else (float(data["bonus_soc"]) if "bonus_soc" in data else (existing.get("bonus_soc") if existing else None))
            ),
            "priority": int(data.get("priority", existing.get("priority", 1) if existing else 1) or 1),
            "notify_morning_receipt": int(bool(data.get("notify_morning_receipt", existing.get("notify_morning_receipt", 1) if existing else 1))),
            "notify_evening_warning": int(bool(data.get("notify_evening_warning", existing.get("notify_evening_warning", 1) if existing else 1))),
            "notify_cheap_fill": int(bool(data.get("notify_cheap_fill", existing.get("notify_cheap_fill", 1) if existing else 1))),
            "session_target_soc": (
                None if ("session_target_soc" in data and data["session_target_soc"] in ("", None))
                else (float(data["session_target_soc"]) if "session_target_soc" in data else (existing.get("session_target_soc") if existing else None))
            ),
            "default_charge_mode": default_mode,
            "created_at": existing["created_at"] if existing else utcnow_iso(),
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        with self.connect() as conn:
            conn.execute(f"INSERT OR REPLACE INTO vehicles ({cols}) VALUES ({placeholders})", list(row.values()))
        return self.get_row("vehicles", vid) or row

    @staticmethod
    def _guess_body_style(text: str) -> str:
        t = (text or "").lower()
        if "buzz" in t or "van" in t:
            return "van"
        if any(k in t for k in ("id3", "id.3", "born", "mg4", "e208", "e-208", "500e", "renault_5", "zoe", "leaf", "spring", "mini", "dolphin", "ec3", "corsa", "inster")):
            return "hatch"
        if any(k in t for k in ("modely", "model_y", "model y", "my_", "eqa", "eqb", "eqc", "suv", "id4", "id.4", "id5", "enyaq", "elroq", "q4", "q6", "q8", "tavascan", "macan", "ioniq5", "kona", "ev3", "ev6", "ev9", "niro", "ex30", "ex40", "ex90", "polestar_3", "polestar_4", "ix1", "ix2", "ix3", "ix_", "atto", "sealion", "seal_u", "zs", "marvel", "scenic", "3008", "5008", "explorer", "capri", "mache", "mach-e", "g6", "g9", "el6", "zeekr_x", "smart", "ariya", "bz4x", "solterra", "avenger", "countryman", "grandland")):
            return "suv"
        return "sedan"

    # --- Chargers ---
    def save_charger(self, data: dict[str, Any], charger_id: str | None = None) -> dict[str, Any]:
        cid = charger_id or data.get("id") or uuid.uuid4().hex[:12]
        existing = self.get_row("chargers", cid)
        existing_cfg = existing.get("config", {}) if existing else {}
        incoming_cfg = data.get("config")
        merged_cfg = (
            self.secrets.merge_masked_update(existing_cfg, incoming_cfg)
            if isinstance(incoming_cfg, dict)
            else existing_cfg
        )
        row = {
            "id": cid,
            "name": data.get("name") or (existing["name"] if existing else "Ladeboks"),
            "driver": data.get("driver", existing["driver"] if existing else "simulator"),
            "template_id": data.get("template_id", existing.get("template_id", "") if existing else ""),
            "config": self.secrets.encrypt_dict(merged_cfg),
            "max_current": float(data.get("max_current", existing["max_current"] if existing else 16.0)),
            "min_current": float(data.get("min_current", existing["min_current"] if existing else 6.0)),
            "phases": int(data.get("phases", existing["phases"] if existing else 3)),
            "supports_phase_switch": int(bool(data.get("supports_phase_switch", existing["supports_phase_switch"] if existing else False))),
            "main_fuse_a": float(data.get("main_fuse_a", existing["main_fuse_a"] if existing else 25.0)),
            "circuit_id": data.get("circuit_id", existing.get("circuit_id") if existing else None),
            "priority": int(data.get("priority", existing.get("priority", 1) if existing else 1)),
            "active_vehicle_id": data.get("active_vehicle_id", existing["active_vehicle_id"] if existing else None),
            "enabled": int(bool(data.get("enabled", existing["enabled"] if existing else True))),
            "created_at": existing["created_at"] if existing else utcnow_iso(),
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        with self.connect() as conn:
            conn.execute(f"INSERT OR REPLACE INTO chargers ({cols}) VALUES ({placeholders})", list(row.values()))
        return self.get_row("chargers", cid) or row

    # --- Solar sites ---
    def save_solar(self, data: dict[str, Any], site_id: str | None = None) -> dict[str, Any]:
        sid = site_id or data.get("id") or uuid.uuid4().hex[:12]
        existing = self.get_row("solar_sites", sid)
        existing_cfg = existing.get("config", {}) if existing else {}
        incoming_cfg = data.get("config")
        merged_cfg = (
            self.secrets.merge_masked_update(existing_cfg, incoming_cfg)
            if isinstance(incoming_cfg, dict)
            else existing_cfg
        )
        row = {
            "id": sid,
            "name": data.get("name") or (existing["name"] if existing else "Solcelleanlæg"),
            "driver": data.get("driver", existing["driver"] if existing else "simulator"),
            "template_id": data.get("template_id", existing.get("template_id", "") if existing else ""),
            "config": self.secrets.encrypt_dict(merged_cfg),
            "battery_priority": data.get("battery_priority", existing["battery_priority"] if existing else "car_first"),
            "battery_grid_lock": int(bool(data.get("battery_grid_lock", existing.get("battery_grid_lock", True) if existing else True))),
            "cloud_buffer_s": int(data.get("cloud_buffer_s", existing.get("cloud_buffer_s", 180) if existing else 180)),
            "export_price": float(data.get("export_price", existing["export_price"] if existing else 0.30)),
            "enabled": int(bool(data.get("enabled", existing["enabled"] if existing else True))),
            "created_at": existing["created_at"] if existing else utcnow_iso(),
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        with self.connect() as conn:
            conn.execute(f"INSERT OR REPLACE INTO solar_sites ({cols}) VALUES ({placeholders})", list(row.values()))
        return self.get_row("solar_sites", sid) or row

    # --- Circuits (hierarchical load balancing) ---
    def save_circuit(self, data: dict[str, Any], circuit_id: str | None = None) -> dict[str, Any]:
        cid = circuit_id or data.get("id") or uuid.uuid4().hex[:12]
        existing = self.get_row("circuits", cid)
        row = {
            "id": cid,
            "name": data.get("name") or (existing["name"] if existing else "Hovedsikring"),
            "max_current_a": float(data.get("max_current_a", existing["max_current_a"] if existing else 25.0)),
            "max_power_w": float(data.get("max_power_w", existing["max_power_w"] if existing else 17250.0)),
            "parent_id": data.get("parent_id", existing["parent_id"] if existing else None),
            "created_at": existing["created_at"] if existing else utcnow_iso(),
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        with self.connect() as conn:
            conn.execute(f"INSERT OR REPLACE INTO circuits ({cols}) VALUES ({placeholders})", list(row.values()))
        return self.get_row("circuits", cid) or row

    # --- Charge sessions ---
    def add_session(self, data: dict[str, Any]) -> dict[str, Any]:
        sid = data.get("id") or uuid.uuid4().hex[:12]
        row = {
            "id": sid,
            "vehicle_id": data.get("vehicle_id"),
            "vehicle_name": data.get("vehicle_name", ""),
            "charger_id": data.get("charger_id"),
            "charger_name": data.get("charger_name", ""),
            "user_id": data.get("user_id"),
            "rfid_tag": data.get("rfid_tag"),
            "kind": data.get("kind", "home"),
            "started_at": data.get("started_at") or utcnow_iso(),
            "ended_at": data.get("ended_at"),
            "kwh": round(float(data.get("kwh", 0.0)), 3),
            "cost": round(float(data.get("cost", 0.0)), 2),
            "currency": data.get("currency", "DKK"),
            "solar_share_pct": round(float(data.get("solar_share_pct", 0.0)), 1),
            "avg_co2_g": data.get("avg_co2_g"),
            "note": data.get("note", ""),
            "start_soc": data.get("start_soc"),
            "end_soc": data.get("end_soc"),
            "operator": str(data.get("operator") or ""),
            "location_name": str(data.get("location_name") or ""),
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        with self.connect() as conn:
            conn.execute(f"INSERT OR REPLACE INTO charge_sessions ({cols}) VALUES ({placeholders})", list(row.values()))
        return self.get_row("charge_sessions", sid) or row

    def add_energy(self, session_id: str, vehicle_id: str | None, when: datetime, kwh: float, cost: float) -> None:
        """Book energy on the quarter of the hour it was used in (UTC quarter start), so days and prices stay right."""
        if kwh <= 0 and cost <= 0:
            return
        w = when.astimezone(UTC)
        bucket = w.replace(minute=(w.minute // 15) * 15, second=0, microsecond=0).isoformat()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO charge_energy (session_id, vehicle_id, bucket, kwh, cost) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(session_id, bucket) DO UPDATE SET kwh = kwh + excluded.kwh, cost = cost + excluded.cost""",
                (session_id, vehicle_id, bucket, float(kwh), float(cost)),
            )

    def list_sessions(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM charge_sessions ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _parse_iso_dt(val: str | None) -> datetime | None:
        if not val:
            return None
        try:
            dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except Exception:
            return None

    def _has_trip_between(self, conn: sqlite3.Connection, t1: datetime, t2: datetime, vehicle_id: str | None) -> bool:
        rows = conn.execute("SELECT started_at, vehicle_id FROM trips ORDER BY started_at ASC").fetchall()
        for r in rows:
            if vehicle_id and r["vehicle_id"] and r["vehicle_id"] != vehicle_id:
                continue
            ts = self._parse_iso_dt(r["started_at"])
            if ts and t1 <= ts <= t2:
                return True
        return False

    def get_resumable_session(
        self,
        charger_id: str,
        vehicle_id: str | None,
        max_gap_hours: float = 8.0,
    ) -> dict[str, Any] | None:
        """Find the latest home session on this charger/vehicle that can be resumed after pause or restart."""
        now = datetime.now(UTC)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM charge_sessions WHERE charger_id = ? AND kind = 'home' ORDER BY started_at DESC LIMIT 1",
                (charger_id,),
            ).fetchone()
            if not row:
                return None
            sess = dict(row)
            if vehicle_id and sess.get("vehicle_id") and sess["vehicle_id"] != vehicle_id:
                return None
            ref_dt = self._parse_iso_dt(sess.get("ended_at") or sess.get("started_at"))
            if not ref_dt:
                return None
            gap_h = (now - ref_dt).total_seconds() / 3600.0
            if gap_h < 0 or gap_h > max_gap_hours:
                return None
            if self._has_trip_between(conn, ref_dt, now, vehicle_id):
                return None
            return sess

    def consolidate_sessions(self, max_gap_hours: float = 8.0) -> dict[str, int]:
        """Merge consecutive home sessions split by pauses/restarts (when no trip occurred between them) and drop 0-kWh noise."""
        with self.connect() as conn:
            sessions = [
                dict(r)
                for r in conn.execute("SELECT * FROM charge_sessions ORDER BY started_at ASC").fetchall()
            ]
            if not sessions:
                return {"before": 0, "after": 0, "merged": 0, "dropped": 0}
            trips = [
                dict(r)
                for r in conn.execute("SELECT started_at, vehicle_id FROM trips ORDER BY started_at ASC").fetchall()
            ]

            def has_trip(t1: datetime, t2: datetime, vid: str | None) -> bool:
                for tr in trips:
                    if vid and tr.get("vehicle_id") and tr["vehicle_id"] != vid:
                        continue
                    ts = self._parse_iso_dt(tr.get("started_at"))
                    if ts and t1 <= ts <= t2:
                        return True
                return False

            keep: list[dict[str, Any]] = []
            delete_ids: list[str] = []
            merge_into: dict[str, str] = {}
            dropped = 0
            merged_count = 0

            for s in sessions:
                kwh_val = float(s.get("kwh") or 0.0)
                cost_val = float(s.get("cost") or 0.0)
                if kwh_val <= 0.02 and cost_val <= 0.02 and s.get("ended_at"):
                    # Drop finished 0-kWh noise rows (keep only if started within last 5 minutes)
                    st_dt = self._parse_iso_dt(s.get("started_at"))
                    if not st_dt or (datetime.now(UTC) - st_dt).total_seconds() > 300:
                        delete_ids.append(s["id"])
                        dropped += 1
                        continue

                if not keep:
                    keep.append(s)
                    continue

                prev = keep[-1]
                t_prev_end = self._parse_iso_dt(prev.get("ended_at") or prev.get("started_at"))
                t_cur_start = self._parse_iso_dt(s.get("started_at"))
                gap_h = (t_cur_start - t_prev_end).total_seconds() / 3600.0 if (t_prev_end and t_cur_start) else 999.0
                same_group = (
                    prev.get("kind") == "home"
                    and s.get("kind") == "home"
                    and prev.get("vehicle_id") == s.get("vehicle_id")
                    and prev.get("charger_id") == s.get("charger_id")
                    and 0.0 <= gap_h <= max_gap_hours
                    and t_prev_end is not None
                    and t_cur_start is not None
                    and not has_trip(t_prev_end, t_cur_start, s.get("vehicle_id"))
                )
                if same_group:
                    prev_kwh = float(prev.get("kwh") or 0.0)
                    cur_kwh = float(s.get("kwh") or 0.0)
                    tot_kwh = prev_kwh + cur_kwh
                    if tot_kwh > 0:
                        prev_solar = prev_kwh * float(prev.get("solar_share_pct") or 0.0)
                        cur_solar = cur_kwh * float(s.get("solar_share_pct") or 0.0)
                        prev["solar_share_pct"] = round((prev_solar + cur_solar) / tot_kwh, 1)
                    prev["kwh"] = round(tot_kwh, 3)
                    prev["cost"] = round(float(prev.get("cost") or 0.0) + float(s.get("cost") or 0.0), 2)
                    if s.get("ended_at") or s.get("started_at"):
                        prev["ended_at"] = s.get("ended_at") or s.get("started_at")
                    if prev.get("start_soc") is None and s.get("start_soc") is not None:
                        prev["start_soc"] = s["start_soc"]
                    if s.get("end_soc") is not None:
                        prev["end_soc"] = s["end_soc"]
                    if s.get("avg_co2_g") is not None and prev.get("avg_co2_g") is None:
                        prev["avg_co2_g"] = s["avg_co2_g"]
                    prev["_dirty"] = True
                    merge_into[s["id"]] = prev["id"]
                    delete_ids.append(s["id"])
                    merged_count += 1
                else:
                    keep.append(s)

            if delete_ids:
                self.set_archive(
                    "sessions_pre_consolidate_backup",
                    {
                        "backed_up_at": datetime.now(UTC).isoformat(),
                        "deleted_rows": [s for s in sessions if s["id"] in set(delete_ids)],
                    },
                )
            for did, keep_id in merge_into.items():
                # the merged session keeps the energy bookings of the sessions it swallowed
                conn.execute(
                    """INSERT INTO charge_energy (session_id, vehicle_id, bucket, kwh, cost)
                       SELECT ?, vehicle_id, bucket, kwh, cost FROM charge_energy WHERE session_id = ?
                       ON CONFLICT(session_id, bucket) DO UPDATE SET kwh = kwh + excluded.kwh, cost = cost + excluded.cost""",
                    (keep_id, did),
                )
            for did in delete_ids:
                conn.execute("DELETE FROM charge_energy WHERE session_id = ?", (did,))
                conn.execute("DELETE FROM charge_sessions WHERE id = ?", (did,))
            for row in keep:
                if row.pop("_dirty", False):
                    conn.execute(
                        """UPDATE charge_sessions
                           SET ended_at = ?, kwh = ?, cost = ?, solar_share_pct = ?,
                               start_soc = ?, end_soc = ?, avg_co2_g = ?
                           WHERE id = ?""",
                        (
                            row.get("ended_at"),
                            row.get("kwh"),
                            row.get("cost"),
                            row.get("solar_share_pct"),
                            row.get("start_soc"),
                            row.get("end_soc"),
                            row.get("avg_co2_g"),
                            row["id"],
                        ),
                    )
        return {
            "before": len(sessions),
            "after": len(keep),
            "merged": merged_count,
            "dropped": dropped,
        }

    # --- Trips & Archive (imported from HA EV Ledger) ---
    def add_trip(self, data: dict[str, Any]) -> dict[str, Any]:
        tid = str(data.get("id") or uuid.uuid4().hex[:12])
        row = {
            "id": tid,
            "vehicle_id": data.get("vehicle_id"),
            "vehicle_name": str(data.get("vehicle_name") or ""),
            "started_at": str(data.get("started_at") or utcnow_iso()),
            "ended_at": data.get("ended_at"),
            "distance_km": round(float(data.get("distance_km") or 0.0), 2),
            "start_odometer_km": data.get("start_odometer_km"),
            "end_odometer_km": data.get("end_odometer_km"),
            "start_soc": data.get("start_soc"),
            "end_soc": data.get("end_soc"),
            "outside_temp_c": data.get("outside_temp_c"),
            "start_lat": data.get("start_lat"),
            "start_lon": data.get("start_lon"),
            "end_lat": data.get("end_lat"),
            "end_lon": data.get("end_lon"),
            "route_json": data.get("route_json") if isinstance(data.get("route_json"), str) else json.dumps(data.get("route_json") or []),
            "start_label": str(data.get("start_label") or ""),
            "end_label": str(data.get("end_label") or ""),
            "is_business": 1 if data.get("is_business") else 0,
            "business_purpose": str(data.get("business_purpose") or ""),
            "employer": str(data.get("employer") or ""),
            "reimbursement_rate_kr": float(data["reimbursement_rate_kr"]) if data.get("reimbursement_rate_kr") not in (None, "") else None,
            "reimbursement_kr": float(data["reimbursement_kr"]) if data.get("reimbursement_kr") not in (None, "") else None,
            "trip_cost_kr": float(data["trip_cost_kr"]) if data.get("trip_cost_kr") not in (None, "") else None,
            "note": str(data.get("note") or ""),
            "is_manual": 1 if data.get("is_manual") else 0,
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        with self.connect() as conn:
            conn.execute(f"INSERT OR REPLACE INTO trips ({cols}) VALUES ({placeholders})", list(row.values()))
        return row

    def get_trip(self, trip_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
            return dict(row) if row else None

    def estimate_trip_cost_kr(self, trip: dict[str, Any]) -> float:
        """Estimate electricity cost in DKK for a trip using SoC delta (or 0.18 kWh/km) * avg charge price."""
        dist = float(trip.get("distance_km") or 0.0)
        s_soc = trip.get("start_soc")
        e_soc = trip.get("end_soc")
        bat_kwh = 75.0
        with self.connect() as conn:
            if trip.get("vehicle_id"):
                vrow = conn.execute("SELECT capacity_kwh FROM vehicles WHERE id = ?", (trip["vehicle_id"],)).fetchone()
                if vrow and vrow["capacity_kwh"]:
                    bat_kwh = float(vrow["capacity_kwh"])
            avg_row = conn.execute(
                "SELECT COALESCE(SUM(cost),0) AS c, COALESCE(SUM(kwh),0) AS k FROM charge_sessions WHERE kwh > 0"
            ).fetchone()
        avg_price = (float(avg_row["c"]) / float(avg_row["k"])) if (avg_row and float(avg_row["k"]) > 0.1) else 2.0
        if s_soc is not None and e_soc is not None and float(s_soc) > float(e_soc):
            used_kwh = ((float(s_soc) - float(e_soc)) / 100.0) * bat_kwh
        else:
            used_kwh = dist * 0.18
        return round(max(0.0, used_kwh * avg_price), 2)

    def update_trip(self, trip_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_trip(trip_id)
        if not existing:
            return None
        allowed = {
            "vehicle_id", "vehicle_name", "started_at", "ended_at", "distance_km",
            "start_label", "end_label", "is_business", "business_purpose", "employer",
            "reimbursement_rate_kr", "reimbursement_kr", "trip_cost_kr", "note",
        }
        updates: dict[str, Any] = {}
        for k, v in data.items():
            if k not in allowed:
                continue
            if k == "is_business":
                updates[k] = 1 if v else 0
            elif k in ("distance_km", "reimbursement_rate_kr", "reimbursement_kr", "trip_cost_kr"):
                updates[k] = None if v in (None, "") else round(float(v), 2)
            elif k in ("vehicle_name", "business_purpose", "employer", "start_label", "end_label", "note"):
                updates[k] = str(v or "").strip()
            else:
                updates[k] = v
        merged = {**existing, **updates}
        # Auto-populate reimbursement & estimated trip cost when marked as business
        if merged.get("is_business"):
            rate = merged.get("reimbursement_rate_kr")
            if rate is None:
                rate = float(self.get_settings().get("business_rate_kr") or 3.81)
                updates["reimbursement_rate_kr"] = round(rate, 2)
            if merged.get("reimbursement_kr") is None and "reimbursement_kr" not in data:
                updates["reimbursement_kr"] = round(float(merged.get("distance_km") or 0.0) * float(rate), 2)
            if merged.get("trip_cost_kr") is None and "trip_cost_kr" not in data:
                updates["trip_cost_kr"] = self.estimate_trip_cost_kr(merged)
        if updates:
            set_sql = ", ".join(f"{k} = ?" for k in updates)
            with self.connect() as conn:
                conn.execute(f"UPDATE trips SET {set_sql} WHERE id = ?", [*updates.values(), trip_id])
        return self.get_trip(trip_id)

    def delete_trip(self, trip_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
            return cur.rowcount > 0

    def list_trips(self, limit: int = 1000) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM trips ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def set_archive(self, key: str, value: Any) -> None:
        with self.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO kv_archive (key, value) VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))

    def get_archive(self, key: str) -> Any:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM kv_archive WHERE key = ?", (key,)).fetchone()
            return json.loads(row["value"]) if row else None

    def create_backup(self, keep: int = 14) -> Path:
        """Create a consistent online SQLite backup (WAL-safe) and prune old backups."""
        bdir = self.path.parent / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y-%m-%d")
        target = bdir / f"evledger-{stamp}.db"
        tmp = bdir / f".evledger-{stamp}.tmp.db"
        with sqlite3.connect(self.path) as src, sqlite3.connect(tmp) as dst:
            src.backup(dst)
        tmp.replace(target)
        existing = sorted(bdir.glob("evledger-*.db"), key=lambda p: p.name, reverse=True)
        for old in existing[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
        return target

    def list_backups(self) -> list[dict[str, Any]]:
        bdir = self.path.parent / "backups"
        if not bdir.is_dir():
            return []
        out = []
        for p in sorted(bdir.glob("evledger-*.db"), key=lambda x: x.name, reverse=True):
            st = p.stat()
            out.append({
                "name": p.name,
                "size_kb": round(st.st_size / 1024, 1),
                "modified": datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
            })
        return out

    def build_backup_zip(self) -> bytes:
        """Return a zip archive with a fresh online SQLite backup + uploaded vehicle photos."""
        import io, zipfile
        fresh = self.create_backup()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(fresh, arcname="evledger.db")
            up_dir = self.path.parent / "uploads"
            if up_dir.is_dir():
                for f in up_dir.iterdir():
                    if f.is_file():
                        zf.write(f, arcname=f"uploads/{f.name}")
        return buf.getvalue()

    def monthly_refund_report(self, month_ym: str | None = None, refund_rate_kr: float = 0.89, refund_enabled: bool = False) -> dict[str, Any]:
        """Aggregate monthly sessions per vehicle/RFID with optional Danish electricity tax refund calculation."""
        eff_rate = float(refund_rate_kr) if refund_enabled else 0.0
        ym = month_ym or datetime.now(UTC).strftime("%Y-%m")
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM charge_sessions WHERE substr(started_at, 1, 7) = ? ORDER BY started_at DESC",
                (ym,),
            ).fetchall()
            months_avail = [
                r[0] for r in conn.execute(
                    "SELECT DISTINCT substr(started_at, 1, 7) AS ym FROM charge_sessions WHERE started_at IS NOT NULL ORDER BY ym DESC LIMIT 24"
                ).fetchall() if r[0]
            ]
        by_group: dict[str, dict[str, Any]] = {}
        tot_kwh = tot_grid_kwh = tot_solar_kwh = tot_cost = tot_refund = 0.0
        sessions_out = []
        for r in rows:
            s = dict(r)
            kwh = float(s.get("kwh") or 0.0)
            solar_pct = float(s.get("solar_share_pct") or 0.0)
            solar_kwh = kwh * (solar_pct / 100.0)
            grid_kwh = max(0.0, kwh - solar_kwh)
            cost = float(s.get("cost") or 0.0)
            kind = str(s.get("kind") or "home")
            # Danish electricity tax refund applies to home grid-charged kWh when enabled
            refund_kr = grid_kwh * eff_rate if kind in ("home", "guest") else 0.0
            vname = s.get("vehicle_name") or "Ukendt bil"
            rfid = s.get("rfid_tag") or ""
            gkey = f"{vname}|{kind}|{rfid}"
            g = by_group.setdefault(gkey, {
                "vehicle_name": vname,
                "kind": kind,
                "rfid_tag": rfid,
                "sessions": 0,
                "kwh": 0.0,
                "grid_kwh": 0.0,
                "solar_kwh": 0.0,
                "cost_kr": 0.0,
                "refund_kr": 0.0,
                "net_cost_kr": 0.0,
            })
            g["sessions"] += 1
            g["kwh"] += kwh
            g["grid_kwh"] += grid_kwh
            g["solar_kwh"] += solar_kwh
            g["cost_kr"] += cost
            g["refund_kr"] += refund_kr
            g["net_cost_kr"] += max(0.0, cost - refund_kr)
            tot_kwh += kwh
            tot_grid_kwh += grid_kwh
            tot_solar_kwh += solar_kwh
            tot_cost += cost
            tot_refund += refund_kr
            sessions_out.append({
                "started_at": s.get("started_at"),
                "vehicle_name": vname,
                "kind": kind,
                "rfid_tag": rfid,
                "kwh": round(kwh, 2),
                "grid_kwh": round(grid_kwh, 2),
                "cost_kr": round(cost, 2),
                "refund_kr": round(refund_kr, 2),
            })
        groups = [
            {
                **g,
                "kwh": round(g["kwh"], 2),
                "grid_kwh": round(g["grid_kwh"], 2),
                "solar_kwh": round(g["solar_kwh"], 2),
                "cost_kr": round(g["cost_kr"], 2),
                "refund_kr": round(g["refund_kr"], 2),
                "net_cost_kr": round(g["net_cost_kr"], 2),
            }
            for g in by_group.values()
        ]
        groups.sort(key=lambda x: -x["kwh"])
        return {
            "month": ym,
            "available_months": months_avail or [ym],
            "refund_enabled": bool(refund_enabled),
            "configured_refund_rate_kr": round(refund_rate_kr, 4),
            "refund_rate_kr": round(eff_rate, 4),
            "total_sessions": len(rows),
            "total_kwh": round(tot_kwh, 2),
            "total_grid_kwh": round(tot_grid_kwh, 2),
            "total_solar_kwh": round(tot_solar_kwh, 2),
            "total_cost_kr": round(tot_cost, 2),
            "total_refund_kr": round(tot_refund, 2),
            "net_cost_kr": round(max(0.0, tot_cost - tot_refund), 2),
            "groups": groups,
            "sessions": sessions_out[:200],
        }

    def business_trips_report(
        self,
        from_date: str | None = None,
        to_date: str | None = None,
        month_ym: str | None = None,
        cutoff_day: int = 0,
        default_rate_kr: float = 3.81,
    ) -> dict[str, Any]:
        """Aggregate business trips (firmakørsel) for a period (month + optional cutoff day or custom range) plus monthly & yearly totals."""
        import calendar
        from datetime import date, timedelta

        ym = month_ym or datetime.now(UTC).strftime("%Y-%m")
        if from_date and to_date:
            p_from, p_to = from_date[:10], to_date[:10]
        else:
            yr_i, mo_i = map(int, ym.split("-"))
            last_day = calendar.monthrange(yr_i, mo_i)[1]
            cday = max(0, min(28, int(cutoff_day or 0)))
            if cday == 0 or cday >= last_day:
                p_from = f"{yr_i:04d}-{mo_i:02d}-01"
                p_to = f"{yr_i:04d}-{mo_i:02d}-{last_day:02d}"
            else:
                prev_mo = 12 if mo_i == 1 else mo_i - 1
                prev_yr = yr_i - 1 if mo_i == 1 else yr_i
                prev_last = calendar.monthrange(prev_yr, prev_mo)[1]
                prev_cut = min(cday, prev_last)
                start_dt = date(prev_yr, prev_mo, prev_cut) + timedelta(days=1)
                end_dt = date(yr_i, mo_i, min(cday, last_day))
                p_from, p_to = start_dt.isoformat(), end_dt.isoformat()

        with self.connect() as conn:
            all_biz = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM trips WHERE is_business = 1 ORDER BY started_at DESC"
                ).fetchall()
            ]
            months_avail = [
                r[0] for r in conn.execute(
                    "SELECT DISTINCT substr(started_at, 1, 7) AS ym FROM trips WHERE started_at IS NOT NULL ORDER BY ym DESC LIMIT 36"
                ).fetchall() if r[0]
            ]

        period_trips: list[dict[str, Any]] = []
        by_month_map: dict[str, dict[str, Any]] = {}
        by_year_map: dict[str, dict[str, Any]] = {}
        tot_km = tot_ret = tot_cost = 0.0

        for t in all_biz:
            d_str = str(t.get("started_at") or "")[:10]
            ym_k = d_str[:7]
            yr_k = d_str[:4]
            km = float(t.get("distance_km") or 0.0)
            rate = float(t.get("reimbursement_rate_kr") if t.get("reimbursement_rate_kr") is not None else default_rate_kr)
            ret = float(t.get("reimbursement_kr") if t.get("reimbursement_kr") is not None else round(km * rate, 2))
            cost = float(t.get("trip_cost_kr") if t.get("trip_cost_kr") is not None else self.estimate_trip_cost_kr(t))
            net = round(ret - cost, 2)

            if ym_k:
                bm = by_month_map.setdefault(ym_k, {"ym": ym_k, "trips": 0, "km": 0.0, "reimbursement_kr": 0.0, "cost_kr": 0.0, "net_kr": 0.0})
                bm["trips"] += 1
                bm["km"] += km
                bm["reimbursement_kr"] += ret
                bm["cost_kr"] += cost
                bm["net_kr"] += net
            if yr_k:
                by = by_year_map.setdefault(yr_k, {"year": yr_k, "trips": 0, "km": 0.0, "reimbursement_kr": 0.0, "cost_kr": 0.0, "net_kr": 0.0})
                by["trips"] += 1
                by["km"] += km
                by["reimbursement_kr"] += ret
                by["cost_kr"] += cost
                by["net_kr"] += net

            if p_from <= d_str <= p_to:
                tot_km += km
                tot_ret += ret
                tot_cost += cost
                period_trips.append({
                    **t,
                    "reimbursement_rate_kr": round(rate, 2),
                    "reimbursement_kr": round(ret, 2),
                    "trip_cost_kr": round(cost, 2),
                    "net_kr": net,
                })

        by_month = [
            {k: (round(v, 2) if isinstance(v, float) else v) for k, v in m.items()}
            for m in sorted(by_month_map.values(), key=lambda x: x["ym"], reverse=True)
        ]
        by_year = [
            {k: (round(v, 2) if isinstance(v, float) else v) for k, v in y.items()}
            for y in sorted(by_year_map.values(), key=lambda x: x["year"], reverse=True)
        ]
        if ym not in months_avail:
            months_avail.insert(0, ym)

        return {
            "month": ym,
            "cutoff_day": int(cutoff_day or 0),
            "period_from": p_from,
            "period_to": p_to,
            "default_rate_kr": round(default_rate_kr, 2),
            "available_months": months_avail,
            "totals": {
                "trips": len(period_trips),
                "km": round(tot_km, 1),
                "reimbursement_kr": round(tot_ret, 2),
                "cost_kr": round(tot_cost, 2),
                "net_kr": round(tot_ret - tot_cost, 2),
            },
            "trips": period_trips,
            "by_month": by_month,
            "by_year": by_year,
        }

    def history_summary(self) -> dict[str, Any]:
        now_local = datetime.now(UTC).astimezone(LOCAL_TZ)
        day_prefix = now_local.strftime("%Y-%m-%d")
        month_prefix = now_local.strftime("%Y-%m")
        with self.connect() as conn:
            sc = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(kwh),0) AS kwh, COALESCE(SUM(cost),0) AS cost FROM charge_sessions").fetchone()
            tc = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(distance_km),0) AS km, MAX(end_odometer_km) AS odo FROM trips").fetchone()
            dt_row = {"km": sum(
                float(t["distance_km"] or 0.0)
                for t in conn.execute("SELECT started_at, distance_km FROM trips WHERE started_at >= ?",
                                      ((now_local - timedelta(days=2)).astimezone(UTC).strftime("%Y-%m-%d"),)).fetchall()
                if (self._parse_iso_dt(t["started_at"]) or datetime.min.replace(tzinfo=UTC)).astimezone(LOCAL_TZ).strftime("%Y-%m-%d") == day_prefix
            )}
            miss_row = conn.execute("SELECT COUNT(*) AS n FROM charge_sessions WHERE kwh > 0.1 AND (cost IS NULL OR cost <= 0)").fetchone()
            lt_row = conn.execute(
                "SELECT distance_km, started_at, ended_at, start_soc, end_soc, outside_temp_c FROM trips ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            lc_row = conn.execute(
                "SELECT kwh, cost, started_at, ended_at, start_soc, end_soc, kind, location_name FROM charge_sessions ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            m_trips = conn.execute(
                "SELECT substr(started_at,1,7) AS ym, COALESCE(SUM(distance_km),0) AS km FROM trips WHERE started_at IS NOT NULL GROUP BY ym ORDER BY ym DESC LIMIT 12"
            ).fetchall()
            m_chg = conn.execute(
                "SELECT substr(started_at,1,7) AS ym, COALESCE(SUM(kwh),0) AS kwh, COALESCE(SUM(cost),0) AS cost FROM charge_sessions WHERE started_at IS NOT NULL GROUP BY ym ORDER BY ym DESC LIMIT 12"
            ).fetchall()

        total_kwh = round(float(sc["kwh"]), 1)
        total_cost = round(float(sc["cost"]), 2)
        total_km = round(float(tc["km"]), 1)

        chg_by_m = {r["ym"]: {"kwh": round(float(r["kwh"]), 1), "cost": round(float(r["cost"]), 2)} for r in m_chg}
        trip_by_m = {r["ym"]: round(float(r["km"]), 1) for r in m_trips}
        all_months = sorted(set(chg_by_m.keys()) | set(trip_by_m.keys()), reverse=True)[:12]
        months = [
            {
                "month": ym,
                "distance_km": trip_by_m.get(ym, 0.0),
                "kwh": chg_by_m.get(ym, {}).get("kwh", 0.0),
                "cost": chg_by_m.get(ym, {}).get("cost", 0.0),
            }
            for ym in all_months
        ]

        # Efficiency score from real trips (start_soc -> end_soc) vs 160 Wh/km Danish baseline
        with self.connect() as conn:
            cap_row = conn.execute("SELECT capacity_kwh FROM vehicles LIMIT 1").fetchone()
            cap_kwh = float(cap_row["capacity_kwh"]) if cap_row and cap_row["capacity_kwh"] else 57.5
            trip_eff_rows = conn.execute(
                "SELECT substr(started_at,1,7) AS ym, distance_km, start_soc, end_soc FROM trips "
                "WHERE distance_km >= 3 AND start_soc IS NOT NULL AND end_soc IS NOT NULL AND start_soc > end_soc"
            ).fetchall()

        tot_ekm, tot_ekwh = 0.0, 0.0
        cur_ekm, cur_ekwh = 0.0, 0.0
        for r in trip_eff_rows:
            dkm = float(r["distance_km"])
            dkwh = ((float(r["start_soc"]) - float(r["end_soc"])) / 100.0) * cap_kwh
            if 0.05 * dkm <= dkwh <= 0.45 * dkm:
                tot_ekm += dkm
                tot_ekwh += dkwh
                if r["ym"] == month_prefix:
                    cur_ekm += dkm
                    cur_ekwh += dkwh

        eff_score = 100
        if tot_ekm >= 30 and tot_ekwh > 3:
            wh_km = (tot_ekwh * 1000.0) / tot_ekm
            eff_score = max(60, min(135, round((160.0 / max(80.0, wh_km)) * 100.0)))

        monthly_perf = eff_score
        if cur_ekm >= 15 and cur_ekwh > 1.5:
            m_wh_km = (cur_ekwh * 1000.0) / cur_ekm
            monthly_perf = max(60, min(135, round((160.0 / max(80.0, m_wh_km)) * 100.0)))

        last_trip = None
        if lt_row:
            last_trip = {
                "distance_km": round(float(lt_row["distance_km"] or 0.0), 1),
                "started_at": lt_row["started_at"],
                "ended_at": lt_row["ended_at"],
                "start_soc": lt_row["start_soc"],
                "end_soc": lt_row["end_soc"],
                "outside_temp_c": lt_row["outside_temp_c"],
            }

        last_charge = None
        if lc_row:
            last_charge = {
                "kwh": round(float(lc_row["kwh"] or 0.0), 2),
                "price": round(float(lc_row["cost"] or 0.0), 2),
                "price_currency": "DKK",
                "started_at": lc_row["started_at"],
                "ended_at": lc_row["ended_at"],
                "start_battery_pct": lc_row["start_soc"],
                "end_battery_pct": lc_row["end_soc"],
                "location_name": lc_row["location_name"] or ("Hjemme" if lc_row["kind"] == "home" else "Offentlig"),
            }

        # 12-month cost chart + year-before comparison for HA Ladeudgifter chart
        with self.connect() as conn:
            cs_all = conn.execute(
                "SELECT substr(started_at,1,7) AS ym, kind, kwh, cost FROM charge_sessions WHERE started_at IS NOT NULL"
            ).fetchall()
        cur_y = now_local.year
        cur_m = now_local.month
        year_prefix = f"{cur_y}"
        prev_year_prefix = f"{cur_y - 1}"
        by_ym: dict[str, dict[str, Any]] = {}
        year_kwh = 0.0
        year_unpriced = 0
        prev_year_cost = 0.0
        prev_year_kwh = 0.0
        for row in cs_all:
            ym = str(row["ym"] or "")
            if len(ym) != 7:
                continue
            k = float(row["kwh"] or 0.0)
            c = float(row["cost"] or 0.0)
            is_home = str(row["kind"] or "home").lower() == "home"
            rec = by_ym.setdefault(ym, {"month": ym, "cost": 0.0, "kwh": 0.0, "home_cost": 0.0, "public_cost": 0.0, "charges": 0, "unpriced": 0})
            rec["cost"] += c
            rec["kwh"] += k
            if is_home:
                rec["home_cost"] += c
            else:
                rec["public_cost"] += c
            rec["charges"] += 1
            if k > 0.1 and c <= 0:
                rec["unpriced"] += 1
            if ym.startswith(year_prefix):
                year_kwh += k
                if k > 0.1 and c <= 0:
                    year_unpriced += 1
            elif ym.startswith(prev_year_prefix):
                prev_year_cost += c
                prev_year_kwh += k

        def _ym_shift(y: int, m: int, delta: int) -> str:
            idx = (y * 12 + (m - 1)) + delta
            return f"{idx // 12:04d}-{(idx % 12) + 1:02d}"

        def _norm_m(ym_key: str) -> dict[str, Any]:
            r = by_ym.get(ym_key)
            if not r:
                return {"month": ym_key, "cost": 0.0, "kwh": 0.0, "home_cost": 0.0, "public_cost": 0.0, "charges": 0, "unpriced": 0}
            return {
                "month": ym_key,
                "cost": round(r["cost"], 2),
                "kwh": round(r["kwh"], 1),
                "home_cost": round(r["home_cost"], 2),
                "public_cost": round(r["public_cost"], 2),
                "charges": int(r["charges"]),
                "unpriced": int(r["unpriced"]),
            }

        months_12 = [_norm_m(_ym_shift(cur_y, cur_m, d)) for d in range(-11, 1)]
        months_12_before = [_norm_m(_ym_shift(cur_y, cur_m, d - 12)) for d in range(-11, 1)]
        cost_chart = {
            "kwh": round(year_kwh, 1),
            "previous_year": round(prev_year_cost, 2),
            "previous_year_kwh": round(prev_year_kwh, 1),
            "unpriced": int(year_unpriced),
            "months": months_12,
            "months_year_before": months_12_before,
        }

        tyres_raw = self.get_archive("tyres") or {"sets": [], "changes": []}
        tyres_summary = self._compute_tyres_summary(tyres_raw, round(float(tc["odo"]), 1) if tc["odo"] is not None else None, cap_kwh)

        return {
            "sessions_count": int(sc["n"]),
            "total_kwh": total_kwh,
            "total_cost": total_cost,
            "avg_price_per_kwh": round(total_cost / total_kwh, 2) if total_kwh > 0 else 0.0,
            "trips_count": int(tc["n"]),
            "total_km": total_km,
            "distance_today_km": round(float(dt_row["km"]), 1),
            "charges_needing_price": int(miss_row["n"]),
            "last_trip": last_trip,
            "last_charge": last_charge,
            "monthly_performance": monthly_perf,
            "months": months,
            "cost_chart": cost_chart,
            "battery_efficiency_score": eff_score,
            "odometer_km": round(float(tc["odo"]), 0) if tc["odo"] is not None else None,
            "tyres": tyres_raw,
            "tyres_summary": tyres_summary,
            "operator_prices": self.get_archive("operator_prices"),
        }

    def _compute_tyres_summary(self, tyres_raw: dict[str, Any], current_odo_km: float | None, cap_kwh: float) -> dict[str, Any]:
        """Compute per-tyre-set distance, Wh/km consumption, avg temperature, and active set."""
        sets = list(tyres_raw.get("sets") or [])
        changes = sorted(list(tyres_raw.get("changes") or []), key=lambda c: str(c.get("at") or ""))
        with self.connect() as conn:
            trips = conn.execute(
                "SELECT started_at, distance_km, start_soc, end_soc, outside_temp_c FROM trips WHERE started_at IS NOT NULL ORDER BY started_at ASC"
            ).fetchall()

        # Build intervals: [(start_iso, end_iso_or_none, set_id, start_odo, end_odo_or_current)]
        intervals: list[tuple[str, str | None, str, float | None, float | None]] = []
        for i, ch in enumerate(changes):
            sid = str(ch.get("set_id") or "")
            t_start = str(ch.get("at") or "")
            t_end = str(changes[i + 1].get("at") or "") if i + 1 < len(changes) else None
            odo_s = float(ch["odometer_km"]) if ch.get("odometer_km") is not None else None
            odo_e = (
                float(changes[i + 1]["odometer_km"])
                if (i + 1 < len(changes) and changes[i + 1].get("odometer_km") is not None)
                else current_odo_km
            )
            intervals.append((t_start, t_end, sid, odo_s, odo_e))

        per_set: dict[str, dict[str, Any]] = {}
        for s in sets:
            sid = str(s.get("id") or "")
            per_set[sid] = {
                **s,
                "km_tracked": 0.0,
                "km_odo": 0.0,
                "kwh_used": 0.0,
                "eff_km": 0.0,
                "trips": 0,
                "temps": [],
                "bands": {
                    "frost": {"label": "< 0 °C", "icon": "🥶", "km": 0.0, "kwh": 0.0, "trips": 0},
                    "cold": {"label": "0–5 °C", "icon": "❄️", "km": 0.0, "kwh": 0.0, "trips": 0},
                    "cool": {"label": "5–10 °C", "icon": "🌬️", "km": 0.0, "kwh": 0.0, "trips": 0},
                    "mild": {"label": "10–15 °C", "icon": "🌤️", "km": 0.0, "kwh": 0.0, "trips": 0},
                    "warm": {"label": "≥ 15 °C", "icon": "☀️", "km": 0.0, "kwh": 0.0, "trips": 0},
                },
                "mounted_since": None,
                "mounted_odo": None,
                "last_note": None,
            }

        for t_start, t_end, sid, odo_s, odo_e in intervals:
            if sid not in per_set:
                continue
            ps = per_set[sid]
            if odo_s is not None and odo_e is not None and odo_e >= odo_s:
                ps["km_odo"] += (odo_e - odo_s)
            ps["mounted_since"] = t_start
            ps["mounted_odo"] = round(odo_s, 0) if odo_s is not None else None

        for ch in changes:
            sid = str(ch.get("set_id") or "")
            if sid in per_set and ch.get("note"):
                per_set[sid]["last_note"] = ch.get("note")

        for tr in trips:
            ts = str(tr["started_at"] or "")
            dkm = float(tr["distance_km"] or 0.0)
            if dkm <= 0.1:
                continue
            matched_sid = None
            for t_start, t_end, sid, _, _ in intervals:
                if ts >= t_start and (t_end is None or ts < t_end):
                    matched_sid = sid
                    break
            if not matched_sid and intervals:
                matched_sid = intervals[-1][2]
            if matched_sid and matched_sid in per_set:
                ps = per_set[matched_sid]
                ps["km_tracked"] += dkm
                ps["trips"] += 1
                s0, s1 = tr["start_soc"], tr["end_soc"]
                if dkm >= 3 and s0 is not None and s1 is not None and float(s0) > float(s1):
                    dkwh = ((float(s0) - float(s1)) / 100.0) * cap_kwh
                    if 0.05 * dkm <= dkwh <= 0.45 * dkm:
                        ps["kwh_used"] += dkwh
                        ps["eff_km"] += dkm
                        if tr["outside_temp_c"] is not None:
                            tc_v = float(tr["outside_temp_c"])
                            bkey = "frost" if tc_v < 0 else ("cold" if tc_v < 5 else ("cool" if tc_v < 10 else ("mild" if tc_v < 15 else "warm")))
                            ps["bands"][bkey]["km"] += dkm
                            ps["bands"][bkey]["kwh"] += dkwh
                            ps["bands"][bkey]["trips"] += 1
                if tr["outside_temp_c"] is not None:
                    ps["temps"].append(float(tr["outside_temp_c"]))

        active_set_id = str(changes[-1].get("set_id") or "") if changes else (str(sets[0].get("id") or "") if sets else None)
        sets_out = []
        for s in sets:
            sid = str(s.get("id") or "")
            ps = per_set[sid]
            km_total = round(float(s.get("km_before") or 0.0) + max(ps["km_odo"], ps["km_tracked"]), 0)
            wh_km = round((ps["kwh_used"] / ps["eff_km"]) * 1000.0) if ps["eff_km"] >= 15 else None
            avg_temp = round(sum(ps["temps"]) / len(ps["temps"]), 1) if ps["temps"] else None
            temp_bands = []
            for bkey in ("frost", "cold", "cool", "mild", "warm"):
                b = ps["bands"][bkey]
                if b["km"] >= 5.0 and b["kwh"] > 0.2:
                    temp_bands.append({
                        "key": bkey,
                        "label": b["label"],
                        "icon": b["icon"],
                        "wh_per_km": round((b["kwh"] / b["km"]) * 1000.0),
                        "km": round(b["km"], 0),
                        "trips": b["trips"],
                    })
            sets_out.append({
                "id": sid,
                "name": s.get("name") or "Dæksæt",
                "kind": s.get("kind") or "summer",
                "brand": s.get("brand"),
                "model": s.get("model"),
                "rim_inch": s.get("rim_inch"),
                "active": sid == active_set_id,
                "retired": bool(s.get("retired")),
                "km_total": km_total,
                "km_since_change": round(max(ps["km_odo"], ps["km_tracked"]), 0),
                "trips": ps["trips"],
                "kwh_used": round(ps["kwh_used"], 1),
                "wh_per_km": wh_km,
                "avg_temp_c": avg_temp,
                "temp_bands": temp_bands,
                "mounted_since": ps["mounted_since"],
                "mounted_odo": ps["mounted_odo"],
                "note": ps["last_note"] or s.get("note"),
            })

        active_set = next((x for x in sets_out if x["active"]), sets_out[0] if sets_out else None)
        return {
            "active_set_id": active_set["id"] if active_set else None,
            "active_name": active_set["name"] if active_set else None,
            "active_kind": active_set["kind"] if active_set else None,
            "odometer_km": round(current_odo_km, 0) if current_odo_km is not None else None,
            "sets": sets_out,
            "changes": list(reversed(changes))[:12],
        }

    def session_stats(self) -> dict[str, Any]:
        """Aggregate charging kWh and cost for today, this month, this year, and all-time (Danish local days).

        Energy is counted on the day it was used (booked per quarter in charge_energy), not on the day the session
        started: a night charge that began the evening before belongs to the morning it ran in. Sessions without
        bookings (older data) fall back to their start time, in local time.
        """
        now_local = datetime.now(UTC).astimezone(LOCAL_TZ)
        day_prefix = now_local.strftime("%Y-%m-%d")
        month_prefix = now_local.strftime("%Y-%m")
        year_prefix = now_local.strftime("%Y")

        def blank() -> dict[str, float]:
            return {"energy_today_kwh": 0.0, "cost_today": 0.0, "energy_month_kwh": 0.0, "cost_month": 0.0,
                    "energy_year_kwh": 0.0, "cost_year": 0.0, "energy_total_kwh": 0.0, "cost_total": 0.0}

        totals = blank()
        per_vehicle: dict[str, dict[str, float]] = {}

        def add(vid: str, local_day: str, kwh: float, cost: float) -> None:
            targets = [totals] + ([per_vehicle.setdefault(vid, blank())] if vid else [])
            for t in targets:
                t["energy_total_kwh"] += kwh
                t["cost_total"] += cost
                if local_day.startswith(year_prefix):
                    t["energy_year_kwh"] += kwh
                    t["cost_year"] += cost
                if local_day.startswith(month_prefix):
                    t["energy_month_kwh"] += kwh
                    t["cost_month"] += cost
                if local_day.startswith(day_prefix):
                    t["energy_today_kwh"] += kwh
                    t["cost_today"] += cost

        def to_local(ts_raw: Any) -> str:
            dt = self._parse_iso_dt(str(ts_raw or ""))
            return dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d") if dt else str(ts_raw or "")

        with self.connect() as conn:
            rows = conn.execute("SELECT id, vehicle_id, started_at, kwh, cost FROM charge_sessions").fetchall()
            booked = conn.execute(
                "SELECT session_id, bucket, SUM(kwh) AS kwh, SUM(cost) AS cost FROM charge_energy GROUP BY session_id, bucket"
            ).fetchall()
        by_sess: dict[str, list[Any]] = {}
        for b in booked:
            by_sess.setdefault(b["session_id"], []).append(b)
        for r in rows:
            kwh = float(r["kwh"] or 0.0)
            cost = float(r["cost"] or 0.0)
            vid = str(r["vehicle_id"] or "")
            b_kwh = b_cost = 0.0
            for b in by_sess.get(r["id"], []):
                add(vid, to_local(b["bucket"]), float(b["kwh"]), float(b["cost"]))
                b_kwh += float(b["kwh"])
                b_cost += float(b["cost"])
            # what the bookings do not cover (older data, or a session that began before bookings existed)
            rest_kwh, rest_cost = kwh - b_kwh, cost - b_cost
            if abs(rest_kwh) > 0.0005 or abs(rest_cost) > 0.005:
                add(vid, to_local(r["started_at"]), rest_kwh, rest_cost)
        for k in totals:
            totals[k] = round(totals[k], 2)
        for pv in per_vehicle.values():
            for k in pv:
                pv[k] = round(pv[k], 2)
        return {"totals": totals, "by_vehicle": per_vehicle}

    def seed_demo_if_empty(self) -> None:
        """Seed a ready-to-test simulator setup on first boot so the user can test immediately."""
        if self.list_rows("vehicles") or self.list_rows("chargers"):
            return
        v1 = self.save_vehicle({
            "name": "Model 3 RWD (Demo)",
            "model_key": "model3_2021_rwd",
            "capacity_kwh": 57.5,
            "chemistry": "lfp",
            "charge_mode": "solar_cheapest",
            "target_soc": 80.0,
            "soc": 54.0,
            "plugged": True,
            "lfp_calibration_days": 7,
        })
        self.save_charger({
            "name": "Indkørsel (Simulator / OCPP-klar)",
            "driver": "simulator",
            "max_current": 16.0,
            "phases": 3,
            "main_fuse_a": 25.0,
            "active_vehicle_id": v1["id"],
        })
        self.save_solar({
            "name": "Solceller & Husbatteri (Simulator)",
            "driver": "simulator",
            "config": {"pv_w": 6200, "house_w": 1100, "battery_w": 0, "battery_soc": 78},
        })
