"""Control and safety fixes of the big review (Claude AI, 2026-12-11): the window edge is used up only by a command the
charger took, old data give no commands, the driver keeps its last command over a reload/restart, a fast unplug/replug
is a new plug-in, "unknown" does not restart the 15-min timers, one-time choices end with the plug-in or at the target,
the deadline guard works per departure, the car's own limit follows the target, one stop outside the windows, the
governor's stricter limits, a held-back current is restored after a restart, and the car is read faster after a command.
"""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _opt in ("websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())

from backend.core.control import ChargerState, Controller  # noqa: E402
from backend.core.governor import FAILURE_BACKOFF_S, HOURLY_LIMIT, CommandGovernor  # noqa: E402
from backend.db import Database  # noqa: E402
from backend.drivers import chargers as chargers_mod  # noqa: E402
from backend.drivers.chargers import ChargerTelemetry, ZaptecChargerDriver  # noqa: E402
from backend.drivers.vehicles import FAST_POLL_S, VehicleDriver  # noqa: E402
from backend.engine import ChargingEngine  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


# ------------------------------------------------------------------------------------------------------ governor
class GovernorStricter(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.g = CommandGovernor(clock=self.clock)
        self.g.note_health("charger:c", True, True)

    def send(self, target: str, command: str, value=None, ok: bool = True, **kw) -> bool:
        d = self.g.check(target, command, value, **kw)
        if d.allowed:
            self.g.record(target, command, value)
            self.g.result(target, command, ok)
        return d.allowed

    def test_twelve_per_hour_and_the_last_is_kept_for_a_stop(self) -> None:
        for i in range(HOURLY_LIMIT - 1):
            self.assertTrue(self.send("vehicle:v", "set_temps", i))
            self.clock.t += 61
        self.assertEqual(self.g.check("vehicle:v", "set_temps", 99).rule, "hourly")
        self.assertTrue(self.send("vehicle:v", "charge_stop"))  # the reserved last one
        self.clock.t += 200
        self.assertEqual(self.g.check("vehicle:v", "charge_stop").rule, "hourly")
        self.clock.t += 3600
        self.assertTrue(self.g.check("vehicle:v", "set_temps", 1).allowed)

    def test_same_command_never_twice_within_a_minute(self) -> None:
        self.assertTrue(self.send("vehicle:v", "set_charge_limit", 80))
        self.clock.t += 30
        self.assertEqual(self.g.check("vehicle:v", "set_charge_limit", 90).rule, "repeat")
        self.clock.t += 31
        self.assertTrue(self.g.check("vehicle:v", "set_charge_limit", 90).allowed)

    def test_backoff_after_failures_but_never_for_the_window_edge_start(self) -> None:
        waits = []
        for _ in range(len(FAILURE_BACKOFF_S) + 1):
            self.assertTrue(self.send("vehicle:v", "climate_on", ok=False))
            start = self.clock.t
            while not self.g.check("vehicle:v", "climate_on").allowed:
                self.clock.t += 10
            waits.append(self.clock.t - start)
        self.assertEqual(waits, [60, 120, 300, 600, 900, 900])
        # a failed start: an ordinary start waits, the plan's window-edge/deadline start (priority) does not
        self.clock.t += 3600
        self.assertTrue(self.send("charger:c", "start", ok=False))
        self.clock.t += 121  # (past the start/stop spacing rules, which still apply; the 2 min backoff does not)
        self.assertTrue(self.g.check("charger:c", "start", priority=True).allowed)
        self.g.result("charger:c", "start", False)  # second failure: backoff 2 min
        self.assertEqual(self.g.check("charger:c", "stop").rule, "backoff")
        self.assertTrue(self.g.check("charger:c", "start", priority=True).allowed)
        self.g.result("charger:c", "start", True)  # a success clears it
        self.assertNotEqual(self.g.check("charger:c", "stop").rule, "backoff")


# ------------------------------------------------------------------------------------------------- Zaptec driver
class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._data, self.headers = status, data, {}
        self.text = json.dumps(data) if data is not None else ""

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class _Client:
    state: list = []

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kw):
        return _Resp(200, {"access_token": "tok", "expires_in": 3600})

    async def get(self, url, **kw):
        return _Resp(200, _Client.state)


class ZaptecTimestamps(unittest.TestCase):
    def test_reports_when_the_charger_last_reported_and_its_session(self) -> None:
        old = (datetime.now(UTC) - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%S.%f")
        _Client.state = [
            {"StateId": 710, "ValueAsString": "3", "Timestamp": old},
            {"StateId": -2, "ValueAsString": "1", "Timestamp": datetime.now(UTC).isoformat()},
            {"StateId": 513, "ValueAsString": "10800", "Timestamp": old},
            {"StateId": 507, "ValueAsString": "15.6", "Timestamp": old},
            {"StateId": 721, "ValueAsString": "sess-1", "Timestamp": old},
        ]
        drv = ZaptecChargerDriver({"charger_id": "z1", "user": "u", "password": "p"})
        with patch.object(chargers_mod.httpx, "AsyncClient", _Client):
            tel = run(drv.poll())
        self.assertEqual(tel.state, ChargerState.CHARGING)
        self.assertAlmostEqual(time.time() - tel.data_at, 2400, delta=5)  # IsOnline (cloud side) does not count
        self.assertEqual(tel.session_id, "sess-1")


# ------------------------------------------------------------------------------------------------------- engine
class EngineBase(unittest.TestCase):
    mode = "now"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.save_charger({"id": "chg1", "name": "Laderen", "driver": "simulator", "enabled": 1, "phases": 3,
                              "max_current": 16.0, "min_current": 6.0, "active_vehicle_id": "veh1"})
        self.db.save_vehicle({"id": "veh1", "name": "Bilen", "model_key": "tesla_m3_rwd_lfp_60", "capacity_kwh": 57.5,
                              "chemistry": "lfp", "charge_mode": self.mode, "target_soc": 100.0, "min_soc": 20.0,
                              "ready_by": "06:15", "soc": 81.0, "plugged": 1, "charging": 0,
                              "lfp_calibration_days": 0}, "veh1")
        self.eng = self.new_engine()
        self.ctrl = Controller()
        self.ctrl.last_desired = True
        self.ctrl.desired_since = datetime.now(UTC) - timedelta(minutes=2)
        self.eng.controllers["chg1"] = self.ctrl

    def new_engine(self) -> ChargingEngine:
        eng = ChargingEngine(self.db, MagicMock())
        eng.prices.refresh_if_due = AsyncMock()
        eng.prices.current_price = MagicMock(return_value=1.5)
        eng.prices.all_slots = MagicMock(return_value=[])
        eng.send_vehicle_command = AsyncMock(return_value={"ok": True})
        eng._send_notification = AsyncMock(return_value=True)
        self.drv = MagicMock()
        self.drv.set_current = AsyncMock(return_value=True)
        self.drv.start = AsyncMock(return_value=True)
        self.drv.stop = AsyncMock(return_value=True)
        self.drv.last_error = ""
        eng.charger_drivers["chg1"] = self.drv
        self.t = [1_000_000.0]
        eng.governor.clock = lambda: self.t[0]
        eng._online_since["chg1"] = time.time() - 600
        return eng

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def tel(self, state, **kw):
        base = dict(state=state, power_w=0.0, current_a=0.0, phases=3, online=True, setpoint_a=16.0, raw_mode="5")
        base.update(kw)
        self.drv.poll = AsyncMock(return_value=ChargerTelemetry(**base))

    def age(self, minutes: float) -> None:
        past = datetime.now(UTC) - timedelta(minutes=minutes)
        if self.ctrl.last_command_at:
            self.ctrl.last_command_at = past
        self.t[0] += minutes * 60

    def titles(self) -> list[str]:
        return [c.args[0] for c in self.eng._send_notification.await_args_list]

    def plan(self, *blocks) -> None:
        real = self.eng._plan_vehicle

        def fake(v, now_local, commute_advice=None):
            res = real(v, now_local, commute_advice=commute_advice)
            now = datetime.now(UTC)
            inside = any(datetime.fromisoformat(b["start"]) <= now < datetime.fromisoformat(b["end"]) for b in blocks)
            res.update(charge_now=inside, blocks=[dict(b) for b in blocks])
            return res

        self.eng._plan_vehicle = fake

    @staticmethod
    def block(start_min: int, end_min: int) -> dict:
        now = datetime.now(UTC)
        return {"start": (now + timedelta(minutes=start_min)).isoformat(),
                "end": (now + timedelta(minutes=end_min)).isoformat(), "kwh": 5.0, "cost": 5.0, "kw": 11.0}


class EdgeAfterAck(EngineBase):
    def test_a_failed_start_is_tried_once_more_then_told_once(self) -> None:
        self.tel(ChargerState.PAUSED)
        self.drv.start = AsyncMock(return_value=False)
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)
        self.assertFalse(self.eng._edge_state("chg1").get("start"))  # not used up by a start the charger did not take
        self.age(4)
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 2)
        self.assertTrue(self.eng._edge_state("chg1").get("start"))  # the second failure uses it up
        for _ in range(3):
            self.age(20)
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 2)  # no retry loop
        self.assertEqual(self.titles().count("Laderen tog ikke imod starten"), 1)

    def test_a_start_held_back_by_the_governor_does_not_use_up_the_window(self) -> None:
        for _ in range(HOURLY_LIMIT):
            self.eng.governor.record("charger:chg1", "set_current", 16)
        self.tel(ChargerState.PAUSED)
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 0)
        edge = self.eng._edge_state("chg1")
        self.assertFalse(edge.get("start"))
        self.assertFalse(edge.get("failed"))
        self.t[0] += 3700
        self.age(4)
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)

    def test_dry_run_never_uses_up_the_window(self) -> None:
        self.db.set_settings({"dry_run": "1"})
        self.tel(ChargerState.PAUSED)
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 0)
        self.assertFalse(self.eng._edge_state("chg1").get("start"))
        self.db.set_settings({"dry_run": "0"})
        self.age(4)
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)

    def test_a_restart_keeps_the_used_window(self) -> None:
        self.tel(ChargerState.PAUSED)
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)
        eng2 = self.new_engine()
        eng2.controllers["chg1"] = Controller()
        self.tel(ChargerState.PAUSED)
        for _ in range(3):
            run(eng2.tick())
        self.assertEqual(self.drv.start.await_count, 0)  # (the new engine's driver mock) – no second start


