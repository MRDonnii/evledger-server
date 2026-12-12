"""Charging safety after the 7 and 9 Dec 2026 charging faults on EnerGitte.

What went wrong (from Zaptec charge history, HA history and the code):
- 9 Dec 02:05-04:39 the charger was offline in Zaptec's cloud (internet on the 4G backup line); at 04:39:36 it came
  back, the charge was interrupted and the car stopped taking current. The watchdog then sent authorise/507/501/
  10001+authorise every 20 s and charge_start to the car every 60 s: 22 empty sessions until the plan ended.
- 7 Dec 16:18-16:27: stop with 502 (not final) resumed by itself; the stop was repeated every ~50 s; ten pulses.
- Regulation compared the target with the MEASURED current, so a car drawing less than offered had maxChargeCurrent
  re-written every 10 s.
"""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _opt in ("websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())

from backend.core.control import ChargerState, Controller
from backend.db import Database
from backend.drivers import chargers as chargers_mod
from backend.drivers.chargers import ChargerTelemetry, ZaptecChargerDriver
from backend import engine as engine_mod
from backend.engine import TOGGLE_MAX_COMMANDS, ChargingEngine


def run(coro):
    return asyncio.run(coro)


# ----------------------------------------------------------------------------------------------- Zaptec driver
class _Resp:
    def __init__(self, status: int = 200, data=None) -> None:
        self.status_code = status
        self._data = data
        self.text = json.dumps(data) if data is not None else ""
        self.headers = {}

    def json(self):
        return self._data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeClient:
    """Stands in for httpx.AsyncClient; records every request."""

    calls: list = []
    state: list = []
    fail = False

    def __init__(self, *a, **kw) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kw):
        if url.endswith("/oauth/token"):
            return _Resp(200, {"access_token": "tok", "expires_in": 3600})
        _FakeClient.calls.append(("POST", url.split("/api/")[-1], kw.get("json")))
        return _Resp(200, {})

    async def get(self, url, **kw):
        if _FakeClient.fail:
            raise ConnectionError("no route to host")
        _FakeClient.calls.append(("GET", url.split("/api/")[-1], None))
        return _Resp(200, _FakeClient.state)


def _obs(mode: str, online: str = "1", power: str = "0", amps: str = "0.02", setpoint: str = "16.000"):
    return [
        {"StateId": 710, "ValueAsString": mode},
        {"StateId": -2, "ValueAsString": online},
        {"StateId": 513, "ValueAsString": power},
        {"StateId": 507, "ValueAsString": amps},
        {"StateId": 508, "ValueAsString": amps},
        {"StateId": 509, "ValueAsString": amps},
        {"StateId": 510, "ValueAsString": setpoint},
        {"StateId": 553, "ValueAsString": "1.0"},
    ]


