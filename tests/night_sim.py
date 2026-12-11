"""Full-night rehearsal: the real ChargingEngine and the real Zaptec driver against a simulated Zaptec cloud and car.

The clock is faked (freezegun) and moved on 10 s per engine round, like the real loop. Every request that reaches the
"Zaptec cloud" is recorded with its time, so a scenario can count exactly what was sent to the charger.

Car model: displayed SoC (what the car's own limit applies to) and the usable SoC EV Ledger sees (1-3 % lower); the
car stops by itself at its own limit; it sleeps when idle and needs a few minutes to wake after a start; it tapers
above 90 %. Charger model (authorisation required, like both real chargers): plug-in -> mode 2; authorise -> mode 3;
506 -> mode 5; 507 -> mode 3; car full -> mode 5; mode 3 without power is read as paused by the driver.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _opt in ("websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())

from freezegun import freeze_time  # noqa: E402

from backend.core.plan import PriceSlot  # noqa: E402
from backend.db import Database  # noqa: E402
from backend.drivers import chargers as chargers_mod  # noqa: E402
from backend.drivers.chargers import ZaptecChargerDriver  # noqa: E402
from backend.engine import ChargingEngine, LOCAL_TZ  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_prices(name: str = "prices_2026-12-09.json") -> list[PriceSlot]:
    raw = json.loads((FIXTURES / name).read_text())["slots"]
    out = []
    for s in raw:
        st = datetime.fromisoformat(s["start"]).astimezone(UTC)
        en = datetime.fromisoformat(s["end"]).astimezone(UTC)
        out.append(PriceSlot(st, en, float(s["price"]), bool(s.get("estimated"))))
    return out


@dataclass
class Car:
    capacity_kwh: float = 57.5
    displayed_soc: float = 63.0
    gap: float = 2.0            # usable SoC (what EV Ledger reads) is this much below the displayed SoC
    limit: float = 100.0        # the car's own charge limit (displayed SoC)
    max_kw: float = 10.8        # what the car draws at 16 A, 3 phases
    wake_min: float = 6.0       # minutes from a start to drawing power when asleep
    accepts: bool = True        # False: the car never takes current (cable fault)
    asleep: bool = True
    idle_since: float | None = None
    wake_until: float | None = None
    soc_report_s: float = 300.0  # how often the car's SoC reaches EV Ledger
    reports_plug: bool = True    # False: the car's "plugged in" never reaches EV Ledger
    last_report: float = -1e9

    @property
    def usable(self) -> float:
        return max(0.0, self.displayed_soc - self.gap)

    def full(self) -> bool:
        return self.displayed_soc >= self.limit - 0.05

    def power_kw(self, setpoint_a: float) -> float:
        kw = min(self.max_kw, setpoint_a * 3 * 230 / 1000.0)
        if self.displayed_soc > 90:  # taper towards the top
            kw *= max(0.3, 1.0 - (self.displayed_soc - 90) * 0.07)
        return kw


@dataclass
class Cloud:
    """The Zaptec cloud and the charger behind it."""
    car: Car
    mode: str = "1"
    setpoint: float = 16.0
    authorised: bool = False
    online: bool = True               # the charger's own connection (IsOnline)
    cloud_down: bool = False          # the cloud API cannot be reached at all
    ratelimit_next: int = 0           # this many GETs answer 429
    drop_next_start: int = 0          # this many starts are answered 200 but never reach the charger
    stuck: list | None = None         # the cloud answers this old reading whatever the charger does (9 Dec 2026)
    stuck_auth: bool = False          # the charger answers 200 to authorise but stays waiting (mode 2): charger side
    stuck_current: bool = False       # the charger answers 200 to a current setting but keeps the old one (8 Dec 2026)
    warnings: int = 0                 # the charger's warning bits (StateId 804)
    restart_fixes: bool = True        # a restart (102) clears the stuck states and the warnings
    reboot_s: float = 90.0            # how long a restarted charger is offline
    reboot_until: float = 0.0
    log: list = field(default_factory=list)  # (local time, what)
    energy_kwh: float = 0.0
    power_w: float = 0.0
    now: float = 0.0
    session: int = 0                  # the charger's session id (StateId 721): a new one at every plug-in
    stamps: dict = field(default_factory=dict)  # StateId -> (value, when it last changed): the observation Timestamp

    def plug(self) -> None:
        self.mode, self.authorised = "2", False
        self.session += 1
        self.car.idle_since = self.now

    def replug(self) -> None:
        """Out and in again between two readings: the cloud never shows mode 1."""
        self.power_w = 0.0
        self.plug()

    def unplug(self) -> None:
        self.mode, self.authorised, self.power_w = "1", False, 0.0

    def _offer(self) -> None:
        self.authorised = True
        self.mode = "3"
        if self.car.asleep:
            self.car.wake_until = self.now + self.car.wake_min * 60

    def is_online(self) -> bool:
        return self.online and self.now >= self.reboot_until

    def step(self, dt: float) -> None:
        """Physics for dt seconds."""
        car = self.car
        drawing = False
        if self.mode == "3" and self.authorised and car.accepts and self.now >= self.reboot_until:
            if car.asleep:
                if car.wake_until is None:
                    car.wake_until = self.now + car.wake_min * 60
                if self.now >= car.wake_until:
                    car.asleep, car.wake_until = False, None
            if not car.asleep:
                if car.full():
                    self.mode = "5"  # the car stopped at its own limit: Connected_Finished
                else:
                    drawing = True
        if drawing:
            kw = car.power_kw(self.setpoint)
            self.power_w = kw * 1000
            self.energy_kwh += kw * dt / 3600
            car.displayed_soc = min(100.0, car.displayed_soc + kw * 0.92 * dt / 3600 / car.capacity_kwh * 100)
            car.idle_since = None
        else:
            self.power_w = 0.0
            if car.idle_since is None:
                car.idle_since = self.now
            if not car.asleep and self.now - car.idle_since > 15 * 60:
                car.asleep = True

    def stick(self, mode: str, power_w: float) -> None:
        """From now on the cloud shows this mode and power, whatever the charger and the car really do."""
        self.stuck = None
        real = (self.mode, self.power_w)
        self.mode, self.power_w = mode, power_w
        self.stuck = self.obs()
        self.mode, self.power_w = real

    def obs(self) -> list[dict[str, Any]]:
        if self.stuck is not None:
            return [dict(o) for o in self.stuck]  # (with the old Timestamps: the charger stopped reporting)
        amps = self.power_w / (3 * 230) if self.power_w else 0.02
        rows = [
            {"StateId": 710, "ValueAsString": self.mode},
            {"StateId": -2, "ValueAsString": "1" if self.is_online() else "0"},
            {"StateId": 804, "ValueAsString": str(self.warnings)},
            {"StateId": 513, "ValueAsString": f"{self.power_w:.1f}"},
            {"StateId": 507, "ValueAsString": f"{amps:.2f}"},
            {"StateId": 508, "ValueAsString": f"{amps:.2f}"},
            {"StateId": 509, "ValueAsString": f"{amps:.2f}"},
            {"StateId": 510, "ValueAsString": f"{self.setpoint:.3f}"},
            {"StateId": 553, "ValueAsString": f"{self.energy_kwh:.3f}"},
            {"StateId": 721, "ValueAsString": f"session-{self.session}" if self.session else ""},
        ]
        for row in rows:  # Zaptec's Timestamp is when the value last changed (reported by the charger)
            old = self.stamps.get(row["StateId"])
            if old is None or old[0] != row["ValueAsString"]:
                self.stamps[row["StateId"]] = old = (row["ValueAsString"], self.now)
            row["Timestamp"] = datetime.fromtimestamp(old[1], UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
        return rows

    def post(self, path: str, body: Any) -> int:
        stamp = datetime.fromtimestamp(self.now, UTC).astimezone(LOCAL_TZ).strftime("%H:%M:%S")
        if self.cloud_down:
            raise ConnectionError("cloud down")
        if not self.is_online():
            self.log.append((stamp, f"{path} (charger offline, ignored)"))
            return 200
        self.log.append((stamp, path if body is None else f"{path} {json.dumps(body)}"))
        if self.drop_next_start and (path.endswith("/authorizecharge") or path.endswith("/sendCommand/507")):
            self.drop_next_start -= 1
            return 200
        if path.endswith("/sendCommand/102"):
            self.reboot_until = self.now + self.reboot_s
            self.power_w = 0.0
            if self.restart_fixes:
                self.stuck_auth = self.stuck_current = False
                self.warnings = 0
            if self.mode != "1":
                self.mode, self.authorised = "2", False  # after a reboot the session needs a new authorisation
            return 200
        if path.endswith("/authorizecharge") and self.stuck_auth:
            return 200
        if path.endswith("/update") and self.stuck_current:
            return 200
        if path.endswith("/authorizecharge"):
            if self.mode == "2":
                self._offer()
        elif path.endswith("/sendCommand/506"):
            if self.mode in ("3", "5"):
                self.mode, self.authorised = "5", True
        elif path.endswith("/sendCommand/507"):
            if self.mode in ("5", "3") and self.authorised:
                if not self.car.full():
                    self._offer()
        elif path.endswith("/update") and isinstance(body, dict) and "maxChargeCurrent" in body:
            self.setpoint = float(body["maxChargeCurrent"])
        return 200


class _Resp:
    def __init__(self, status: int = 200, data: Any = None, headers: dict | None = None) -> None:
        self.status_code = status
        self._data = data
        self.text = json.dumps(data) if data is not None else ""
        self.headers = headers or {}

    def json(self) -> Any:
        return self._data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def make_client(cloud: Cloud):
    class _Client:
        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        async def post(self, url: str, **kw: Any) -> _Resp:
            if url.endswith("/oauth/token"):
                if cloud.cloud_down:
                    raise ConnectionError("cloud down")
                return _Resp(200, {"access_token": "tok", "expires_in": 3600})
            status = cloud.post(url.split("/api/")[-1], kw.get("json"))
            return _Resp(status, {})

        async def get(self, url: str, **kw: Any) -> _Resp:
            if cloud.cloud_down:
                raise ConnectionError("cloud down")
            if cloud.ratelimit_next > 0:
                cloud.ratelimit_next -= 1
                return _Resp(429, {}, {"Retry-After": "120"})
            return _Resp(200, cloud.obs())

    return _Client


@dataclass
class Night:
    """One night for one car and one charger, run through the real engine."""
    name: str = "Bil"
    mode: str = "now"
    target: float = 100.0
    ready_by: str = "06:15"
    chemistry: str = "lfp"
    car: Car = field(default_factory=Car)
    start_local: str = "2026-12-09T17:00:00"
    plug_local: str = "2026-12-09T17:30:00"
    prices: list[PriceSlot] | None = None
    tick_s: float = 10.0
    events: dict[str, Any] = field(default_factory=dict)   # local "HH:MM" or iso -> callable(night)
    notifications: list = field(default_factory=list)
    vehicle_cmds: list = field(default_factory=list)
    soc_trace: list = field(default_factory=list)
    settings: dict = field(default_factory=dict)            # extra EV Ledger settings, e.g. the automatic restart
    default_mode: str | None = None                         # the car's default_charge_mode (None: as the mode)
    car_control: bool = False                               # EV Ledger can command the car (its own charge limit)

    def __post_init__(self) -> None:
        self.cloud = Cloud(self.car)
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "evl.db"

    # ------------------------------------------------------------------ engine
    def _new_engine(self) -> ChargingEngine:
        eng = ChargingEngine(self.db, MagicMock())
        eng.prices.refresh_if_due = AsyncMock()
        eng.prices.slots = list(self.prices or load_prices())
        eng.check_ha_connection = AsyncMock(return_value={"connected": True})
        eng.db.create_backup = MagicMock()
        eng._broadcast_ws = AsyncMock()

        async def _vcmd(vehicle_id, command, params=None, **kw):
            self.vehicle_cmds.append((self.local_now(), command, params))
            if not self.car_control:
                return {"ok": False, "error": "no car control"}
            if command == "set_charge_limit":
                self.car.limit = float((params or {})["percent"])
                if self.cloud.mode == "5" and not self.car.full() and self.cloud.authorised:
                    self.cloud.mode = "3"  # a higher limit: the car takes current again from a finished session
            return {"ok": True}

        eng.send_vehicle_command = _vcmd

        async def _notify(title, message, **_kw):
            self.notifications.append((self.local_now(), title, message))
            if _kw.get("on_delivered"):
                _kw["on_delivered"]()  # delivery confirmed
            return True

        eng._send_notification = _notify
        drv = ZaptecChargerDriver({"charger_id": "z1", "user": "u", "password": "p"})
        eng.charger_drivers = {"chg": drv}
        eng.vehicle_drivers = {"car": MagicMock(supports_commands=True)} if self.car_control else {}
        eng.solar_drivers = {}
        return eng

    def local_now(self) -> str:
        return datetime.now(UTC).astimezone(LOCAL_TZ).strftime("%H:%M:%S")

    def restart(self) -> None:
        """A container restart: a new engine on the same database, the real start-up path."""
        self.eng = self._new_engine()
        asyncio.run(self._start_engine())

    async def _start_engine(self) -> None:
        self.eng._running = True
        # engine.start() without the background loop and the network calls
        with patch.object(self.eng, "_loop", AsyncMock()):
            try:
                await self.eng.start()
            except Exception:
                pass
        self.eng.prices.slots = list(self.prices or load_prices())

    def run(self, until_local: str | None = None) -> "Night":
        start = datetime.fromisoformat(self.start_local).replace(tzinfo=LOCAL_TZ)
        plug = datetime.fromisoformat(self.plug_local).replace(tzinfo=LOCAL_TZ)
        hh, mm = map(int, self.ready_by.split(":"))
        dep = (plug + timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dep - plug > timedelta(days=1):
            dep -= timedelta(days=1)
        self.departure = dep
        end = datetime.fromisoformat(until_local).replace(tzinfo=LOCAL_TZ) if until_local else dep
        with freeze_time(start.astimezone(UTC), real_asyncio=True) as frozen, \
                patch.object(chargers_mod.httpx, "AsyncClient", make_client(self.cloud)):
            self.frozen = frozen
            self.db = Database(self.db_path)
            self.db.set_settings({"fuse_protection_enabled": "0", "plan_merge_gap_min": "60", "plan_merge_max_kr": "10",
                                  **self.settings})
            self.db.save_charger({"id": "chg", "name": "Laderen", "driver": "zaptec", "enabled": 1, "phases": 3,
                                  "max_current": 16.0, "min_current": 6.0, "active_vehicle_id": "car"})
            self.db.save_vehicle({"id": "car", "name": self.name, "model_key": "", "capacity_kwh": self.car.capacity_kwh,
                                  "chemistry": self.chemistry, "charge_mode": self.mode, "target_soc": self.target,
                                  "min_soc": 20.0, "ready_by": self.ready_by, "soc": self.car.usable, "plugged": 0,
                                  "charging": 0, "api_driver": "", "lfp_calibration_days": 0,
                                  "last_full_at": datetime.now(UTC).isoformat(),
                                  **({"default_charge_mode": self.default_mode} if self.default_mode else {})}, "car")
            self.db.set_archive("veh_tel_car", {"charge_limit_soc": self.car.limit, "awake": False})
            self.cloud.now = start.timestamp()
            self.restart()
            pending = sorted(((datetime.fromisoformat(k).replace(tzinfo=LOCAL_TZ) if "T" in k else
                               self._at(k, plug)), fn) for k, fn in self.events.items())
            plugged = False
            t = start
            while t <= end:
                self.cloud.now = t.timestamp()
                if not plugged and t >= plug:
                    self.cloud.plug()
                    plugged = True
                while pending and pending[0][0] <= t:
                    pending.pop(0)[1](self)
                # the car reports its SoC (Tesla API / HA) every few minutes
                if plugged and self.cloud.now - self.car.last_report >= self.car.soc_report_s:
                    self.car.last_report = self.cloud.now
                    self.db.save_vehicle({"soc": round(self.car.usable, 1),
                                          "plugged": 1 if (self.car.reports_plug and self.cloud.mode != "1") else 0,
                                          "charging": 1 if self.cloud.power_w > 0 else 0,
                                          "last_api_sync": datetime.now(UTC).isoformat()}, "car")
                    tel = dict(self.db.get_archive("veh_tel_car") or {})
                    tel["charge_limit_soc"] = self.car.limit
                    self.db.set_archive("veh_tel_car", tel)
                asyncio.run(self.eng.tick())
                self.cloud.step(self.tick_s)
                if int(t.timestamp()) % 900 == 0:
                    self.soc_trace.append((t.strftime("%H:%M"), round(self.car.displayed_soc, 1), self.cloud.mode,
                                           round(self.cloud.power_w)))
                frozen.tick(timedelta(seconds=self.tick_s))
                t += timedelta(seconds=self.tick_s)
            self.plan_at_end = (self.eng.live_state.get("vehicles") or {}).get("car", {})
        return self

    @staticmethod
    def _at(hhmm: str, plug: datetime) -> datetime:
        hh, mm = map(int, hhmm.split(":"))
        cand = plug.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return cand if cand >= plug - timedelta(hours=1) else cand + timedelta(days=1)

    # ------------------------------------------------------------------ results
    def commands(self) -> list[tuple[str, str]]:
        return [(t, c) for t, c in self.cloud.log]

    def starts(self) -> list:
        return [c for c in self.cloud.log if "authorizecharge" in c[1] or "sendCommand/507" in c[1]]

    def stops(self) -> list:
        return [c for c in self.cloud.log if "sendCommand/506" in c[1] or "sendCommand/10001" in c[1]
                or "sendCommand/502" in c[1]]

    def restarts(self) -> list:
        return [c for c in self.cloud.log if "sendCommand/102" in c[1]]

    def current_changes(self) -> list:
        return [c for c in self.cloud.log if "maxChargeCurrent" in c[1]]

    def reached(self) -> bool:
        return self.car.displayed_soc >= min(self.target, self.car.limit) - 0.6

    def close(self) -> None:
        self.tmp.cleanup()