class Freshness(EngineBase):
    mode = "smart"

    def setUp(self) -> None:
        super().setUp()
        self.plan(self.block(120, 180))  # the plan's window is later: now the car must not charge

    def test_old_reports_give_no_stop(self) -> None:
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, raw_mode="3", data_at=time.time() - 1800)
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.stop.await_count, 0)
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, raw_mode="3", data_at=time.time() - 30)
        run(self.eng.tick())
        self.assertEqual(self.drv.stop.await_count, 1)

    def test_charger_that_disagrees_with_the_car_gets_no_commands(self) -> None:
        self.db.save_vehicle({"charging": 1, "last_api_sync": datetime.now(UTC).isoformat()}, "veh1")
        self.tel(ChargerState.READY, raw_mode="2", setpoint_a=8.0)
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count + self.drv.stop.await_count + self.drv.set_current.await_count, 0)


class DriverState(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.save_charger({"id": "z", "name": "Z", "driver": "zaptec", "enabled": 1, "phases": 3, "max_current": 16.0,
                              "config": {"charger_id": "zid", "user": "u", "password": "p"}})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_reload_and_restart_keep_the_last_command(self) -> None:
        eng = ChargingEngine(self.db, MagicMock())
        drv = eng.charger_drivers["z"]
        drv._last_cmd, drv._mode = 506, "5"
        eng.reload_drivers()  # a PATCH of anything
        self.assertIs(eng.charger_drivers["z"], drv)
        self.db.save_charger({"phases": 1}, "z")  # its own setup changed: a new driver with the state carried over
        eng.reload_drivers()
        self.assertIsNot(eng.charger_drivers["z"], drv)
        self.assertEqual(eng.charger_drivers["z"]._last_cmd, 506)
        eng._set_edge("z", drv_last_cmd=506)
        eng2 = ChargingEngine(self.db, MagicMock())  # a restart
        self.assertEqual(eng2.charger_drivers["z"]._last_cmd, 506)


class PlugIns(EngineBase):
    def test_fast_replug_is_a_new_plug_in(self) -> None:
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, raw_mode="3", session_id="s1")
        run(self.eng.tick())
        self.eng._set_edge("chg1", start="blk:old")
        self.eng._manual_hold["chg1"] = {"mode": "now", "since": "x"}
        self.tel(ChargerState.READY, raw_mode="2", session_id="s2")
        run(self.eng.tick())
        self.assertNotEqual(self.eng._edge_state("chg1").get("start"), "blk:old")
        self.assertNotIn("chg1", self.eng._manual_hold)
        self.assertEqual(self.drv.start.await_count, 0)  # first fresh data
        self.eng._online_since["chg1"] = time.time() - 61
        self.age(4)
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)  # the new plug-in's one start

    def test_unknown_keeps_the_15_minute_timers(self) -> None:
        self.tel(ChargerState.PAUSED)
        self.drv.start = AsyncMock(return_value=True)
        run(self.eng.tick())
        t0 = time.time() - 600
        self.eng._not_charging_since["chg1"] = t0
        self.eng._idle_since["chg1"] = t0
        self.tel(ChargerState.UNKNOWN, online=False)
        run(self.eng.tick())
        self.tel(ChargerState.PAUSED)
        run(self.eng.tick())
        self.assertEqual(self.eng._not_charging_since.get("chg1"), t0)
        self.assertEqual(self.eng._idle_since.get("chg1"), t0)