class ZaptecDriverSafety(unittest.TestCase):
    def setUp(self) -> None:
        _FakeClient.calls = []
        _FakeClient.state = []
        _FakeClient.fail = False
        self._p = patch.object(chargers_mod.httpx, "AsyncClient", _FakeClient)
        self._p.start()
        self.drv = ZaptecChargerDriver({"charger_id": "z1", "user": "u", "password": "p"})

    def tearDown(self) -> None:
        self._p.stop()

    def poll(self):
        self.drv._next_regular_poll = 0.0  # each test step is a new reading
        return run(self.drv.poll())

    def posts(self):
        return [c[1] for c in _FakeClient.calls if c[0] == "POST"]

    def test_start_sends_one_command_that_fits_the_mode_and_never_deauthorises(self) -> None:
        for mode, expected in (("2", ["chargers/z1/authorizecharge"]), ("5", ["chargers/z1/sendCommand/507"]), ("3", [])):
            _FakeClient.calls = []
            _FakeClient.state = _obs(mode)
            self.poll()
            for _ in range(3):  # repeated starts never escalate
                run(self.drv.start())
            self.assertEqual(sorted(set(self.posts())), expected, mode)
            self.assertFalse(any("10001" in p or "/501" in p or "/502" in p for p in self.posts()), mode)

    def test_stop_is_only_final_stop_506(self) -> None:
        _FakeClient.state = _obs("3", power="10800", amps="16")
        self.poll()
        run(self.drv.stop())
        self.assertEqual(self.posts(), ["chargers/z1/sendCommand/506"])

    def test_offline_charger_reports_unknown_and_gets_no_commands(self) -> None:
        # 8-9 Dec: the cloud said "charging 10.8 kW" for 2.5 h while the charger itself was offline.
        _FakeClient.state = _obs("3", online="0", power="10800", amps="16")
        tel = self.poll()
        self.assertEqual(tel.state, ChargerState.UNKNOWN)
        self.assertFalse(tel.online)
        self.assertFalse(run(self.drv.start()))
        self.assertFalse(run(self.drv.stop()))
        self.assertFalse(run(self.drv.set_current(10)))
        self.assertEqual(self.posts(), [])

    def test_poll_failures_back_off_and_block_commands(self) -> None:
        _FakeClient.fail = True
        self.assertFalse(self.poll().online)
        gets_after_first = len([c for c in _FakeClient.calls if c[0] == "GET"])
        self.poll()  # inside the backoff window: no request at all
        self.assertEqual(len([c for c in _FakeClient.calls if c[0] == "GET"]), gets_after_first)
        self.assertFalse(run(self.drv.start()))
        self.assertEqual(self.posts(), [])

    def test_set_current_is_idempotent(self) -> None:
        _FakeClient.state = _obs("3", power="10800", amps="16", setpoint="16.000")
        self.poll()
        self.assertTrue(run(self.drv.set_current(16)))
        self.assertEqual(self.posts(), [])
        self.assertTrue(run(self.drv.set_current(10)))
        self.assertTrue(run(self.drv.set_current(10)))
        self.assertEqual(self.posts(), ["chargers/z1/update"])

    def test_mode_3_without_power_after_our_stop_gets_one_resume(self) -> None:
        _FakeClient.state = _obs("3", power="10800", amps="16")
        self.poll()
        run(self.drv.stop())
        _FakeClient.state = _obs("3", power="0", amps="0.0")  # the cloud still says mode 3
        self.poll()
        run(self.drv.start())
        run(self.drv.start())
        self.assertEqual(self.posts(), ["chargers/z1/sendCommand/506", "chargers/z1/sendCommand/507"])

    def test_polls_gently_and_soon_after_a_command(self) -> None:
        _FakeClient.state = _obs("3", power="10800", amps="16")
        run(self.drv.poll())
        for _ in range(5):
            run(self.drv.poll())  # within 30 s: the last reading is reused
        gets = [c for c in _FakeClient.calls if c[0] == "GET"]
        self.assertEqual(len(gets), 1)
        run(self.drv.stop())
        self.assertLessEqual(self.drv._next_regular_poll - chargers_mod.time.time(), 10.5)

    def test_rate_limit_is_respected(self) -> None:
        class _Busy(_FakeClient):
            async def get(self, url, **kw):
                r = _Resp(429, {})
                r.headers = {"Retry-After": "300"}
                return r

        with patch.object(chargers_mod.httpx, "AsyncClient", _Busy):
            tel = run(self.drv.poll())
        self.assertFalse(tel.online)
        self.assertGreaterEqual(self.drv._next_poll_at - chargers_mod.time.time(), 290)
        self.assertFalse(run(self.drv.start()))  # no commands while Zaptec asks us to wait

    def test_a_rejected_login_is_renewed(self) -> None:
        class _Expired(_FakeClient):
            async def get(self, url, **kw):
                return _Resp(401, {})

        with patch.object(chargers_mod.httpx, "AsyncClient", _Expired):
            self.assertFalse(self.poll().online)
        self.assertEqual(self.drv._token, "")

    def test_same_phase_count_is_never_resent(self) -> None:
        self.assertTrue(run(self.drv.set_phases(3)))
        self.assertEqual(self.posts(), [])


