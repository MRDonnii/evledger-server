"""Real-time EV charging, solar surplus, main-fuse load balancing, and ledger engine."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import time as time_mod
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from .catalog.car_images import resolve_car_image, resolve_default_car_image
from .commute import compute_commute_advice, fetch_weather_forecast
from .core import plan as plan_core
from .core import cheap_fill as cheap_fill_core
from .core import charge_report as charge_report_core
from .core import solar as solar_core
from .core.control import Action, ChargerState, Controller
from .core.governor import RESTART_COMMANDS, STOP_COMMANDS, TOGGLE_COMMANDS, CommandGovernor
from .core.eventlog import event, read_events
from .db import DEFAULT_CHARGE_MODES, ONE_TIME_CHARGE_MODES, Database, lookup_ev_model, utcnow_iso
from .drivers.chargers import (
    CARRY_OVER,
    ChargerDriver,
    ChargerTelemetry,
    EaseeChargerDriver,
    GoeChargerDriver,
    HaBridgeChargerDriver,
    OcppChargerDriver,
    SimulatorChargerDriver,
    WallboxChargerDriver,
    ZaptecChargerDriver,
    ZAPTEC_CAR_SIDE_WARNINGS,
    ZAPTEC_RESTARTABLE_WARNINGS,
    warning_names,
)
from .drivers.ocpp_server import OcppCentralSystem
from .drivers.prices import PriceProvider
from .drivers.solar_meters import (
    EnphaseLocalDriver,
    FroniusHttpDriver,
    GrowattCloudDriver,
    HaBridgeSolarDriver,
    HomeWizardP1Driver,
    ModbusHuaweiDriver,
    ModbusSunSpecDriver,
    Shelly3EMDriver,
    SimulatorSolarDriver,
    SiteTelemetry,
    SolarEdgeCloudDriver,
    SolarMeterDriver,
    SolaXCloudDriver,
)
from .drivers.vehicles import VehicleDriver, build_vehicle_driver

_LOGGER = logging.getLogger(__name__)
# The send in progress (channels already delivered + push options); see _send_notification.
_NOTIFY_CTX: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("evl_notify_ctx", default=None)

# Charging safety (after the 7 and 9 Dec 2026 charging faults on EnerGitte)
FRESH_DATA_HOLD_S = 60.0          # after offline/unknown: act only on data that has been good this long
TOGGLE_WINDOW_S = 1800.0          # anti-toggle guard window ...
TOGGLE_MAX_COMMANDS = 6           # ... at most this many start/stop commands per charger in it
PLAN_CURRENT_RESEND_S = 600.0     # never resend the same current within 10 min
RAMP_HOLD_S = 120.0               # no current changes while the car ramps up after a start
REGULATE_MIN_INTERVAL_S = 60.0    # at most one current change a minute
FAULT_AFTER_S = 900.0             # plan wants charging, car takes nothing this long -> fault + notification
TICK_FAULT_NOTIFY_EVERY_S = 6 * 3600.0  # a program fault in one car/charger's control: told at most this often
OFFLINE_NOTIFY_AFTER_S = 900.0    # charger unreachable this long while the plan wants charging -> notification
DEADLINE_MARGIN_H = 0.5           # deadline guard: start this long before the last moment the target can still be reached
DEADLINE_IDLE_S = 900.0           # ... only when the car has been connected and not charging this long (and no start for as long)
DEADLINE_PLAN_LOOKAHEAD_S = 1800.0  # ... and the plan has no window beginning within this time (+12 % of the time needed)
WINDOW_CONTINUE_S = 1200.0        # a re-planned window that begins this soon after the started one ends is the same window
DEADLINE_FOLLOW_UP_S = 900.0      # ... and tell the user if its one start has not taken after this long
DEADLINE_MODES = ("smart", "now", "cheapest", "fixed", "solar_cheapest")
# A car's normal charge mode (vehicle.default_charge_mode, the star in the app) and the one-time ones that end with the
# plug-in ("Lad nu" also when its target is reached).
DEFAULT_MODES = DEFAULT_CHARGE_MODES
ONE_TIME_MODES = ONE_TIME_CHARGE_MODES
GUESSED_REPLUG_QUIET_S = 600.0    # a new session within this time of our own start/stop is not taken for a replug
GUESSED_REPLUG_EVERY_S = 1800.0   # ... and at most one guessed replug per this time
# Statuses that say the car charges or waits to charge. With the cable out they are only what WOULD happen if it is
# plugged in, so the car's charge_status is reported as "not_plugged" instead (reporting only; control is unchanged).
CHARGING_STATUSES = frozenset({
    "waiting_cheap", "waiting_cheap_or_solar", "waiting_solar", "scheduled_charging", "charging_now",
    "cheap_price_override", "solar_charging", "emergency_min_soc", "user_started", "deadline_guard",
})
CAR_LIMIT_MAX_PER_PLUG = 3        # charge limit commands to the car per plug-in (up for a one-time target, down again)
CHARGER_DATA_MAX_AGE_S = 900.0    # a charger showing charging whose own power/energy reports are older is stale
CAR_CHARGING_FRESH_S = 900.0      # the car's own "charging" counts when its data is at most this old (9 Dec 2026: the
                                  # Zaptec cloud showed ready/0 W for hours while the car charged at 11 kW)
PLAN_CHARGING_STATUSES = ("scheduled_charging", "charging_now", "emergency_min_soc", "cheap_price_override")
RESTART_SETTLE_S = 300.0          # after a charger restart: no commands for this long (it reboots), then ONE start
RESTART_RESULT_S = 1200.0         # an automatic restart is judged after this long at the latest (charging again or not)
RESTART_FAULT_S = 300.0           # a charger fault (Zaptec warning) must last this long before the automatic restart
RESTART_NO_TAKE_S = 600.0         # the plan's start has not moved the charger (still waiting for authorisation) this long
CURRENT_TAKE_S = 300.0            # the charger still shows another current than the plan this long after our one setting
AUTO_RESTART_SETTING = "auto_restart_charger_fault"  # "Genstart laderen automatisk ved laderfejl" (default off)
NOTIFY_ICON = "mdi:ev-station"    # user's rule: every phone notification has an icon and a colour
NOTIFY_COLOR = "#16a34a"
NOTIFY_WARN_ICON = "mdi:alert"
NOTIFY_WARN_COLOR = "#f59e0b"
NOTIFY_OK_ICON = "mdi:car-electric"
CHEAP_FILL_ICON = "mdi:piggy-bank"   # "Fyld op når det er billigt"
CHEAP_FILL_COLOR = "#16a34a"
NOTIFY_RETRY_S = 600.0            # a failed notification is tried once more after this long, never more
LOCAL_TZ = ZoneInfo("Europe/Copenhagen")
LFP_FULL_SOC = 98.5               # an LFP car at or above this has had its full (calibration) charge


class ChargingEngine:
    def __init__(self, db: Database, ocpp: OcppCentralSystem) -> None:
        self.db = db
        self.ocpp = ocpp
        self.prices = PriceProvider()
        self.charger_drivers: dict[str, ChargerDriver] = {}
        self.solar_drivers: dict[str, SolarMeterDriver] = {}
        self.vehicle_drivers: dict[str, VehicleDriver] = {}
        self.controllers: dict[str, Controller] = {}
        self.regulators: dict[str, solar_core.SolarRegulator] = {}
        self._phase_switch_since: dict[str, datetime] = {}
        self._cloud_dip_since: dict[str, datetime] = {}
        self._battery_locked: bool = False
        self._ha_cache_ts: float = 0.0
        self._ha_status: dict[str, Any] = {"configured": False, "connected": False, "url": "", "message": "Selvstændig drift (uden Home Assistant)"}
        self.live_state: dict[str, Any] = {
            "updated_at": None,
            "price_now": None,
            "co2_now": None,
            "price_source": "none",
            "site": {},
            "chargers": {},
            "vehicles": {},
            "ocpp_connected": [],
        }
        self._active_sessions: dict[str, dict[str, Any]] = {}
        self._ws_clients: set[Any] = set()
        self._task: asyncio.Task | None = None
        self._running = False
        self._last_limit_sync: dict[str, tuple[int, float]] = {}
        self._startup_grace_until: float = 0.0
        self._watchdog_until: float = 0.0
        self._watchdog_last_retry: dict[str, float] = {}
        self._watchdog_last_veh_start: dict[str, float] = {}
        self._watchdog_pending: dict[str, dict[str, Any]] = {}
        self._watchdog_verified: set[str] = set()
        self._active_trips: dict[str, dict[str, Any]] = {}
        # Last logged snapshots, so the event log records changes only (see _log_* helpers).
        self._evl_last: dict[str, Any] = {}
        # Charging safety state (per charger id)
        self._online_since: dict[str, float] = {}
        self._cmd_times: dict[str, list[float]] = {}
        self._last_start_cmd: dict[str, float] = {}
        self._last_regulate: dict[str, float] = {}
        self._last_set_a: dict[str, tuple[float, float]] = {}
        self._not_charging_since: dict[str, float] = {}
        self._offline_since: dict[str, float] = {}
        self._fault_notified: dict[str, set[str]] = {}
        self.charger_faults: dict[str, dict[str, Any]] = {}
        # Every charger and car command goes through this gate (see backend/core/governor.py and CLAUDE.md).
        self.governor = CommandGovernor()
        self._governor_notified: set[str] = set()
        self._notify_tasks: set[asyncio.Task] = set()
        self.push: Any = None  # PushService (backend/push.py), set by app.py: EV Ledger's own notifications
        self._notif_seen: set[tuple[str, str]] = set()  # (car, event) already handled in this run (also when a send failed)
        self._cheap_active: dict[str, bool] = {}
        self._manual_hold: dict[str, dict[str, Any]] = {}
        self._limit_sync_tasks: dict[str, asyncio.Task] = {}
        self._edge: dict[str, dict[str, Any]] = {}  # per charger: the plan window we sent a start/stop for (kept in kv)
        self._plug_id: dict[str, str] = {}
        self._unplugs: dict[str, dict[str, Any]] = {}  # per charger: when the cable was last taken out (for the report)
        self._report_memo: dict[str, dict[str, Any]] = {}  # per car: deadline/target that applied to the report
        # Deadline guard (fail-safe towards charging, see CLAUDE.md): per charger, kept in kv so a restart neither
        # forgets a start it made nor makes a second one.
        self._deadline: dict[str, dict[str, Any]] = {}
        self._idle_since: dict[str, float] = {}
        self._energy_acc: dict[str, tuple[float, float]] = {}  # per charger: (kWh delivered, ts of the last reading)
        self._soc_seen: dict[str, tuple[float, float]] = {}    # per charger: (car SoC, kWh delivered when it was read)
        self._deadline_kick: set[str] = set()
        # Charger restart (CLAUDE.md, "Ladesikkerhed" 12): per charger and plug-in, kept in kv
        self._restart: dict[str, dict[str, Any]] = {}
        self._rate_cache: dict[str, dict] = {}     # per car: learned charging power per battery band (plan)
        self._rate_saved: dict[str, float] = {}    # per car: ts the learned power was last saved
        self._cur_track: dict[str, tuple[float, float]] = {}   # per charger: (amps we set, ts of the first accepted setting)
        self._warn_since: dict[str, float] = {}               # per charger: a restartable charger fault seen since
        self._start_probe: dict[str, tuple[float, str]] = {}  # per charger: (ts, Zaptec mode) of our last accepted start
        self._current_hint: dict[str, str] = {}               # per charger: the user changed the full current (log reason)
        self._last_refused: dict[str, str] = {}               # per charger: the governor rule that held back the last command
        self._last_stop_cmd: dict[str, float] = {}            # per charger: our last stop that was sent
        self._guessed_replug_at: dict[str, float] = {}        # per charger: the last replug guessed from a new session
        self._held_loaded: set[str] = set()                   # per charger: the held-back current was read from kv
        self._known_state: dict[str, tuple[ChargerState, str]] = {}  # per charger: last known (state, raw mode)
        self._session_seen: dict[str, str] = {}               # per charger: the charger's session id
        self._unknown_since: dict[str, float] = {}            # per charger: unknown/offline since (the 15-min timers)
        self._stale_since: dict[str, float] = {}              # per charger: the charger's data are old since
        self._user_cmd_at: dict[str, float] = {}              # per charger: last button on the Zaptec page
        self._car_limit: dict[str, dict[str, Any]] = {}       # per car: the charge limits sent this plug-in (kv)
        self._tick_faults: dict[str, float] = {}             # per car/charger part of the round: failing since
        self._tick_fault_told: dict[str, float] = {}          # per part: when the user was last told about a fault
        self._car_live: dict[str, tuple[float, bool]] = {}    # per car: (ts, charging) of its last LIVE read of an awake car
        self.reload_drivers()

    def reload_drivers(self) -> None:
        settings = self.db.get_settings()
        ha_url = settings.get("ha_url", "")
        ha_token = settings.get("ha_token", "")

        # Keep existing simulator instances so live sliders persist
        new_chargers: dict[str, ChargerDriver] = {}
        for ch in self.db.list_rows("chargers"):
            cid = ch["id"]
            drv = ch["driver"]
            cfg = ch.get("config") or {}
            # A PATCH of anything reloads all drivers. A charger whose own setup did not change keeps its driver (and
            # with it the last command, mode, setpoint and login); a changed one gets the runtime state carried over.
            sig = (drv, json.dumps(cfg, sort_keys=True, default=str), int(ch["phases"]),
                   (ha_url, ha_token) if drv == "ha_bridge" else None)
            old = self.charger_drivers.get(cid)
            if old is not None and getattr(old, "_evl_sig", None) == sig and drv != "simulator":
                new_chargers[cid] = old
                self.controllers.setdefault(cid, Controller())
                self.regulators.setdefault(cid, solar_core.SolarRegulator())
                continue
            if drv == "simulator" and isinstance(self.charger_drivers.get(cid), SimulatorChargerDriver):
                sim = self.charger_drivers[cid]
                sim.max_current = float(ch["max_current"])
                sim.phases = int(ch["phases"])
                new_chargers[cid] = sim
            elif drv == "simulator":
                new_chargers[cid] = SimulatorChargerDriver(ch)
            elif drv == "ocpp":
                new_chargers[cid] = OcppChargerDriver(self.ocpp, str(cfg.get("cp_id") or cid), int(ch["phases"]))
            elif drv == "zaptec":
                new_chargers[cid] = ZaptecChargerDriver(cfg, int(ch["phases"]))
            elif drv == "easee":
                new_chargers[cid] = EaseeChargerDriver(cfg, int(ch["phases"]))
            elif drv == "wallbox":
                new_chargers[cid] = WallboxChargerDriver(cfg, int(ch["phases"]))
            elif drv == "goe":
                new_chargers[cid] = GoeChargerDriver(str(cfg.get("host") or ""), int(ch["phases"]))
            elif drv == "ha_bridge":
                new_chargers[cid] = HaBridgeChargerDriver(ha_url, ha_token, cfg, int(ch["phases"]))
            else:
                new_chargers[cid] = SimulatorChargerDriver(ch)
            fresh_drv = new_chargers[cid]
            if fresh_drv is not old:
                self._carry_driver_state(cid, old, fresh_drv)
            try:
                fresh_drv._evl_sig = sig
            except AttributeError:
                pass
            self.controllers.setdefault(cid, Controller())
            self.regulators.setdefault(cid, solar_core.SolarRegulator())
        self.charger_drivers = new_chargers

        new_solar: dict[str, SolarMeterDriver] = {}
        for site in self.db.list_rows("solar_sites"):
            sid = site["id"]
            drv = site["driver"]
            cfg = site.get("config") or {}
            if drv == "simulator" and isinstance(self.solar_drivers.get(sid), SimulatorSolarDriver):
                new_solar[sid] = self.solar_drivers[sid]
            elif drv == "simulator":
                new_solar[sid] = SimulatorSolarDriver(cfg)
            elif drv == "shelly_3em":
                new_solar[sid] = Shelly3EMDriver(
                    str(cfg.get("host") or ""),
                    str(cfg.get("username") or "admin"),
                    str(cfg.get("password") or ""),
                )
            elif drv == "homewizard_p1":
                new_solar[sid] = HomeWizardP1Driver(str(cfg.get("host") or ""))
            elif drv == "fronius_http":
                new_solar[sid] = FroniusHttpDriver(str(cfg.get("host") or ""))
            elif drv == "modbus_huawei":
                new_solar[sid] = ModbusHuaweiDriver(cfg)
            elif drv == "modbus_sunspec":
                new_solar[sid] = ModbusSunSpecDriver(cfg)
            elif drv == "solax_cloud":
                new_solar[sid] = SolaXCloudDriver(cfg)
            elif drv == "solaredge_cloud":
                new_solar[sid] = SolarEdgeCloudDriver(cfg)
            elif drv == "enphase_local":
                new_solar[sid] = EnphaseLocalDriver(cfg)
            elif drv == "growatt_cloud":
                new_solar[sid] = GrowattCloudDriver(cfg)
            elif drv == "ha_bridge":
                new_solar[sid] = HaBridgeSolarDriver(ha_url, ha_token, cfg)
            else:
                new_solar[sid] = SimulatorSolarDriver(cfg)
        self.solar_drivers = new_solar

        new_vehicles: dict[str, VehicleDriver] = {}
        for v in self.db.list_rows("vehicles"):
            vid = v["id"]

            def _make_saver(vehicle_id: str):
                def _save_tokens(updated_cfg: dict[str, Any]) -> None:
                    self.db.save_vehicle({"api_config": updated_cfg}, vehicle_id)
                return _save_tokens

            new_vehicles[vid] = build_vehicle_driver(v, ha_url, ha_token, on_token_refresh=_make_saver(vid))
            old_v = self.vehicle_drivers.get(vid)
            if old_v is not None and getattr(old_v, "fast_poll_until", 0.0):
                new_vehicles[vid].fast_poll_until = old_v.fast_poll_until  # (a PATCH right after a command)
        self.vehicle_drivers = new_vehicles

    def _carry_driver_state(self, cid: str, old: Any, new: Any) -> None:
        """Runtime state a new driver instance must not lose: from the old instance (same charger), else the last
        start/stop command from kv (a restart)."""
        if old is not None and type(old) is type(new) and getattr(old, "charger_id", None) == getattr(new, "charger_id", None):
            for attr in CARRY_OVER:
                if hasattr(old, attr):
                    setattr(new, attr, getattr(old, attr))
            return
        saved = self._edge_state(cid).get("drv_last_cmd")
        if saved is not None and isinstance(new, ZaptecChargerDriver):
            new._last_cmd = saved

    def _poll_car_soon(self, vehicle_id: str | None) -> None:
        """We just sent the car or its charger a command: read the car every minute for ten minutes."""
        drv = self.vehicle_drivers.get(vehicle_id or "")
        if drv is not None and callable(getattr(drv, "poll_fast", None)):
            drv.poll_fast()

    async def sync_vehicle(self, vehicle_id: str, force_wake: bool = False) -> dict[str, Any]:
        drv = self.vehicle_drivers.get(vehicle_id)
        if not drv:
            return {"ok": False, "error": "Ukendt bil"}
        if force_wake:
            await drv.wake_up()
            await asyncio.sleep(2)
        if hasattr(drv, "_last_poll"):
            drv._last_poll = 0.0  # bypass cache for explicit sync
        tel = await drv.poll()
        self._note_car_read(vehicle_id, tel)
        if tel.online:
            upd: dict[str, Any] = {"last_api_sync": utcnow_iso()}
            if tel.soc is not None:
                upd["soc"] = round(tel.soc, 1)
            if tel.range_km is not None:
                upd["range_km"] = round(tel.range_km, 1)
            if tel.plugged is not None:
                upd["plugged"] = tel.plugged
            if tel.charging is not None:
                upd["charging"] = tel.charging
            prev_tel = dict(self.db.get_archive(f"veh_tel_{vehicle_id}") or {})
            prev_tel.update(tel.extra or {})
            prev_tel["awake"] = bool(tel.awake)
            self._safe_archive(f"veh_tel_{vehicle_id}", prev_tel)
            self.db.save_vehicle(upd, vehicle_id)
        return {
            "ok": tel.online,
            "soc": tel.soc,
            "range_km": tel.range_km,
            "plugged": tel.plugged,
            "charging": tel.charging,
            "awake": tel.awake,
            "error": tel.error,
        }

    async def send_vehicle_command(
        self, vehicle_id: str, command: str, params: dict[str, Any] | None = None, source: str = "user", reason: str = ""
    ) -> dict[str, Any]:
        drv = self.vehicle_drivers.get(vehicle_id)
        if not drv:
            event("command", f"Bil {vehicle_id}: {command} afvist (ukendt bil)", level=logging.WARNING, target="vehicle",
                  vehicle_id=vehicle_id, command=command, ok=False, source=source, reason=reason)
            return {"ok": False, "error": "Ukendt bil"}
        if not getattr(drv, "supports_commands", False):
            return {"ok": False, "error": "Bilen er ikke opsat med Tesla Fleet styring"}
        gov_value = self._gov_value(command, params)
        decision = self.governor.check(f"vehicle:{vehicle_id}", command, gov_value)
        if not decision.allowed:
            await self._governor_refused(f"vehicle:{vehicle_id}", self._vehicle_name(vehicle_id), command, decision,
                                         source=source, reason=reason)
            return {"ok": False, "error": f"Holdt tilbage for at beskytte bilen: {decision.reason}", "refused": True}
        self.governor.record(f"vehicle:{vehicle_id}", command, gov_value)
        try:
            res = await drv.send_command(command, params or {})
        except Exception as exc:
            res = {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
        self.governor.result(f"vehicle:{vehicle_id}", command, bool(res.get("ok")))
        self._poll_car_soon(vehicle_id)
        event(
            "command", f"Bil {vehicle_id}: {command} -> {'ok' if res.get('ok') else 'FEJL'}",
            level=logging.INFO if res.get("ok") else logging.WARNING, target="vehicle", vehicle_id=vehicle_id,
            command=command, params=params or {}, ok=bool(res.get("ok")), error=res.get("error"), source=source, reason=reason,
        )
        if res.get("ok"):
            tel_key = f"veh_tel_{vehicle_id}"
            prev_tel = dict(self.db.get_archive(tel_key) or {})
            cmd = str(command or "").strip().lower()
            p = dict(params or {})
            if cmd == "door_lock":
                prev_tel["locked"] = True
            elif cmd == "door_unlock":
                prev_tel["locked"] = False
            elif cmd == "climate_on":
                prev_tel["climate_on"] = True
            elif cmd == "climate_off":
                prev_tel["climate_on"] = False
            elif cmd == "set_temps" and (p.get("temp") is not None or p.get("driver_temp") is not None):
                prev_tel["climate_target_c"] = round(float(p.get("temp", p.get("driver_temp"))), 1)
            elif cmd == "sentry_on":
                prev_tel["sentry_mode"] = True
            elif cmd == "sentry_off":
                prev_tel["sentry_mode"] = False
            elif cmd == "defrost_on":
                prev_tel["defrost_on"] = True
            elif cmd == "defrost_off":
                prev_tel["defrost_on"] = False
            elif cmd == "set_charge_limit" and p.get("percent") is not None:
                prev_tel["charge_limit_soc"] = max(50, min(100, int(p["percent"])))
            self._safe_archive(tel_key, prev_tel)
        return res

    # ---------------------------------------------------------------- event log helpers
    def _changed(self, key: str, value: Any) -> bool:
        if self._evl_last.get(key) == value:
            return False
        self._evl_last[key] = value
        return True

    def _log_charger_state(self, ch: dict[str, Any], tel: Any, drv: Any) -> None:
        power_band = 0 if tel.power_w < 50 else (1 if tel.power_w < 300 else round(tel.power_w / 1000.0))
        snap = (tel.state.value, bool(tel.online), getattr(tel, "raw_mode", ""), power_band, round(float(tel.current_a or 0) / 2.0))
        if self._changed(f"ch:{ch['id']}", snap):
            event(
                "charger_state", f"{ch.get('name')}: {tel.state.value}",
                charger_id=ch["id"], state=tel.state.value, online=bool(tel.online), raw_mode=getattr(tel, "raw_mode", ""),
                power_w=round(tel.power_w), current_a=round(float(tel.current_a or 0), 1), energy_kwh=round(tel.energy_kwh, 3),
                phases=tel.phases, error=(getattr(drv, "last_error", "") if not tel.online else ""),
            )

    def _log_vehicle_state(self, v: dict[str, Any], vtel: Any, tel_extra: dict[str, Any] | None) -> None:
        extra = tel_extra or {}
        snap = (
            bool(vtel.online), bool(vtel.awake), vtel.plugged, vtel.charging,
            None if vtel.soc is None else int(vtel.soc), vtel.charge_limit_soc, extra.get("charging_state"),
        )
        if self._changed(f"veh:{v['id']}", snap):
            event(
                "vehicle_state", f"{v.get('name')}: soc={vtel.soc} plugged={vtel.plugged} charging={vtel.charging}",
                vehicle_id=v["id"], online=bool(vtel.online), awake=bool(vtel.awake), plugged=vtel.plugged, charging=vtel.charging,
                soc=vtel.soc, charge_limit_soc=vtel.charge_limit_soc, charging_state=extra.get("charging_state"),
                charger_power_kw=extra.get("charger_power_kw"), error=getattr(vtel, "error", None),
            )

    def _log_plan(self, v: dict[str, Any], plan_info: dict[str, Any]) -> None:
        blocks = [
            (str(b.get("start", ""))[:16], str(b.get("end", ""))[:16], round(float(b.get("kwh") or 0), 1), b.get("amps"))
            for b in (plan_info.get("blocks") or [])
        ]
        sig = (v.get("charge_mode"), plan_info.get("effective_target_soc"), str(plan_info.get("deadline") or "")[:16], tuple(blocks))
        if self._changed(f"plan:{v['id']}", sig):
            event(
                "plan", f"Plan for {v.get('name')} genberegnet: {len(blocks)} vindue(r) = {len(blocks)} start og {len(blocks)} stop",
                vehicle_id=v["id"], mode=v.get("charge_mode"), soc=v.get("soc"), plugged=v.get("plugged"),
                target_soc=v.get("target_soc"), effective_target_soc=plan_info.get("effective_target_soc"),
                deadline=plan_info.get("deadline"), charge_now=plan_info.get("charge_now"),
                planned_kwh=plan_info.get("planned_kwh"), planned_cost=plan_info.get("planned_cost"), blocks=blocks,
                starts=len(blocks), stops=len(blocks),
            )

    def _log_decision(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, desired: bool, status_text: str,
                      desired_amps: float, **inputs: Any) -> None:
        sig = (bool(desired), status_text, round(float(desired_amps or 0)))
        if self._changed(f"dec:{ch['id']}", sig):
            event(
                "decision", f"{ch.get('name')}: {'lad' if desired else 'lad ikke'} ({status_text})",
                charger_id=ch["id"], vehicle_id=(vehicle or {}).get("id"), desired=bool(desired), status=status_text,
                desired_amps=round(float(desired_amps or 0), 1), **inputs,
            )

    async def _charger_cmd(self, ch: dict[str, Any], name: str, func: Any, *args: Any, reason: str = "",
                           priority: bool = False, **ctx: Any) -> bool:
        """Send one command to a charger through the command governor and record it in the event log.
        priority: the plan's window-edge start or the deadline guard's start (never held back by the failure backoff)."""
        target = f"charger:{ch['id']}"
        value = args[0] if args else None
        decision = self.governor.check(target, name, value, priority=priority)
        if not decision.allowed:
            self._last_refused[ch["id"]] = decision.rule
            await self._governor_refused(target, ch.get("name") or "Laderen", name, decision, reason=reason, args=list(args))
            return False
        self._last_refused.pop(ch["id"], None)
        self.governor.record(target, name, value)
        try:
            ok = bool(await func(*args))
            err = ""
        except Exception as exc:  # a driver must not take the engine down
            ok, err = False, f"{exc.__class__.__name__}: {exc}"
        self.governor.result(target, name, ok)
        event(
            "command", f"{ch.get('name')}: {name}{'(' + ', '.join(str(a) for a in args) + ')' if args else ''} -> {'ok' if ok else 'FEJL'}",
            level=logging.INFO if ok else logging.WARNING, target="charger", charger_id=ch["id"], command=name,
            args=list(args), ok=ok, error=err, reason=reason, **ctx,
        )
        return ok

    @staticmethod
    def _gov_value(command: str, params: dict[str, Any] | None) -> Any:
        p = params or {}
        for key in ("percent", "amps", "charging_amps", "temp", "driver_temp", "value"):
            if key in p:
                return p[key]
        return tuple(sorted((k, str(v)) for k, v in p.items())) or None

    def _vehicle_name(self, vehicle_id: str) -> str:
        try:
            row = self.db.get_row("vehicles", vehicle_id)
        except Exception:
            row = None
        return (row or {}).get("name") or "Bilen"

    async def _governor_refused(self, target: str, name: str, command: str, decision: Any, **ctx: Any) -> None:
        """Log every refused command; tell the user once when a start/stop was held back by the limits."""
        event("governor", f"{name}: {command} holdt tilbage – {decision.reason}", level=logging.WARNING,
              target=target, command=command, rule=decision.rule, refused=True, **ctx)
        if command not in TOGGLE_COMMANDS or decision.rule in ("offline", "stale") or ctx.get("page") == "zaptec":
            return  # (a button on the Zaptec page: the user sees the refusal at once)
        if target in self._governor_notified:
            return
        self._governor_notified.add(target)
        what = "stoppe" if command in STOP_COMMANDS else "starte"
        title = f"{name}: EV Ledger holder igen"
        message = (f"EV Ledger ville {what} opladningen, men har allerede sendt mange kommandoer på kort tid. "
                   "Den venter lidt, så bilen ikke går i ladefejl. Se efter bilen, hvis den ikke lader som planlagt.")
        self.charger_faults[target.split(":", 1)[1]] = {
            "kind": "governor", "title": title, "message": message,
            "since": datetime.now(UTC).isoformat(),
        }
        await self._send_notification(title, message, icon=NOTIFY_WARN_ICON, color=NOTIFY_WARN_COLOR)

    # ---------------------------------------------------------------- charging safety helpers
    @staticmethod
    def _plan_block_amps(blocks: list[dict[str, Any]], now: datetime, min_a: float, max_a: float) -> tuple[float, str]:
        """Current the plan wants right now: full, or the running block's planned (reduced) amps."""
        for blk in blocks:
            try:
                b_start = datetime.fromisoformat(blk["start"]).astimezone(UTC)
                b_end = datetime.fromisoformat(blk["end"]).astimezone(UTC)
            except Exception:
                continue
            if b_start <= now < b_end:
                # Only a current the planner explicitly chose for this block ("reduced_amps"). The "amps"/"throttled" display
                # fields come from wake-time losses in short blocks, not from a decision to charge slower.
                amps = blk.get("reduced_amps")
                if amps is not None and float(amps) < max_a:
                    amps = max(min_a, min(max_a, float(amps)))
                    span = f"{b_start.astimezone(LOCAL_TZ):%H:%M}–{b_end.astimezone(LOCAL_TZ):%H:%M}"
                    return amps, f"plan: nedsat til {amps:.0f} A i perioden {span} for at spare penge"
                break
        return max_a, "plan: fuld strøm"

    async def _apply_plan_current(self, ch: dict[str, Any], drv: Any, tel: Any, target_a: float, reason: str,
                                  now_ts: float, dry_run: bool) -> str | None:
        """Set the charger current to the plan's value once, only if the charger's setting differs."""
        cid = ch["id"]
        if cid not in self._held_loaded:
            # A current the plan held back before a restart (kv): a charger that cannot tell its setting still gets
            # full current again once the saving period is over (one command).
            self._held_loaded.add(cid)
            try:
                held = self.db.get_archive(f"held_current:{cid}")
            except Exception:
                held = None
            if isinstance(held, dict) and held.get("amps") is not None and cid not in self._last_set_a:
                self._last_set_a[cid] = (float(held["amps"]), 0.0)
        if not tel.online or tel.state == ChargerState.UNKNOWN:
            return None
        if self._restarting(cid, now_ts) or self._restart_state(cid).get("cur_stuck"):
            return None  # rebooting, or the charger would not take the last setting (told once; no resending)
        track = self._cur_track.get(cid)
        if track and tel.setpoint_a is not None and abs(float(tel.setpoint_a) - track[0]) < 0.5:
            self._cur_track.pop(cid, None)  # the setting took (any driver that reports it, not only Zaptec)
            track = None
        if track and abs(track[0] - target_a) < 0.5 and now_ts - track[1] >= CURRENT_TAKE_S:
            return None  # this value did not take after one setting: not resent (no retry loop); see _restart_cause
        last = self._last_set_a.get(cid)  # (amps, ts) of our last accepted setting
        setpoint = tel.setpoint_a if tel.setpoint_a is not None else (last[0] if last else None)
        if setpoint is None and tel.state != ChargerState.CHARGING:
            return None  # charger cannot tell its setting: it is set at the next start
        if setpoint is not None and abs(float(setpoint) - target_a) < 0.5:
            return None
        if tel.state == ChargerState.CHARGING and now_ts - self._last_start_cmd.get(cid, 0.0) < RAMP_HOLD_S:
            return None  # let the car ramp up after a start
        if now_ts - self._last_regulate.get(cid, 0.0) < REGULATE_MIN_INTERVAL_S:
            return None
        if last and abs(last[0] - target_a) < 0.5 and now_ts - last[1] < PLAN_CURRENT_RESEND_S:
            return None  # just sent this value; the cloud may still show the old setting
        if dry_run:
            return f"🧪 Dry-Run: Ville sætte ladestrømmen til {target_a:.0f} A ({reason})"
        self._last_regulate[cid] = now_ts
        hint = self._current_hint.pop(cid, None)
        if await self._charger_cmd(ch, "set_current", drv.set_current, target_a,
                                   reason=f"{hint} ({reason})" if hint else reason,
                                   setpoint_a=setpoint, measured_a=round(float(tel.current_a or 0), 1)):
            self._remember_current(cid, float(target_a), now_ts, float(ch.get("max_current") or 16.0))
            self._note_current_sent(cid, target_a, now_ts)
        return None

    def _remember_current(self, cid: str, amps: float, now_ts: float, full_a: float) -> None:
        """Our accepted current setting; a held-back (reduced) one is kept in kv so a restart still restores full."""
        self._last_set_a[cid] = (amps, now_ts)
        held = amps < float(full_a) - 0.5
        self._safe_archive(f"held_current:{cid}", {"amps": amps, "full": float(full_a)} if held else None)

    @staticmethod
    def _drv_last_cmd(drv: Any) -> Any:
        value = getattr(drv, "_last_cmd", None)
        return value if isinstance(value, (int, str)) else None

    async def _edge_failed(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, kind: str, tok: str,
                           status_text: str, now_ts: float, **consume: Any) -> None:
        """A start/stop the charger did not take (an error, not a refusal by the governor). The window's edge is not
        used up by it: ONE more try later (the controller's wait, 2-3 min, and the governor's backoff). A second failure
        uses up the edge, and the user is told once – no retry loop (CLAUDE.md, "Ladesikkerhed" 4 and 8)."""
        cid = ch["id"]
        failed = self._edge_state(cid).get("failed") or {}
        n = int(failed.get("n") or 0) + 1 if (failed.get("tok") == tok and failed.get("kind") == kind) else 1
        what = "start" if kind == "start" else "stop"
        if n < 2:
            self._set_edge(cid, failed={"kind": kind, "tok": tok, "n": n, "at": now_ts})
            event("watchdog", f"{ch.get('name')}: {what} blev ikke modtaget – prøver én gang til om lidt",
                  level=logging.WARNING, charger_id=cid, command=kind, window=tok, attempt=n)
            return
        self._set_edge(cid, failed={"kind": kind, "tok": tok, "n": n, "at": now_ts, "gave_up": True}, **consume)
        event("fault", f"{ch.get('name')}: {what} blev heller ikke modtaget anden gang – sender ikke flere",
              level=logging.WARNING, charger_id=cid, command=kind, window=tok, attempt=n)
        if status_text != "deadline_guard":  # (the deadline guard's own follow-up tells the user)
            await self._notify_fault(ch, vehicle, f"{kind}_failed", now_ts)

    def _car_limit_state(self, vehicle_id: str, plug: str | None) -> dict[str, Any]:
        st = self._car_limit.get(vehicle_id)
        if st is None:
            try:
                saved = self.db.get_archive(f"car_limit:{vehicle_id}")
            except Exception:
                saved = None
            st = self._car_limit[vehicle_id] = dict(saved) if isinstance(saved, dict) else {}
        if st.get("plug") != plug or "sent" not in st:
            st = self._car_limit[vehicle_id] = {"plug": plug, "sent": [], "told": False}
        return st

    def _save_car_limit_state(self, vehicle_id: str) -> None:
        self._safe_archive(f"car_limit:{vehicle_id}", self._car_limit.get(vehicle_id))

    async def _follow_car_limit(self, ch: dict[str, Any], vehicle: dict[str, Any], v_live: dict[str, Any],
                                now: datetime, tel: Any = None) -> None:
        """The car's own charge limit follows the plan's effective target, up and down, so the car stops by itself at
        the target (CLAUDE.md, "Ladesikkerhed" 4). Never below what the plan may charge to (a cheap-price or solar bonus
        above the target, the minimum). One command per value per plug-in (the car may be woken for it), at most
        CAR_LIMIT_MAX_PER_PLUG per plug-in, through the governor; no loops. If the limit is below the target and cannot
        be set, the user is told once per plug-in instead of the car silently never reaching the target."""
        vid = vehicle["id"]
        mode = str(vehicle.get("charge_mode") or "")
        if mode in ("off", "pause", "manual") or not ch.get("enabled", True):
            return
        car_lim = (v_live.get("telemetry") or {}).get("charge_limit_soc")
        if car_lim is None:
            return
        try:
            synced = datetime.fromisoformat(str(vehicle.get("last_api_sync")))
            if synced.tzinfo is None:
                synced = synced.replace(tzinfo=UTC)
            fresh = (now - synced).total_seconds() <= CAR_CHARGING_FRESH_S
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            return  # never act on a limit read long ago
        if not vehicle.get("plugged"):
            # Only the car that is really in this charger (its own fresh "plugged in"): the charger's vehicle can be a
            # fallback (active car / the first car) or a guest car, and another car must never be woken or changed.
            return
        tag = getattr(tel, "rfid_tag", None)
        if tag and vehicle.get("rfid_tag") != tag:
            return  # the charger names another car (RFID)
        eff = float(v_live.get("effective_target_soc") or vehicle.get("target_soc") or 80.0)
        want = eff
        bonus = vehicle.get("bonus_soc")
        if bonus is not None and (vehicle.get("cheap_price_limit") is not None or mode in ("solar", "solar_cheapest")):
            want = max(want, min(100.0, float(bonus)))  # the plan may charge above the target when power is cheap/free
        if mode in ("solar", "solar_cheapest") and v_live.get("solar_target_soc") is not None:
            want = max(want, float(v_live["solar_target_soc"]))
        want = float(max(50, min(100, round(max(want, float(vehicle.get("min_soc") or 0.0))))))
        if abs(float(car_lim) - want) < 1.0:
            return
        plug = self._plug_of(ch["id"])
        st = self._car_limit_state(vid, plug)
        raising = float(car_lim) < want
        vdrv = self.vehicle_drivers.get(vid)
        api_cfg = vehicle.get("api_config") or {}
        can = bool(vdrv and getattr(vdrv, "supports_commands", False) and api_cfg.get("auto_sync_charge_limit", True))
        if not can or want in st["sent"] or len(st["sent"]) >= CAR_LIMIT_MAX_PER_PLUG:
            if raising and not st.get("told") and (not can or st.get("failed") == want):
                st["told"] = True
                self._save_car_limit_state(vid)
                await self._notify_fault(ch, vehicle, "car_limit", now.timestamp(), limit=round(float(car_lim)),
                                         target=round(want))
            return
        task = self._limit_sync_tasks.get(vid)
        if task is not None and not task.done():
            return
        st["sent"] = [*st["sent"], want]
        self._save_car_limit_state(vid)
        task = self._limit_sync_tasks[vid] = asyncio.create_task(
            self._sync_charge_limit(vid, want, car_lim, ch, vehicle), name=f"evl_limit_{vid}")
        await asyncio.wait({task}, timeout=1.0)  # (an awake car answers at once; waking one goes on in the background)

    async def _sync_charge_limit(self, vehicle_id: str, want: float, car_lim: Any, ch: dict[str, Any] | None = None,
                                 vehicle: dict[str, Any] | None = None) -> None:
        """Sent in the background: a sleeping car that is woken for it never holds up the control of the chargers."""
        direction = "under" if float(car_lim) < want else "over"
        try:
            res = await asyncio.wait_for(self.send_vehicle_command(
                vehicle_id, "set_charge_limit", {"percent": int(want)}, source="auto",
                reason=f"bilens grænse {car_lim} % er {direction} planens mål {want:.0f} %"), timeout=90)
        except Exception as exc:
            event("command", f"Bil {vehicle_id}: set_charge_limit gav op ({exc.__class__.__name__})", level=logging.WARNING,
                  target="vehicle", vehicle_id=vehicle_id, command="set_charge_limit", ok=False)
            res = {"ok": False}
        live = (self.live_state.get("vehicles") or {}).get(vehicle_id) if isinstance(self.live_state, dict) else None
        if res.get("ok"):
            if isinstance(live, dict):
                live.setdefault("telemetry", {})["charge_limit_soc"] = want
            return
        st = self._car_limit.get(vehicle_id)
        if st is not None:
            st["failed"] = want
            self._save_car_limit_state(vehicle_id)
        if ch is not None and vehicle is not None and float(car_lim) < want and not (st or {}).get("told"):
            if st is not None:
                st["told"] = True
                self._save_car_limit_state(vehicle_id)
            await self._notify_fault(ch, vehicle, "car_limit", time_mod.time(), limit=round(float(car_lim)),
                                     target=round(want))

    def _merge_plan_windows(self, blocks: list[dict[str, Any]], settings: dict[str, Any], power_kw: float = 11.0,
                            cap: float | None = None) -> list[dict[str, Any]]:
        """Join plan windows whose gap is short (setting plan_merge_gap_min, default 60) or cheap (the extra cost of
        charging through the gap at full power instead of later is at most plan_merge_max_kr, default 10 kr). The energy
        pulled into the gap is priced in time order (it is drawn at the gap's start) at the plan's power. With a price
        cap, a gap whose energy would cost more than the cap is never joined: the cap is a real cap."""
        if len(blocks) < 2:
            return blocks
        try:
            gap_max_s = float(settings.get("plan_merge_gap_min") or 60) * 60.0
            cost_max = float(settings.get("plan_merge_max_kr") or 10)
        except (TypeError, ValueError):
            gap_max_s, cost_max = 3600.0, 10.0
        power_kw = max(float(power_kw or 0.0), 1.0)
        out = [dict(blocks[0])]
        for b in blocks[1:]:
            prev = out[-1]
            p_end = datetime.fromisoformat(prev["end"]).astimezone(UTC)
            b_start = datetime.fromisoformat(b["start"]).astimezone(UTC)
            gap_s = (b_start - p_end).total_seconds()
            extra = 0.0
            over_cap = False
            if gap_s > 0:
                later_price = float(b.get("cost") or 0) / max(float(b.get("kwh") or 0), 0.01)
                remaining = min(gap_s / 3600.0 * power_kw, float(b.get("kwh") or 0))
                gap_cost = gap_kwh = 0.0
                for sl in sorted((sl for sl in self.prices.slots
                                  if getattr(sl, "end", sl.start + plan_core.SLOT) > p_end and sl.start < b_start),
                                 key=lambda sl: sl.start):
                    if remaining <= 1e-9:
                        break
                    sl_end = getattr(sl, "end", sl.start + plan_core.SLOT)
                    hours = (min(sl_end, b_start) - max(sl.start, p_end)).total_seconds() / 3600.0
                    amount = min(hours * power_kw, remaining)
                    gap_cost += amount * sl.price
                    gap_kwh += amount
                    remaining -= amount
                    if cap is not None and amount > 1e-6 and sl.price > cap + 1e-9:
                        over_cap = True
                extra = max(0.0, gap_cost - later_price * gap_kwh)
            if not over_cap and (gap_s <= gap_max_s or extra <= cost_max):
                prev["end"] = b["end"]
                prev["kwh"] = round(float(prev.get("kwh") or 0) + float(b.get("kwh") or 0), 2)
                prev["cost"] = round(float(prev.get("cost") or 0) + float(b.get("cost") or 0) + extra, 2)
                prev["merged"] = int(prev.get("merged") or 1) + 1
                prev.pop("reduced_amps", None)
                prev["throttled"] = False
            else:
                out.append(dict(b))
        return out

    def _charger_for_vehicle(self, v: dict[str, Any]) -> dict[str, Any] | None:
        """The charger this car uses: the one it is set as active on, else the first enabled one."""
        try:
            chargers = self.db.list_rows("chargers")
        except Exception:
            return None
        return (next((c for c in chargers if c.get("active_vehicle_id") == v.get("id")), None)
                or next((c for c in chargers if c.get("enabled", True)), None))

    def _note_lfp_full(self, v: dict[str, Any]) -> None:
        """An LFP car at about 100 % has had its calibration charge: last_full_at is set (at most every 6 h), so the
        calibration comes once per interval and not every night."""
        soc = plan_core.finite(v.get("soc"))
        if soc is None or soc < LFP_FULL_SOC:
            return
        try:
            last = datetime.fromisoformat(str(v.get("last_full_at"))) if v.get("last_full_at") else None
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=UTC)
        except ValueError:
            last = None
        now = datetime.now(UTC)
        if last is not None and (now - last).total_seconds() < 6 * 3600:
            return
        stamp = now.isoformat()
        try:
            self.db.save_vehicle({"last_full_at": stamp}, v["id"])
        except Exception:
            _LOGGER.exception("Could not save last_full_at for %s", v.get("id"))
            return
        v["last_full_at"] = stamp
        event("plan", f"{v.get('name')}: batteriet er fuldt ({soc:.0f} %) – næste kalibrering til 100 % om "
              f"{int(v.get('lfp_calibration_days') or 0)} dage", vehicle_id=v.get("id"), soc=soc)

    def _learn_charge_rate(self, cid: str, vehicle: dict[str, Any] | None, tel: Any, status_text: str, max_a: float,
                           fuse_throttled: bool, now_ts: float) -> None:
        """Learn the car's real charging power per battery band from the charger's measured power, only while it
        actively charges at the charger's full current (no planned reduction, no fuse limit, no cabin preheating,
        not user-started/idle, and not ramping up after a start)."""
        if not vehicle or fuse_throttled:
            return
        if status_text not in ("scheduled_charging", "charging_now", "cheap_price_override",
                               "deadline_guard", "emergency_min_soc"):
            return
        if bool(vehicle.get("climate_on")):
            return  # cabin preheating / defrost draws 2-4 kW on the plug and is not the battery's full charge rate
        if not tel.online or tel.state != ChargerState.CHARGING or float(tel.power_w or 0.0) < 1000.0:
            return
        if tel.setpoint_a is not None and float(tel.setpoint_a) < max_a - 0.5:
            return
        if now_ts - self._last_start_cmd.get(cid, 0.0) < RAMP_HOLD_S:
            return
        soc = plan_core.finite(vehicle.get("soc"))
        if soc is None:
            return
        try:
            synced = datetime.fromisoformat(str(vehicle.get("last_api_sync")))
            if synced.tzinfo is None:
                synced = synced.replace(tzinfo=UTC)
            if (datetime.now(UTC) - synced).total_seconds() > 900:
                return  # the SoC is old: the band could be wrong
        except Exception:
            return
        ch_v = self.db.get_row("chargers", cid) or self._charger_for_vehicle(vehicle)
        model = lookup_ev_model(str(vehicle.get("model_key") or ""))
        nominal_kw = plan_core.nominal_power_kw(
            max_a, int((ch_v or {}).get("phases") or 3), model.get("max_ac_kw"), model.get("phases")
        )
        measured_kw = float(tel.power_w) / 1000.0
        band_idx = plan_core.rate_band(soc)
        min_kw = plan_core.min_band_power_kw(nominal_kw, band_idx)
        if measured_kw < min_kw:
            return  # implausibly low power at full current (e.g. preheat, thermal conditioning or car-side cap)
        vid = vehicle["id"]
        key = f"charge_rate:{vid}"
        store = self._rate_cache.get(vid)
        if store is None:
            saved = self.db.get_archive(key)
            store = saved if isinstance(saved, dict) else {}
        # Self-heal any previously poisoned band immediately instead of dragging a bad average via EMA.
        bkey = str(band_idx)
        old_band = store.get(bkey)
        if isinstance(old_band, dict):
            old_kw = plan_core.finite(old_band.get("kw"))
            if old_kw is not None and old_kw < min_kw:
                store = {k: v for k, v in store.items() if k != bkey}
        store = plan_core.learn_rate(store, soc, measured_kw)
        self._rate_cache[vid] = store
        if now_ts - self._rate_saved.get(vid, 0.0) >= 300.0:
            self._rate_saved[vid] = now_ts
            self._safe_archive(key, store)

    @staticmethod
    def _plan_constraints(before: list[tuple[datetime, float]], deadline: datetime, target: float) -> list[list[Any]]:
        """The departures a plan was made for (ordinary days before a trip, then the deadline): [[utc iso, target]]."""
        return [[d.astimezone(UTC).isoformat(), round(float(t), 1)] for d, t in [*before, (deadline, target)]]

    @staticmethod
    def _same_constraints(saved_plan: dict[str, Any], current: list[list[Any]], now_utc: datetime) -> bool:
        """The saved plan was made for the same departures as now: those still ahead (more than 5 min away) have the
        same times (within 60 s) and targets. One that has simply passed since the plan was made does not count."""
        saved = saved_plan.get("constraints")
        if not isinstance(saved, list):
            return False  # saved by an older version: not known

        def ahead(items: list[Any]) -> list[tuple[datetime, float]]:
            out = []
            for d, t in items:
                dt = datetime.fromisoformat(str(d))
                dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
                if dt.astimezone(UTC) > now_utc + timedelta(minutes=5):
                    out.append((dt.astimezone(UTC), float(t)))
            return out
        try:
            a, b = ahead(saved), ahead(current)
        except (TypeError, ValueError):
            return False
        return len(a) == len(b) and all(abs((x[0] - y[0]).total_seconds()) <= 60.0 and abs(x[1] - y[1]) < 1.0
                                        for x, y in zip(a, b, strict=True))

    def _keep_saved_plan(self, saved_plan: Any, new_blocks: list[dict[str, Any]], v: dict[str, Any], mode: str,
                         target: float, deadline: datetime, timeline: list[Any], power_kw: float, wake_h: float,
                         now_utc: datetime, settings: dict[str, Any],
                         before: list[tuple[datetime, float]] | None = None) -> list[dict[str, Any]] | None:
        """Plan stability: the plan already made (and saved) is kept when new prices or a new battery reading give a
        new plan that is not clearly better: it must save more than plan_keep_min_kr (0.50 kr) and plan_keep_min_pct
        (2 %), or finish earlier for at most a few øre more. The kept plan must still deliver what the new one does by
        the departure, otherwise the new plan is used. Returns the kept windows (trimmed to the energy needed) or None."""
        if not v.get("plugged") or not isinstance(saved_plan, dict):
            return None
        try:
            if saved_plan.get("mode") != mode or abs(float(saved_plan.get("target_soc") or 0) - target) >= 1.0:
                return None
            if abs((datetime.fromisoformat(saved_plan["deadline"]) - deadline).total_seconds()) > 60:
                return None
            if before and not self._same_constraints(saved_plan, self._plan_constraints(before, deadline, target),
                                                     now_utc):
                return None  # made for other ordinary departures before the trip
            old = [b for b in (saved_plan.get("blocks") or [])
                   if datetime.fromisoformat(b["end"]).astimezone(UTC) > now_utc]
            if not old or any(datetime.fromisoformat(b["start"]).astimezone(UTC) <= now_utc for b in old):
                return None  # a running window is handled by the restore above
            soc = plan_core.finite(v.get("soc"))
            cap_kwh = float(v.get("capacity_kwh") or 0)
            if soc is None or cap_kwh <= 0:
                return None
            need = max(target - soc, 0.0) * cap_kwh / 100.0 / 0.90
            if need <= 0.05:
                return None
            dl = deadline.astimezone(UTC)

            def windows(blocks):
                return [(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])) for b in blocks]

            new_got, _, _ = plan_core.allocate_windows(windows(new_blocks), timeline, need, power_kw, wake_h, now_utc, dl)
            required = min(need, new_got)
            if required <= 0.05:
                return None
            old_got, old_cost, old_uses = plan_core.allocate_windows(windows(old), timeline, required, power_kw, wake_h,
                                                                     now_utc, dl)
            if old_got < required - 0.05:
                return None  # the old plan no longer gets the car there: the new one
            for d_i, t_i in before or []:
                # each ordinary departure before a trip: the kept plan must get as far by then as the new one
                need_i = max(t_i - soc, 0.0) * cap_kwh / 100.0 / 0.90
                if need_i <= 0.05:
                    continue
                dl_i = d_i.astimezone(UTC)
                new_i, _, _ = plan_core.allocate_windows(windows(new_blocks), timeline, need_i, power_kw, wake_h,
                                                         now_utc, dl_i)
                req_i = min(need_i, new_i)
                old_i, _, _ = plan_core.allocate_windows(windows(old), timeline, req_i, power_kw, wake_h, now_utc, dl_i)
                if old_i < req_i - 0.05:
                    return None
            _, new_cost, new_uses = plan_core.allocate_windows(windows(new_blocks), timeline, required, power_kw,
                                                               wake_h, now_utc, dl)
            old_end = max((u.end for u in old_uses if u.kwh > 0), default=None)
            new_end = max((u.end for u in new_uses if u.kwh > 0), default=None)
            try:
                min_kr = float(settings.get("plan_keep_min_kr", plan_core.PLAN_KEEP_MIN_KR))
                min_pct = float(settings.get("plan_keep_min_pct", plan_core.PLAN_KEEP_MIN_PCT))
            except (TypeError, ValueError):
                min_kr, min_pct = plan_core.PLAN_KEEP_MIN_KR, plan_core.PLAN_KEEP_MIN_PCT
            if plan_core.new_plan_wins(old_cost, new_cost, old_end, new_end, min_kr, min_pct):
                return None
            kept: list[dict[str, Any]] = []
            for b, use in zip(old, old_uses, strict=True):
                if use.kwh <= 0.01:
                    continue  # a window no longer needed is dropped (it has not started)
                blk = dict(b)
                end = datetime.fromisoformat(b["end"]).astimezone(UTC)
                if use.end < end:
                    blk["end"] = use.end.astimezone(LOCAL_TZ).isoformat()
                blk["kwh"] = round(use.kwh, 2)
                blk["cost"] = round(use.cost, 2)
                blk["kw"] = round(power_kw, 1)
                blk["throttled"] = False
                kept.append(blk)
            return kept or None
        except Exception:
            _LOGGER.exception("Plan stability check failed for %s", v.get("id"))
            return None

    def _prices_status(self, deadline: datetime) -> dict[str, Any]:
        """Are the prices up to the departure out? If not, the plan uses an estimate for the rest (the same time on an
        earlier day) and still gets the car ready in time; it is made again when the prices come."""
        known = [sl.end for sl in self.prices.slots if not sl.estimated]
        until = max(known) if known else None
        waiting = until is None or until < deadline.astimezone(UTC)
        return {
            "waiting_for_prices": waiting,
            "prices_known_until": until.astimezone(LOCAL_TZ).isoformat() if until else None,
            "prices_text": ("Venter på morgendagens priser – planen bruger et skøn indtil da, så bilen bliver klar til tiden"
                            if waiting else None),
        }

    @staticmethod
    def _price_cap_status(sched: Any, cap: float | None, deadline: datetime) -> dict[str, Any]:
        """Price cap: charges only when the price is at or below the cap, except the energy that is needed to reach the
        target by the departure – said plainly."""
        if cap is None:
            return {"price_cap_text": None, "over_cap_kwh": None}
        cap_txt = f"{cap:.2f}".replace(".", ",")
        over = float(getattr(sched, "over_cap_kwh", 0.0) or 0.0) if sched is not None else 0.0
        if over > 0.05:
            top = getattr(sched, "over_cap_max_price", None)
            top_txt = f" (op til {top:.2f} kr/kWh)".replace(".", ",") if top is not None else ""
            over_txt = f"{over:.1f}".replace(".", ",")
            text = (f"Lader kun under {cap_txt} kr/kWh – undtagen {over_txt} kWh{top_txt}, "
                    f"som skal til for at bilen er klar kl. {deadline.astimezone(LOCAL_TZ):%H:%M}")
        else:
            text = f"Lader kun, når prisen er højst {cap_txt} kr/kWh"
        return {"price_cap_text": text, "over_cap_kwh": round(over, 2)}

    @staticmethod
    def _honest_status(v: dict[str, Any], mode: str, target: float, deadline: datetime, blocks: list[dict[str, Any]],
                       now_local: datetime, power_kw: float) -> dict[str, Any]:
        """Does the plan get the car to its target by the departure? "Klar kl. 05:40" only when a charge is planned
        before it, "Har nok til 05:40" when none is needed, "Når ikke målet – mangler ca. X %" when it cannot."""
        dl_local = deadline.astimezone(LOCAL_TZ)
        days = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"]
        far = (dl_local - now_local.astimezone(LOCAL_TZ)).total_seconds() > 24 * 3600
        clock = f"{dl_local:%H:%M}"
        when = f"{days[dl_local.weekday()]} kl. {clock}" if far else f"kl. {clock}"
        soc = plan_core.finite(v.get("soc"))
        cap_kwh = float(v.get("capacity_kwh") or 0)
        if soc is None or cap_kwh <= 0:
            return {"reaches_target": None, "ready_text": "Kender ikke batteriniveauet", "shortfall_pct": None}
        need_pct = max(target - soc, 0.0)
        if need_pct <= 0.5:
            return {"reaches_target": True,
                    "ready_text": f"Har nok til {days[dl_local.weekday()]} {clock}" if far else f"Har nok til {clock}",
                    "shortfall_pct": 0.0}
        need_kwh = need_pct * cap_kwh / 100.0 / 0.90
        got_kwh = 0.0
        planned_before = False
        now_utc = now_local.astimezone(UTC)
        dl = deadline.astimezone(UTC)
        if mode not in ("off", "pause", "manual", "solar"):
            for b in blocks:
                start = datetime.fromisoformat(b["start"]).astimezone(UTC)
                end = min(datetime.fromisoformat(b["end"]).astimezone(UTC), dl)
                hours = (end - max(start, now_utc)).total_seconds() / 3600.0
                if hours <= 0:
                    continue
                planned_before = True
                # What the window can still deliver: its planned energy, or less when part of it has passed.
                full_h = max((end - start).total_seconds() / 3600.0, 1e-6)
                got_kwh += min(float(b.get("kwh") or 0.0) * min(hours / full_h, 1.0) if start < now_utc
                               else float(b.get("kwh") or 0.0), hours * max(power_kw, 0.1))
        short_pct = max(0.0, need_kwh - got_kwh) * 0.90 / cap_kwh * 100.0
        if planned_before and short_pct < 1.0:
            return {"reaches_target": True, "ready_text": f"Klar {when}", "shortfall_pct": 0.0}
        short = max(1, round(short_pct))
        return {"reaches_target": False, "ready_text": f"Når ikke målet – mangler ca. {short} %",
                "shortfall_pct": round(short_pct, 1)}

    def _edge_state(self, cid: str) -> dict[str, Any]:
        if cid not in self._edge:
            saved = None
            try:
                saved = self.db.get_archive(f"edge:{cid}")
            except Exception:
                saved = None
            self._edge[cid] = dict(saved) if isinstance(saved, dict) else {}
            if self._edge[cid].get("plug"):
                self._plug_id.setdefault(cid, self._edge[cid]["plug"])
        return self._edge[cid]

    def _set_edge(self, cid: str, **values: Any) -> None:
        edge = self._edge_state(cid)
        edge.update(values)
        edge["plug"] = self._plug_id.get(cid) or edge.get("plug")
        self._safe_archive(f"edge:{cid}", edge)

    def _window_token(self, cid: str, vehicle: dict[str, Any] | None, status_text: str, now: datetime,
                      live_vehicles: dict[str, Any], connected: bool = True) -> str:
        """Identity of the charging window we are in: the plan block, or the reason plus this plug-in."""
        plug = self._plug_id.get(cid) or self._edge_state(cid).get("plug")
        if not plug:
            plug = now.isoformat()
            if connected:  # a plug-in's identity is kept over a restart (faults are told once per plug-in)
                self._plug_id[cid] = plug
                self._set_edge(cid)
        dl = self._deadline_state(cid)
        if dl.get("hold"):
            return f"deadline:{plug}:{dl.get('deadline') or ''}"  # the guard's one start covers the rest of this plug-in: no window start on top
        if vehicle:
            edge = self._edge_state(cid)
            for blk in ((live_vehicles.get(vehicle["id"]) or {}).get("blocks") or []):
                try:
                    b_start = datetime.fromisoformat(blk["start"]).astimezone(UTC)
                    if b_start <= now < datetime.fromisoformat(blk["end"]).astimezone(UTC):
                        # A window that was planned again when the started one ran out (the car charged a little slower
                        # than planned, or "Lad nu" re-plans as time passes) is the same window: no second start.
                        tok = f"blk:{blk['start']}"
                        if edge.get("start") and edge.get("cur_blk") == tok and not edge.get("stopped"):
                            return str(edge["start"])
                        started_end = edge.get("start_end")
                        started = str(edge.get("start") or "")
                        if (started_end and not edge.get("stopped") and started.startswith("blk:")
                                and datetime.fromisoformat(started[4:]).astimezone(UTC) - timedelta(seconds=60) <= b_start
                                <= datetime.fromisoformat(started_end).astimezone(UTC) + timedelta(seconds=WINDOW_CONTINUE_S)):
                            self._set_edge(cid, start_end=blk["end"], cur_blk=tok)
                            return str(edge["start"])
                        return tok
                except Exception:
                    continue
        return f"{status_text}:{plug}"

    def _bridges_to_next_window(self, cid: str, v_live: dict[str, Any], now: datetime) -> bool:
        """The window we started (and did not stop) has ended, and the plan's next window begins within
        WINDOW_CONTINUE_S of its end: the gap is bridged instead of a stop and a new start."""
        edge = self._edge_state(cid)
        started_end = edge.get("start_end")
        if not edge.get("start") or edge.get("stopped") or not started_end:
            return False
        try:
            end = datetime.fromisoformat(str(started_end)).astimezone(UTC)
        except ValueError:
            return False
        if now < end - timedelta(seconds=60):
            return False
        for blk in v_live.get("blocks") or []:
            try:
                b_start = datetime.fromisoformat(blk["start"]).astimezone(UTC)
            except Exception:
                continue
            if now < b_start <= end + timedelta(seconds=WINDOW_CONTINUE_S):
                return True
        return False

    def _clear_manual_hold(self, cid: str) -> None:
        if self._manual_hold.pop(cid, None) is not None:
            self._safe_archive(f"manual_hold:{cid}", None)

    def _safe_archive(self, key: str, value: Any) -> None:
        """A state write that failed (e.g. database locked) is logged; it must not skip the charger commands."""
        try:
            self.db.set_archive(key, value)
        except Exception as exc:
            _LOGGER.warning("Could not save %s: %s", key, exc)
            event("error", f"Kunne ikke gemme {key.split(':')[0]} ({exc.__class__.__name__})", level=logging.WARNING,
                  key=key, error=str(exc)[:300])

    def _command_budget_ok(self, cid: str, now_ts: float) -> bool:
        recent = [t for t in self._cmd_times.get(cid, []) if now_ts - t < TOGGLE_WINDOW_S]
        self._cmd_times[cid] = recent
        return len(recent) < TOGGLE_MAX_COMMANDS

    def _note_command(self, cid: str, now_ts: float) -> None:
        self._cmd_times.setdefault(cid, []).append(now_ts)

    async def _check_charge_fault(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, tel: Any, desired: bool,
                                  now_ts: float, data_fresh: bool, car_charging: bool = False) -> None:
        cid = ch["id"]
        if tel.state == ChargerState.DISCONNECTED:
            self._reset_plug_state(ch)
            return
        # 1) charger unreachable while the plan wants charging
        stale_why = self._evl_last.get(f"stale:{cid}")
        if (desired and cid in self._stale_since and stale_why in ("old_reports", "car_disagrees")
                and now_ts - self._stale_since[cid] >= OFFLINE_NOTIFY_AFTER_S):
            # Old charger reports, or a car that says it charges while the charger says it does not: either way no
            # commands are sent, so a lasting one is told (once per plug-in), never silently waited out.
            await self._notify_fault(ch, vehicle, "stale", now_ts, minutes=int((now_ts - self._stale_since[cid]) // 60),
                                     why=stale_why)
        if desired and (not tel.online or tel.state == ChargerState.UNKNOWN):
            since = self._offline_since.setdefault(cid, now_ts)
            if now_ts - since >= OFFLINE_NOTIFY_AFTER_S:
                await self._notify_fault(ch, vehicle, "offline", now_ts, minutes=int((now_ts - since) // 60))
        elif tel.online and tel.state != ChargerState.UNKNOWN:
            if self._offline_since.pop(cid, None) is not None and (self.charger_faults.get(cid) or {}).get("kind") == "offline":
                self.charger_faults.pop(cid, None)
                event("fault", f"{ch.get('name')}: forbindelsen er tilbage", charger_id=cid)
        # 2) connected, online, plan wants charging, but the car takes no current
        if self._deadline_state(cid).get("fired"):
            self._not_charging_since.pop(cid, None)  # the deadline guard follows up on its own start
        elif desired and data_fresh and tel.state in (ChargerState.READY, ChargerState.PAUSED) and not car_charging:
            since = self._not_charging_since.setdefault(cid, now_ts)
            tried = self._last_start_cmd.get(cid, 0.0) > 0.0 or bool(self._edge_state(cid).get("start"))
            restart = self._restart_state(cid)
            restart_open = restart.get("by") == "auto" and restart.get("result") != "ok"  # its own messages say it
            if now_ts - since >= FAULT_AFTER_S and tried and not restart_open:
                await self._notify_fault(ch, vehicle, "no_current", now_ts, minutes=int((now_ts - since) // 60),
                                         state=tel.state.value, raw_mode=getattr(tel, "raw_mode", ""))
        elif desired and (not data_fresh or not tel.online or tel.state == ChargerState.UNKNOWN) and not car_charging:
            pass  # unknown or old data for a moment: the 15-min timer neither restarts nor runs out on it
        else:
            self._not_charging_since.pop(cid, None)
            if ((tel.state == ChargerState.CHARGING or car_charging)
                    and (self.charger_faults.get(cid) or {}).get("kind") == "no_current"):
                self.charger_faults.pop(cid, None)
                event("fault", f"{ch.get('name')}: bilen lader igen", charger_id=cid)

    def _reset_plug_state(self, ch: dict[str, Any]) -> None:
        """A new plug-in starts clean: faults can be reported again, and the start/stop budget is reset (the user
        replugs to clear a fault; the next plug-in must be allowed to start at once)."""
        cid = ch["id"]
        self._cmd_times.pop(cid, None)
        self.governor.reset(f"charger:{cid}")
        self._governor_notified.discard(f"charger:{cid}")
        had_edge = self._edge.pop(cid, None) is not None
        had_plug = self._plug_id.pop(cid, None) is not None
        if had_edge or had_plug:
            self._safe_archive(f"edge:{cid}", None)
        if self._deadline.pop(cid, None):
            self._safe_archive(f"deadline_guard:{cid}", None)
        if self._restart.pop(cid, None):
            self._safe_archive(f"charger_restart:{cid}", None)
        for trk in (self._warn_since, self._start_probe):  # (_cur_track stays: a setting that did not take is
            trk.pop(cid, None)                           # not resent while no car is connected either)
        self._idle_since.pop(cid, None)
        self._soc_seen.pop(cid, None)
        self._not_charging_since.pop(cid, None)
        if self._fault_notified.pop(cid, None):
            self._safe_archive(f"fault_notified:{cid}", None)
        if self.charger_faults.pop(cid, None):
            event("fault", f"{ch.get('name')}: kablet er taget ud – fejlen er nulstillet", charger_id=cid)

    async def _notify_fault(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, kind: str, now_ts: float, **info: Any) -> None:
        cid = ch["id"]
        sent = self._fault_notified.get(cid)
        if sent is None:  # after a restart: what was already told for this plug-in (told once, not once per restart)
            saved = None
            try:
                saved = self.db.get_archive(f"fault_notified:{cid}")
            except Exception:
                saved = None
            same_plug = isinstance(saved, dict) and saved.get("plug") == self._plug_of(cid)
            sent = self._fault_notified[cid] = set(saved.get("kinds") or []) if same_plug else set()
        if kind in sent:
            return
        sent.add(kind)  # no second try while this one (and its single retry) is under way
        plug_now = self._plug_of(cid)
        car = (vehicle or {}).get("name") or "Bilen"
        charger = ch.get("name") or "Laderen"
        if kind == "no_current":
            title = f"{car} lader ikke"
            message = (f"{car} tager ikke strøm fra {charger}, selvom den skal lade nu. "
                       "Tag ladekablet ud af bilen og sæt det i igen. Så fortsætter planen af sig selv.")
        elif kind == "offline":
            title = f"{charger} har mistet forbindelsen"
            message = (f"{charger} har ikke haft forbindelse til internettet i {info.get('minutes', 15)} minutter. "
                       "Den kan godt lade videre, men EV Ledger kan ikke se eller styre den, før forbindelsen er tilbage.")
        elif kind == "start_failed":
            title = f"{charger} tog ikke imod starten"
            message = (f"EV Ledger kunne ikke starte opladningen af {car} (prøvede to gange). "
                       "Tag ladekablet ud og sæt det i igen – så starter planen forfra.")
        elif kind == "stop_failed":
            title = f"{charger} tog ikke imod stop"
            message = (f"EV Ledger kunne ikke stoppe opladningen af {car} (prøvede to gange). Bilen lader videre til "
                       "sin egen ladegrænse. Stop den i bilens app, hvis den ikke skal lade nu.")
        elif kind == "stale" and info.get("why") == "car_disagrees":
            title = f"{car} og {charger} er uenige"
            message = (f"{car} melder, at den lader, men {charger} viser, at den ikke gør – nu i {info.get('minutes', 15)} "
                       "minutter. EV Ledger sender ingen kommandoer, før de er enige igen. Se i bilens app, om den lader.")
        elif kind == "stale":
            title = f"{charger} sender gamle data"
            message = (f"{charger} har ikke sendt nye målinger i {info.get('minutes', 15)} minutter. EV Ledger kan ikke se, "
                       "om bilen lader, og sender ingen kommandoer, før der kommer friske data igen.")
        elif kind == "car_limit":
            title = f"{car}: ladegrænsen er for lav"
            message = (f"{car}s egen ladegrænse er {info.get('limit')} %, men målet er {info.get('target')} %. "
                       f"EV Ledger kunne ikke ændre den, så bilen stopper ved {info.get('limit')} %. "
                       "Ret ladegrænsen i bilens app.")
        elif kind in ("charger_current", "charger_fault"):
            title = f"{charger} vil ikke skifte ladestrøm" if kind == "charger_current" else f"{charger} melder en fejl"
            message = (f"{charger} {info.get('text', 'har en fejl')}. Prøv at genstarte laderen på Zaptec-siden i EV Ledger "
                       "– eller tag kablet ud og sæt det i igen.")
        else:  # toggle guard
            title = f"{charger}: styringen holder pause"
            message = (f"EV Ledger har startet og stoppet {charger} for mange gange på kort tid. "
                       "Styringen holder pause i 30 minutter, så bilen ikke går i fejl.")
        self.charger_faults[cid] = {"kind": kind, "title": title, "message": message,
                                    "since": datetime.fromtimestamp(now_ts, UTC).isoformat()}
        event("fault", f"{charger}: {title}", level=logging.WARNING, charger_id=cid, fault=kind,
              vehicle_id=(vehicle or {}).get("id"), **info)

        def delivered() -> None:  # only a delivered message counts as told (also after a restart)
            self._safe_archive(f"fault_notified:{cid}", {"plug": plug_now, "kinds": sorted(sent)})
        await self._send_notification(title, message, icon=NOTIFY_WARN_ICON, color=NOTIFY_WARN_COLOR, on_delivered=delivered)

    # ---------------------------------------------------------------- deadline guard (fail-safe towards charging)
    def _note_car_read(self, vehicle_id: str, vtel: Any) -> None:
        """Keep when the car itself was last read live (awake, a real read, not a cached or asleep snapshot)."""
        read_at = getattr(vtel, "read_at", None)
        if not getattr(vtel, "online", False):
            return  # no answer: the last live read keeps its own time (and ages out)
        if not getattr(vtel, "awake", True):
            self._car_live.pop(vehicle_id, None)  # asleep or out of reach: its "charging" is only a memory
        elif read_at is not None and vtel.charging is not None:
            self._car_live[vehicle_id] = (float(read_at), bool(vtel.charging))

    def _car_says_charging(self, vehicle: dict[str, Any] | None, now: datetime) -> bool:
        """The car itself (a live read of the awake car, at most CAR_CHARGING_FRESH_S old) says it is charging. The car
        is the authority for "is it charging": the charger's cloud can be stuck at ready/0 W while the car charges
        (9 Dec 2026, hours). A cached snapshot of a car that fell asleep or lost its connection never counts: a stale
        "charging" would mark the charger's data as old and hold back every command (the next window would not start)."""
        if not vehicle:
            return False
        if vehicle.get("api_driver") in ("", "manual", None):
            # No car API: the stored reading is the only source (it is stamped when it is written).
            if not vehicle.get("charging"):
                return False
            try:
                synced = datetime.fromisoformat(str(vehicle.get("last_api_sync")))
            except (TypeError, ValueError):
                return False
            if synced.tzinfo is None:
                synced = synced.replace(tzinfo=UTC)
            return -60.0 <= (now - synced).total_seconds() <= CAR_CHARGING_FRESH_S
        live = self._car_live.get(str(vehicle.get("id")))
        if not live or not live[1]:
            return False
        return -60.0 <= now.timestamp() - live[0] <= CAR_CHARGING_FRESH_S

    def _stale_reason(self, ch: dict[str, Any], tel: Any, car_charging: bool, now_ts: float) -> tuple[str, str] | None:
        """Data that must not be acted on although the charger is "online": (key, plain Danish text) or None.

        (1) The charger shows charging, but its own power/energy reports (Zaptec observation timestamps) are older than
        CHARGER_DATA_MAX_AGE_S: the cloud keeps showing an old reading (8-9 Dec 2026, "10.8 kW" for 2.5 h).
        (2) The car's own fresh data say it charges while the charger shows ready/paused (9 Dec 2026: the cloud stuck
        at ready/0 W for hours while the car drew 11 kW): the charger's state is old (v0.25.40, the car decides)."""
        if not tel.online or tel.state == ChargerState.UNKNOWN:
            return None
        data_at = getattr(tel, "data_at", None)
        if (tel.state == ChargerState.CHARGING and data_at is not None
                and now_ts - float(data_at) > CHARGER_DATA_MAX_AGE_S):
            return "old_reports", f"laderen har ikke meldt nye målinger i {int((now_ts - float(data_at)) // 60)} min"
        if car_charging and tel.state in (ChargerState.READY, ChargerState.PAUSED):
            return "car_disagrees", "bilen melder selv, at den lader, men laderen viser noget andet"
        return None

    def _detect_replug(self, ch: dict[str, Any], tel: Any, now_ts: float) -> bool:
        """The cable was taken out and put back in faster than the charger is read (no "disconnected" seen): the charger
        reports a new charging session, or (Zaptec) it waits for a new authorisation (mode 2) right after charging or
        finished (3/5) without a restart or a button of ours. That is a new plug-in, with a new window start."""
        cid = ch["id"]
        if not tel.online or tel.state == ChargerState.UNKNOWN:
            return False
        prev = self._known_state.get(cid)
        self._known_state[cid] = (tel.state, str(getattr(tel, "raw_mode", "") or ""))
        sess = getattr(tel, "session_id", None)
        prev_sess = self._session_seen.get(cid)
        if sess:
            self._session_seen[cid] = sess
        if tel.state not in (ChargerState.READY, ChargerState.CHARGING, ChargerState.PAUSED) or prev is None:
            return False
        restarted = self._restart_state(cid).get("at")
        if restarted is not None and now_ts - float(restarted) < 1800.0:
            return False  # a charger restart also begins a new session: not a replug
        if now_ts - self._user_cmd_at.get(cid, 0.0) < 600.0:
            return False  # a button on the Zaptec page (e.g. "tag lov")
        # A guess, so it must be cautious (safety review 11 Dec 2026: a charger that flipped 3 -> 2 every 6 min without
        # any cable change gave 8 starts in 48 min): only a NEW SESSION id while it waits for authorisation counts, never
        # within GUESSED_REPLUG_QUIET_S of our own start/stop, and at most one guess per GUESSED_REPLUG_EVERY_S.
        if not (sess and prev_sess and sess != prev_sess and tel.state == ChargerState.READY):
            return False
        own = max(self._last_start_cmd.get(cid, 0.0), self._last_stop_cmd.get(cid, 0.0))
        if now_ts - own < GUESSED_REPLUG_QUIET_S:
            return False
        if now_ts - self._guessed_replug_at.get(cid, 0.0) < GUESSED_REPLUG_EVERY_S:
            return False
        return True

    def _car_finished(self, vehicle: dict[str, Any], v_live: dict[str, Any], tel: Any, cid: str, target: float,
                      now: datetime) -> bool:
        """The car reports that it has finished charging at a limit that is at the target: its own fresh
        charging_state "complete", or the charger finished (Zaptec mode 5) after our start without a stop of ours."""
        telemetry = v_live.get("telemetry") or {}
        lim = telemetry.get("charge_limit_soc")
        if lim is None or float(lim) < target - 1.0:
            return False
        try:
            synced = datetime.fromisoformat(str(vehicle.get("last_api_sync")))
            synced = synced if synced.tzinfo else synced.replace(tzinfo=UTC)
            fresh = (now - synced).total_seconds() <= CAR_CHARGING_FRESH_S
        except (TypeError, ValueError):
            fresh = False
        if fresh and str(telemetry.get("charging_state") or "").lower() == "complete":
            return True
        edge = self._edge_state(cid)
        return (str(getattr(tel, "raw_mode", "")) == "5" and bool(edge.get("start")) and not edge.get("stopped")
                and self._last_stop_cmd.get(cid, 0.0) <= self._last_start_cmd.get(cid, 0.0))

    def _guessed_replug(self, ch: dict[str, Any], ctrl: Any, now: datetime, now_ts: float) -> None:
        """A replug we did not see (only a new session id): the window may be started once more, and nothing else is
        reset – the command governor, the start/stop budget, what the user was told, the deadline guard, the charger
        restart and the one-time choices all stay (only a real "disconnected" resets those)."""
        cid = ch["id"]
        self._guessed_replug_at[cid] = now_ts
        self._set_edge(cid, start=None, stopped=None, failed=None, start_end=None, cur_blk=None)
        self._clear_manual_hold(cid)
        self._start_probe.pop(cid, None)
        ctrl.observe(ChargerState.DISCONNECTED, now)  # (the controller starts clean: next round is a plug-in)
        self._online_since[cid] = now_ts               # and nothing is sent before the data have settled
        event("plug", f"{ch.get('name')}: ny ladesession uden at kablet sås taget ud – planens start må sendes én gang til",
              charger_id=cid, replug=True, guessed=True)

    def _plug_in_ended(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, live_vehicles: dict[str, Any],
                       replug: bool) -> None:
        cid = ch["id"]
        plug = self._plug_of(cid)
        ended = bool(plug)
        self._reset_plug_state(ch)
        if not ended:
            return  # (every round while nothing is connected: the plug-in already ended)
        if not replug:
            self._note_unplug(cid, plug, vehicle)
        self._clear_manual_hold(cid)
        self._car_limit.pop((vehicle or {}).get("id") or "", None)
        event("plug", f"{ch.get('name')}: {'kablet er taget ud og sat i igen' if replug else 'kablet er taget ud'}",
              charger_id=cid, vehicle_id=(vehicle or {}).get("id"), replug=replug)
        if vehicle:
            self._end_one_time(vehicle, live_vehicles, "unplug")

    def _end_one_time(self, vehicle: dict[str, Any], live_vehicles: dict[str, Any], why: str) -> None:
        """One-time choices go back to normal. On unplug: "Lad nu", "Manuel" and "Pause" go back to the car's
        default_charge_mode, and a target for this time only (session_target_soc) to the normal target. When the target
        is reached: "Lad nu" and the one-time target."""
        upd: dict[str, Any] = {}
        mode = str(vehicle.get("charge_mode") or "")
        default = str(vehicle.get("default_charge_mode") or "") or "smart"
        one_time = ONE_TIME_MODES if why == "unplug" else ("now",)
        if mode in one_time and default != mode and default in DEFAULT_MODES:
            upd["charge_mode"] = default
            upd["week_plan_enabled"] = bool(vehicle.get("week_plan_enabled"))  # (saving "smart" must not turn it off)
        if vehicle.get("session_target_soc") is not None:
            upd["session_target_soc"] = None
        if not upd:
            return
        self.db.save_vehicle(upd, vehicle["id"])
        vehicle.update(upd)
        live = live_vehicles.get(vehicle["id"])
        if isinstance(live, dict):
            live.update({k: v for k, v in upd.items() if k != "week_plan_enabled"})
        text = "kablet er taget ud" if why == "unplug" else "målet er nået"
        event("decision", f"{vehicle.get('name')}: {text} – engangsvalg er slut "
              f"({'tilstand ' + mode + ' -> ' + upd['charge_mode'] if 'charge_mode' in upd else 'mål for denne gang'})",
              vehicle_id=vehicle["id"], why=why, mode_before=mode, mode_after=upd.get("charge_mode", mode),
              session_target_cleared="session_target_soc" in upd)

    def _plug_of(self, cid: str) -> str | None:
        return self._plug_id.get(cid) or self._edge_state(cid).get("plug")

    # ------------------------------------------------------------ "Bilen er færdig" (display only)
    def _remember_plug_prices(self, cid: str, now: datetime) -> None:
        """The prices from this plug-in on, so the report can later tell what charging at once would have cost
        (the price list itself drops yesterday's prices at midnight)."""
        try:
            keep = [[sl.start.astimezone(UTC).isoformat(), sl.end.astimezone(UTC).isoformat(), round(float(sl.price), 4)]
                    for sl in sorted(getattr(self.prices, "slots", None) or [], key=lambda sl: sl.start)
                    if sl.end > now - timedelta(minutes=15)][:200]
            self.db.set_archive(f"plug_prices:{cid}", {"plug": self._plug_id.get(cid), "slots": keep})
        except Exception as exc:  # a report detail must never stop the control
            _LOGGER.warning("Could not keep the plug-in prices for %s: %s", cid, exc)

    def _note_unplug(self, cid: str, plug: str | None, vehicle: dict[str, Any] | None) -> None:
        try:
            info = {"at": datetime.now(UTC).isoformat(), "plug": plug, "vehicle_id": (vehicle or {}).get("id")}
            self._unplugs[cid] = info
            self.db.set_archive(f"unplug:{cid}", info)
        except Exception as exc:
            _LOGGER.warning("Could not note the unplug on %s: %s", cid, exc)

    def _unplug_info(self, cid: str) -> dict[str, Any] | None:
        if cid not in self._unplugs:
            try:
                saved = self.db.get_archive(f"unplug:{cid}")
            except Exception:
                saved = None
            self._unplugs[cid] = saved if isinstance(saved, dict) else {}
        return self._unplugs[cid] or None

    def _charge_report(self, vid: str, lv: dict[str, Any], live_chargers: dict[str, Any], now: datetime,
                       currency: str) -> dict[str, Any] | None:
        """The report of this car's last charge, while it should be shown (see core/charge_report.py)."""
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM charge_sessions WHERE vehicle_id = ? AND kind = 'home' "
                               "ORDER BY started_at DESC LIMIT 1", (vid,)).fetchone()
        sess = dict(row) if row else None
        if not sess or float(sess.get("kwh") or 0.0) < charge_report_core.MIN_KWH:
            return None
        cid = sess.get("charger_id") or ""
        ch = live_chargers.get(cid) or {}
        ch_state = str(ch.get("state") or "").lower()
        mine = ch.get("active_vehicle_id") in (None, vid)
        plugged = bool(lv.get("plugged")) or (mine and ch_state not in ("", "disconnected", "unknown", "offline"))
        charging = bool(lv.get("charging")) or (mine and ch_state == "charging")
        target = charge_report_core._num(lv.get("effective_target_soc") or lv.get("target_soc"))
        soc = charge_report_core._num(lv.get("soc"))
        done = ch.get("status") == "target_reached" or (soc is not None and target is not None and soc >= target - 0.5)
        if plugged and (charging or not done):
            return None
        if plugged and soc is not None and soc > float(sess.get("end_soc") or 0.0):
            sess["end_soc"] = soc  # the car often adds the last percent after the last energy was booked
        unplug = None if plugged else self._unplug_info(cid)
        if not plugged and not unplug:
            return None
        plug_s = self._plug_of(cid) if plugged else (unplug or {}).get("plug")
        # The deadline and target that applied are kept from the moment the report first appeared: the plan's own
        # deadline moves on to the next day once this one has passed.
        memo = self._report_memo.get(vid)
        if memo is None:
            try:
                memo = self.db.get_archive(f"charge_report:{vid}") or {}
            except Exception:
                memo = {}
            self._report_memo[vid] = memo
        if memo.get("session") != sess.get("id"):
            memo = {"session": sess.get("id"), "deadline": lv.get("deadline"), "target": target}
            self._report_memo[vid] = memo
            self._safe_archive(f"charge_report:{vid}", memo)
        slots: list[tuple[datetime, datetime, float]] = []
        try:
            snap = self.db.get_archive(f"plug_prices:{cid}") or {}
        except Exception:
            snap = {}
        if snap.get("plug") and snap.get("plug") == plug_s:
            for a, b, pr in snap.get("slots") or []:
                ta, tb = charge_report_core.parse_dt(a), charge_report_core.parse_dt(b)
                if ta and tb:
                    slots.append((ta, tb, float(pr)))
        else:
            slots = [(sl.start, sl.end, float(sl.price)) for sl in (getattr(self.prices, "slots", None) or [])]
        with self.db.connect() as conn:
            quarters = [dict(r) for r in conn.execute(
                "SELECT bucket AS t, kwh, cost FROM charge_energy WHERE session_id = ? ORDER BY bucket", (sess["id"],))]
        return charge_report_core.build_report(
            session=sess, quarters=quarters, vehicle_name=lv.get("name") or "Bilen", plugged=plugged,
            charging=charging, done=done, plug_at=charge_report_core.parse_dt(plug_s), unplug=unplug, now=now,
            target_soc=charge_report_core._num(memo.get("target")) or target,
            deadline=charge_report_core.parse_dt(memo.get("deadline")), price_slots=slots, currency=currency)

    def _deadline_state(self, cid: str) -> dict[str, Any]:
        """The guard's state for this plug-in (kept in kv; a state from an earlier plug-in is ignored)."""
        if cid not in self._deadline:
            saved = None
            try:
                saved = self.db.get_archive(f"deadline_guard:{cid}")
            except Exception:
                saved = None
            self._deadline[cid] = dict(saved) if isinstance(saved, dict) else {}
        st = self._deadline[cid]
        if st.get("plug") and st.get("plug") != self._plug_of(cid):
            st = self._deadline[cid] = {}
        return st

    def _set_deadline_state(self, cid: str, **values: Any) -> None:
        st = self._deadline_state(cid)
        st.update(values)
        st["plug"] = self._plug_of(cid)
        self._safe_archive(f"deadline_guard:{cid}", st)

    def _deadline_guard(self, ch: dict[str, Any], vehicle: dict[str, Any], v_live: dict[str, Any], tel: Any, mode: str,
                        status_text: str, car_full: bool, max_a: float, phases: int, now: datetime, now_ts: float,
                        dry_run: bool, wanted_since: datetime | None = None, car_charging: bool = False) -> bool:
        """Fail-safe towards charging. The car is plugged in, below its target and not charging at the last moment it
        can still reach the target before departure (with a margin): EV Ledger sends ONE start, through the governor,
        and keeps that charge going until the target, the departure time or an unplug. At most once per plug-in; never
        while the charger is offline or its data is old; if the start has not taken after 15 min the user is told to
        replug and nothing more is sent. True while the guard wants charging (the caller sets desired)."""
        cid = ch["id"]
        # kWh delivered since the car last reported a new SoC: the car's SoC can be old while it charges
        acc, last_ts = self._energy_acc.get(cid, (0.0, now_ts))
        acc += max(0.0, float(tel.power_w or 0.0)) * max(0.0, min(now_ts - last_ts, 120.0)) / 3_600_000.0
        self._energy_acc[cid] = (acc, now_ts)
        soc = float(vehicle.get("soc") or 0.0)
        seen = self._soc_seen.get(cid)
        if seen is None or abs(seen[0] - soc) >= 0.05:
            seen = self._soc_seen[cid] = (soc, acc)
        cap = max(10.0, float(vehicle.get("capacity_kwh") or 60.0))
        est_soc = soc + (acc - seen[1]) * 0.9 / cap * 100.0
        if car_charging or tel.state in (ChargerState.CHARGING, ChargerState.DISCONNECTED):
            self._idle_since.pop(cid, None)  # the car's own "charging" counts too: the cloud can be stuck at ready
        elif tel.online and tel.state in (ChargerState.READY, ChargerState.PAUSED):
            self._idle_since.setdefault(cid, now_ts)
        # (unknown/offline for a moment: the 15-min timer is kept; a long outage restarts it, see _tick)
        st = self._deadline_state(cid)
        # The 15-min allowances are kept with the guard's state, so a restart does not start them over.
        timers = {"idle_since": self._idle_since.get(cid),
                  "wanted_since": wanted_since.isoformat() if wanted_since is not None else None}
        if any(st.get(k) != val for k, val in timers.items()):
            self._set_deadline_state(cid, **timers)
            st = self._deadline_state(cid)
        if st.get("fired") and not st.get("hold"):
            # The guard is once per DEPARTURE, not once per plug-in: a car left plugged in over several nights gets
            # its one start again before the next departure.
            try:
                passed = now >= datetime.fromisoformat(str(st.get("deadline"))).astimezone(UTC)
            except (TypeError, ValueError):
                passed = False
            if passed:
                self._deadline[cid] = {}
                self._set_deadline_state(cid, last_departure=st.get("deadline"))
                st = self._deadline_state(cid)
                self._deadline_kick.discard(cid)
        if st.get("hold"):
            try:
                # The user moved the departure: the hold follows it (ending at the old time gave a stop and, before the
                # new time, a second guard start).
                cur_deadline = datetime.fromisoformat(str(v_live.get("deadline"))).astimezone(UTC)
                held_to = datetime.fromisoformat(st["deadline"]).astimezone(UTC)
                # (only before the held time: once it has passed, the plan already shows the NEXT departure)
                if now < held_to and cur_deadline > now and abs((cur_deadline - held_to).total_seconds()) > 60.0:
                    self._set_deadline_state(cid, deadline=cur_deadline.isoformat())
            except (KeyError, TypeError, ValueError):
                pass
            try:
                ended = now >= datetime.fromisoformat(st["deadline"]).astimezone(UTC)
            except Exception:
                ended = True
            if ended or status_text in ("target_reached", "paused", "manual", "fuse_overload_protection") or mode not in DEADLINE_MODES:
                self._set_deadline_state(cid, hold=False)
                event("deadline", f"{vehicle.get('name')}: sikringen af afgangstiden er slut ({'afgang' if ended else status_text})",
                      charger_id=cid, vehicle_id=vehicle["id"])
                return False
            return True
        if st.get("fired") or dry_run or not ch.get("enabled", True) or mode not in DEADLINE_MODES:
            return False
        if car_charging:
            return False  # the car says it is charging: never a start on top, whatever the charger's cloud shows
        restart = self._restart_state(cid)
        if restart.get("by") == "auto" and restart.get("result") != "ok":
            return False  # the automatic restart is followed up (or the user is already asked to replug): no more tries
        if status_text in ("target_reached", "paused", "manual", "user_started", "fuse_overload_protection") or car_full:
            return False
        if not tel.online or tel.state not in (ChargerState.READY, ChargerState.PAUSED):
            return False
        fresh = (cid in self._online_since and now_ts - self._online_since[cid] >= FRESH_DATA_HOLD_S)
        if not fresh or now_ts - self._idle_since.get(cid, now_ts) < DEADLINE_IDLE_S:
            return False
        if now_ts - self._last_start_cmd.get(cid, 0.0) < DEADLINE_IDLE_S:
            return False
        target = float(v_live.get("effective_target_soc") or vehicle.get("target_soc") or 80.0)
        if est_soc >= target - 1.0:
            return False
        car_lim = (v_live.get("telemetry") or {}).get("charge_limit_soc")
        if car_lim is not None and est_soc >= float(car_lim) - 4.0:
            return False  # most likely stopped at its own limit (its SoC reading can lag behind)
        try:
            deadline = datetime.fromisoformat(str(v_live.get("deadline"))).astimezone(UTC)
        except Exception:
            return False
        if now >= deadline:
            return False
        # The charger's power, or the plan's (learned, car-limited) power when that is lower; then 10 % slower.
        kw = min(max(6.0, float(max_a)) * max(1, int(phases or 3)) * 230.0 / 1000.0,
                 float(v_live.get("plan_power_kw") or 99.0)) * 0.9
        grid_kwh = (target - est_soc) / 100.0 * cap / 0.9
        taper_min = 0.0
        if target > 85.0:
            taper_min = (max(0.0, min(target, 95.0) - max(est_soc, 85.0)) * 0.7
                         + max(0.0, min(target, 100.0) - max(est_soc, 95.0)) * 2.8)
        need_h = grid_kwh / kw + taper_min / 60.0
        latest = deadline - timedelta(hours=need_h + DEADLINE_MARGIN_H)
        if now < latest:
            return False
        if status_text in PLAN_CHARGING_STATUSES:
            # The plan wants charging now: its own start gets 15 min to take before the guard steps in.
            if wanted_since is None or (now - wanted_since).total_seconds() < DEADLINE_IDLE_S:
                return False
        soon = now + timedelta(seconds=DEADLINE_PLAN_LOOKAHEAD_S + 0.12 * need_h * 3600.0)
        for blk in (v_live.get("blocks") or []) if status_text not in PLAN_CHARGING_STATUSES else []:
            try:
                b_start = datetime.fromisoformat(blk["start"]).astimezone(UTC)
            except Exception:
                continue
            if now - timedelta(seconds=DEADLINE_IDLE_S) < b_start <= soon:
                return False  # the plan starts (or just started) the car itself; the guard is only for when that fails
        self._deadline_kick.add(cid)
        self._set_deadline_state(cid, fired=now.isoformat(), hold=True, deadline=deadline.isoformat(),
                                 soc=round(est_soc, 1), target=target, need_h=round(need_h, 2))
        event("deadline", f"{vehicle.get('name')}: lader ikke, og afgangstiden nærmer sig – sender én start",
              level=logging.WARNING, charger_id=cid, vehicle_id=vehicle["id"], soc=round(est_soc, 1), target=target,
              deadline=deadline.isoformat(), latest=latest.isoformat(), need_h=round(need_h, 2), state=tel.state.value,
              status=status_text)
        return True

    async def _deadline_follow_up(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, tel: Any, now_ts: float,
                                  car_charging: bool = False) -> None:
        """After the guard's one start: the car charges (done), or after 15 min it does not (tell the user once)."""
        cid = ch["id"]
        st = self._deadline_state(cid)
        if not st.get("fired") or st.get("followed"):
            return
        car = (vehicle or {}).get("name") or "Bilen"
        if (tel.state == ChargerState.CHARGING and float(tel.power_w or 0) > 50) or car_charging:
            self._set_deadline_state(cid, followed="charging")
            event("deadline", f"{car}: lader igen efter startet fra sikringen af afgangstiden", charger_id=cid)
            return
        started = st.get("started_at")
        try:
            fired_ts = datetime.fromisoformat(st["fired"]).timestamp()
        except Exception:
            fired_ts = now_ts
        if started is None and now_ts - fired_ts < 300:
            return  # the start goes out in the next round or two
        if started is not None and now_ts - float(started) < DEADLINE_FOLLOW_UP_S:
            return
        self._set_deadline_state(cid, followed="failed")
        title = f"{car}: ladningen kunne ikke startes"
        message = "Ladningen kunne ikke startes – tag kablet ud og sæt det i igen."
        self.charger_faults[cid] = {"kind": "deadline_failed", "title": title, "message": message,
                                    "since": datetime.fromtimestamp(now_ts, UTC).isoformat()}
        event("fault", f"{ch.get('name')}: {title}", level=logging.WARNING, charger_id=cid, fault="deadline_failed",
              vehicle_id=(vehicle or {}).get("id"), started=started is not None)
        await self._send_notification(title, message, icon=NOTIFY_WARN_ICON, color=NOTIFY_WARN_COLOR)

    async def _deadline_started(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, ok: bool, now_ts: float) -> None:
        cid = ch["id"]
        car = (vehicle or {}).get("name") or "Bilen"
        if not ok:
            self._set_deadline_state(cid, started_at=None)
            return  # _deadline_follow_up tells the user after five minutes; nothing is retried
        self._set_deadline_state(cid, started_at=now_ts)
        await self._send_notification(f"{car}: ladningen er startet",
                                      "Bilen var ikke i gang – jeg har startet ladningen nu.")

    # ---------------------------------------------------------------- charger restart (CLAUDE.md, "Ladesikkerhed" 12)
    def _restart_state(self, cid: str) -> dict[str, Any]:
        """This plug-in's charger restart (kept in kv, so a container restart neither forgets it nor allows another)."""
        if cid not in self._restart:
            saved = None
            try:
                saved = self.db.get_archive(f"charger_restart:{cid}")
            except Exception:
                saved = None
            self._restart[cid] = dict(saved) if isinstance(saved, dict) else {}
        st = self._restart[cid]
        if st.get("plug") and st.get("plug") != self._plug_of(cid):
            st = self._restart[cid] = {}
        return st

    def _set_restart_state(self, cid: str, **values: Any) -> None:
        st = self._restart_state(cid)
        st.update(values)
        st["plug"] = self._plug_of(cid)
        self._safe_archive(f"charger_restart:{cid}", st)

    def _restarting(self, cid: str, now_ts: float) -> bool:
        """The charger was restarted less than RESTART_SETTLE_S ago: it reboots, and nothing is sent to it meanwhile."""
        at = self._restart_state(cid).get("at")
        return at is not None and 0.0 <= now_ts - float(at) < RESTART_SETTLE_S

    def _after_restart(self, cid: str) -> None:
        """A restarted charger starts clean: the plan sets its current once more, and the fault trackers start over."""
        self._last_set_a.pop(cid, None)
        self._cur_track.pop(cid, None)
        self._warn_since.pop(cid, None)
        self._start_probe.pop(cid, None)

    def _note_current_sent(self, cid: str, amps: float, now_ts: float) -> None:
        track = self._cur_track.get(cid)
        if track is None or abs(track[0] - float(amps)) >= 0.5:
            self._cur_track[cid] = (float(amps), now_ts)  # the FIRST accepted setting of this value counts

    def _restart_cause(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, v_live: dict[str, Any], tel: Any,
                       desired: bool, plan_target_a: float, now_ts: float) -> tuple[str, str] | None:
        """A charger-side fault that a restart can clear, as (kind, plain Danish text), or None.

        Only the charger's own faults: (1) the charger reports a restartable fault (internal communication/watchdog,
        never an earth fault, a welded relay, heat or missing voltage) for RESTART_FAULT_S; (2) the charger is online but
        still shows another current than the plan CURRENT_TAKE_S after our one accepted setting; (3) the plan's start was
        accepted but the charger still waits for authorisation (Zaptec mode 2) after RESTART_NO_TAKE_S. Never when the car
        is the one refusing (the charger offers current and the car takes none, car-side warnings, the car says it is
        complete): a restart did not clear EnerGitte's cable fault on 9 Dec 2026 – only an unplug did. Never while the
        car draws power normally (only a wrong current is fixed while charging)."""
        cid = ch["id"]
        warn = int(getattr(tel, "warnings", 0) or 0)
        if tel.online and warn & ZAPTEC_RESTARTABLE_WARNINGS:
            self._warn_since.setdefault(cid, now_ts)
        else:
            self._warn_since.pop(cid, None)
        track = self._cur_track.get(cid)
        if track and (tel.setpoint_a is not None and abs(float(tel.setpoint_a) - track[0]) < 0.5
                      or abs(track[0] - float(plan_target_a)) >= 0.5):
            self._cur_track.pop(cid, None)  # the setting took, or the plan wants another current now
            track = None
        probe = self._start_probe.get(cid)
        if probe and tel.online and (tel.raw_mode != probe[1] or tel.state == ChargerState.CHARGING):
            self._start_probe.pop(cid, None)  # the start moved the charger
            probe = None
        if not desired or not tel.online or tel.state not in (ChargerState.READY, ChargerState.PAUSED, ChargerState.CHARGING):
            return None
        drawing = tel.state == ChargerState.CHARGING and float(tel.power_w or 0.0) > 50.0
        car_state = str(((v_live or {}).get("telemetry") or {}).get("charging_state") or "").lower()
        if warn & ZAPTEC_CAR_SIDE_WARNINGS or (tel.raw_mode == "3" and not drawing) or car_state == "complete":
            return None  # the car is the one not charging: a restart does not help (replug)
        if track and tel.setpoint_a is not None and now_ts - track[1] >= CURRENT_TAKE_S:
            return "current", (f"vil ikke skifte ladestrøm – den står på {float(tel.setpoint_a):.0f} A, "
                               f"men planen siger {track[0]:.0f} A")
        if drawing:
            return None
        since = self._warn_since.get(cid)
        started = self._last_start_cmd.get(cid, 0.0)
        if since is not None and now_ts - since >= RESTART_FAULT_S and started and now_ts - started >= RESTART_FAULT_S:
            # (only once the plan's start has had its chance: a warning alone, before any start, is not a reason)
            names = ", ".join(warning_names(warn & ZAPTEC_RESTARTABLE_WARNINGS)).lower() or "intern fejl"
            return "fault", f"melder en fejl ({names})"
        if (probe and probe[1] == "2" and tel.raw_mode == "2" and tel.state == ChargerState.READY
                and now_ts - probe[0] >= RESTART_NO_TAKE_S):
            return "no_start", "reagerer ikke på starten – den venter stadig på lov til at lade"
        return None

    async def _charger_restart_guard(self, ch: dict[str, Any], drv: Any, ctrl: Any, vehicle: dict[str, Any] | None,
                                     v_live: dict[str, Any], tel: Any, desired: bool, plan_target_a: float, now: datetime,
                                     now_ts: float, data_fresh: bool, dry_run: bool, sent_start: bool, auto_on: bool) -> None:
        """Restart as a fix for charger-side faults: at most once per plug-in, through the governor, with a message
        before it and one with the result; if it did not help the user is asked to replug, and nothing more is tried.
        Also sends the ONE start after any restart (the user's too) when the plan wants charging."""
        cid = ch["id"]
        if not callable(getattr(drv, "restart", None)):
            return
        st = self._restart_state(cid)
        if st.get("at") is not None:
            await self._restart_follow_up(ch, drv, ctrl, vehicle, tel, desired, now, now_ts, data_fresh, dry_run, sent_start)
            await self._restart_result(ch, vehicle, tel, desired, plan_target_a, now_ts)
        cause = self._restart_cause(ch, vehicle, v_live, tel, desired, plan_target_a, now_ts)
        if cause is None:
            return
        kind, text = cause
        charger = ch.get("name") or "Laderen"
        if kind == "current" and not st.get("cur_stuck") and data_fresh:  # (never on an old cloud setpoint)
            self._set_restart_state(cid, cur_stuck=True)  # told once: the plan does not set it again for this plug-in
        if st.get("at") is not None or not data_fresh or dry_run or not ch.get("enabled", True):
            return  # at most one restart per plug-in; never on old data
        dl = self._deadline_state(cid)
        if dl.get("fired") and dl.get("followed") != "charging":
            return  # the deadline guard's one start is being followed up (or the user is already asked to replug)
        info = {"cause": kind, "mode": tel.raw_mode, "state": tel.state.value, "warnings": int(getattr(tel, "warnings", 0) or 0),
                "setpoint_a": tel.setpoint_a, "plan_a": plan_target_a, "power_w": round(float(tel.power_w or 0))}
        if not auto_on:
            noted = set(st.get("noted") or [])
            if kind not in noted:
                self._set_restart_state(cid, noted=sorted(noted | {kind}))
                event("fault", f"{charger} {text} – en genstart kan måske hjælpe (automatisk genstart er slået fra)",
                      level=logging.WARNING, charger_id=cid, vehicle_id=(vehicle or {}).get("id"), auto_restart=False, **info)
                if kind in ("current", "fault"):
                    await self._notify_fault(ch, vehicle, f"charger_{kind}", now_ts, text=text)
            return
        if not self.governor.check(f"charger:{cid}", "restart").allowed:
            return  # offline, stale data or the limits: nothing is sent, and the restart is not used up
        self._set_restart_state(cid, at=now_ts, by="auto", cause=kind, text=text, want_a=plan_target_a, cur_stuck=False,
                                follow_start=None, result=None)
        event("fault", f"{charger} {text} – genstarter laderen (én gang for denne tilslutning)", level=logging.WARNING,
              charger_id=cid, vehicle_id=(vehicle or {}).get("id"), auto_restart=True, **info)
        await self._send_notification(f"{charger} genstartes",
                                      f"{charger} {text}. Jeg genstarter laderen nu – kun denne ene gang. "
                                      "Ladningen fortsætter bagefter.")
        self._note_command(cid, now_ts)
        ok = await self._charger_cmd(ch, "restart", drv.restart, reason=f"automatisk genstart: {text}", cause=kind)
        self._after_restart(cid)
        if not ok:
            self._set_restart_state(cid, result="failed", follow_start="skipped")
            await self._restart_told(ch, vehicle, False, now_ts, sent=False)

    async def _restart_follow_up(self, ch: dict[str, Any], drv: Any, ctrl: Any, vehicle: dict[str, Any] | None, tel: Any,
                                 desired: bool, now: datetime, now_ts: float, data_fresh: bool, dry_run: bool,
                                 sent_start: bool) -> None:
        """After a restart the charger needs a new start (the plan's start of this window is used): ONE, when it is
        back with fresh data and the plan wants charging. Never repeated."""
        cid = ch["id"]
        st = self._restart_state(cid)
        at = float(st["at"])
        if st.get("follow_start") is not None or now_ts - at < RESTART_SETTLE_S:
            return
        if self._last_start_cmd.get(cid, 0.0) > at:
            self._set_restart_state(cid, follow_start="plan")  # the plan's own start came after the restart
            return
        if not data_fresh or not tel.online or dry_run or sent_start:
            return
        if tel.state == ChargerState.CHARGING:
            self._set_restart_state(cid, follow_start="not_needed")
            return
        if not desired or tel.state not in (ChargerState.READY, ChargerState.PAUSED):
            return
        if not self.governor.check(f"charger:{cid}", "start").allowed:
            return
        self._note_command(cid, now_ts)
        ok = await self._charger_cmd(ch, "start", drv.start, reason="én start efter genstart af laderen", state=tel.state.value)
        self._last_start_cmd[cid] = now_ts
        ctrl.note_own_start(now)
        self._set_restart_state(cid, follow_start=now_ts, follow_ok=bool(ok))

    async def _restart_result(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, tel: Any, desired: bool,
                              plan_target_a: float, now_ts: float) -> None:
        """Tell the user once whether the automatic restart helped."""
        cid = ch["id"]
        st = self._restart_state(cid)
        if st.get("by") != "auto" or st.get("result"):
            return
        elapsed = now_ts - float(st["at"])
        if elapsed < RESTART_SETTLE_S:
            return
        charging = tel.online and tel.state == ChargerState.CHARGING and float(tel.power_w or 0.0) > 50.0
        current_ok = st.get("cause") != "current" or (
            tel.setpoint_a is not None and abs(float(tel.setpoint_a) - float(plan_target_a)) < 0.5)
        if charging and current_ok:
            self._set_restart_state(cid, result="ok")
            await self._restart_told(ch, vehicle, True, now_ts)
        elif elapsed >= RESTART_RESULT_S:
            if not desired and not charging:
                self._set_restart_state(cid, result="ended")  # the plan no longer wants charging: nothing to judge
                event("fault", f"{ch.get('name')}: planen lader ikke længere – genstarten kan ikke bedømmes",
                      charger_id=cid)
                return
            self._set_restart_state(cid, result="failed")
            await self._restart_told(ch, vehicle, False, now_ts)

    async def _restart_told(self, ch: dict[str, Any], vehicle: dict[str, Any] | None, ok: bool, now_ts: float,
                            sent: bool = True) -> None:
        cid = ch["id"]
        charger = ch.get("name") or "Laderen"
        car = (vehicle or {}).get("name") or "Bilen"
        if ok:
            if (self.charger_faults.get(cid) or {}).get("kind") in ("restart_failed", "charger_current", "charger_fault"):
                self.charger_faults.pop(cid, None)
            event("fault", f"{charger}: genstarten hjalp – {car} lader igen", charger_id=cid, restart_result="ok")
            await self._send_notification(f"{charger} virker igen", f"Genstarten hjalp – {car} lader igen.")
            return
        title = f"{charger}: genstarten hjalp ikke" if sent else f"{charger} kunne ikke genstartes"
        message = "Genstarten hjalp ikke – tag kablet ud og sæt det i igen." if sent else \
            "Laderen kunne ikke genstartes – tag kablet ud og sæt det i igen."
        self.charger_faults[cid] = {"kind": "restart_failed", "title": title, "message": message,
                                    "since": datetime.fromtimestamp(now_ts, UTC).isoformat()}
        event("fault", f"{charger}: {title}", level=logging.WARNING, charger_id=cid, restart_result="failed", sent=sent)
        await self._send_notification(title, message, icon=NOTIFY_WARN_ICON, color=NOTIFY_WARN_COLOR)

    # ---------------------------------------------------------------- the Zaptec page: user commands and facts
    USER_CHARGER_COMMANDS = {  # page command -> (governor/log name, driver method)
        "restart": ("restart", "restart"),
        "authorize": ("authorize", "authorize"),
        "deauthorize": ("deauthorize", "deauthorize"),
        "resume": ("resume", "resume"),
        "stop": ("stop", "stop"),
        "cable_lock": ("cable_lock", "set_cable_lock"),
        "firmware_update": ("firmware_update", "upgrade_firmware"),
    }
    USER_COMMAND_DONE = {
        "restart": "Laderen genstarter nu. Den er væk i et par minutter, og bagefter starter EV Ledger ladningen én gang, hvis planen skal lade.",
        "authorize": "Laderen har fået lov til at lade.",
        "deauthorize": "Ladningen er stoppet og afsluttet.",
        "resume": "Ladningen er genoptaget.",
        "stop": "Ladningen er stoppet.",
        "cable_lock": "Kabellåsen er ændret.",
        "firmware_update": "Laderen henter ny software og genstarter.",
    }

    async def charger_user_command(self, charger_id: str, command: str, value: Any = None, user: str = "") -> dict[str, Any]:
        """A button on the Zaptec page. Through the governor like every other command, logged with "brugeren" as the
        reason. The full current is not written here: it becomes the plan's full current, and the plan sets it."""
        ch = self.db.get_row("chargers", charger_id)
        drv = self.charger_drivers.get(charger_id)
        if not ch or drv is None:
            return {"ok": False, "error": "Ukendt lader"}
        name = ch.get("name") or "Laderen"
        if command == "max_current":
            try:
                amps = int(round(float(value)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "Skriv et tal i ampere"}
            low = max(6, int(round(float(ch.get("min_current") or 6))))
            if not low <= amps <= 32:
                return {"ok": False, "error": f"Vælg mellem {low} og 32 A"}
            self.db.save_charger({"max_current": float(amps)}, charger_id)
            self._current_hint[charger_id] = f"brugeren: fuld strøm {amps} A"
            event("decision", f"{name}: brugeren satte fuld ladestrøm til {amps} A – planen sætter laderen",
                  charger_id=charger_id, amps=amps, reason="brugeren", source="user", user=user)
            return {"ok": True, "message": f"Gemt. Planen sætter laderen til {amps} A, når den lader med fuld strøm."}
        spec = self.USER_CHARGER_COMMANDS.get(command)
        func = getattr(drv, spec[1], None) if spec else None
        if not callable(func):
            return {"ok": False, "error": "Laderen kan ikke det"}
        if str(self.db.get_settings().get("dry_run") or "").lower() in ("1", "true", "yes", "on"):
            return {"ok": False, "error": "Prøvetilstand (Dry-Run) er slået til – intet er sendt"}
        args: tuple[Any, ...] = (bool(value),) if command == "cable_lock" else ()
        target = f"charger:{charger_id}"
        decision = self.governor.check(target, spec[0], args[0] if args else None)
        if not decision.allowed:
            await self._governor_refused(target, name, spec[0], decision, reason="brugeren", source="user", user=user,
                                         page="zaptec")
            return {"ok": False, "refused": True, "error": f"Holdt tilbage for at beskytte bilen: {decision.reason}"}
        now_ts = time_mod.time()
        if spec[0] in TOGGLE_COMMANDS:
            self._note_command(charger_id, now_ts)
        self._user_cmd_at[charger_id] = time_mod.time()
        ok = await self._charger_cmd(ch, spec[0], func, *args, reason="brugeren", source="user", user=user)
        if ok and spec[0] in RESTART_COMMANDS:
            self._set_restart_state(charger_id, at=now_ts, by="user", cause="user", follow_start=None, result=None,
                                    cur_stuck=False)
            self._after_restart(charger_id)
        if not ok:
            return {"ok": False, "error": getattr(drv, "last_error", "") or "Laderen tog ikke imod kommandoen"}
        return {"ok": True, "message": self.USER_COMMAND_DONE.get(command, "Sendt.")}

    async def charger_info(self, charger_id: str) -> dict[str, Any] | None:
        """Everything the Zaptec page shows (read-only; one cheap cloud read at most, see ZaptecChargerDriver.info)."""
        ch = self.db.get_row("chargers", charger_id)
        if not ch:
            return None
        drv = self.charger_drivers.get(charger_id)
        live = dict((self.live_state.get("chargers") or {}).get(charger_id) or {})
        info: dict[str, Any] = {}
        if drv is not None and callable(getattr(drv, "info", None)):
            try:
                info = await drv.info()
            except Exception as exc:
                info = {"error": f"{exc.__class__.__name__}: {exc}"}
        settings = self.db.get_settings()
        st = dict(self._restart_state(charger_id))
        cmds = []
        try:
            rows = read_events(limit=4000, kind="command,governor")
        except Exception:
            rows = []
        for e in reversed(rows):
            if e.get("charger_id") != charger_id and e.get("target") != f"charger:{charger_id}":
                continue
            if e.get("kind") == "command" and "reason" not in e:
                continue  # the driver's own line; the engine's line has the reason and the result
            cmds.append({k: e.get(k) for k in ("ts", "kind", "command", "args", "ok", "reason", "error", "rule", "refused")
                         if e.get(k) is not None})
            if len(cmds) >= 15:
                break
        commands = [c for c in self.USER_CHARGER_COMMANDS if callable(getattr(drv, self.USER_CHARGER_COMMANDS[c][1], None))]
        return {
            "id": charger_id,
            "name": ch.get("name"),
            "driver": ch.get("driver"),
            "full_current_a": ch.get("max_current"),
            "min_current_a": ch.get("min_current"),
            "live": {k: live.get(k) for k in ("state", "power_w", "current_a", "online", "desired", "status",
                                              "active_vehicle_name", "fault", "energy_kwh")},
            "charging_now": live.get("state") == ChargerState.CHARGING.value and float(live.get("power_w") or 0) > 50,
            "zaptec": info,
            "commands": commands + ["max_current"],
            "auto_restart": str(settings.get(AUTO_RESTART_SETTING) or "0").lower() in ("1", "true", "yes", "on"),
            "dry_run": str(settings.get("dry_run") or "").lower() in ("1", "true", "yes", "on"),
            "restart": {k: st.get(k) for k in ("at", "by", "cause", "text", "result") if st.get(k) is not None},
            "recent_commands": cmds,
        }

    async def _send_notification(self, title: str, message: str, *, icon: str | None = None, color: str | None = None,
                                 retry: bool = True, on_delivered: Any = None, push: dict[str, Any] | None = None,
                                 extra: dict[str, Any] | None = None,
                                 _ctx: dict[str, Any] | None = None) -> bool:
        """Phone notification with icon and colour, to Home Assistant and/or EV Ledger's own push (each user's
        `notify_channel`). Returns True only when every channel in use delivered (HA: every target confirmed; push: at
        least one device accepted) - then `on_delivered` is called. A failed send is tried once more after
        NOTIFY_RETRY_S - never more - and only on the channel that failed. `push` may add url/tag/actions; `extra` is
        merged into the Home Assistant `data` (e.g. companion app actions)."""
        ctx = _ctx if _ctx is not None else {"done": set(), "push": push or {}, "extra": extra or {}}
        token = _NOTIFY_CTX.set(ctx)
        try:
            ok = await self._deliver_notification(title, message, icon or NOTIFY_ICON, color or NOTIFY_COLOR)
        finally:
            _NOTIFY_CTX.reset(token)
        if ok:
            if on_delivered:
                try:
                    on_delivered()
                except Exception:  # bookkeeping must not undo a delivered message
                    _LOGGER.exception("notification bookkeeping failed")
        elif retry and self._notify_configured():
            task = asyncio.create_task(self._retry_notification(title, message, icon, color, on_delivered, ctx))
            self._notify_tasks.add(task)
            task.add_done_callback(self._notify_tasks.discard)
        return ok

    def _ha_notify_configured(self) -> bool:
        st = self.db.get_settings()
        return bool(str(st.get("notify_targets") or "").strip() and str(st.get("ha_url") or "").strip()
                    and str(st.get("ha_token") or "").strip())

    def _notify_configured(self) -> bool:
        ha = self._ha_notify_configured()
        if self.push is None:
            return ha
        try:
            route = self.push.route()
            return (ha and route["ha"]) or self.push.device_count(route["push_users"]) > 0
        except Exception:
            return ha

    async def _retry_notification(self, title: str, message: str, icon: str | None, color: str | None, on_delivered: Any,
                                  ctx: dict[str, Any] | None = None) -> None:
        await asyncio.sleep(NOTIFY_RETRY_S)
        await self._send_notification(title, message, icon=icon, color=color, retry=False, on_delivered=on_delivered, _ctx=ctx)

    async def _deliver_notification(self, title: str, message: str, icon: str, color: str) -> bool:
        """Deliver on the channels the users chose. A channel that already delivered (first attempt) is skipped."""
        ctx = _NOTIFY_CTX.get(None) or {"done": set(), "push": {}}
        route = {"ha": True, "push_users": []}
        if self.push is not None:
            try:
                route = self.push.route()
            except Exception:
                _LOGGER.exception("push routing failed - using Home Assistant")
        all_ok = True
        # HA is a channel in use when someone chose it and it is set up (or when there is nothing else, so the
        # "no receivers" warning is still logged as before).
        use_ha = route["ha"] and (not route["push_users"] or self._ha_notify_configured())
        if use_ha and "ha" not in ctx["done"]:
            if await self._deliver_ha_notification(title, message, icon, color):
                ctx["done"].add("ha")
            else:
                all_ok = False
        if route["push_users"] and "push" not in ctx["done"]:
            try:
                payload = self.push.build_payload(title, message, color=color, **(ctx.get("push") or {}))
                res = await self.push.send_to_users(route["push_users"], payload)
                delivered = res["accepted"] > 0
            except Exception as exc:
                event("notify", f"EV Ledger-besked kunne ikke sendes: {title}", level=logging.WARNING,
                      title=title, error=exc.__class__.__name__)
                delivered = False
            if delivered:
                ctx["done"].add("push")
            else:
                all_ok = False
        return all_ok

    async def _deliver_ha_notification(self, title: str, message: str, icon: str, color: str) -> bool:
        ctx_extra = (_NOTIFY_CTX.get(None) or {}).get("extra")
        settings = self.db.get_settings()
        targets = [t.strip().removeprefix("notify.") for t in str(settings.get("notify_targets") or "").split(",") if t.strip()]
        ha_url = str(settings.get("ha_url") or "").strip().rstrip("/")
        ha_token = str(settings.get("ha_token") or "").strip()
        if not targets or not ha_url or not ha_token:
            event("notify", "Ingen besked sendt: ingen modtagere sat op (indstilling notify_targets)", level=logging.WARNING,
                  title=title, targets=targets, ha=bool(ha_url and ha_token))
            return False
        payload = {"title": title, "message": message,
                   "data": {"notification_icon": icon, "notification_icon_color": "white", "color": color,
                            **(ctx_extra or {})}}
        base = str(settings.get("public_base_url") or "").strip().rstrip("/")
        if base.startswith(("https://", "http://")):
            payload["data"]["image"] = f"{base}/static/icon-192.png"
        all_ok = True
        for target in targets:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    r = await client.post(f"{ha_url}/api/services/notify/{target}",
                                          headers={"Authorization": f"Bearer {ha_token}"}, json=payload)
                ok = r.status_code in (200, 201)
                err = "" if ok else f"HTTP {r.status_code}: {r.text[:200]}"
            except Exception as exc:
                ok, err = False, f"{exc.__class__.__name__}: {exc}"
            all_ok = all_ok and ok
            event("notify", f"Besked til {target}: {title}", level=logging.INFO if ok else logging.WARNING,
                  target=target, title=title, message=message, ok=ok, error=err)
        return all_ok

    async def start(self) -> None:
        self._running = True
        now_ts = time_mod.time()
        self._startup_grace_until = now_ts + 25.0
        self._watchdog_until = now_ts + 240.0
        self._watchdog_last_retry.clear()
        self._watchdog_verified.clear()
        self._watchdog_pending.clear()
        for ch in self.db.list_rows("chargers"):
            cid = ch["id"]
            saved_wd = self.db.get_archive(f"watchdog_charge:{cid}")
            if isinstance(saved_wd, dict) and saved_wd.get("desired"):
                self._watchdog_pending[cid] = saved_wd
                event("watchdog", f"{ch.get('name')} havde aktiv ladning/plan før genstart", charger_id=cid, saved=saved_wd)
                _LOGGER.warning(
                    "Watchdog: %s havde aktiv ladning/plan (%s) før genstart — overvåger opstart",
                    ch.get("name"),
                    saved_wd.get("status", "ukendt"),
                )
        await self.prices.refresh_if_due(self.db.get_settings(), force=True)
        try:
            res = self.db.consolidate_sessions()
            if res.get("merged") or res.get("dropped"):
                _LOGGER.info(
                    "Laderegnskab samlet ved opstart: %s -> %s sessioner (%s samlet, %s tomme fjernet)",
                    res["before"], res["after"], res["merged"], res["dropped"],
                )
        except Exception as exc:
            _LOGGER.warning("Kunne ikke samle ladesessioner ved opstart: %s", exc)
        try:  # a charge the user started survives a restart (it is not stopped when the start-up grace ends)
            for ch_row in self.db.list_rows("chargers"):
                val = self.db.get_archive(f"manual_hold:{ch_row['id']}")
                if isinstance(val, dict):
                    self._manual_hold[ch_row["id"]] = val
        except Exception as exc:
            _LOGGER.warning("Could not restore manual holds: %s", exc)
        for ch_row in self.db.list_rows("chargers"):
            try:
                self._restore_control_state(ch_row["id"], datetime.now(UTC))
            except Exception as exc:
                _LOGGER.warning("Could not restore the control state of %s: %s", ch_row.get("name"), exc)
        try:
            await self.tick()
        except Exception:
            _LOGGER.exception("First engine tick failed; the loop keeps trying")
        self._task = asyncio.create_task(self._loop(), name="evledger_engine")

    def _restore_control_state(self, cid: str, now: datetime) -> None:
        """After a restart of EV Ledger: (a) a window we started and did not stop is still ours, so its charging is
        never taken for a start from the app (and the car charged on past the window); (b) the deadline guard's 15-min
        allowances go on from where they were instead of starting over."""
        ctrl = self.controllers.get(cid)
        if ctrl is None:
            return
        edge = self._edge_state(cid)  # (also restores this plug-in's identity)
        end_s = edge.get("start_end")
        try:
            ended = bool(end_s) and datetime.fromisoformat(str(end_s)).astimezone(UTC) <= now
        except (TypeError, ValueError):
            ended = False
        if edge.get("start") and not edge.get("stopped") and not ended and ctrl.last_command == Action.NONE:
            ctrl.note_own_start(now)
            event("watchdog", "Genstart: ladevinduet var startet af EV Ledger – det er stadig vores", charger_id=cid,
                  window=edge.get("start"))
        st = self._deadline_state(cid)
        if st.get("idle_since") is not None:
            self._idle_since.setdefault(cid, float(st["idle_since"]))
        if st.get("wanted_since") and ctrl.last_desired is None:
            try:
                ctrl.desired_since = datetime.fromisoformat(str(st["wanted_since"])).astimezone(UTC)
                ctrl.last_desired = True
            except (TypeError, ValueError):
                pass

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(10)
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception:
                _LOGGER.exception("Engine tick failed")

    async def check_ha_connection(self, force: bool = False) -> dict[str, Any]:
        settings = self.db.get_settings()
        ha_url = (settings.get("ha_url") or "").strip().rstrip("/")
        ha_token = (settings.get("ha_token") or "").strip()
        if not ha_url or not ha_token:
            self._ha_status = {
                "configured": False,
                "connected": False,
                "url": "",
                "message": "Selvstændig drift (uden Home Assistant)",
            }
            self._ha_cache_ts = time_mod.time()
            return self._ha_status
        if not force and (time_mod.time() - self._ha_cache_ts) < 60:
            return self._ha_status
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                r = await client.get(
                    f"{ha_url}/api/",
                    headers={"Authorization": f"Bearer {ha_token}"},
                )
                if r.status_code == 200:
                    self._ha_status = {
                        "configured": True,
                        "connected": True,
                        "url": ha_url,
                        "message": "Home Assistant forbundet",
                    }
                else:
                    self._ha_status = {
                        "configured": True,
                        "connected": False,
                        "url": ha_url,
                        "message": f"Home Assistant svarede HTTP {r.status_code}",
                    }
        except Exception as err:
            self._ha_status = {
                "configured": True,
                "connected": False,
                "url": ha_url,
                "message": f"Kunne ikke nå Home Assistant ({err.__class__.__name__})",
            }
        self._ha_cache_ts = time_mod.time()
        return self._ha_status

    async def _tick_part_failed(self, key: str, name: str, exc: Exception) -> None:
        """One car or charger failed in this round: logged, and the user told once per fault (not every round)."""
        first = key not in self._tick_faults
        self._tick_faults[key] = time_mod.time()
        if not first:
            _LOGGER.debug("Still failing (%s): %s", key, exc)
            return
        _LOGGER.exception("Engine tick failed for %s", key)
        event("error", f"{name}: en fejl i styringen ({exc.__class__.__name__}) – de andre styres videre",
              level=logging.ERROR, part=key, error=str(exc)[:300])
        now_ts = time_mod.time()
        if now_ts - self._tick_fault_told.get(key, 0.0) < TICK_FAULT_NOTIFY_EVERY_S:
            return  # it came back shortly after it was told: no second message for the same fault
        self._tick_fault_told[key] = now_ts
        try:
            await self._send_notification(
                f"{name}: fejl i EV Ledger",
                f"EV Ledger kan ikke styre {name} lige nu på grund af en fejl i programmet. Der sendes ingen kommandoer "
                "til den, før fejlen er væk. Hold øje med, at bilen lader, eller start den selv i bilens app.",
                icon=NOTIFY_WARN_ICON, color=NOTIFY_WARN_COLOR)
        except Exception as err:  # a message must never stop the control of the others
            _LOGGER.warning("Could not send the fault message for %s: %s", key, err)

    def _tick_part_ok(self, key: str) -> None:
        if self._tick_faults.pop(key, None) is not None:
            event("error", f"Styringen virker igen ({key})", part=key)

    async def tick(self) -> dict[str, Any]:
        """One control round. Rounds never overlap: the API also calls tick() after a settings change, and two rounds
        at once would both see "not charging" and both send a start."""
        lock = getattr(self, "_tick_lock", None)
        if lock is None:
            lock = self._tick_lock = asyncio.Lock()
        async with lock:
            return await self._tick()

    async def _tick(self) -> dict[str, Any]:
        now = datetime.now(UTC)
        now_local = now.astimezone(LOCAL_TZ)
        # Daily consistent SQLite online backup (runs at most once per calendar day)
        today_stamp = now_local.strftime("%Y-%m-%d")
        if getattr(self, "_last_backup_day", None) != today_stamp:
            try:
                self.db.create_backup(keep=14)
                self._last_backup_day = today_stamp
            except Exception as exc:
                _LOGGER.warning("Daily backup failed: %s", exc)
        settings = self.db.get_settings()
        try:
            await self.prices.refresh_if_due(settings)
        except Exception as exc:
            _LOGGER.warning("Price refresh failed: %s", exc)
        ha_info = await self.check_ha_connection()

        vehicles_list = self.db.list_rows("vehicles")
        # Background poll of vehicle APIs (respects per-driver cache & sleep)
        for v in vehicles_list:
            try:
                vdrv = self.vehicle_drivers.get(v["id"])
                if vdrv and v.get("api_driver") not in ("", "manual", None):
                    vtel = await vdrv.poll()
                    self._note_car_read(v["id"], vtel)
                    self._log_vehicle_state(v, vtel, getattr(vtel, "extra", None))
                    if vtel.online:
                        tel_key = f"veh_tel_{v['id']}"
                        prev_tel = dict(self.db.get_archive(tel_key) or {})
                        changed_tel = prev_tel.get("awake") != bool(vtel.awake) or bool(vtel.extra)
                        prev_tel.update(vtel.extra or {})
                        if vtel.charge_limit_soc is not None:
                            prev_tel["charge_limit_soc"] = round(float(vtel.charge_limit_soc), 1)
                        prev_tel["awake"] = bool(vtel.awake)
                        is_plugged_now = bool(v.get("plugged") or v.get("charging") or vtel.plugged or vtel.charging)
                        if not vtel.awake or is_plugged_now:
                            if str(prev_tel.get("shift_state") or "").upper() in ("D", "R", "N") or float(prev_tel.get("speed_kmh") or 0) > 0:
                                changed_tel = True
                            prev_tel["shift_state"] = "P"
                            prev_tel["speed_kmh"] = 0.0
                            if not vtel.awake:
                                if prev_tel.get("climate_on") or prev_tel.get("defrost_on"):
                                    changed_tel = True
                                prev_tel["climate_on"] = False
                                prev_tel["defrost_on"] = False
                        elif str(prev_tel.get("shift_state") or "").upper() in ("D", "R", "N"):
                            prev_tel["driving_seen_at"] = time_mod.time()
                            changed_tel = True
                        if changed_tel:
                            self._safe_archive(tel_key, prev_tel)
                        if vtel.soc is not None:
                            v["soc"] = round(vtel.soc, 1)
                            upd: dict[str, Any] = {"soc": v["soc"], "last_api_sync": utcnow_iso()}
                            v["last_api_sync"] = upd["last_api_sync"]
                            if vtel.range_km is not None:
                                v["range_km"] = round(vtel.range_km, 1)
                                upd["range_km"] = v["range_km"]
                            if vtel.plugged is not None:
                                v["plugged"] = vtel.plugged
                                upd["plugged"] = vtel.plugged
                            if vtel.charging is not None:
                                v["charging"] = vtel.charging
                                upd["charging"] = vtel.charging
                            self.db.save_vehicle(upd, v["id"])
            except Exception as exc:  # one car's API fault must never stop the others
                await self._tick_part_failed(f"vehicle_poll:{v['id']}", v.get("name") or "Bilen", exc)
            else:
                self._tick_part_ok(f"vehicle_poll:{v['id']}")
        vehicles_by_id = {v["id"]: v for v in vehicles_list}
        chargers_list = self.db.list_rows("chargers")
        solar_list = self.db.list_rows("solar_sites")
        circuits_by_id = {c["id"]: c for c in self.db.list_rows("circuits")}

        # 1. Poll chargers first to know current charging power
        charger_tel: dict[str, ChargerTelemetry] = {}
        total_charger_w = 0.0
        for ch in chargers_list:
            try:
                drv = self.charger_drivers.get(ch["id"])
                tel = await drv.poll() if drv else ChargerTelemetry()
                charger_tel[ch["id"]] = tel
                self._log_charger_state(ch, tel, drv)
                total_charger_w += max(tel.power_w, 0.0)
            except Exception as exc:  # unknown data: no commands for this charger, the others go on
                charger_tel[ch["id"]] = ChargerTelemetry(online=False)
                await self._tick_part_failed(f"charger_poll:{ch['id']}", ch.get("name") or "Laderen", exc)
            else:
                self._tick_part_ok(f"charger_poll:{ch['id']}")

        # 2. Poll primary solar/grid site
        site_tel = SiteTelemetry()
        active_site = next((s for s in solar_list if s.get("enabled")), None)
        if active_site and active_site["id"] in self.solar_drivers:
            try:
                site_tel = await self.solar_drivers[active_site["id"]].poll(total_charger_w)
            except Exception as exc:
                _LOGGER.warning("Solar meter poll failed: %s", exc)
                site_tel = SiteTelemetry()

        surplus_res = solar_core.surplus(site_tel.grid_w, total_charger_w, site_tel.battery_w)
        has_pv_prod = active_site is not None and bool(getattr(site_tel, "pv_w", 0.0) and float(site_tel.pv_w) > 20.0)
        raw_sun_w = solar_core.from_sun(site_tel.grid_w, total_charger_w, site_tel.battery_w) if has_pv_prod else 0.0
        sun_to_car_w = min(raw_sun_w, float(site_tel.pv_w)) if has_pv_prod else 0.0

        # 3. Compute plan & control per charger/vehicle
        price_now = self.prices.current_price(now)
        co2_now = self.prices.current_co2(now)
        live_vehicles: dict[str, Any] = {}
        live_chargers: dict[str, Any] = {}

        recent_trips = self.db.list_trips(limit=400)
        for v in vehicles_list:
            try:
                v_trips = [t for t in recent_trips if not t.get("vehicle_id") or t.get("vehicle_id") == v["id"]]
                comm_cfg = v.get("commute_config") or {}
                weather_by_date = None
                if isinstance(comm_cfg, dict) and comm_cfg.get("enabled") and comm_cfg.get("home_lat") and comm_cfg.get("home_lon"):
                    weather_by_date = await fetch_weather_forecast(float(comm_cfg["home_lat"]), float(comm_cfg["home_lon"]))
                commute_advice = compute_commute_advice(
                    v, self.prices.slots, now_local, recent_trips=v_trips, weather_by_date=weather_by_date
                )
                plan_info = self._plan_vehicle(v, now_local, commute_advice=commute_advice)
                if self._apply_cheap_fill(v, plan_info, now_local):
                    plan_info = self._plan_vehicle(v, now_local, commute_advice=commute_advice)
                cheap_fill = self._cheap_fill_suggestion(v, plan_info, commute_advice, now_local)
                self._log_plan(v, plan_info)
                if (
                    commute_advice
                    and v.get("plugged")
                    and str(v.get("charge_mode") or "") not in ("off", "manual")
                    and float(plan_info.get("planned_kwh") or 0.0) > 0.3
                    and float(plan_info.get("effective_target_soc") or 0.0) > float(v.get("soc") or 0.0) + 0.5
                ):
                    baseline_adv = commute_advice
                    proj_advice = compute_commute_advice(
                        v,
                        self.prices.slots,
                        now_local,
                        recent_trips=v_trips,
                        weather_by_date=weather_by_date,
                        projected_start_soc=float(plan_info["effective_target_soc"]),
                        planned_info=plan_info,
                    )
                    if proj_advice:
                        b_days = baseline_adv.get("days") or []
                        proj_advice["baseline_can_wait_days"] = baseline_adv.get("can_wait_days")
                        proj_advice["baseline_comfort_wait_days"] = baseline_adv.get("comfort_wait_days")
                        proj_advice["baseline_must_charge_day"] = baseline_adv.get("must_charge_day")
                        proj_advice["baseline_tomorrow_soc"] = round(float(b_days[1]["soc_end"])) if len(b_days) > 1 else None
                        commute_advice = proj_advice
                default_img = resolve_default_car_image(v.get("model_key", ""), v.get("name", ""), v.get("body_style", "sedan"))
                v_tel_now = dict(self.db.get_archive(f"veh_tel_{v['id']}") or {})
                # Safety timeout: clear stale driving state if parked/plugged or no live driving update for >10 min
                shift_raw = str(v_tel_now.get("shift_state") or "").upper()
                if shift_raw in ("D", "R", "N"):
                    last_drv = float(v_tel_now.get("driving_seen_at") or 0.0)
                    if v.get("plugged") or v.get("charging") or not v_tel_now.get("awake") or (last_drv > 0 and (time_mod.time() - last_drv) > 600):
                        v_tel_now["shift_state"] = "P"
                        v_tel_now["speed_kmh"] = 0.0
                        self._safe_archive(f"veh_tel_{v['id']}", v_tel_now)
                # Track live driving trips with GPS coordinates & route trail
                lat_now = v_tel_now.get("latitude")
                lon_now = v_tel_now.get("longitude")
                shift_now = str(v_tel_now.get("shift_state") or "").upper()
                odo_now = v_tel_now.get("odometer_km")
                is_driving = shift_now in ("D", "R", "N")
                act_trip = self._active_trips.get(v["id"])
                if is_driving:
                    if not act_trip:
                        pts = [[round(float(lat_now), 5), round(float(lon_now), 5)]] if lat_now is not None and lon_now is not None else []
                        self._active_trips[v["id"]] = {
                            "started_at": utcnow_iso(),
                            "start_odometer_km": float(odo_now) if odo_now is not None else None,
                            "start_soc": float(v.get("soc")) if v.get("soc") is not None else None,
                            "outside_temp_c": float(v_tel_now["outside_temp_c"]) if v_tel_now.get("outside_temp_c") is not None else None,
                            "start_lat": float(lat_now) if lat_now is not None else None,
                            "start_lon": float(lon_now) if lon_now is not None else None,
                            "route": pts,
                        }
                    elif lat_now is not None and lon_now is not None:
                        pt = [round(float(lat_now), 5), round(float(lon_now), 5)]
                        route = act_trip["route"]
                        if not route or abs(route[-1][0] - pt[0]) > 0.0004 or abs(route[-1][1] - pt[1]) > 0.0004:
                            if len(route) < 600:
                                route.append(pt)
                elif act_trip:
                    # Car parked — finalize and store trip if distance >= 0.3 km
                    start_odo = act_trip.get("start_odometer_km")
                    dist_km = round(float(odo_now) - float(start_odo), 2) if (odo_now is not None and start_odo is not None and float(odo_now) > float(start_odo)) else 0.0
                    if dist_km >= 0.3 or len(act_trip.get("route") or []) >= 2:
                        if lat_now is not None and lon_now is not None:
                            pt = [round(float(lat_now), 5), round(float(lon_now), 5)]
                            if not act_trip["route"] or act_trip["route"][-1] != pt:
                                act_trip["route"].append(pt)
                        self.db.add_trip({
                            "vehicle_id": v["id"],
                            "vehicle_name": v.get("name", ""),
                            "started_at": act_trip["started_at"],
                            "ended_at": utcnow_iso(),
                            "distance_km": dist_km,
                            "start_odometer_km": start_odo,
                            "end_odometer_km": float(odo_now) if odo_now is not None else None,
                            "start_soc": act_trip.get("start_soc"),
                            "end_soc": float(v.get("soc")) if v.get("soc") is not None else None,
                            "outside_temp_c": act_trip.get("outside_temp_c"),
                            "start_lat": act_trip.get("start_lat"),
                            "start_lon": act_trip.get("start_lon"),
                            "end_lat": float(lat_now) if lat_now is not None else None,
                            "end_lon": float(lon_now) if lon_now is not None else None,
                            "route_json": act_trip.get("route") or [],
                        })
                    self._active_trips.pop(v["id"], None)

                live_vehicles[v["id"]] = {
                    **self.db.mask_row(v),
                    **plan_info,
                    "default_image_url": default_img,
                    "resolved_image_url": resolve_car_image(v.get("model_key", ""), v.get("name", ""), v.get("body_style", "sedan"), v.get("image_url", "")),
                    "supports_commands": bool(getattr(vdrv, "supports_commands", False)),
                    "telemetry": v_tel_now,
                    "active_trip_route": (self._active_trips.get(v["id"]) or {}).get("route") or [],
                    "commute_advice": commute_advice,
                    "cheap_fill": cheap_fill,
                    "cheap_fill_pending": self._cheap_fill_pending(v["id"]),
                }
            except Exception as exc:  # one car's fault must never stop the plan and control of the others
                await self._tick_part_failed(f"vehicle:{v['id']}", v.get("name") or "Bilen", exc)
            else:
                self._tick_part_ok(f"vehicle:{v['id']}")

        for v in vehicles_list:  # evening warning / morning receipt (per car setting, one message per event)
            try:
                lv = live_vehicles.get(v["id"])
                if lv is not None:
                    await self._check_night_notifications({**v, "charging": lv.get("charging", v.get("charging"))}, lv, now)
                    await self._check_cheap_fill_notification(v, lv.get("cheap_fill"), now)
            except Exception as exc:  # a message must never stop the charging control
                _LOGGER.warning("Night notification check failed for %s: %s", v.get("name"), exc)

        # Pre-calculate hierarchical circuit current budgets across active chargers
        circuit_budgets: dict[str, float] = {}
        by_circuit: dict[str, list[dict[str, Any]]] = {}
        for ch in chargers_list:
            cid_grp = ch.get("circuit_id")
            if cid_grp and cid_grp in circuits_by_id and ch.get("enabled", True):
                by_circuit.setdefault(cid_grp, []).append(ch)
        for grp_id, members in by_circuit.items():
            circuit = circuits_by_id[grp_id]
            active_members = [
                m for m in members
                if charger_tel[m["id"]].state in (ChargerState.CHARGING, ChargerState.READY, ChargerState.PAUSED)
            ] or members
            # Multi-car priority: lower priority number (1 = highest) + earliest deadline gets current first
            def _prio_key(m: dict[str, Any]) -> tuple[int, int, str]:
                mv = vehicles_by_id.get(m.get("active_vehicle_id") or "")
                v_prio = int((mv or {}).get("priority") or 1)
                c_prio = int(m.get("priority") or 1)
                dl = str((live_vehicles.get((mv or {}).get("id") or "") or {}).get("deadline") or "9999")
                return (c_prio, v_prio, dl)
            ordered = sorted(active_members, key=_prio_key)
            avail_a = float(circuit.get("max_current_a") or 25.0)
            remaining_a = avail_a
            for idx_m, m in enumerate(ordered):
                rem_others = len(ordered) - idx_m - 1
                min_reserve = rem_others * float(m.get("min_current") or m.get("min_current_a") or 6.0)
                max_m = float(m.get("max_current") or m.get("max_current_a") or 16.0)
                alloc = max(0.0, min(max_m, remaining_a - min_reserve)) if rem_others > 0 else max(0.0, min(max_m, remaining_a))
                circuit_budgets[m["id"]] = round(alloc, 1)
                remaining_a = max(0.0, remaining_a - alloc)

        any_grid_charging = False
        dry_run = str(settings.get("dry_run") or "").lower() in ("1", "true", "yes", "on")
        if self.ocpp is not None:
            self.ocpp.upstream_url = str(settings.get("ocpp_upstream_url") or "").strip()
        phase_switch_enabled = settings.get("phase_switch_enabled", "1") == "1"
        fuse_protection = str(settings.get("fuse_protection_enabled") or "0").lower() in ("1", "true", "yes", "on")
        auto_restart = str(settings.get(AUTO_RESTART_SETTING) or "0").lower() in ("1", "true", "yes", "on")
        phase_switch_delay_s = int(settings.get("phase_switch_delay_s") or 180)
        cloud_buffer_s = int((active_site or {}).get("cloud_buffer_s") or settings.get("solar_cloud_buffer_s") or 180)

        for ch in chargers_list:
            try:
                cid = ch["id"]
                tel = charger_tel[cid]
                drv = self.charger_drivers.get(cid)
                ctrl = self.controllers[cid]
                reg = self.regulators[cid]

                # Match vehicle (RFID tag takes priority, else active_vehicle_id)
                vehicle = None
                if tel.rfid_tag:
                    vehicle = next((v for v in vehicles_list if v.get("rfid_tag") == tel.rfid_tag), None)
                if vehicle is None and ch.get("active_vehicle_id"):
                    vehicle = vehicles_by_id.get(ch["active_vehicle_id"])
                if vehicle is None and vehicles_list:
                    vehicle = vehicles_list[0]

                # The plug-in ends: unplugged, or out and in again faster than the charger is read. The window's start,
                # the user's own start and the one-time choices ("Lad nu", "Manuel", 100 % this time) end with it.
                replug = (self._detect_replug(ch, tel, time_mod.time())
                          and not self._car_says_charging(vehicle, now))  # (a cloud stuck at "2" while the car charges)
                if tel.state == ChargerState.DISCONNECTED:
                    self._plug_in_ended(ch, vehicle, live_vehicles, False)
                elif replug:
                    self._guessed_replug(ch, ctrl, now, time_mod.time())
                if (tel.state in (ChargerState.READY, ChargerState.CHARGING, ChargerState.PAUSED)
                        and not self._plug_of(cid)):
                    self._plug_id[cid] = now.isoformat()  # this plug-in's identity (kept over a restart), in every mode
                    self._set_edge(cid)
                    self._remember_plug_prices(cid, now)

                # Simulate SoC increase when simulator is charging
                if isinstance(drv, SimulatorChargerDriver) and vehicle and tel.state == ChargerState.CHARGING:
                    added_kwh = tel.power_w / 1000.0 * (10.0 / 3600.0) * 0.90
                    new_soc = min(100.0, float(vehicle.get("soc") or 50.0) + added_kwh / max(vehicle["capacity_kwh"], 1.0) * 100.0)
                    vehicle["soc"] = round(new_soc, 2)
                    if new_soc >= 99.0 and vehicle["chemistry"] == "lfp":
                        self.db.save_vehicle({"soc": vehicle["soc"], "last_full_at": utcnow_iso()}, vehicle["id"])
                    else:
                        self.db.save_vehicle({"soc": vehicle["soc"]}, vehicle["id"])

                # Main fuse & hierarchical circuit load balancing (L1/L2/L3)
                main_fuse_a = float(ch.get("main_fuse_a") or 25.0)
                max_ch_a = float(ch.get("max_current") or 16.0)
                min_ch_a = max(6.0, float(ch.get("min_current") or 6.0))
                phases = int(tel.phases or ch.get("phases") or 3)
                # Load balancing (main fuse headroom from the house meter, circuit budgets) only when the user has
                # explicitly turned it on (setting fuse_protection_enabled, default off): otherwise the current
                # follows the plan and nothing else.
                fuse_limit_a = min(max_ch_a, circuit_budgets.get(cid, max_ch_a)) if fuse_protection else max_ch_a
                fuse_throttled = fuse_protection and cid in circuit_budgets and circuit_budgets[cid] < max_ch_a
                if fuse_protection and site_tel.phase_a is not None:
                    charger_per_phase_a = tel.power_w / (230.0 * max(phases, 1)) if tel.state == ChargerState.CHARGING else 0.0
                    house_max_phase_a = max(0.0, max(site_tel.phase_a) - charger_per_phase_a)
                    headroom_a = max(0.0, main_fuse_a - house_max_phase_a - 1.0)  # 1 A safety margin
                    if headroom_a < fuse_limit_a:
                        fuse_limit_a = headroom_a
                        fuse_throttled = True

                # Automatic 1P<->3P phase switching with hysteresis (evcc-style)
                phase_switched = False
                phase_data_ok = (
                    not dry_run
                    and tel.online
                    and tel.state != ChargerState.UNKNOWN
                    and (cid in self._online_since and time_mod.time() - self._online_since[cid] >= FRESH_DATA_HOLD_S)
                )
                if (
                    phase_data_ok
                    and phase_switch_enabled
                    and ch.get("supports_phase_switch")
                    and drv
                    and vehicle
                    and vehicle["charge_mode"] in ("solar", "solar_cheapest")
                    and not live_vehicles[vehicle["id"]].get("charge_now")
                ):
                    min_3p_w = min_ch_a * 3 * 230.0  # e.g. 4140 W
                    min_1p_w = min_ch_a * 1 * 230.0  # e.g. 1380 W
                    want_phases = phases
                    if phases == 3 and min_1p_w <= surplus_res.watts < min_3p_w - 200:
                        want_phases = 1
                    elif phases == 1 and surplus_res.watts >= min_3p_w + 200:
                        want_phases = 3
                    if want_phases != phases:
                        since = self._phase_switch_since.setdefault(cid, now)
                        if (now - since).total_seconds() >= phase_switch_delay_s:
                            if await self._charger_cmd(ch, "set_phases", drv.set_phases, want_phases,
                                                       reason="solar 1P/3P", surplus_w=round(surplus_res.watts)):
                                phases = want_phases
                                phase_switched = True
                                self._phase_switch_since.pop(cid, None)
                    else:
                        self._phase_switch_since.pop(cid, None)

                # Desired charging decision
                desired = False
                bridge = False
                desired_amps = min(max_ch_a, fuse_limit_a)
                car_charging = self._car_says_charging(vehicle, now)
                current_reason = "plan: fuld strøm"
                car_lim_now = None
                eff_target = 100.0
                status_text = "idle"
                reported_status: str | None = None
                if vehicle:
                    v_live = live_vehicles[vehicle["id"]]
                    mode = vehicle["charge_mode"]
                    soc_known = vehicle.get("soc") is not None
                    soc = float(vehicle.get("soc") or 0.0)
                    eff_target = float(v_live["effective_target_soc"])

                    reg.update(surplus_res.watts, now, phases, min_ch_a)
                    # Cloud buffer: keep solar charging alive at min_ch_a during brief cloud dips
                    solar_on = reg.on
                    if tel.state == ChargerState.CHARGING and mode in ("solar", "solar_cheapest"):
                        if not solar_on:
                            dip_since = self._cloud_dip_since.setdefault(cid, now)
                            if (now - dip_since).total_seconds() < cloud_buffer_s:
                                solar_on = True
                        else:
                            self._cloud_dip_since.pop(cid, None)
                    else:
                        self._cloud_dip_since.pop(cid, None)

                    min_soc = float(vehicle.get("min_soc") or 0.0)
                    bonus_soc = float(vehicle.get("bonus_soc") or eff_target)
                    bonus_cap = max(eff_target, min(100.0, bonus_soc))
                    cheap_limit = vehicle.get("cheap_price_limit")
                    # Hysteresis: once a cheap run has started it keeps going until the price is clearly above the limit,
                    # so a price that wobbles around the limit every quarter does not start/stop the car every 15 min.
                    cheap_was_on = self._cheap_active.get(vehicle["id"], False)
                    cheap_margin = 0.0 if not cheap_was_on else max(0.10, 0.10 * abs(float(cheap_limit or 0)))
                    cheap_override = (
                        cheap_limit is not None
                        and price_now is not None
                        and price_now <= float(cheap_limit) + cheap_margin
                        and soc < bonus_cap - 0.5
                        and mode in ("smart", "cheapest", "solar", "solar_cheapest")
                    )
                    self._cheap_active[vehicle["id"]] = bool(cheap_override)
                    # The car stops by itself at its own charge limit. SoC here is usable_battery_level, which can be
                    # 1-3 % below the level the car's limit applies to, so a car that stopped near its limit is full –
                    # not a stop to fight (old integration: car_full).
                    car_lim_now = ((v_live.get("telemetry") or {}).get("charge_limit_soc"))
                    car_full = (
                        car_lim_now is not None
                        and tel.state in (ChargerState.PAUSED, ChargerState.READY)
                        and (soc >= float(car_lim_now) - 3.0 or soc >= 99.5)
                    )
                    manual_hold = self._manual_hold.get(cid)
                    if manual_hold and (tel.state == ChargerState.DISCONNECTED or manual_hold.get("mode") != mode
                                        or (manual_hold.get("plug") and manual_hold.get("plug") != self._plug_of(cid))):
                        self._clear_manual_hold(cid)
                        manual_hold = None

                    if not ch.get("enabled", True) or mode in ("off", "pause", "manual"):
                        desired = False
                        status_text = "paused" if mode in ("off", "pause") else "manual"
                    elif soc >= eff_target - 0.5 and not cheap_override and not (mode in ("solar", "solar_cheapest") and solar_on and soc < bonus_cap - 0.5):
                        desired = False
                        status_text = "target_reached"
                    elif car_full:
                        desired = False
                        status_text = "target_reached"
                        if self._changed(f"carfull:{cid}", True):
                            event("decision", f"{vehicle.get('name')}: bilen har stoppet ved sin egen ladegrænse ({car_lim_now:.0f} %)",
                                  charger_id=cid, vehicle_id=vehicle["id"], soc=soc, car_limit=car_lim_now)
                    elif fuse_limit_a < min_ch_a:
                        desired = False
                        status_text = "fuse_overload_protection"
                    elif manual_hold:
                        desired = True
                        any_grid_charging = True
                        status_text = "user_started"
                    elif soc_known and min_soc > 0 and soc < min_soc - 0.5:
                        desired = True
                        any_grid_charging = True
                        status_text = "emergency_min_soc"
                    elif mode == "now":
                        desired = True
                        any_grid_charging = True
                        status_text = "charging_now"
                    elif cheap_override:
                        desired = True
                        any_grid_charging = True
                        status_text = "cheap_price_override"
                    elif mode == "solar":
                        # Respect NMC top_up_soc before top-up window
                        solar_cap = v_live.get("solar_target_soc", eff_target)
                        desired = solar_on and soc < solar_cap - 0.5
                        desired_amps = min(
                            solar_core.current_for(surplus_res.watts, phases, min_ch_a, max_ch_a),
                            fuse_limit_a,
                        )
                        status_text = "solar_charging" if desired else "waiting_solar"
                    elif mode == "solar_cheapest":
                        if v_live["charge_now"]:
                            desired = True
                            any_grid_charging = True
                            status_text = "scheduled_charging"
                        else:
                            solar_cap = v_live.get("solar_target_soc", eff_target)
                            desired = solar_on and soc < solar_cap - 0.5
                            desired_amps = min(
                                solar_core.current_for(surplus_res.watts, phases, min_ch_a, max_ch_a),
                                fuse_limit_a,
                            )
                            status_text = "solar_charging" if desired else "waiting_cheap_or_solar"
                    else:
                        desired = bool(v_live["charge_now"])
                        if desired:
                            any_grid_charging = True
                        status_text = "scheduled_charging" if desired else "waiting_cheap"

                    if status_text == "scheduled_charging" and desired:
                        # The plan decides the current, and only the plan: full current, unless the block that is running
                        # now was planned as a reduced block (to use the cheapest hours); then that block's amps.
                        plan_amps, current_reason = self._plan_block_amps(v_live.get("blocks") or [], now, min_ch_a, max_ch_a)
                        desired_amps = min(plan_amps, fuse_limit_a)
                    elif mode in ("solar", "solar_cheapest") and status_text == "solar_charging":
                        current_reason = "solcelle-tilstand: strøm efter overskud"
                    if fuse_limit_a < max_ch_a and desired_amps >= fuse_limit_a - 0.05 and status_text != "solar_charging":
                        current_reason = f"hovedsikring: kun {fuse_limit_a:.0f} A ledig"

                    if not car_full:
                        self._evl_last.pop(f"carfull:{cid}", None)
                    # "Lad nu" and a target for this time only end when the target is reached (back to the car's default).
                    # Reached means the SoC is at the target (-1), or the car itself has finished at a limit that is at the
                    # target: not just "near its own limit" (car_full is SoC >= limit - 3: a one-time 100 % ended at 97 %).
                    if (status_text == "target_reached" and (mode == "now" or vehicle.get("session_target_soc") is not None)
                            and (soc >= eff_target - 1.0 or self._car_finished(vehicle, v_live, tel, cid, eff_target, now))):
                        self._end_one_time(vehicle, live_vehicles, "target")
                    # Fail-safe towards charging (CLAUDE.md, "Ladesikkerhed" 11): one start at the last moment the target can
                    # still be reached, when the car is plugged in, below target and not charging.
                    if self._deadline_guard(ch, vehicle, v_live, tel, mode, status_text, car_full, max_ch_a, phases, now,
                                            time_mod.time(), dry_run,
                                            wanted_since=ctrl.desired_since if ctrl.last_desired else None,
                                            car_charging=car_charging):
                        desired = True
                        any_grid_charging = True
                        status_text = "deadline_guard"
                        desired_amps = min(max_ch_a, fuse_limit_a)
                        current_reason = "fuld strøm (bilen skal nå målet før afgang)"
                    if (not desired and status_text in ("waiting_cheap", "waiting_cheap_or_solar")
                            and self._bridges_to_next_window(cid, v_live, now)):
                        # The started window ran out and the plan placed the rest a few minutes later (the car charged a
                        # little slower than planned): that is the SAME window (CLAUDE.md, "Ladesikkerhed" 5), so no stop
                        # and new start over the short gap – the car just keeps charging.
                        desired = True
                        bridge = True
                        any_grid_charging = True
                        status_text = "scheduled_charging"
                        desired_amps = min(max_ch_a, fuse_limit_a)
                    # Reported status only: the control decisions above and below keep using status_text.
                    reported_status = status_text
                    if (status_text in CHARGING_STATUSES and tel.state == ChargerState.DISCONNECTED
                            and not vehicle.get("plugged") and not car_charging):
                        reported_status = "not_plugged"
                    v_live["charge_status"] = reported_status

                # The car's own charge limit follows the plan's target, up and down (one command per value and plug-in).
                if vehicle and not dry_run and tel.state in (ChargerState.READY, ChargerState.CHARGING, ChargerState.PAUSED):
                    await self._follow_car_limit(ch, vehicle, live_vehicles.get(vehicle["id"]) or {}, now, tel)

                # Persist watchdog state when charging is desired, clear when stopped intentionally
                wd_key = f"watchdog_charge:{cid}"
                if desired and not dry_run and vehicle and vehicle.get("charge_mode") != "manual" and ch.get("enabled", True):
                    prev_wd = self._watchdog_pending.get(cid)
                    if not prev_wd or not prev_wd.get("desired") or prev_wd.get("vehicle_id") != vehicle["id"] or prev_wd.get("status") != status_text:
                        wd_rec = {
                            "desired": True,
                            "vehicle_id": vehicle["id"],
                            "status": status_text,
                            "amps": round(max(min_ch_a, desired_amps)),
                            "ts": now.isoformat(),
                        }
                        self._watchdog_pending[cid] = wd_rec
                        self._safe_archive(wd_key, wd_rec)
                elif not desired and cid in self._watchdog_pending:
                    self._watchdog_pending.pop(cid, None)
                    self._watchdog_verified.discard(cid)
                    self._safe_archive(wd_key, None)

                self._log_decision(
                    ch, vehicle, desired, status_text, desired_amps,
                    mode=(vehicle or {}).get("charge_mode"), soc=(vehicle or {}).get("soc"),
                    effective_target_soc=(live_vehicles.get((vehicle or {}).get("id") or "") or {}).get("effective_target_soc"),
                    charge_now=(live_vehicles.get((vehicle or {}).get("id") or "") or {}).get("charge_now"),
                    charger_state=tel.state.value, charger_online=tel.online, power_w=round(tel.power_w),
                    current_a=round(float(tel.current_a or 0), 1), fuse_limit_a=round(fuse_limit_a, 1), price_now=price_now,
                )
                # Apply charger commands (or log shadow action in Dry-Run mode)
                ev_ctrl = ctrl.observe(tel.state, now)
                if ev_ctrl is not None and ev_ctrl.value == "manual_start" and vehicle and vehicle.get("charge_mode") not in ("off", "pause", "manual"):
                    # The user started charging from the car or the charger's app: follow the user until the cable is
                    # unplugged or the mode is changed, instead of stopping it again (old integration: Charge now).
                    self._manual_hold[cid] = {"mode": vehicle.get("charge_mode"), "since": now.isoformat(),
                                              "plug": self._plug_of(cid)}
                    self._safe_archive(f"manual_hold:{cid}", self._manual_hold[cid])
                    event("decision", f"{ch.get('name')}: opladning startet af brugeren – EV Ledger lader den fortsætte",
                          charger_id=cid, vehicle_id=vehicle.get("id"))
                if ev_ctrl is not None:
                    event("charger_state", f"{ch.get('name')}: {ev_ctrl.value}", charger_id=cid, controller_event=ev_ctrl.value,
                          state=tel.state.value, last_command=str(ctrl.last_command), blocked=ctrl.blocked,
                          external_stops=ctrl.external_stops)
                now_ts = time_mod.time()
                # Fresh data only: after the charger was offline/unknown, wait FRESH_DATA_HOLD_S before acting on it
                # (9 Dec 2026 04:39: the charger came back from 2.5 h offline and its first states were reconnect noise).
                if not tel.online or tel.state == ChargerState.UNKNOWN:
                    self._online_since.pop(cid, None)
                    self._unknown_since.setdefault(cid, now_ts)
                else:
                    self._online_since.setdefault(cid, now_ts)
                    gone = self._unknown_since.pop(cid, None)
                    if gone is not None and now_ts - gone >= DEADLINE_IDLE_S:
                        # A real outage (not a 429 or a single failed read): what the car did meanwhile is not known, so the
                        # 15-min timers start over. A short "unknown" keeps them running (they must not restart forever).
                        self._idle_since.pop(cid, None)
                        self._not_charging_since.pop(cid, None)
                data_fresh = (cid in self._online_since and now_ts - self._online_since[cid] >= FRESH_DATA_HOLD_S) or (
                    now_ts < self._startup_grace_until + FRESH_DATA_HOLD_S and tel.online and tel.state != ChargerState.UNKNOWN
                )
                stale_why = self._stale_reason(ch, tel, car_charging, now_ts)
                if stale_why:
                    data_fresh = False
                    self._stale_since.setdefault(cid, now_ts)
                    if self._changed(f"stale:{cid}", stale_why[0]):
                        event("watchdog", f"{ch.get('name')}: {stale_why[1]} – ingen kommandoer", level=logging.WARNING,
                              charger_id=cid, why=stale_why[0], state=tel.state.value, power_w=round(tel.power_w))
                else:
                    if self._stale_since.pop(cid, None) is not None:
                        self._evl_last.pop(f"stale:{cid}", None)
                        if (self.charger_faults.get(cid) or {}).get("kind") == "stale":
                            self.charger_faults.pop(cid, None)
                        event("watchdog", f"{ch.get('name')}: friske data igen", charger_id=cid)
                self.governor.note_health(f"charger:{cid}", tel.online and tel.state != ChargerState.UNKNOWN, data_fresh)
                shadow_action: str | None = None
                ctrl_before: tuple[Any, Any, Any] | None = None  # the controller before decide() (a stop not sent)
                if ch.get("enabled", True) and drv and (not vehicle or vehicle["charge_mode"] != "manual"):
                    if not data_fresh:
                        action = Action.NONE
                        if self._changed(f"hold:{cid}", (tel.online, tel.state.value)):
                            event("watchdog", f"{ch.get('name')}: venter på friske data – ingen kommandoer",
                                  charger_id=cid, online=tel.online, state=tel.state.value, desired=desired,
                                  error=getattr(drv, "last_error", ""))
                    else:
                        if cid in self._deadline_kick:
                            # The guard's one start goes out now: the controller's own waits after an earlier start that did
                            # not take must not hold it back (the governor still checks it).
                            self._deadline_kick.discard(cid)
                            ctrl.reset()
                            ctrl.last_desired = None
                            ctrl.last_command_at = None
                        ctrl_before = (ctrl.last_command, ctrl.last_command_at, ctrl.start_seq_at)
                        action = ctrl.decide(desired, now)
                    if action in (Action.START, Action.STOP) and not self._command_budget_ok(cid, now_ts):
                        if self._changed(f"budget:{cid}", int(now_ts // TOGGLE_WINDOW_S)):
                            event("fault", f"{ch.get('name')}: for mange start/stop på kort tid – styringen holder pause",
                                  level=logging.WARNING, charger_id=cid, action=action.value, window_s=TOGGLE_WINDOW_S,
                                  max_commands=TOGGLE_MAX_COMMANDS)
                            await self._notify_fault(ch, vehicle, "toggle", now_ts)
                        action = Action.NONE
                    if action in (Action.START, Action.STOP) and self._restarting(cid, now_ts):
                        if self._changed(f"restarting:{cid}", self._restart_state(cid).get("at")):
                            event("decision", f"{ch.get('name')}: laderen genstarter – ingen kommandoer imens",
                                  charger_id=cid, action=action.value)
                        action = Action.NONE
                    # Start/stop ONLY at the edges of a plan window: one start when a window begins, one stop when it ends.
                    # Never again inside the same window – not when power drops to 0, not after an error, not when a start
                    # "did not take" (the fault guard tells the user instead). See CLAUDE.md, "Ladesikkerhed".
                    win_tok = self._window_token(cid, vehicle, status_text, now, live_vehicles,
                                                 connected=tel.state in (ChargerState.READY, ChargerState.CHARGING, ChargerState.PAUSED))
                    edge = self._edge_state(cid)
                    if action == Action.START and edge.get("start") == win_tok:
                        if self._changed(f"edge-start:{cid}", win_tok):
                            event("decision", f"{ch.get('name')}: start er allerede sendt i dette ladevindue – sender ikke igen",
                                  charger_id=cid, window=win_tok, state=tel.state.value)
                        action = Action.NONE
                    # ONE stop per started window (or per plug-in before any start) for the plan, whatever the reason the
                    # plan gives (window over, target reached, waiting); the user's own pause/manual and the fuse guard
                    # get their own stop.
                    stop_kind = status_text if status_text in ("paused", "manual", "fuse_overload_protection") else "plan"
                    stop_tok = f"{edge.get('start') or '-'}|{stop_kind}"
                    if action == Action.STOP and edge.get("stopped") == stop_tok:
                        action = Action.NONE
                    if (action == Action.STOP and vehicle and status_text == "target_reached"
                            and car_lim_now is not None and float(car_lim_now) <= float(eff_target) + 1.0):
                        if self._changed(f"edge-carstop:{cid}", stop_tok):
                            event("decision", f"{ch.get('name')}: målet er nået – bilen stopper selv ved sin ladegrænse ({float(car_lim_now):.0f} %)",
                                  charger_id=cid, car_limit=car_lim_now, target=eff_target)
                        action = Action.NONE
                    if action == Action.START and bridge:
                        action = Action.NONE  # (bridging a gap keeps a charge going; it never starts one)
                    if action == Action.START and car_charging:
                        # The car itself says it is charging (fresh data): no start/authorise on top, whatever the
                        # charger's cloud shows (9 Dec 2026: Zaptec stuck at ready/0 W for hours while the car drew 11 kW).
                        if self._changed(f"car-charging-start:{cid}", win_tok):
                            event("decision", f"{ch.get('name')}: bilen melder selv, at den lader – sender ingen start",
                                  charger_id=cid, window=win_tok, state=tel.state.value)
                        action = Action.NONE
                    if action == Action.START:
                        blk_end = None
                        if vehicle and win_tok.startswith("blk:"):
                            for blk in (live_vehicles.get(vehicle["id"]) or {}).get("blocks") or []:
                                if f"blk:{blk.get('start')}" == win_tok:
                                    blk_end = blk.get("end")
                        a_cmd = round(max(min_ch_a, desired_amps))
                        if dry_run:
                            # (Dry-Run never uses up the window's start: the real start must still go when it is turned off)
                            shadow_action = f"🧪 Dry-Run: Ville starte ladning ved {a_cmd} A"
                        else:
                            self._note_command(cid, now_ts)
                            if await self._charger_cmd(ch, "set_current", drv.set_current, a_cmd,
                                                       reason=f"start ({status_text}) – {current_reason}"):
                                self._remember_current(cid, float(a_cmd), now_ts, max_ch_a)
                                self._cur_track[cid] = (float(a_cmd), now_ts)  # the window's one setting: a fresh attempt
                            # The plan's window-edge start and the deadline guard's start are PRIORITY: the governor's
                            # failure backoff never holds them back (backend/core/governor.py, FAILURE_BACKOFF_S).
                            ok_start = await self._charger_cmd(ch, "start", drv.start, reason=status_text, priority=True,
                                                               state=tel.state.value, attempt=ctrl.start_attempts)
                            sent = cid not in self._last_refused
                            if sent:
                                self._last_start_cmd[cid] = now_ts
                                self._poll_car_soon((vehicle or {}).get("id"))
                            if ok_start:
                                # The window's start is used up only now that the charger has taken the command.
                                self._start_probe[cid] = (now_ts, str(tel.raw_mode or ""))
                                self._set_edge(cid, start=win_tok, stopped=None, start_end=blk_end,
                                               cur_blk=win_tok if blk_end else None, failed=None,
                                               drv_last_cmd=self._drv_last_cmd(drv))
                            elif sent:
                                await self._edge_failed(ch, vehicle, "start", win_tok, status_text, now_ts,
                                                        start=win_tok, stopped=None, start_end=blk_end,
                                                        cur_blk=win_tok if blk_end else None)
                            if status_text == "deadline_guard" and sent:
                                await self._deadline_started(ch, vehicle, ok_start, now_ts)
                    elif action == Action.STOP:
                        # Survive server restarts cleanly: never send STOP during the first 25s startup grace
                        # unless explicitly paused/off, target reached, or fuse overload protection triggered.
                        if now_ts < self._startup_grace_until and status_text not in ("paused", "manual", "target_reached", "fuse_overload_protection"):
                            event("decision", f"{ch.get('name')}: opstartsfrist – stopper ikke ({status_text})", charger_id=cid)
                            if ctrl_before is not None:
                                # Not sent, so not "our stop": otherwise the real stop after the grace waits ~2 min more.
                                ctrl.last_command, ctrl.last_command_at, ctrl.start_seq_at = ctrl_before
                        elif dry_run:
                            shadow_action = "🧪 Dry-Run: Ville stoppe ladning"
                        else:
                            self._note_command(cid, now_ts)
                            ok_stop = await self._charger_cmd(ch, "stop", drv.stop, reason=status_text, state=tel.state.value)
                            if cid not in self._last_refused:
                                self._last_stop_cmd[cid] = now_ts
                                self._poll_car_soon((vehicle or {}).get("id"))
                                if ok_stop:
                                    edge_upd: dict[str, Any] = {
                                        "stopped": stop_tok,
                                        "failed": None,
                                        "drv_last_cmd": self._drv_last_cmd(drv),
                                    }
                                    cur_start = str(edge.get("start") or "")
                                    if cur_start and not cur_start.startswith(("blk:", "deadline:")):
                                        edge_upd["start"] = None
                                    self._set_edge(cid, **edge_upd)
                                else:
                                    await self._edge_failed(ch, vehicle, "stop", stop_tok, status_text, now_ts,
                                                            stopped=stop_tok)
                    elif data_fresh and action == Action.NONE:
                        # The charger current follows the plan and nothing else (never what the car happens to draw):
                        # full current, or a planned reduced block's amps for exactly that block. Also after a restart or
                        # a lost connection: set it once to what the plan says now, and only if the charger differs.
                        target_a = round(max(min_ch_a, desired_amps)) if desired else round(max_ch_a)
                        reason = current_reason if desired else "plan: fuld strøm (ingen nedsat periode nu)"
                        shadow = await self._apply_plan_current(ch, drv, tel, target_a, reason, now_ts, dry_run)
                        shadow_action = shadow or shadow_action

                    # Restart as a fix for charger-side faults (at most once per plug-in; setting, default off) and the one
                    # start after any charger restart. CLAUDE.md, "Ladesikkerhed" 12.
                    await self._charger_restart_guard(
                        ch, drv, ctrl, vehicle, live_vehicles.get((vehicle or {}).get("id") or "") or {}, tel, desired,
                        round(max(min_ch_a, desired_amps)) if desired else round(max_ch_a), now, now_ts, data_fresh, dry_run,
                        action == Action.START, auto_restart)
                    # Fault guard: the plan wants charging, the charger is online and connected, but the car takes no current.
                    # No more commands are sent for it (the controller's slow retry is the only one); the user is told at once.
                    await self._check_charge_fault(ch, vehicle, tel, desired, now_ts, data_fresh, car_charging)
                    if vehicle:
                        await self._deadline_follow_up(ch, vehicle, tel, now_ts, car_charging)

                # Learn the car's real charging power for the plan (only measurements at the charger's full current)
                try:
                    self._learn_charge_rate(cid, vehicle, tel, status_text, max_ch_a, fuse_throttled, time_mod.time())
                except Exception:
                    _LOGGER.exception("Learning the charging power failed for %s", cid)

                # Track active charging session in SQLite ledger
                try:
                    self._track_session(ch, tel, vehicle, price_now, co2_now, sun_to_car_w, settings.get("currency", "DKK"))
                except Exception as exc:  # the ledger must never stop the charging control
                    _LOGGER.exception("Session tracking failed for %s", cid)
                    event("error", f"{ch.get('name')}: kunne ikke gemme ladesessionen ({exc.__class__.__name__})",
                          level=logging.ERROR, charger_id=cid, error=str(exc)[:300])

                # Physical charging efficiency, loss, remaining kWh & live ETA
                eff_power_w = tel.power_w if tel.power_w > 300 else (max_ch_a * phases * 230.0)
                eff = self._estimate_efficiency(eff_power_w)
                loss_w = round(tel.power_w * (1.0 - eff), 0) if tel.state == ChargerState.CHARGING and tel.power_w > 50 else 0.0
                rem_batt_kwh = 0.0
                rem_grid_kwh = 0.0
                eta_min: int | None = None
                est_finish: str | None = None
                if vehicle:
                    v_live = live_vehicles[vehicle["id"]]
                    cur_soc = float(vehicle.get("soc") or 0.0)
                    eff_tgt = float(v_live.get("effective_target_soc") or 80.0)
                    cap_kwh = float(vehicle.get("capacity_kwh") or 60.0)
                    rem_batt_kwh = max(0.0, (eff_tgt - cur_soc) / 100.0 * cap_kwh)
                    rem_grid_kwh = rem_batt_kwh / max(eff, 0.70)
                    # BMS tapering model: realistic power ramp-down above 85% SoC (especially LFP/cold)
                    out_temp = (v_live.get("telemetry") or {}).get("outside_temp_c")
                    cold_extra = 1.25 if (out_temp is not None and float(out_temp) < 3.0) else 1.0
                    taper_min = 0
                    if eff_tgt > 85.0 and rem_batt_kwh > 0.2:
                        band_85_95 = max(0.0, min(eff_tgt, 95.0) - max(cur_soc, 85.0))
                        band_95_100 = max(0.0, min(eff_tgt, 100.0) - max(cur_soc, 95.0))
                        taper_min = int(round((band_85_95 * 0.7 + band_95_100 * 2.8) * cold_extra))
                    v_live["taper_extra_min"] = taper_min
                    if tel.state == ChargerState.CHARGING and tel.power_w > 300 and rem_grid_kwh > 0.05:
                        eta_min = int(round((rem_grid_kwh / (tel.power_w / 1000.0)) * 60.0)) + taper_min
                        est_finish = (now_local + timedelta(minutes=eta_min)).isoformat()
                    elif v_live.get("blocks"):
                        try:
                            dt_end = datetime.fromisoformat(v_live["blocks"][-1]["end"]) + timedelta(minutes=taper_min)
                            est_finish = dt_end.isoformat()
                            eta_min = max(0, int((dt_end.astimezone(UTC) - now).total_seconds() // 60))
                        except ValueError:
                            est_finish = v_live["blocks"][-1]["end"]
                            eta_min = None

                # Human-readable Danish live explanation of what is happening right now
                explain = self._explain_status(status_text, tel, vehicle, live_vehicles.get(vehicle["id"]) if vehicle else None, sun_to_car_w, phases, fuse_throttled, fuse_limit_a, self._battery_locked)
                if dry_run:
                    explain = f"🧪 PRØVEKØRSEL (Dry-Run): {shadow_action or explain}"

                live_chargers[cid] = {
                    "fault": self.charger_faults.get(cid),
                    **self.db.mask_row(ch),
                    "state": tel.state.value,
                    "power_w": round(tel.power_w, 1),
                    "energy_kwh": round(tel.energy_kwh, 3),
                    "current_a": round(tel.current_a, 1),
                    "active_phases": phases,
                    "phase_switched": phase_switched,
                    "online": tel.online,
                    "rfid_tag": tel.rfid_tag,
                    "desired": desired,
                    "status": reported_status or status_text,
                    "status_explain": explain,
                    "shadow_action": shadow_action,
                    "dry_run": dry_run,
                    "fuse_limit_a": round(fuse_limit_a, 1),
                    "fuse_throttled": fuse_throttled,
                    "active_vehicle_name": vehicle["name"] if vehicle else None,
                    "efficiency_pct": round(eff * 100.0, 1),
                    "charging_loss_w": loss_w,
                    "remaining_battery_kwh": round(rem_batt_kwh, 2),
                    "remaining_grid_kwh": round(rem_grid_kwh, 2),
                    "eta_minutes": eta_min,
                    "estimated_finish_at": est_finish,
                    "solar_power_w": round(sun_to_car_w, 1) if tel.state == ChargerState.CHARGING else 0.0,
                    "grid_power_w": round(max(0.0, tel.power_w - sun_to_car_w), 1) if tel.state == ChargerState.CHARGING else 0.0,
                }
            except Exception as exc:  # one charger's fault must never stop the control of the others
                await self._tick_part_failed(f"charger:{cid}", ch.get("name") or "Laderen", exc)
            else:
                self._tick_part_ok(f"charger:{cid}")

        # Home battery grid-charge lock (prevent discharging home battery into EV during cheap grid charging)
        want_batt_lock = bool(
            any_grid_charging
            and active_site
            and active_site.get("battery_grid_lock", True)
            and settings.get("battery_grid_lock", "1") == "1"
        )
        if not dry_run and active_site and active_site["id"] in self.solar_drivers and want_batt_lock != self._battery_locked:
            try:
                await self.solar_drivers[active_site["id"]].set_battery_grid_lock(want_batt_lock)
                self._battery_locked = want_batt_lock
            except Exception as exc:
                _LOGGER.warning("Battery grid lock command failed: %s", exc)

        active_drv_name = (active_site or {}).get("driver", "")
        has_solar = bool(
            (
                active_site
                and active_drv_name not in ("shelly_3em", "homewizard_p1")
                and not (active_drv_name == "ha_bridge" and not ((active_site.get("config") or {}).get("pv_entity")))
            )
            or (site_tel.pv_w and site_tel.pv_w > 5.0)
        )
        has_battery = bool(site_tel.battery_soc is not None or (site_tel.battery_w is not None and abs(site_tel.battery_w) > 1.0))

        for vid, lv in live_vehicles.items():  # "Bilen er færdig": the report of the last charge (display only)
            try:
                lv["charge_report"] = self._charge_report(vid, lv, live_chargers, now, settings.get("currency", "DKK"))
            except Exception as exc:  # a report must never stop the charging control
                _LOGGER.warning("Charge report failed for %s: %s", lv.get("name"), exc)
                lv["charge_report"] = None

        self.live_state = {
            "updated_at": now.isoformat(),
            "price_now": price_now,
            "co2_now": co2_now,
            "price_source": self.prices.last_source,
            "currency": settings.get("currency", "DKK"),
            "site": {
                "grid_w": site_tel.grid_w,
                "pv_w": site_tel.pv_w,
                "house_w": site_tel.house_w,
                "battery_w": site_tel.battery_w,
                "battery_soc": site_tel.battery_soc,
                "battery_grid_locked": self._battery_locked,
                "has_solar": has_solar,
                "has_battery": has_battery,
                "phase_a": list(site_tel.phase_a) if site_tel.phase_a else None,
                "surplus_w": round(surplus_res.watts, 1),
                "surplus_reason": surplus_res.reason,
                "sun_to_car_w": round(sun_to_car_w, 1),
                "charger_total_w": round(total_charger_w, 1),
                "online": site_tel.online,
            },
            "chargers": live_chargers,
            "vehicles": live_vehicles,
            "circuits": list(circuits_by_id.values()),
            "ocpp_connected": self.ocpp.list_connected(),
            "ha": ha_info,
            "dry_run": dry_run,
            "ocpp_upstream_url": str(settings.get("ocpp_upstream_url") or "").strip(),
            "refund_enabled": str(settings.get("refund_enabled") or "0").lower() in ("1", "true", "yes"),
            "refund_rate_kr": (
                float(settings["refund_rate_kr"])
                if settings.get("refund_rate_kr") is not None
                else 0.89
            )
            if str(settings.get("refund_enabled") or "0").lower() in ("1", "true", "yes")
            else 0.0,
            "stats": self.db.session_stats(),
        }
        await self._broadcast_ws()
        return self.live_state

    @staticmethod
    def _estimate_efficiency(power_w: float) -> float:
        """Realistic EV AC charging efficiency accounting for ~280 W awake overhead + 6% OBC conversion loss."""
        p = max(1200.0, float(power_w or 11000.0))
        net = max(0.0, (p - 280.0) * 0.94)
        return max(0.72, min(0.93, net / p))

    @staticmethod
    def _explain_status(
        status: str,
        tel: ChargerTelemetry,
        vehicle: dict[str, Any] | None,
        v_live: dict[str, Any] | None,
        sun_to_car_w: float,
        phases: int,
        fuse_throttled: bool,
        fuse_limit_a: float,
        battery_locked: bool,
    ) -> str:
        if not vehicle or not v_live:
            return "Ingen bil tilknyttet ladeboksen endnu."
        if tel.state == ChargerState.DISCONNECTED:
            nxt_s0, nxt_e0 = v_live.get("next_start"), v_live.get("next_end")
            if (not vehicle.get("plugged") and isinstance(nxt_s0, str) and len(nxt_s0) >= 16
                    and isinstance(nxt_e0, str) and len(nxt_e0) >= 16):
                return (f"Ikke sat til. Sæt den til – så lader den kl. {nxt_s0[11:16].replace(':', '.')}"
                        f"–{nxt_e0[11:16].replace(':', '.')} (billigst).")
            return "Ladekabel er ikke tilsluttet bilen."
        target = round(float(v_live.get("effective_target_soc") or 80))
        ready = vehicle.get("ready_by", "07:00")
        with contextlib.suppress(TypeError, ValueError):  # the time the plan uses (the day's own, the week plan's, a trip's)
            ready = datetime.fromisoformat(str(v_live.get("deadline"))).astimezone(LOCAL_TZ).strftime("%H:%M")
        kw = tel.power_w / 1000.0
        sun_kw = sun_to_car_w / 1000.0
        nxt_s = v_live.get("next_start")
        nxt_hhmm = nxt_s[11:16] if isinstance(nxt_s, str) and len(nxt_s) >= 16 else None
        extra = []
        if fuse_throttled:
            extra.append(f"droslet til {fuse_limit_a:.0f} A af hovedsikring")
        if battery_locked:
            extra.append("husbatteri net-låst")
        if v_live.get("lfp_calibration_due"):
            extra.append("LFP 100 %-kalibrering aktiv")
        tail = f" ({', '.join(extra)})." if extra else "."

        if status == "target_reached":
            return f"Målet på {target} % er nået — ladning er færdig{tail}"
        if status == "paused":
            return "Ladning er sat på pause (Tilstand: Fra)."
        if status == "manual":
            return "Manuel tilstand — EV Ledger styrer ikke ladeboksen."
        if status == "fuse_overload_protection":
            return f"Midlertidigt sat på pause for at beskytte hovedsikringen (kun {fuse_limit_a:.1f} A ledig)."
        if status == "emergency_min_soc":
            min_s = round(float(vehicle.get("min_soc") or 20))
            return f"🚨 Nødopladning op til minimumsgrænsen ({min_s} %) med fuld styrke uanset elpris{tail}"
        if status == "cheap_price_override":
            lim = vehicle.get("cheap_price_limit")
            return f"💸 Ultra-billig strøm (under {float(lim):.2f} kr/kWh) — lader straks op til {target} %{tail}"
        if status == "solar_charging":
            return f"Lader på soloverskud med {kw:.1f} kW ({tel.current_a:.0f} A · {phases}P) — heraf {sun_kw:.1f} kW direkte fra solen{tail}"
        if status == "deadline_guard":
            return f"Bilen ladede ikke, og afgangstiden nærmer sig – EV Ledger har sendt én start for at nå {target} % kl. {ready}{tail}"
        if status in ("scheduled_charging", "charging_now"):
            grid_kw = max(0.0, kw - sun_kw)
            src = f"{sun_kw:.1f} kW sol + {grid_kw:.1f} kW elnet" if sun_kw >= 0.2 else f"{kw:.1f} kW fra elnettet"
            why = "straks-ladning" if status == "charging_now" else f"billigste tidsrum mod {target} % kl. {ready}"
            return f"Lader nu ({why}): {src} ({tel.current_a:.0f} A · {phases}P){tail}"
        if status == "waiting_solar":
            return f"Venter på nok soloverskud (kræver min. {1.4 if phases == 1 else 4.1:.1f} kW ved {phases}P){tail}"
        if status in ("waiting_cheap", "waiting_cheap_or_solar"):
            if v_live.get("deferred_reason"):
                return f"{v_live['deferred_reason']} — lader automatisk når det billigste vindue rammer{tail}"
            if nxt_hhmm:
                cost = v_live.get("planned_cost")
                cost_txt = f" (est. {cost:.1f} kr)" if cost is not None else ""
                return f"Venter på billigere strøm: næste planlagte ladeblok starter kl. {nxt_hhmm} for at nå {target} % kl. {ready}{cost_txt}{tail}"
            return f"Venter på billige timer eller soloverskud mod {target} % kl. {ready}{tail}"
        return f"Klar til ladning ({target} % kl. {ready}){tail}"

    @staticmethod
    def _ordinary_deadlines(v: dict[str, Any], now_local: datetime, until: datetime) -> list[tuple[datetime, float]]:
        """The car's ordinary departures (week plan, else the daily ready-by time) before `until`, each with its target
        ("mål denne gang" included). Used so a one-time trip does not hide the days before it."""
        out: list[tuple[datetime, float]] = []
        target = float(v.get("target_soc") or 80.0)
        if v.get("session_target_soc") is not None:
            try:
                target = max(float(v.get("min_soc") or 20.0), min(100.0, float(v["session_target_soc"])))
            except (TypeError, ValueError):
                pass
        wp = v.get("week_plan") if v.get("week_plan_enabled") and isinstance(v.get("week_plan"), dict) else None
        for offset in range(0, 15):
            day = (now_local + timedelta(days=offset)).date()
            if wp is not None:
                cfg = wp.get(str(day.weekday()))
                if not isinstance(cfg, dict) or not cfg.get("enabled"):
                    continue
                try:
                    cand = datetime.combine(day, plan_core.parse_clock(cfg.get("ready_by", "07:00")), tzinfo=LOCAL_TZ)
                    day_target = float(cfg.get("target_soc", target))
                except (TypeError, ValueError):
                    continue
            else:
                cand = datetime.combine(day, plan_core.day_clock(v, day.weekday()), tzinfo=LOCAL_TZ)
                day_target = target
            if cand >= until:
                break
            if cand > now_local + timedelta(minutes=5):
                out.append((cand, day_target))
        return out

    def _plan_vehicle(self, v: dict[str, Any], now_local: datetime, commute_advice: dict[str, Any] | None = None) -> dict[str, Any]:
        # Parse deadline & target: 1) One-time trip, 2) Week-optimization strategy, 3) Week plan, 4) Daily ready_by
        eff_target = float(v["target_soc"])
        active_schedule_label: str | None = None
        deferred_reason: str | None = None
        deadline: datetime | None = None
        one_time_active = False
        DAYS_DA = ["Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag"]

        # 1) One-time trip override (highest priority, auto-clears once passed)
        ot_raw = str(v.get("one_time_deadline") or "").strip()
        if ot_raw:
            try:
                ot_dt = datetime.fromisoformat(ot_raw)
                if ot_dt.tzinfo is None:
                    ot_dt = ot_dt.replace(tzinfo=LOCAL_TZ)
                else:
                    ot_dt = ot_dt.astimezone(LOCAL_TZ)
                if ot_dt > now_local + timedelta(minutes=2):
                    deadline = ot_dt
                    eff_target = float(v.get("one_time_target_soc") or 100.0)
                    one_time_active = True
                    active_schedule_label = f"🚀 Engangstur: {DAYS_DA[ot_dt.weekday()]} {ot_dt.strftime('%d/%m kl. %H:%M')} ({round(eff_target)} %)"
                else:
                    # Expired one-time trip -> auto-clear in DB
                    self.db.save_vehicle({"one_time_deadline": "", "one_time_target_soc": None}, v["id"])
                    v["one_time_deadline"] = ""
                    v["one_time_target_soc"] = None
            except Exception:
                pass

        # 2) Automatic week-optimization strategy ("week_safe" / "week_cheapest") using commute_advice
        strategy = str(v.get("plan_strategy") or "daily")
        if deadline is None and strategy in ("week_safe", "week_cheapest") and isinstance(commute_advice, dict) and commute_advice.get("enabled"):
            if commute_advice.get("action") != "charge_today":
                opt = commute_advice.get("safe_option") if strategy == "week_safe" else commute_advice.get("cheapest_option")
                if not opt:
                    opt = commute_advice.get("cheapest_option") or commute_advice.get("safe_option")
                if isinstance(opt, dict) and opt.get("date"):
                    today_iso = now_local.date().isoformat()
                    if opt["date"] > today_iso:
                        try:
                            d_obj = datetime.fromisoformat(opt["date"]).date()
                            ready_clock = plan_core.day_clock(v, d_obj.weekday())
                            hh, mm = ready_clock.hour, ready_clock.minute
                            # Target ready_by the morning AFTER the chosen cheap night (or same date morning if cheap window is overnight)
                            cand_dt = datetime(d_obj.year, d_obj.month, d_obj.day, hh, mm, tzinfo=LOCAL_TZ)
                            if cand_dt <= now_local + timedelta(hours=6):
                                # That day's departure is the next one anyway: nothing to wait for, plan as normal
                                # (moving it a day later skipped that morning's departure).
                                raise ValueError("strategy day is the next departure")
                            deadline = cand_dt
                            icon = "🛡️" if strategy == "week_safe" else "⭐"
                            sav = opt.get("savings_kr")
                            sav_txt = f" · sparer ~{round(sav)} kr" if sav and sav > 0 else ""
                            deferred_reason = f"{icon} Venter til {opt.get('label', opt['date'])} ({opt.get('best_price', '?')} kr/kWh{sav_txt})"
                            active_schedule_label = deferred_reason
                        except Exception:
                            pass

        # 3) Weekly per-day plan
        if deadline is None and v.get("week_plan_enabled") and isinstance(v.get("week_plan"), dict):
            wp = v["week_plan"]
            for offset in range(0, 8):
                cand_date = (now_local + timedelta(days=offset)).date()
                wd = str(cand_date.weekday())
                day_cfg = wp.get(wd)
                if not isinstance(day_cfg, dict) or not day_cfg.get("enabled"):
                    continue
                try:
                    day_clock = plan_core.parse_clock(day_cfg.get("ready_by", "07:00"))
                    hh, mm = day_clock.hour, day_clock.minute
                    cand_dt = datetime(cand_date.year, cand_date.month, cand_date.day, hh, mm, tzinfo=LOCAL_TZ)
                except Exception:
                    continue
                if cand_dt > now_local + timedelta(minutes=5):
                    deadline = cand_dt
                    eff_target = float(day_cfg.get("target_soc", eff_target))
                    active_schedule_label = f"{DAYS_DA[cand_date.weekday()]} kl. {hh:02d}:{mm:02d} ({round(eff_target)} %)"
                    break

        if deadline is None:
            # "05:40:00" (seconds, from HA's time entity) used to fall back to 07:00 without a word.
            deadline = plan_core.next_deadline(now_local, plan_core.parse_clock(v.get("ready_by")),
                                               clock_for=lambda wd: plan_core.day_clock(v, wd))
        # A one-time trip must not hide the ordinary departures before it: the car still has to be ready for those
        # days (each with its own target), and the trip's own target by the trip (a firm constraint).
        before_trip = self._ordinary_deadlines(v, now_local, deadline) if one_time_active else []

        # One-session target override (e.g. user skipped expensive/throttled block for tonight only)
        if not one_time_active and v.get("session_target_soc") is not None:
            try:
                eff_target = max(float(v.get("min_soc") or 20.0), min(100.0, float(v["session_target_soc"])))
            except (TypeError, ValueError):
                pass

        # LFP 100 % periodic calibration check
        lfp_cal_due = False
        lfp_days_since: int | None = None
        if v["chemistry"] == "lfp":
            self._note_lfp_full(v)
            since = v.get("last_full_at")
            if not since:
                # Never seen full: counted from the first time EV Ledger saw the car, not "due" every night (the old
                # code forced 100 % every night because last_full_at was only ever set by the simulator).
                since = self.db.get_archive(f"lfp_first_seen:{v['id']}")
                if not since:
                    since = utcnow_iso()
                    self._safe_archive(f"lfp_first_seen:{v['id']}", since)
            try:
                dt_full = datetime.fromisoformat(str(since))
                if dt_full.tzinfo is None:
                    dt_full = dt_full.replace(tzinfo=UTC)
                lfp_days_since = max(0, (now_local.astimezone(UTC) - dt_full.astimezone(UTC)).days)
            except ValueError:
                lfp_days_since = None
            cal_days = int(v.get("lfp_calibration_days") or 0)
            if cal_days > 0 and lfp_days_since is not None and lfp_days_since >= cal_days:
                eff_target = 100.0
                lfp_cal_due = True

        # NMC battery-sparing top-up
        top_up_soc = None
        solar_target_soc = eff_target
        if v["chemistry"] == "nmc" and v.get("nmc_top_up") and eff_target > float(v.get("top_up_soc", 80.0)):
            top_up_soc = float(v.get("top_up_soc", 80.0))
            window_h = float(v.get("top_up_window_h", 3.0))
            if (deadline.astimezone(UTC) - now_local.astimezone(UTC)).total_seconds() > window_h * 3600:
                solar_target_soc = min(eff_target, top_up_soc)

        mode = v.get("charge_mode", "smart")
        plan_mode = plan_core.MODE_OFF if mode == "solar" else (plan_core.MODE_SMART if mode == "solar_cheapest" else mode)
        if plan_mode not in (plan_core.MODE_SMART, plan_core.MODE_NOW, plan_core.MODE_PRICE_CAP, plan_core.MODE_FIXED, plan_core.MODE_OFF, plan_core.MODE_MANUAL):
            plan_mode = plan_core.MODE_SMART

        timeline = plan_core.build_timeline(now_local, self.prices.slots, deadline + timedelta(hours=2))
        # The charging power: the charger's full current x phases x 230 V, capped by the car's AC limit, learned per
        # battery band from real charges (slower near full). Not a fixed 11 kW (Claude AI, 2026-12-11).
        ch_v = self._charger_for_vehicle(v)
        model = lookup_ev_model(str(v.get("model_key") or ""))
        full_a = float((ch_v or {}).get("max_current") or 16.0)
        nominal_kw = plan_core.nominal_power_kw(full_a, int((ch_v or {}).get("phases") or 3),
                                                model.get("max_ac_kw"), model.get("phases"))
        learned_rate = self.db.get_archive(f"charge_rate:{v['id']}")
        soc_now = plan_core.finite(v.get("soc"))
        power_kw = plan_core.plan_power_kw(soc_now, eff_target, nominal_kw,
                                           learned_rate if isinstance(learned_rate, dict) else None)
        inp = plan_core.ScheduleInput(
            mode=plan_mode,
            soc=v.get("soc"),
            target_soc=eff_target,
            capacity_kwh=float(v["capacity_kwh"]),
            efficiency=0.90,
            power_kw=power_kw,
            price_factor=1.0,
            charging=bool(v.get("charging")),
            wake_h=5.0 / 60.0,  # the car takes minutes to wake and start (old integration: measured, default 5 min)
            margin_h=0.25,  # be ready 15 min before the ready-by time (old integration)
            timeline=timeline,
            constraints=(*(plan_core.Constraint(d.astimezone(UTC), t) for d, t in before_trip),
                         plan_core.Constraint(deadline.astimezone(UTC), eff_target)),
            price_cap=float(v.get("price_cap", 2.0)) if plan_mode == plan_core.MODE_PRICE_CAP else None,
            min_soc=float(v.get("min_soc", 20.0)),
            top_up_soc=top_up_soc,
            top_up_window_h=float(v.get("top_up_window_h", 3.0)),
            prefer_early=True,  # among windows a few øre apart, the one that finishes first (user, 2026-12-11)
        )
        # Persist & restore active charging blocks across restarts so an ongoing block is never
        # dropped or rescheduled mid-session when EV Ledger or Home Assistant restarts.
        now_utc = now_local.astimezone(UTC)
        plan_key = f"active_plan:{v['id']}"
        saved_plan = self.db.get_archive(plan_key)
        restored_blocks = None
        if v.get("plugged") and isinstance(saved_plan, dict):
            try:
                sp_mode = saved_plan.get("mode")
                sp_target = float(saved_plan.get("target_soc") or 0)
                sp_deadline = datetime.fromisoformat(saved_plan["deadline"])
                sp_blocks = saved_plan.get("blocks") or []
                has_live_block = any(
                    datetime.fromisoformat(b["start"]).astimezone(UTC) <= now_utc < datetime.fromisoformat(b["end"]).astimezone(UTC)
                    for b in sp_blocks
                )
                if sp_deadline.tzinfo is None:
                    sp_deadline = sp_deadline.replace(tzinfo=UTC)
                saved_kw_sane = all(
                    bool(b.get("reduced_amps")) or float(b.get("kw") or power_kw) >= power_kw * 0.70
                    for b in sp_blocks
                )
                if (
                    sp_mode == mode
                    and abs(sp_target - eff_target) < 1.0
                    and abs((sp_deadline - deadline.astimezone(UTC)).total_seconds()) <= 60.0  # same departure
                    # (before a trip: only a plan made for the same ordinary departures)
                    and (not before_trip or self._same_constraints(
                        saved_plan, self._plan_constraints(before_trip, deadline, eff_target), now_utc))
                    and sp_deadline > now_utc
                    and has_live_block
                    and saved_kw_sane
                    and float(v.get("soc") or 0) < eff_target - 0.5
                ):
                    restored_blocks = [
                        b for b in sp_blocks
                        if datetime.fromisoformat(b["end"]).astimezone(UTC) > now_utc
                    ]
            except Exception:
                restored_blocks = None

        settings = self.db.get_settings()
        cap_kr = float(v.get("price_cap", 2.0)) if plan_mode == plan_core.MODE_PRICE_CAP else None
        sched = plan_core.build_schedule(inp, now_utc) if restored_blocks is None else None
        plan_source = "restored" if restored_blocks is not None else "new"
        if restored_blocks is not None:
            # A plan saved by an older version may carry "throttled"/14 A from the wake-up minutes: only a block with
            # reduced_amps is reduced.
            blocks = [{**b, "throttled": bool(b.get("reduced_amps"))} for b in restored_blocks]
        else:
            blocks = []
            for b in sched.blocks:
                # The plan charges at full current: kw is the planned charging power and amps the charger's full
                # current. A block is only "reduced" when the planner chose a lower current for it (reduced_amps). The old
                # amps/throttled came from kWh / block length, where the car's wake-up minutes made a short block look
                # like 14 A "throttled" (night 9→10 Dec 2026) – shown and offered as a block to skip, never planned.
                blocks.append({
                    "start": b.start.astimezone(LOCAL_TZ).isoformat(),
                    "end": b.end.astimezone(LOCAL_TZ).isoformat(),
                    "kwh": round(b.kwh, 2),
                    "cost": round(b.cost, 2),
                    "kw": round(power_kw, 1),
                    "amps": round(full_a),
                    "throttled": False,
                })
            # Fewest possible windows: every window is one start and one stop for the car. Windows with a short or
            # cheap gap between them are joined, so a normal night is one continuous charge.
            blocks = self._merge_plan_windows(blocks, settings, power_kw=power_kw, cap=cap_kr)
            # Plan stability: the plan already made is kept unless the new one is clearly cheaper, or finishes earlier
            # for at most a few øre more.
            kept = self._keep_saved_plan(saved_plan, blocks, v, mode, eff_target, deadline, timeline, power_kw,
                                         inp.wake_h, now_utc, settings, before=before_trip)
            if kept is not None:
                blocks, plan_source = kept, "kept"

        live_now = any(
            datetime.fromisoformat(b["start"]).astimezone(UTC) <= now_utc < datetime.fromisoformat(b["end"]).astimezone(UTC)
            for b in blocks
        )
        plan_charge_now = live_now or (plan_source == "new" and bool(sched.charge_now))
        nxt = next(({"start": datetime.fromisoformat(b["start"]).astimezone(UTC),
                     "end": datetime.fromisoformat(b["end"]).astimezone(UTC)}
                    for b in blocks if datetime.fromisoformat(b["end"]).astimezone(UTC) > now_utc), None)

        if v.get("plugged") and blocks:
            self._safe_archive(plan_key, {
                "mode": mode,
                "target_soc": eff_target,
                "deadline": deadline.astimezone(UTC).isoformat(),
                "constraints": self._plan_constraints(before_trip, deadline, eff_target),
                "blocks": blocks,
            })
        elif not v.get("plugged"):
            if saved_plan is not None:
                self._safe_archive(plan_key, None)
        skip_advice: dict[str, Any] | None = None
        if v.get("session_target_soc") is None and len(blocks) >= 2 and v.get("soc") is not None:
            cur_soc_f = float(v["soc"])
            cap_f = max(10.0, float(v["capacity_kwh"]))
            min_f = float(v.get("min_soc") or 20.0)
            throttled_blks = [b for b in blocks if b.get("throttled")]
            if throttled_blks and len(throttled_blks) < len(blocks):
                drop_blks = throttled_blks
            else:
                # Otherwise check the single most expensive block (price per kWh)
                priced = sorted(blocks, key=lambda b: (b["cost"] / max(b["kwh"], 0.01)), reverse=True)
                top_b = priced[0]
                avg_other = sum(b["cost"] for b in priced[1:]) / max(0.01, sum(b["kwh"] for b in priced[1:]))
                top_rate = top_b["cost"] / max(top_b["kwh"], 0.01)
                drop_blks = [top_b] if top_rate >= avg_other * 1.15 else []
            if drop_blks:
                saved_kr = round(sum(b["cost"] for b in drop_blks), 1)
                kept_kwh = sum(b["kwh"] for b in blocks if b not in drop_blks)
                new_soc = int(round(min(eff_target - 1, cur_soc_f + (kept_kwh * 0.90 / cap_f) * 100.0)))
                if saved_kr >= 1.5 and new_soc >= min_f + 5 and new_soc < round(eff_target):
                    skip_advice = {
                        "skip_target_soc": new_soc,
                        "saved_kr": saved_kr,
                        "skipped_blocks": len(drop_blks),
                        "text": (
                            f"✂️ Spring dyreste/reducerede blok over: Hvis du nøjes med {new_soc} % kun denne gang "
                            f"(i stedet for {round(eff_target)} %), sparer du {saved_kr:.1f} kr — "
                            f"og næste gang vender den automatisk tilbage til {round(float(v['target_soc']))} %."
                        ),
                    }
        return {
            "effective_target_soc": eff_target,
            "session_target_soc": v.get("session_target_soc"),
            "skip_expensive_advice": skip_advice,
            "solar_target_soc": solar_target_soc,
            "lfp_calibration_due": lfp_cal_due,
            "lfp_days_since_full": lfp_days_since,
            "deadline": deadline.isoformat(),
            "active_schedule_label": active_schedule_label,
            "deferred_reason": deferred_reason,
            "one_time_active": one_time_active,
            "charge_now": False if (deferred_reason and (deadline - now_local).total_seconds() > 20 * 3600) else plan_charge_now,
            "planned_kwh": round(sum(float(b.get("kwh") or 0) for b in blocks), 2),
            "planned_cost": round(sum(float(b.get("cost") or 0) for b in blocks), 2) if blocks else None,
            "next_start": nxt["start"].astimezone(LOCAL_TZ).isoformat() if nxt else None,
            "next_end": nxt["end"].astimezone(LOCAL_TZ).isoformat() if nxt else None,
            # Not plugged in: the plan is only what would happen if the car is plugged in now.
            "plugged": bool(v.get("plugged")),
            "plan_if_plugged": bool(blocks) and not v.get("plugged"),
            "blocks": blocks,
            "plan_source": plan_source,
            "plan_power_kw": power_kw,
            "plan_power_learned": isinstance(learned_rate, dict) and any(
                isinstance(learned_rate.get(str(i)), dict)
                and int(learned_rate[str(i)].get("n") or 0) >= plan_core.RATE_MIN_SAMPLES
                and (plan_core.finite(learned_rate[str(i)].get("kw")) or 0.0) >= plan_core.min_band_power_kw(nominal_kw, i)
                for i in range(len(plan_core.RATE_BANDS))
            ),
            **self._prices_status(deadline),
            **self._price_cap_status(sched, cap_kr, deadline),
            **self._honest_status(v, mode, eff_target, deadline, blocks, now_local, power_kw),
        }

    # ---------------------------------------------------------------- "Fyld op når det er billigt" (a suggestion only)
    def _cheap_fill_pending(self, vid: str) -> dict[str, Any] | None:
        p = self._safe_get(f"cheap_fill_pending:{vid}")
        return p if isinstance(p, dict) and p.get("night") and p.get("target_soc") is not None else None

    def _cheap_fill_answers(self, vid: str) -> dict[str, Any]:
        a = self._safe_get(f"cheap_fill_answer:{vid}")
        return a if isinstance(a, dict) else {}

    def _cheap_fill_suggestion(self, v: dict[str, Any], plan_info: dict[str, Any], commute_advice: Any,
                               now_local: datetime) -> dict[str, Any] | None:
        """The current suggestion for this car (None when there is none, or it was answered). Never changes anything."""
        try:
            if not isinstance(commute_advice, dict) or not commute_advice.get("enabled"):
                return None
            if str(v.get("charge_mode") or "") in ("off", "pause", "manual") or plan_info.get("one_time_active"):
                return None
            st = self.db.get_settings()
            min_kr = float(st.get("cheap_fill_min_kr") or 10.0)
            min_pct = float(st.get("cheap_fill_min_pct") or 20.0)
            normal = float(plan_info.get("effective_target_soc") or v.get("target_soc") or 80.0)
            pending = self._cheap_fill_pending(v["id"])
            if pending and pending.get("applied"):
                return None  # this night's fill is already running
            sug = cheap_fill_core.suggest(v, commute_advice.get("days") or [], self.prices.slots, now_local, normal,
                                          min_kr=min_kr, min_pct=min_pct,
                                          power_kw=float(plan_info.get("plan_power_kw") or 11.0))
            if not sug:
                return None
            answer = self._cheap_fill_answers(v["id"]).get(sug["night"])
            if answer == "no":
                return None
            sug["accepted"] = answer == "yes"
            return sug
        except Exception as exc:  # a suggestion must never stop the charging control
            _LOGGER.warning("Cheap fill suggestion failed for %s: %s", v.get("name"), exc)
            return None

    def _apply_cheap_fill(self, v: dict[str, Any], plan_info: dict[str, Any], now_local: datetime) -> bool:
        """An accepted fill becomes this time's target (session_target_soc) once the car is plugged in on the day of
        the cheap night. Only ever raises the target; expires after that night; done when the car has it."""
        vid = v["id"]
        p = self._cheap_fill_pending(vid)
        if not p:
            return False
        try:
            until = datetime.fromisoformat(str(p["until"]))
            target = float(p["target_soc"])
            start = cheap_fill_core.apply_from(str(p["night"]), LOCAL_TZ)
        except (KeyError, TypeError, ValueError):
            self._safe_archive(f"cheap_fill_pending:{vid}", None)
            return False
        soc = v.get("soc")
        if now_local >= until or (soc is not None and float(soc) >= target - 0.5):
            self._safe_archive(f"cheap_fill_pending:{vid}", None)
            event("decision", f"{v.get('name')}: billig opfyldning {'er nået' if now_local < until else 'er udløbet'}",
                  vehicle_id=vid, night=p["night"], target=target)
            return False
        if not v.get("plugged") or now_local < start or plan_info.get("one_time_active"):
            return False
        if v.get("session_target_soc") is not None:
            return False  # the user chose a target for this time already: left alone
        if target <= float(plan_info.get("effective_target_soc") or 0.0) + 0.5:
            return False  # never lower (or "change" to the same) target
        self.db.save_vehicle({"session_target_soc": target}, vid)
        v["session_target_soc"] = target
        self._safe_archive(f"cheap_fill_pending:{vid}", {**p, "applied": True})
        event("decision", f"{v.get('name')}: billig opfyldning – mål denne gang {round(target)} % "
              f"(normalt {round(float(plan_info.get('effective_target_soc') or 0))} %)",
              vehicle_id=vid, night=p["night"], target=target)
        return True

    async def answer_cheap_fill(self, vid: str, night: str, yes: bool) -> dict[str, Any]:
        """The user's answer ("Ja, lad op" / "Nej tak"). Yes stores the fill as pending for that night; it is applied
        when the car is plugged in. No changes nothing (the suggestion is just not shown again for that night)."""
        lv = (self.live_state.get("vehicles") or {}).get(vid) or {}
        sug = lv.get("cheap_fill") if isinstance(lv.get("cheap_fill"), dict) else None
        answers = {k: a for k, a in self._cheap_fill_answers(vid).items() if k >= (datetime.now(UTC).astimezone(LOCAL_TZ).date()
                                                                                  - timedelta(days=7)).isoformat()}
        answers[night] = "yes" if yes else "no"
        self._safe_archive(f"cheap_fill_answer:{vid}", answers)
        if not yes:
            event("decision", f"{lv.get('name') or vid}: billig opfyldning – nej tak", vehicle_id=vid, night=night)
            return {"ok": True, "pending": self._cheap_fill_pending(vid)}
        if not sug or sug.get("night") != night:
            return {"ok": False, "error": "Forslaget gælder ikke længere"}
        pend = {"night": night, "target_soc": float(sug["target_soc"]), "until": sug["until"], "applied": False}
        self._safe_archive(f"cheap_fill_pending:{vid}", pend)
        event("decision", f"{lv.get('name') or vid}: billig opfyldning – ja, lad op til {sug['target_soc']} % "
              f"natten {night}", vehicle_id=vid, night=night, target=sug["target_soc"])
        return {"ok": True, "pending": pend}

    async def _check_cheap_fill_notification(self, v: dict[str, Any], sug: dict[str, Any] | None, now: datetime) -> None:
        """One push per cheap night per car (setting notify_cheap_fill, default on). Quiet 22:30-07:00, except for
        tonight's night before its window."""
        if not sug or sug.get("accepted") or not v.get("notify_cheap_fill", True):
            return
        vid, key = v["id"], f"cheap_fill:{sug['night']}"
        if self._already_told(vid, key):
            return
        now_local = now.astimezone(LOCAL_TZ)
        hm = now_local.hour * 60 + now_local.minute
        if hm >= 22 * 60 + 30 or hm < 7 * 60:
            try:
                ws = datetime.fromisoformat(str(sug.get("window_start")))
            except (TypeError, ValueError):
                return
            if not (sug.get("tonight") and hm >= 12 * 60 and now_local < ws):
                return
        car = v.get("name") or "Bilen"
        tag = f"evl_cheap_fill_{vid}"
        extra: dict[str, Any] = {
            "tag": tag,
            "actions": [
                {"action": f"EVL_CHEAP_FILL_YES|{vid}|{sug['night']}", "title": "Ja, lad op"},
                {"action": f"EVL_CHEAP_FILL_NO|{vid}|{sug['night']}", "title": "Nej tak"},
            ],
        }
        # One address for everything: public_base_url (set by hand or by Tailscale). The old `web_url` is read only as
        # a fallback when it was already set. The link opens Overblik with the cheap fill card (iOS shows no buttons).
        st = self.db.get_settings()
        base = next((u for u in (str(st.get(k) or "").strip().rstrip("/") for k in ("public_base_url", "web_url"))
                     if u.startswith(("https://", "http://"))), "")
        path = f"?cheap_fill={quote(vid)}"
        if base:
            extra["url"] = extra["clickAction"] = f"{base}/{path}"
        target = f"{vid}|{sug['night']}"
        push = {"url": f"./{path}", "tag": tag, "actions": [
            {"action": "cheap_fill_yes", "title": "Ja, lad op", "target": target},
            {"action": "cheap_fill_no", "title": "Nej tak", "target": target},
        ]}
        await self._notify_once(vid, key, f"{car}: billig strøm", sug["text"], CHEAP_FILL_ICON, CHEAP_FILL_COLOR,
                                extra=extra, push=push)

    # ---------------------------------------------------------------- notifications about the night (per car, default on)
    @staticmethod
    def _dk(x: float, dec: int = 1) -> str:
        return f"{x:.{dec}f}".replace(".", ",")

    async def _notify_once(self, vid: str, key: str, title: str, message: str, icon: str, color: str,
                           extra: dict[str, Any] | None = None, push: dict[str, Any] | None = None) -> None:
        """At most one message per car and event. Persisted only when delivered; one retry if it failed. `extra` goes
        to Home Assistant's `data`, `push` (url/tag/actions) to EV Ledger's own Web Push."""
        mark = (vid, key)
        if mark in self._notif_seen:
            return
        self._notif_seen.add(mark)
        archive_key = f"notif_sent:{vid}"
        await self._send_notification(
            title, message, icon=icon, color=color, **({"extra": extra} if extra else {}),
            **({"push": push} if push else {}),
            on_delivered=lambda: self._safe_archive(archive_key, {**(self._safe_get(archive_key) or {}), key: True}))

    def _safe_get(self, key: str) -> Any:
        try:
            return self.db.get_archive(key)
        except Exception:
            return None

    def _already_told(self, vid: str, key: str) -> bool:
        return (vid, key) in self._notif_seen or bool((self._safe_get(f"notif_sent:{vid}") or {}).get(key))

    @staticmethod
    def _plan_reaches(v: dict[str, Any], plan: dict[str, Any]) -> tuple[bool, float | None]:
        """(reaches_target, shortfall_pct). Uses the plan's own fields when it has them, else a rough estimate."""
        if plan.get("reaches_target") is not None:
            short = plan.get("shortfall_pct")
            return bool(plan["reaches_target"]), (float(short) if short is not None else None)
        try:
            soc = float(v.get("soc"))
            target = float(plan.get("effective_target_soc"))
            cap = max(10.0, float(v.get("capacity_kwh") or 60.0))
        except (TypeError, ValueError):
            return True, None  # unknown: say nothing rather than guess a warning
        got = soc + float(plan.get("planned_kwh") or 0.0) * 0.90 / cap * 100.0
        short = max(0.0, target - got)
        return short <= 1.5, round(short, 1)

    async def _check_night_notifications(self, v: dict[str, Any], plan: dict[str, Any], now: datetime) -> None:
        vid = v["id"]
        car = v.get("name") or "Bilen"
        now_local = now.astimezone(LOCAL_TZ)
        if v.get("notify_evening_warning", True) and v.get("plugged") and 21 <= now_local.hour < 23 \
                and str(v.get("charge_mode") or "") not in ("off", "manual"):
            key = f"evening:{now_local:%Y-%m-%d}"
            if not self._already_told(vid, key):
                ok, short = self._plan_reaches(v, plan)
                # (a charger fault already told for this car's plug-in is the same problem: not told twice)
                told_fault = any(self.charger_faults.get(c["id"]) for c in self.db.list_rows("chargers")
                                 if c.get("active_vehicle_id") == vid)
                # (a shortfall under 3 % is within the estimate's own error – the car's reported SoC is 1-3 % under what
                # it shows, and the planner counts efficiency roughly: 11 Dec 2026 a car that reached 100 % was "1 % short")
                if not ok and not told_fault and (short is None or short >= 3.0):
                    target = int(round(float(plan.get("effective_target_soc") or v.get("target_soc") or 0)))
                    # (the plan's ready_text is a whole status line, "Når ikke målet – ...": the time is used here)
                    try:
                        ready = f"kl. {datetime.fromisoformat(plan['deadline']).astimezone(LOCAL_TZ):%H:%M}"
                    except Exception:
                        ready = "afgang"
                    extra = f" Der mangler ca. {int(round(short))} %." if short else ""
                    await self._notify_once(vid, key, f"{car} når ikke målet",
                                            f"{car} når ikke {target} % til {ready}.{extra} Tjek at kablet sidder i, "
                                            "eller vælg et lavere mål.", NOTIFY_WARN_ICON, NOTIFY_WARN_COLOR)
        if v.get("notify_morning_receipt", True) and 6 <= now_local.hour < 12 and not v.get("charging"):
            await self._morning_receipt(v, plan, now, now_local)

    async def _morning_receipt(self, v: dict[str, Any], plan: dict[str, Any], now: datetime, now_local: datetime) -> None:
        vid = v["id"]
        car = v.get("name") or "Bilen"
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, ended_at, kwh, cost, end_soc FROM charge_sessions WHERE vehicle_id = ? AND kind = 'home' "
                "ORDER BY ended_at DESC LIMIT 1", (vid,)).fetchone()
        if not row:
            return
        ended = self.db._parse_iso_dt(row["ended_at"])
        key = f"receipt:{row['id']}"
        if not ended or self._already_told(vid, key):
            return
        ended_local = ended.astimezone(LOCAL_TZ)
        # a night charge: it ended this morning, a quarter of an hour ago or earlier
        if ended_local.date() != now_local.date() or ended_local.hour >= 12 or (now - ended).total_seconds() < 900:
            return
        kwh, cost = float(row["kwh"] or 0.0), float(row["cost"] or 0.0)
        if kwh < 0.5:
            return
        soc = row["end_soc"] if row["end_soc"] is not None else v.get("soc")
        target = float(plan.get("effective_target_soc") or v.get("target_soc") or 0.0)
        tail = f"{self._dk(kwh)} kWh · {self._dk(cost, 2)} kr"
        if soc is None or float(soc) >= target - 1.0:
            head = f"{car} er klar: {int(round(float(soc)))} % · " if soc is not None else f"{car} er klar: "
            await self._notify_once(vid, key, f"{car} er klar", head + tail, NOTIFY_OK_ICON, NOTIFY_COLOR)
        else:
            await self._notify_once(
                vid, key, f"{car} nåede ikke målet",
                f"{car} har {int(round(float(soc)))} %, målet var {int(round(target))} %. {tail}. Tjek at kablet sidder i.",
                NOTIFY_WARN_ICON, NOTIFY_WARN_COLOR)

    @staticmethod
    def _energy_delta(active: dict[str, Any], energy_kwh: float) -> tuple[float, float]:
        """New kWh since the last reading, and the reading to remember. A lower reading is a new charger counter only
        when it is confirmed by a second, positive reading - a one-off dip (0 while the charger is offline) must not
        make the whole counter count again when it comes back (that counted energy twice)."""
        last_e = float(active.get("_last_energy", energy_kwh))
        e = max(0.0, float(energy_kwh))
        if e >= last_e - 0.05:
            active["_drop_seen"] = None
            return max(0.0, e - last_e), (e if e >= last_e else last_e)
        # a drop of more than the noise limit
        if active.get("_drop_seen") is None or e <= 0.001:
            active["_drop_seen"] = e
            return 0.0, last_e
        active["_drop_seen"] = None
        return e, e  # confirmed: the charger counter started over

    def _price_parts(self, t0: datetime, t1: datetime, fallback: float | None) -> list[tuple[datetime, float, float]]:
        """Split [t0, t1] over the price slots it covers: (time inside the slot, share of the energy, price per kWh)."""
        t0 = t0.astimezone(UTC)
        t1 = max(t1.astimezone(UTC), t0)
        slots = sorted(getattr(self.prices, "slots", None) or [], key=lambda sl: sl.start)

        def price_at(t: datetime) -> float | None:
            for sl in slots:
                if sl.start <= t < sl.end:
                    return float(sl.price)
            return None

        if t1 - t0 < timedelta(seconds=1):
            pr = price_at(t0)
            return [(t0, 1.0, pr if pr is not None else float(fallback or 0.0))]
        parts: list[tuple[datetime, float, float]] = []
        total = (t1 - t0).total_seconds()
        for sl in slots:
            a, b = max(sl.start, t0), min(sl.end, t1)
            if b > a:
                parts.append((a, (b - a).total_seconds(), float(sl.price)))
        covered = sum(w for _, w, _ in parts)
        if covered < total - 1:  # part of the time has no known price: use the nearest known one, else the fallback
            parts.append((t0, total - covered, float(parts[0][2] if parts else (fallback or 0.0))))
        s_w = sum(w for _, w, _ in parts) or 1.0
        return [(when, w / s_w, pr) for when, w, pr in parts]

    def _track_session(
        self,
        ch: dict[str, Any],
        tel: ChargerTelemetry,
        vehicle: dict[str, Any] | None,
        price_now: float | None,
        co2_now: float | None,
        sun_to_car_w: float,
        currency: str,
    ) -> None:
        cid = ch["id"]
        active = self._active_sessions.get(cid)
        veh_id = vehicle["id"] if vehicle else None
        veh_soc = vehicle.get("soc") if vehicle else None
        is_guest = bool(tel.rfid_tag and (not vehicle or vehicle.get("rfid_tag") != tel.rfid_tag))

        if tel.state == ChargerState.CHARGING:
            if active is None:
                resumed = None if is_guest else self.db.get_resumable_session(cid, veh_id)
                if resumed:
                    active = resumed
                    active["_last_energy"] = tel.energy_kwh
                    active["_last_energy_ts"] = datetime.now(UTC)
                    active["_solar_kwh"] = float(active.get("kwh") or 0.0) * (float(active.get("solar_share_pct") or 0.0) / 100.0)
                    active["_disconnect_since"] = None
                    if active.get("start_soc") is None and veh_soc is not None:
                        active["start_soc"] = veh_soc
                    if veh_soc is not None:
                        active["end_soc"] = veh_soc
                    self._active_sessions[cid] = active
                else:
                    active = self.db.add_session({
                        "vehicle_id": None if is_guest else veh_id,
                        "vehicle_name": "Gæstebil" if is_guest else (vehicle["name"] if vehicle else "Ukendt bil"),
                        "charger_id": cid,
                        "charger_name": ch["name"],
                        "rfid_tag": tel.rfid_tag,
                        "kind": "guest" if is_guest else "home",
                        "currency": currency,
                        "start_soc": None if is_guest else veh_soc,
                        "end_soc": None if is_guest else veh_soc,
                    })
                    active["_last_energy"] = tel.energy_kwh
                    active["_last_energy_ts"] = datetime.now(UTC)
                    active["_solar_kwh"] = 0.0
                    active["_disconnect_since"] = None
                    self._active_sessions[cid] = active
                    event("session", f"Ladesession startet på {ch.get('name')}", charger_id=cid, session_id=active.get("id"),
                          vehicle_id=veh_id, start_soc=veh_soc, charger_energy_kwh=tel.energy_kwh, guest=is_guest)
            else:
                active["_disconnect_since"] = None
                now_dt = datetime.now(UTC)
                active["_last_charge_ts"] = now_dt
                active["_pause_seen_ts"] = None
                delta_kwh, new_last = self._energy_delta(active, tel.energy_kwh)
                if delta_kwh > 0:
                    solar_frac = min(1.0, max(0.0, sun_to_car_w / max(tel.power_w, 1.0))) if tel.power_w > 50 else 0.0
                    active["_solar_kwh"] = float(active.get("_solar_kwh", 0.0)) + delta_kwh * solar_frac
                    active["kwh"] = round(float(active.get("kwh", 0.0)) + delta_kwh, 3)
                    grid_kwh = delta_kwh * (1.0 - solar_frac)
                    if price_now is not None:
                        active["_last_price"] = float(price_now)
                    # No price covers now (stale/missing feed): use the last known price rather than 0 kr.
                    unit = price_now if price_now is not None else active.get("_last_price")
                    delta_cost = grid_kwh * float(unit or 0.0)
                    active["cost"] = round(float(active.get("cost", 0.0)) + delta_cost, 2)
                    active["solar_share_pct"] = round((active["_solar_kwh"] / max(active["kwh"], 1e-6)) * 100.0, 1)
                    active["avg_co2_g"] = co2_now
                    active["ended_at"] = utcnow_iso()
                if not is_guest and veh_soc is not None:
                    if active.get("start_soc") is None:
                        active["start_soc"] = veh_soc
                    active["end_soc"] = veh_soc
                active["_last_energy"] = new_last
                if delta_kwh > 0:
                    active["_last_energy_ts"] = now_dt
                    self.db.add_session(active)
                    self.db.add_energy(active["id"], active.get("vehicle_id"), now_dt, delta_kwh, delta_cost)
        elif active is not None:
            if active.get("_pause_seen_ts") is None:
                active["_pause_seen_ts"] = datetime.now(UTC)
            # Energy the charger reports late (its cloud catches up after an outage, 9 Dec 2026: +27.8 kWh at once while
            # the charger already said "paused") still belongs to this session.
            if tel.online and tel.state in (ChargerState.PAUSED, ChargerState.READY):
                late_kwh, new_last = self._energy_delta(active, tel.energy_kwh)
                if late_kwh > 0.01:
                    # Priced at the quarters it was really used in (between the last energy we saw and the moment the
                    # charger went quiet), never at today's price. Booked on those quarters for the right day too.
                    t0 = active.get("_last_energy_ts") or active.get("_last_charge_ts") or datetime.now(UTC)
                    t1 = active.get("_pause_seen_ts") or active.get("_last_charge_ts") or t0
                    parts = self._price_parts(t0, t1, price_now)
                    late_cost = sum(late_kwh * w * pr for _, w, pr in parts)
                    for when, w, pr in parts:
                        self.db.add_energy(active["id"], active.get("vehicle_id"), when, late_kwh * w, late_kwh * w * pr)
                    active["kwh"] = round(float(active.get("kwh", 0.0)) + late_kwh, 3)
                    active["cost"] = round(float(active.get("cost", 0.0)) + late_cost, 2)
                    active["_last_energy_ts"] = datetime.now(UTC)
                    active["ended_at"] = utcnow_iso()
                    if not is_guest and veh_soc is not None:
                        active["end_soc"] = veh_soc
                    active["_last_energy"] = new_last
                    self.db.add_session(active)
                    event("session", f"Sen energi lagt til sessionen på {ch.get('name')}", charger_id=cid,
                          session_id=active.get("id"), late_kwh=round(late_kwh, 3), kwh=active["kwh"])
                elif late_kwh <= 0.0 and new_last != float(active.get("_last_energy", new_last)):
                    active["_last_energy"] = new_last  # the charger started a new session counter (confirmed twice)
            # Keep the session open while paused/waiting with the cable plugged in; only close after confirmed unplug
            if tel.state == ChargerState.DISCONNECTED and not (vehicle and vehicle.get("plugged")):
                now_ts = time_mod.time()
                disc_since = active.get("_disconnect_since")
                if disc_since is None:
                    active["_disconnect_since"] = now_ts
                elif now_ts - float(disc_since) >= 90.0:
                    if float(active.get("kwh") or 0.0) <= 0.02 and float(active.get("cost") or 0.0) <= 0.02:
                        with self.db.connect() as conn:
                            conn.execute("DELETE FROM charge_sessions WHERE id = ?", (active["id"],))
                            conn.execute("DELETE FROM charge_energy WHERE session_id = ?", (active["id"],))
                    else:
                        active["ended_at"] = utcnow_iso()
                        if not is_guest and veh_soc is not None:
                            active["end_soc"] = veh_soc
                        self.db.add_session(active)
                    event("session", f"Ladesession lukket på {ch.get('name')}", charger_id=cid, session_id=active.get("id"),
                          kwh=active.get("kwh"), cost=active.get("cost"), start_soc=active.get("start_soc"),
                          end_soc=active.get("end_soc"), started_at=active.get("started_at"))
                    self._active_sessions.pop(cid, None)
            else:
                active["_disconnect_since"] = None

    async def _broadcast_ws(self) -> None:
        dead = []
        for ws in list(self._ws_clients):
            try:
                await ws.send_json({"type": "state", "data": self.live_state})
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)