class OneTime(EngineBase):
    def _vehicle(self) -> dict:
        return self.db.get_row("vehicles", "veh1")

    def test_default_charge_mode_field(self) -> None:
        self.assertEqual(self._vehicle()["default_charge_mode"], "smart")  # "Lad nu" is one-time: an existing car in now gets smart as its default
        self.db.save_vehicle({"charge_mode": "smart"}, "veh1")  # a regular mode picked: it becomes the default
        self.assertEqual(self._vehicle()["default_charge_mode"], "smart")
        self.db.save_vehicle({"charge_mode": "now"}, "veh1")  # "Lad nu" is one-time: the default stays
        self.assertEqual(self._vehicle()["default_charge_mode"], "smart")
        self.db.save_vehicle({"default_charge_mode": "cheapest"}, "veh1")  # the star
        self.assertEqual(self._vehicle()["default_charge_mode"], "cheapest")
        self.db.save_vehicle({"default_charge_mode": "bogus"}, "veh1")
        self.assertEqual(self._vehicle()["default_charge_mode"], "cheapest")

    def test_charge_now_manual_and_this_time_target_end_on_unplug(self) -> None:
        for mode in ("now", "manual", "pause"):
            self.db.save_vehicle({"default_charge_mode": "smart", "charge_mode": mode, "session_target_soc": 100,
                                  "week_plan_enabled": True}, "veh1")
            self.tel(ChargerState.READY, raw_mode="2")
            run(self.eng.tick())
            self.eng._manual_hold["chg1"] = {"mode": mode, "since": "x"}
            self.tel(ChargerState.DISCONNECTED, raw_mode="1")
            run(self.eng.tick())
            v = self._vehicle()
            self.assertEqual(v["charge_mode"], "smart", mode)
            self.assertIsNone(v["session_target_soc"])
            self.assertTrue(v["week_plan_enabled"])  # going back to smart does not turn the week plan off
            self.assertNotIn("chg1", self.eng._manual_hold)

    def test_a_choice_made_before_plugging_in_is_kept(self) -> None:
        self.db.save_vehicle({"default_charge_mode": "smart", "charge_mode": "now"}, "veh1")
        self.tel(ChargerState.DISCONNECTED, raw_mode="1")
        run(self.eng.tick())
        self.assertEqual(self._vehicle()["charge_mode"], "now")

    def test_charge_now_and_this_time_target_end_at_the_target(self) -> None:
        self.db.save_vehicle({"default_charge_mode": "smart", "charge_mode": "now", "session_target_soc": 90,
                              "target_soc": 80, "soc": 90.5}, "veh1")
        self.tel(ChargerState.PAUSED)
        run(self.eng.tick())
        v = self._vehicle()
        self.assertEqual(v["charge_mode"], "smart")
        self.assertIsNone(v["session_target_soc"])
        self.assertEqual(self.drv.start.await_count, 0)