# ----------------------------------------------------------------------------------------------- engine
class EngineSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.save_charger({"id": "chg1", "name": "TH.Charger", "driver": "simulator", "enabled": 1, "phases": 3,
                              "max_current": 16.0, "min_current": 6.0, "active_vehicle_id": "veh1"})
        self.db.save_vehicle({"id": "veh1", "name": "EnerGitte", "model_key": "tesla_m3_rwd_lfp_60", "capacity_kwh": 57.5,
                              "chemistry": "lfp", "charge_mode": "now", "target_soc": 100.0, "min_soc": 20.0,
                              "ready_by": "06:15", "soc": 81.0, "plugged": 1, "charging": 0}, "veh1")
        self.eng = ChargingEngine(self.db, MagicMock())
        self.eng.prices.refresh_if_due = AsyncMock()
        self.eng.prices.current_price = MagicMock(return_value=1.5)
        self.eng.prices.all_slots = MagicMock(return_value=[])
        self.eng.send_vehicle_command = AsyncMock(return_value={"ok": True})
        self.eng._send_notification = AsyncMock(return_value=True)
        self.drv = MagicMock()
        self.drv.set_current = AsyncMock(return_value=True)
        self.drv.start = AsyncMock(return_value=True)
        self.drv.stop = AsyncMock(return_value=True)
        self.drv.last_error = ""
        self.eng.charger_drivers["chg1"] = self.drv
        self.ctrl = Controller()
        self.ctrl.last_desired = True
        self.ctrl.desired_since = datetime.now(UTC) - timedelta(minutes=2)
        self.eng.controllers["chg1"] = self.ctrl
        self.t = [1_000_000.0]  # the command governor's clock; tests move it on explicitly
        self.eng.governor.clock = lambda: self.t[0]
        self.eng._online_since["chg1"] = time.time() - 600  # data has been good for 10 min

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def tel(self, state, **kw):
        base = dict(state=state, power_w=0.0, current_a=0.0, phases=3, online=True, setpoint_a=16.0, raw_mode="5")
        base.update(kw)
        self.drv.poll = AsyncMock(return_value=ChargerTelemetry(**base))

    def test_car_that_stopped_gets_one_start_not_a_hammering(self) -> None:
        self.tel(ChargerState.PAUSED)
        for _ in range(8):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)
        self.assertEqual(self.drv.stop.await_count, 0)
        sent = [c.args[1] for c in self.eng.send_vehicle_command.await_args_list]
        self.assertNotIn("charge_start", sent)

    def test_no_commands_on_offline_or_unknown_data(self) -> None:
        self.tel(ChargerState.UNKNOWN, online=False)
        self.eng._online_since.pop("chg1", None)
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count + self.drv.stop.await_count + self.drv.set_current.await_count, 0)

    def test_back_online_waits_for_fresh_data(self) -> None:
        self.tel(ChargerState.READY, raw_mode="2")
        self.eng._online_since.pop("chg1", None)  # it just came back
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 0)
        self.eng._online_since["chg1"] = time.time() - 61
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)

    def test_regulation_uses_the_setting_not_what_the_car_draws(self) -> None:
        # Brother's car drew 6.1 A of 16 A offered; the old code re-wrote maxChargeCurrent=16 every 10 s.
        self.tel(ChargerState.CHARGING, power_w=4100.0, current_a=6.1, setpoint_a=16.0, raw_mode="3")
        for _ in range(5):
            run(self.eng.tick())
        self.assertEqual(self.drv.set_current.await_count, 0)

    def test_regulation_is_rate_limited(self) -> None:
        self.tel(ChargerState.CHARGING, power_w=6900.0, current_a=10.0, setpoint_a=10.0, raw_mode="3")
        for _ in range(4):
            run(self.eng.tick())
        self.assertEqual(self.drv.set_current.await_count, 1)  # one change to 16 A, then wait a minute

    # ---- the charger current follows the plan and nothing else
    def _plan(self, *blocks) -> None:
        real = self.eng._plan_vehicle

        def fake(v, now_local, commute_advice=None):
            res = real(v, now_local, commute_advice=commute_advice)
            now = datetime.now(UTC)
            inside = any(datetime.fromisoformat(b["start"]) <= now < datetime.fromisoformat(b["end"]) for b in blocks)
            res.update(charge_now=inside, blocks=[dict(b) for b in blocks])
            return res

        self.eng._plan_vehicle = fake
        self.db.save_vehicle({"charge_mode": "smart"}, "veh1")

    @staticmethod
    def _block(start_min: int, end_min: int, amps: int, throttled: bool) -> dict:
        now = datetime.now(UTC)
        return {"start": (now + timedelta(minutes=start_min)).isoformat(), "end": (now + timedelta(minutes=end_min)).isoformat(),
                "kwh": 5.0, "cost": 5.0, "kw": amps * 0.69, "amps": amps, "throttled": throttled,
                **({"reduced_amps": amps} if throttled else {})}

    def test_reduced_period_sets_its_amps_then_full_current_again(self) -> None:
        self._plan(self._block(-10, 50, 8, True))
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual([c.args[0] for c in self.drv.set_current.await_args_list], [8])
        # the period ends: back to full current, once
        self._plan(self._block(-70, -10, 8, True), self._block(-10, 50, 16, False))
        self.eng._last_regulate.clear()
        self.t[0] += 120  # the governor allows a current change at most once a minute
        self.tel(ChargerState.CHARGING, power_w=5500.0, current_a=8.0, setpoint_a=8.0, raw_mode="3")
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual([c.args[0] for c in self.drv.set_current.await_args_list], [8, 16])

    def test_restart_in_the_middle_of_a_reduced_period_sets_the_plan_value_once(self) -> None:
        # a fresh engine (after a restart) sees the charger on 16 A while the plan says 8 A right now
        self._plan(self._block(-20, 40, 8, True))
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        for _ in range(4):
            run(self.eng.tick())
        self.assertEqual([c.args[0] for c in self.drv.set_current.await_args_list], [8])

    def test_full_current_is_restored_after_a_reduced_period_even_when_not_charging(self) -> None:
        # e.g. the reduced block ended while the server or the network was down; the plan now waits for later
        self.db.save_vehicle({"charge_mode": "smart"}, "veh1")
        self.ctrl.last_desired = False
        self.tel(ChargerState.PAUSED, setpoint_a=8.0)
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual([c.args[0] for c in self.drv.set_current.await_args_list], [16])
        self.assertEqual(self.drv.start.await_count, 0)

    def test_no_current_change_when_the_car_draws_less_than_the_setting(self) -> None:
        for measured in (15.2, 12.0, 6.1):
            self.tel(ChargerState.CHARGING, power_w=measured * 690, current_a=measured, setpoint_a=16.0, raw_mode="3")
            for _ in range(3):
                run(self.eng.tick())
        self.assertEqual(self.drv.set_current.await_count, 0)

    # ---- robustness review 9 Dec 2026
    def test_two_rounds_at_once_send_one_start(self) -> None:
        # the API calls tick() after a settings change while the 10 s loop also runs
        self.tel(ChargerState.PAUSED)

        async def both():
            await asyncio.gather(self.eng.tick(), self.eng.tick(), self.eng.tick())

        run(both())
        self.assertEqual(self.drv.start.await_count, 1)

    def test_a_ledger_write_error_does_not_stop_the_control(self) -> None:
        self.tel(ChargerState.PAUSED)
        self.eng._track_session = MagicMock(side_effect=RuntimeError("database is locked"))
        self.db.set_archive = MagicMock(side_effect=RuntimeError("database is locked"))
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)

    def test_a_stop_is_not_repeated_within_two_minutes(self) -> None:
        self.db.save_vehicle({"charge_mode": "off"}, "veh1")
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        for _ in range(6):  # the cloud still says charging for a minute
            run(self.eng.tick())
        self.assertEqual(self.drv.stop.await_count, 1)

    def test_replug_clears_the_start_stop_pause(self) -> None:
        now = time.time()
        for _ in range(TOGGLE_MAX_COMMANDS):
            self.eng._note_command("chg1", now)
        self.tel(ChargerState.DISCONNECTED, raw_mode="1")
        run(self.eng.tick())
        self.assertTrue(self.eng._command_budget_ok("chg1", time.time()))

    def test_load_balancing_is_off_unless_turned_on(self) -> None:
        self.assertEqual(self.db.get_settings().get("fuse_protection_enabled"), "0")
        self.db.save_charger({"main_fuse_a": 10.0}, "chg1")  # a small fuse must not lower the current while it is off
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.set_current.await_count, 0)
        self.assertEqual(self.eng.live_state["chargers"]["chg1"]["fuse_limit_a"], 16.0)

    def test_a_short_block_with_display_amps_still_gets_full_current(self) -> None:
        blk = self._block(-5, 10, 9, False)
        blk.update(throttled=True)  # wake-time loss in a 1 kWh block, not a planned reduction
        self._plan(blk)
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.set_current.await_count, 0)

    def test_car_that_stopped_at_its_own_limit_is_full_not_faulted(self) -> None:
        # usable_battery_level 98 % while the car's own 100 % limit was reached: no start, no fault message
        self.db.save_vehicle({"soc": 98.0, "target_soc": 100.0}, "veh1")
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 100.0})
        self.tel(ChargerState.PAUSED)
        run(self.eng.tick())
        self.eng._not_charging_since["chg1"] = time.time() - 3600
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 0)
        self.eng._send_notification.assert_not_awaited()

    def test_cheap_price_run_does_not_flap_around_the_limit(self) -> None:
        self.db.save_vehicle({"charge_mode": "smart", "cheap_price_limit": 1.0, "soc": 50.0, "target_soc": 60.0,
                              "bonus_soc": 90.0}, "veh1")
        self.db.save_vehicle({"soc": 70.0}, "veh1")  # above target: only the cheap price makes it charge
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        seen = []
        for price in (0.95, 1.04, 0.99, 1.06, 1.25):
            self.eng.prices.current_price = MagicMock(return_value=price)
            run(self.eng.tick())
            seen.append(self.eng.live_state["vehicles"]["veh1"]["charge_status"])
        self.assertEqual(seen[:4], ["cheap_price_override"] * 4)
        self.assertNotEqual(seen[4], "cheap_price_override")

    def test_a_charge_the_user_started_is_not_stopped(self) -> None:
        self.db.save_vehicle({"charge_mode": "smart"}, "veh1")
        self.eng._manual_hold["chg1"] = {"mode": "smart"}
        self.ctrl.last_desired = True
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.stop.await_count, 0)
        self.assertEqual(self.eng.live_state["vehicles"]["veh1"]["charge_status"], "user_started")
        self.tel(ChargerState.DISCONNECTED, raw_mode="1")
        run(self.eng.tick())
        self.assertNotIn("chg1", self.eng._manual_hold)

    def test_charge_limit_is_only_raised_once_and_in_the_background(self) -> None:
        self.db.save_vehicle({"target_soc": 100.0, "soc": 60.0, "last_api_sync": datetime.now(UTC).isoformat()}, "veh1")
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 80.0})
        self.eng.send_vehicle_command = AsyncMock(return_value={"ok": False, "error": "asleep"})
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")

        async def rounds():
            for _ in range(4):
                await self.eng.tick()
                await asyncio.sleep(0)

        run(rounds())
        calls = [c for c in self.eng.send_vehicle_command.await_args_list if c.args[1] == "set_charge_limit"]
        self.assertLessEqual(len(calls), 1)
        for c in calls:
            self.assertEqual(c.args[2]["percent"], 100)
        # this car cannot be commanded (manual driver): nothing is sent; the limit following the target up AND down
        # with a car that can be commanded is in tests/test_control_safety.py (CarLimit)
        self.eng.send_vehicle_command.reset_mock()
        self.db.save_vehicle({"target_soc": 80.0}, "veh1")
        self.db.set_archive("veh_tel_veh1", {"charge_limit_soc": 100.0})
        self.eng._last_limit_sync.clear()
        run(rounds())
        self.assertFalse([c for c in self.eng.send_vehicle_command.await_args_list if c.args[1] == "set_charge_limit"])

    # ---- start/stop only at the edges of a plan window
    def _fresh_controller(self) -> None:
        self.ctrl = Controller()
        self.eng.controllers["chg1"] = self.ctrl

    def _age_controller(self, minutes: float) -> None:
        """Pretend the controller's own timers ran out (its retries would fire now)."""
        past = datetime.now(UTC) - timedelta(minutes=minutes)
        if self.ctrl.desired_since:
            self.ctrl.desired_since = past
        if self.ctrl.last_command_at:
            self.ctrl.last_command_at = past
        if self.ctrl.blocked_at:
            self.ctrl.blocked_at = past
        self.t[0] += minutes * 60

    def test_a_normal_night_is_one_start_and_at_most_one_stop(self) -> None:
        self._fresh_controller()
        self.db.save_vehicle({"charge_mode": "smart", "soc": 40.0, "target_soc": 80.0}, "veh1")
        self._plan(self._block(60, 300, 16, False))  # the window starts in an hour
        self.tel(ChargerState.PAUSED)
        for _ in range(3):
            run(self.eng.tick())
        self._plan(self._block(-1, 240, 16, False))  # the window begins
        run(self.eng.tick())
        self._age_controller(1)
        run(self.eng.tick())
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        for _ in range(3):
            run(self.eng.tick())
        # mid-window the car draws 0 W for a while (cold battery, the car pauses): no restart
        self.tel(ChargerState.PAUSED)
        for _ in range(3):
            run(self.eng.tick())
            self._age_controller(20)
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        run(self.eng.tick())
        self._plan(self._block(-300, -1, 16, False))  # the window ends
        for _ in range(4):  # the cloud may still say charging for a while
            run(self.eng.tick())
            self._age_controller(5)
        self.assertEqual(self.drv.start.await_count, 1)
        self.assertLessEqual(self.drv.stop.await_count, 1)

    def test_a_fault_during_a_session_gives_no_commands_only_a_message(self) -> None:
        self._fresh_controller()
        self.db.save_vehicle({"charge_mode": "smart", "soc": 40.0, "target_soc": 80.0}, "veh1")
        self._plan(self._block(-5, 240, 16, False))
        self.tel(ChargerState.CHARGING, power_w=11000.0, current_a=16.0, setpoint_a=16.0, raw_mode="3")
        run(self.eng.tick())
        self.eng._set_edge("chg1", start=self.eng._window_token("chg1", self.db.get_row("vehicles", "veh1"),
                                                                 "scheduled_charging", datetime.now(UTC),
                                                                 self.eng.live_state["vehicles"]))
        self.tel(ChargerState.PAUSED, raw_mode="5")  # the car stops: cable fault
        for _ in range(6):
            run(self.eng.tick())
            self._age_controller(20)
        self.eng._not_charging_since["chg1"] = time.time() - 16 * 60
        run(self.eng.tick())
        run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count + self.drv.stop.await_count, 0)
        self.assertEqual(self.eng._send_notification.await_count, 1)

    def test_windows_with_a_short_or_cheap_gap_are_joined(self) -> None:
        from types import SimpleNamespace
        base = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)

        def blk(h0, h1, kwh=10.0, cost=15.0):
            return {"start": (base + timedelta(hours=h0)).isoformat(), "end": (base + timedelta(hours=h1)).isoformat(),
                    "kwh": kwh, "cost": cost, "kw": 11.0, "amps": 16, "throttled": False}

        self.eng.prices.slots = [SimpleNamespace(start=base + timedelta(minutes=15 * i), price=1.5 if 4 <= i < 24 else 4.0)
                                 for i in range(48)]
        settings = {"plan_merge_gap_min": "60", "plan_merge_max_kr": "10"}
        self.assertEqual(len(self.eng._merge_plan_windows([blk(0, 1), blk(1.5, 2)], settings)), 1)  # 30 min gap
        self.assertEqual(len(self.eng._merge_plan_windows([blk(0, 1), blk(3, 4)], settings)), 1)    # cheap 2 h gap
        # 6 h gap, dearer than later: 10 kWh pulled into the gap's first hour at 1.50 instead of 0.40 later = 11 kr extra
        self.assertEqual(len(self.eng._merge_plan_windows([blk(0, 1), blk(7, 8, cost=4.0)], settings)), 2)

    def test_fault_is_reported_once_with_plain_danish(self) -> None:
        self.tel(ChargerState.PAUSED)
        run(self.eng.tick())  # the one start
        self.eng._not_charging_since["chg1"] = time.time() - 16 * 60
        run(self.eng.tick())
        run(self.eng.tick())
        self.assertEqual(self.eng._send_notification.await_count, 1)
        title, message = self.eng._send_notification.await_args.args
        self.assertEqual(title, "EnerGitte lader ikke")
        self.assertIn("Tag ladekablet ud af bilen og sæt det i igen", message)
        self.assertEqual(self.eng.live_state["chargers"]["chg1"]["fault"]["kind"], "no_current")
        # unplugging clears it, so the next plug-in can report again
        self.tel(ChargerState.DISCONNECTED, raw_mode="1")
        run(self.eng.tick())
        self.assertNotIn("chg1", self.eng.charger_faults)

    def test_toggle_guard(self) -> None:
        now = time.time()
        for _ in range(TOGGLE_MAX_COMMANDS):
            self.assertTrue(self.eng._command_budget_ok("chg1", now))
            self.eng._note_command("chg1", now)
        self.assertFalse(self.eng._command_budget_ok("chg1", now))
        self.assertTrue(self.eng._command_budget_ok("chg1", now + engine_mod.TOGGLE_WINDOW_S + 1))

    def test_notification_carries_icon_and_colour(self) -> None:
        eng = ChargingEngine(self.db, MagicMock())
        self.db.set_settings({"notify_targets": "notify.mobile_app_x, mobile_app_y", "ha_url": "http://ha:8123", "ha_token": "t"})
        sent = []

        class _HA(_FakeClient):
            async def post(self, url, **kw):
                sent.append((url, kw.get("json")))
                return _Resp(200, [])

        with patch.object(engine_mod.httpx, "AsyncClient", _HA):
            self.assertTrue(run(eng._send_notification("EnerGitte lader ikke", "Tag ladekablet ud")))
        self.assertEqual([u for u, _ in sent], ["http://ha:8123/api/services/notify/mobile_app_x",
                                                 "http://ha:8123/api/services/notify/mobile_app_y"])
        data = sent[0][1]["data"]
        self.assertEqual(data["notification_icon"], "mdi:ev-station")
        self.assertEqual(data["notification_icon_color"], "white")
        self.assertEqual(data["color"], "#16a34a")
        self.assertEqual(sent[0][1]["title"], "EnerGitte lader ikke")

    def test_late_energy_after_an_outage_stays_in_the_session(self) -> None:
        ch = self.db.list_rows("chargers")[0]
        veh = self.db.list_rows("vehicles")[0]
        active = self.db.add_session({"vehicle_id": "veh1", "charger_id": "chg1", "charger_name": "TH.Charger",
                                      "kwh": 0.716, "cost": 1.39, "start_soc": 35.0, "end_soc": 35.0})
        active["_last_energy"] = 0.716
        self.eng._active_sessions["chg1"] = active
        tel = ChargerTelemetry(state=ChargerState.PAUSED, energy_kwh=28.48, online=True)
        self.eng._track_session(ch, tel, veh, 1.0, None, 0.0, "DKK")
        self.assertAlmostEqual(self.eng._active_sessions["chg1"]["kwh"], 28.48, places=2)