class CarLimit(EngineBase):
    def setUp(self) -> None:
        super().setUp()
        self.eng.vehicle_drivers["veh1"] = SimpleNamespace(supports_commands=True, poll_fast=lambda *a: None)
        self.db.save_vehicle({"soc": 60.0, "last_api_sync": datetime.now(UTC).isoformat()}, "veh1")

    def limit_cmds(self) -> list:
        return [c.args[2]["percent"] for c in self.eng.send_vehicle_command.await_args_list
                if c.args[1] == "set_charge_limit"]

    def test_follows_the_target_up_and_down_once_each(self) -> None:
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 80.0})
        self.tel(ChargerState.PAUSED)
        for _ in range(4):
            run(self.eng.tick())
        self.assertEqual(self.limit_cmds(), [100])
        self.db.save_vehicle({"target_soc": 80.0, "charge_mode": "smart"}, "veh1")
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 100.0})
        self.age(10)
        for _ in range(4):
            run(self.eng.tick())
        self.assertEqual(self.limit_cmds(), [100, 80])
        self.assertEqual(self.titles(), [])

    def test_a_limit_below_the_target_that_cannot_be_set_is_told_once(self) -> None:
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 80.0})
        self.eng.send_vehicle_command = AsyncMock(return_value={"ok": False, "error": "asleep"})
        self.tel(ChargerState.PAUSED)
        for _ in range(5):
            run(self.eng.tick())
        self.assertEqual(self.limit_cmds(), [100])  # one command, no loop
        self.assertEqual(self.titles().count("Bilen: ladegrænsen er for lav"), 1)

    def test_no_car_control_is_told_once(self) -> None:
        self.eng.vehicle_drivers.pop("veh1")
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 80.0})
        self.tel(ChargerState.PAUSED)
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.titles().count("Bilen: ladegrænsen er for lav"), 1)


class SmartOneStop(EngineBase):
    mode = "smart"

    def test_outside_the_windows_exactly_one_stop(self) -> None:
        self.plan(self.block(120, 180))
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, raw_mode="3")
        run(self.eng.tick())
        self.assertEqual(self.drv.stop.await_count, 1)
        for soc in (82.0, 99.8):  # waiting -> target reached: the plan's reason changes, still the same stop
            self.db.save_vehicle({"soc": soc}, "veh1")
            self.age(5)
            run(self.eng.tick())
        self.assertEqual(self.drv.stop.await_count, 1)


class HeldCurrent(EngineBase):
    mode = "smart"

    def test_held_back_current_goes_back_to_full_after_a_restart(self) -> None:
        self.eng._remember_current("chg1", 8.0, time.time(), 16.0)  # a saving period, then the server restarts
        eng2 = self.new_engine()
        eng2.controllers["chg1"] = Controller()
        self.plan(self.block(120, 180))
        eng2._plan_vehicle = self.eng._plan_vehicle
        self.tel(ChargerState.PAUSED, setpoint_a=None)  # a charger that cannot tell its setting
        for _ in range(3):
            run(eng2.tick())
        self.assertEqual([c.args[0] for c in self.drv.set_current.await_args_list], [16])
        self.assertIsNone(self.db.get_archive("held_current:chg1"))