if __name__ == "__main__":
    unittest.main()


class DeadlineAcrossDaylightSaving(unittest.TestCase):
    def test_ready_by_keeps_its_clock_time_over_the_dst_change(self) -> None:
        from datetime import time as dtime
        from zoneinfo import ZoneInfo
        from backend.core import plan as plan_core
        cph = ZoneInfo("Europe/Copenhagen")
        for now, utc_hour in ((datetime(2026, 3, 28, 22, 0, tzinfo=cph), 4), (datetime(2026, 10, 24, 22, 0, tzinfo=cph), 5)):
            d = plan_core.next_deadline(now, dtime(6, 15))
            self.assertEqual((d.hour, d.minute), (6, 15))
            self.assertEqual(d.astimezone(UTC).hour, utc_hour)


class ReadyByPerDay(unittest.TestCase):
    """Smart (billigst) with another ready-by time on single days."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.v = self.db.save_vehicle({"name": "Bil", "capacity_kwh": 75, "ready_by": "05:40", "soc": 20, "target_soc": 80,
                                       "plugged": True, "smart_days": {"6": "08:00", "5": "09:30:00", "9": "01:00", "1": "bad", "2": ""}})
        self.eng = ChargingEngine(self.db, MagicMock(slots=[]))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def plan(self, *at: int) -> datetime:
        from zoneinfo import ZoneInfo
        cph = ZoneInfo("Europe/Copenhagen")
        res = self.eng._plan_vehicle(self.db.get_row("vehicles", self.v["id"]), datetime(*at, tzinfo=cph))
        return datetime.fromisoformat(res["deadline"]).astimezone(cph)

    def test_only_valid_days_are_kept_and_other_saves_leave_them(self) -> None:
        self.assertEqual(self.v["smart_days"], {"6": "08:00", "5": "09:30"})
        self.db.save_vehicle({"charge_mode": "smart"}, self.v["id"])
        self.assertEqual(self.db.get_row("vehicles", self.v["id"])["smart_days"], {"6": "08:00", "5": "09:30"})

    def test_each_day_uses_its_own_time(self) -> None:
        self.assertEqual(self.plan(2026, 12, 12, 20, 0).strftime("%a %H:%M"), "Sun 08:00")
        self.assertEqual(self.plan(2026, 12, 13, 6, 0).strftime("%a %H:%M"), "Sun 08:00")   # past 05:40, before 08:00
        self.assertEqual(self.plan(2026, 12, 13, 20, 0).strftime("%a %H:%M"), "Mon 05:40")  # no own time: the normal one
        self.assertEqual(self.plan(2026, 12, 11, 20, 0).strftime("%a %H:%M"), "Sat 09:30")

    def test_week_plan_still_decides_when_it_is_on(self) -> None:
        self.db.save_vehicle({"week_plan_enabled": True, "week_plan": {"6": {"enabled": True, "ready_by": "10:00", "target_soc": 70}}}, self.v["id"])
        self.assertEqual(self.plan(2026, 12, 12, 20, 0).strftime("%a %H:%M"), "Sun 10:00")

    def test_without_own_times_nothing_changes(self) -> None:
        self.db.save_vehicle({"smart_days": {}}, self.v["id"])
        self.assertEqual(self.plan(2026, 12, 12, 20, 0).strftime("%a %H:%M"), "Sun 05:40")