class FastCarPoll(unittest.TestCase):
    def test_car_is_read_every_minute_for_ten_minutes_after_a_command(self) -> None:
        drv = VehicleDriver()
        self.assertEqual(drv._ttl(300.0), 300.0)
        drv.poll_fast()
        self.assertEqual(drv._ttl(300.0), FAST_POLL_S)
        drv.fast_poll_until = time.time() - 1
        self.assertEqual(drv._ttl(300.0), 300.0)

    def test_engine_asks_for_it_after_a_car_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "t.db")
            eng = ChargingEngine(db, MagicMock())
            car = VehicleDriver()
            car.supports_commands = True
            car.send_command = AsyncMock(return_value={"ok": True})
            eng.vehicle_drivers["v"] = car
            run(eng.send_vehicle_command("v", "set_charge_limit", {"percent": 90}, source="auto"))
            self.assertGreater(car.fast_poll_until, time.time() + 500)


class DeadlinePerDeparture(EngineBase):
    def test_a_new_departure_gets_its_own_guard(self) -> None:
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, raw_mode="3")
        run(self.eng.tick())
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        self.eng._set_deadline_state("chg1", fired=past, hold=False, deadline=past, followed="failed")
        run(self.eng.tick())
        st = self.eng._deadline_state("chg1")
        self.assertFalse(st.get("fired"))
        self.assertEqual(st.get("last_departure"), past)
        future = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
        self.eng._set_deadline_state("chg1", fired=past, hold=False, deadline=future)
        run(self.eng.tick())
        self.assertTrue(self.eng._deadline_state("chg1").get("fired"))  # the same departure: once


if __name__ == "__main__":
    unittest.main()


class SafetyReview(EngineBase):
    """Independent safety review of 11 Dec 2026."""

    def _tick_tel(self, state, **kw) -> None:
        self.tel(state, **kw)
        run(self.eng.tick())

    def test_a_guessed_replug_needs_a_new_session_and_resets_nothing_else(self) -> None:
        self._tick_tel(ChargerState.PAUSED, raw_mode="3", session_id="s1")  # the plan's one start goes out
        self.assertEqual(self.drv.start.await_count, 1)
        plug = self.eng._plug_of("chg1")
        self.eng._last_start_cmd["chg1"] = time.time() - 900  # (our start was 15 min ago)
        self._tick_tel(ChargerState.READY, raw_mode="2", session_id="s1")  # 3 -> 2, same session: not a replug
        self.assertTrue(self.eng._edge_state("chg1").get("start"))
        history = len(self.eng.governor.history("charger:chg1"))
        self.eng._fault_notified["chg1"] = {"no_current"}
        self._tick_tel(ChargerState.READY, raw_mode="2", session_id="s2")  # a new session: one guessed replug
        edge = self.eng._edge_state("chg1")
        self.assertFalse(edge.get("start"))
        self.assertEqual(self.eng._plug_of("chg1"), plug)  # the same plug-in: deadline guard, restart, told faults stay
        self.assertEqual(len(self.eng.governor.history("charger:chg1")), history)  # the governor keeps its history
        self.assertEqual(self.eng._fault_notified["chg1"], {"no_current"})
        self.eng._set_edge("chg1", start="x")
        self._tick_tel(ChargerState.PAUSED, raw_mode="3", session_id="s2")
        self._tick_tel(ChargerState.READY, raw_mode="2", session_id="s3")  # a second guess within 30 min: no
        self.assertEqual(self.eng._edge_state("chg1").get("start"), "x")

    def test_no_guessed_replug_right_after_our_own_start(self) -> None:
        self._tick_tel(ChargerState.PAUSED, raw_mode="3", session_id="s1")
        self.eng._set_edge("chg1", start="x")
        self.eng._last_start_cmd["chg1"] = time.time() - 120
        self._tick_tel(ChargerState.READY, raw_mode="2", session_id="s2")
        self.assertEqual(self.eng._edge_state("chg1").get("start"), "x")

    def test_one_time_target_is_not_ended_near_the_car_limit(self) -> None:
        # car_full (SoC >= limit - 3) says target reached at 97 %, but a one-time 100 % is not reached yet
        self.db.save_vehicle({"default_charge_mode": "smart", "charge_mode": "now", "session_target_soc": 100,
                              "soc": 97.5, "last_api_sync": datetime.now(UTC).isoformat()}, "veh1")
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 100.0})
        self._tick_tel(ChargerState.PAUSED, raw_mode="2")
        v = self.db.get_row("vehicles", "veh1")
        self.assertEqual(v["charge_mode"], "now")
        self.assertEqual(v["session_target_soc"], 100)
        # the car itself reports it has finished at the target: reached
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 100.0, "charging_state": "Complete"})
        self._tick_tel(ChargerState.PAUSED, raw_mode="2")
        v = self.db.get_row("vehicles", "veh1")
        self.assertEqual(v["charge_mode"], "smart")
        self.assertIsNone(v["session_target_soc"])

    def test_car_limit_only_for_the_car_that_is_plugged_in(self) -> None:
        self.eng.vehicle_drivers["veh1"] = SimpleNamespace(supports_commands=True, poll_fast=lambda *a: None)
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 80.0})
        self.db.save_vehicle({"soc": 60.0, "plugged": 0, "last_api_sync": datetime.now(UTC).isoformat()}, "veh1")
        for _ in range(2):
            self._tick_tel(ChargerState.PAUSED)
        self.db.save_vehicle({"plugged": 1, "rfid_tag": "mine"}, "veh1")
        self._tick_tel(ChargerState.PAUSED, rfid_tag="guest")  # another car's tag on the charger
        sent = [c for c in self.eng.send_vehicle_command.await_args_list if c.args[1] == "set_charge_limit"]
        self.assertEqual(sent, [])
        self.assertEqual(self.titles().count("Bilen: ladegrænsen er for lav"), 0)

    def test_stale_setpoint_never_marks_the_current_as_stuck(self) -> None:
        drv = MagicMock()
        drv.restart = AsyncMock(return_value=True)
        self.eng._cur_track["chg1"] = (16.0, time.time() - 900)
        tel = ChargerTelemetry(state=ChargerState.PAUSED, online=True, setpoint_a=8.0, raw_mode="5")
        ch = self.db.get_row("chargers", "chg1")
        run(self.eng._charger_restart_guard(ch, drv, self.ctrl, None, {}, tel, True, 16.0, datetime.now(UTC),
                                            time.time(), False, False, False, False))
        self.assertFalse(self.eng._restart_state("chg1").get("cur_stuck"))

    def test_current_track_cleared_for_any_driver_when_the_setting_took(self) -> None:
        self.eng._cur_track["chg1"] = (16.0, time.time() - 900)
        ch = self.db.get_row("chargers", "chg1")
        tel = ChargerTelemetry(state=ChargerState.PAUSED, online=True, setpoint_a=16.0, raw_mode="5")
        run(self.eng._apply_plan_current(ch, self.drv, tel, 16.0, "plan", time.time(), False))
        self.assertNotIn("chg1", self.eng._cur_track)
