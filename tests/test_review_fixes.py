"""Charging-safety fixes from the code review of v0.25.52.

1. A cached/asleep/offline "car is charging" never counts as fresh (it blocked every command); a lasting
   "car_disagrees" is told once.
2. A one-time trip does not hide the ordinary departures before it.
3. A running plan is restored only for the same departure; a deadline-guard hold follows a moved departure.
4. The week strategy never skips the next departure.
5. One failing car or charger does not stop the control of the others (and is told once).
6. Restart: the controller knows the window it started; the guard's 15-min allowances survive; a stop held back by the
   start-up grace is not recorded as sent.
"""
import asyncio
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
for _opt in ("websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())

from backend.core.control import Action, ChargerState, Controller, Event  # noqa: E402
from backend.db import Database  # noqa: E402
from backend.drivers import vehicles as vehicles_mod  # noqa: E402
from backend.drivers.chargers import ChargerTelemetry  # noqa: E402
from backend.drivers.vehicles import HaBridgeVehicleDriver, VehicleTelemetry, _asleep_telemetry  # noqa: E402
from backend.engine import ChargingEngine  # noqa: E402
from test_plan_bigfix import CPH, _EngineCase, prices  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class _CarDriver:
    supports_commands = False

    def __init__(self, tel: VehicleTelemetry) -> None:
        self.tel = tel

    async def poll(self) -> VehicleTelemetry:
        return self.tel


class _EngineBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.save_charger({"id": "chg1", "name": "Lader", "driver": "simulator", "enabled": 1, "phases": 3,
                              "max_current": 16.0, "min_current": 6.0, "active_vehicle_id": "veh1"})
        self.db.save_vehicle({"id": "veh1", "name": "Bil", "model_key": "custom", "capacity_kwh": 57.5,
                              "chemistry": "nmc", "charge_mode": "now", "target_soc": 80.0, "min_soc": 20.0,
                              "ready_by": "06:15", "soc": 50.0, "plugged": 1, "charging": 0}, "veh1")
        self.eng = ChargingEngine(self.db, MagicMock())
        self.eng.prices.refresh_if_due = AsyncMock()
        self.eng.prices.current_price = MagicMock(return_value=1.5)
        self.eng.prices.all_slots = MagicMock(return_value=[])
        self.eng.send_vehicle_command = AsyncMock(return_value={"ok": True})
        self.eng._send_notification = AsyncMock(return_value=True)
        self.drv = self.charger_driver()
        self.eng.charger_drivers["chg1"] = self.drv
        ctrl = self.eng.controllers["chg1"] = Controller()
        ctrl.last_desired = True
        ctrl.desired_since = datetime.now(UTC) - timedelta(minutes=2)
        self.t = [1_000_000.0]
        self.eng.governor.clock = lambda: self.t[0]
        self.eng._online_since["chg1"] = time.time() - 600

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def charger_driver(state=ChargerState.READY, **kw) -> MagicMock:
        drv = MagicMock()
        drv.set_current = AsyncMock(return_value=True)
        drv.start = AsyncMock(return_value=True)
        drv.stop = AsyncMock(return_value=True)
        drv.last_error = ""
        base = dict(state=state, power_w=0.0, current_a=0.0, phases=3, online=True, setpoint_a=16.0, raw_mode="2")
        base.update(kw)
        drv.poll = AsyncMock(return_value=ChargerTelemetry(**base))
        return drv

    def with_car_api(self, tel: VehicleTelemetry) -> None:
        self.db.save_vehicle({"api_driver": "tesla_fleet"}, "veh1")
        self.eng.vehicle_drivers["veh1"] = _CarDriver(tel)

    def notified(self) -> list[str]:
        return [c.args[0] for c in self.eng._send_notification.await_args_list]


# ------------------------------------------------------------------------------------------- 1. stale car "charging"
class StaleCarCharging(_EngineBase):
    def test_asleep_snapshot_carries_no_live_read_time(self) -> None:
        live = VehicleTelemetry(soc=60.0, plugged=True, charging=True, online=True, awake=True, read_at=time.time())
        snap = _asleep_telemetry(live)
        self.assertTrue(snap.charging)  # (the UI still shows what the car last said)
        self.assertFalse(snap.awake)
        self.assertIsNone(snap.read_at)

    def test_ha_bridge_charging_is_as_old_as_the_entity_report(self) -> None:
        old = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
        states = {"sensor.soc": {"state": "61", "last_updated": old},
                  "binary_sensor.charging": {"state": "on", "last_reported": old, "last_updated": old}}

        class _Client:
            def __init__(self, *a, **kw) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, **kw):
                resp = MagicMock()
                body = states.get(url.rsplit("/", 1)[-1])
                resp.status_code = 200 if body else 404
                resp.json = MagicMock(return_value=body)
                return resp

        drv = HaBridgeVehicleDriver("http://ha.invalid", "tok", {"soc_entity": "sensor.soc",
                                                                 "charging_entity": "binary_sensor.charging"})
        with patch.object(vehicles_mod.httpx, "AsyncClient", _Client):
            tel = run(drv.poll())
        self.assertTrue(tel.charging)
        self.assertAlmostEqual(tel.read_at, datetime.fromisoformat(old).timestamp(), delta=1)
        self.eng._note_car_read("veh1", tel)
        self.db.save_vehicle({"api_driver": "ha_bridge", "charging": 1,
                              "last_api_sync": datetime.now(UTC).isoformat()}, "veh1")
        self.assertFalse(self.eng._car_says_charging(self.db.get_row("vehicles", "veh1"), datetime.now(UTC)))

    def test_only_a_live_read_of_an_awake_car_counts(self) -> None:
        self.db.save_vehicle({"api_driver": "tesla_fleet", "charging": 1,
                              "last_api_sync": datetime.now(UTC).isoformat()}, "veh1")
        v = self.db.get_row("vehicles", "veh1")
        now = datetime.now(UTC)
        self.assertFalse(self.eng._car_says_charging(v, now))  # a stored "charging" alone is not a live read
        live = VehicleTelemetry(soc=60.0, charging=True, online=True, awake=True, read_at=time.time())
        self.eng._note_car_read("veh1", live)
        self.assertTrue(self.eng._car_says_charging(v, now))
        self.eng._note_car_read("veh1", _asleep_telemetry(live))  # asleep / offline (408)
        self.assertFalse(self.eng._car_says_charging(v, now))
        self.eng._note_car_read("veh1", VehicleTelemetry(soc=60.0, charging=True, online=True, awake=True,
                                                         read_at=time.time() - 1000))
        self.assertFalse(self.eng._car_says_charging(v, now))  # older than CAR_CHARGING_FRESH_S

    def test_car_lost_connection_while_charging_does_not_block_the_next_start(self) -> None:
        # the car fell asleep / offline while it was charging; its cached "charging" must not hold back the start
        live = VehicleTelemetry(soc=50.0, plugged=True, charging=True, online=True, awake=True, read_at=time.time())
        self.with_car_api(_asleep_telemetry(live))
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)
        self.assertNotIn("chg1", self.eng._stale_since)

    def test_awake_car_that_charges_while_the_cloud_shows_ready_gets_no_start(self) -> None:
        # 9 Dec 2026 still covered: a live read of the awake car says charging, the charger cloud shows ready/0 W
        self.with_car_api(VehicleTelemetry(soc=50.0, plugged=True, charging=True, online=True, awake=True,
                                           read_at=time.time()))
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 0)
        self.assertEqual(self.eng._evl_last.get("stale:chg1"), "car_disagrees")

    def test_lasting_disagreement_is_told_once(self) -> None:
        ch = self.db.get_row("chargers", "chg1")
        v = self.db.get_row("vehicles", "veh1")
        tel = ChargerTelemetry(state=ChargerState.READY, online=True)
        now_ts = time.time()
        self.eng._stale_since["chg1"] = now_ts - 1000
        self.eng._evl_last["stale:chg1"] = "car_disagrees"
        for _ in range(3):
            run(self.eng._check_charge_fault(ch, v, tel, True, now_ts, False, car_charging=True))
        self.assertEqual(self.notified(), ["Bil og Lader er uenige"])


# -------------------------------------------------------------------------------------------- 2.-4. plan deadlines
class TripDoesNotHideDays(_EngineCase):
    def test_daily_departure_before_a_trip_is_met_and_the_trip_too(self) -> None:
        now = datetime(2026, 12, 10, 20, 0, tzinfo=CPH)  # Thursday; only Sunday night is cheap
        self.eng.prices.slots = prices(now - timedelta(hours=2), 24 * 4,
                                       lambda t: 0.4 if (t.weekday() == 6 and t.hour < 6) else 1.5)
        v = self.vehicle(ready_by="07:00", target_soc=80.0, soc=25.0,
                         one_time_deadline="2026-12-13T10:00:00+01:00", one_time_target_soc=90)
        r = self.eng._plan_vehicle(v, now)
        self.assertTrue(r["deadline"].startswith("2026-12-13T10:00"))  # the trip is still the one shown

        def kwh_by(limit: datetime) -> float:  # (a window charges from its start at its power until its kWh are in)
            total = 0.0
            for b in r["blocks"]:
                hours = (min(datetime.fromisoformat(b["end"]), limit) - datetime.fromisoformat(b["start"])).total_seconds()
                total += min(float(b["kwh"]), max(0.0, hours / 3600.0) * float(b["kw"]))
            return total
        friday = datetime(2026, 12, 11, 7, 0, tzinfo=CPH)
        self.assertGreaterEqual(kwh_by(friday), (80 - 25) / 100 * 57.5 / 0.9 - 0.5)
        self.assertGreaterEqual(kwh_by(datetime(2026, 12, 13, 10, 0, tzinfo=CPH)), (90 - 25) / 100 * 57.5 / 0.9 - 0.5)

    def test_ordinary_deadlines_follow_the_week_plan(self) -> None:
        now = datetime(2026, 12, 10, 20, 0, tzinfo=CPH)
        v = self.vehicle(week_plan_enabled=1, week_plan={"4": {"enabled": True, "ready_by": "06:00", "target_soc": 70},
                                                         "5": {"enabled": False}})
        got = ChargingEngine._ordinary_deadlines(v, now, datetime(2026, 12, 13, 10, 0, tzinfo=CPH))
        self.assertEqual(got, [(datetime(2026, 12, 11, 6, 0, tzinfo=CPH), 70.0)])


class RestoreOnlySameDeparture(_EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.eng.prices.slots = prices(datetime(2026, 12, 10, 19, 0, tzinfo=CPH), 30,
                                       lambda t: 0.5 if t.hour == 22 or 5 <= t.hour < 7 else 3.0)
        self.eng._plan_vehicle(self.vehicle(ready_by="07:00", soc=30.0), datetime(2026, 12, 10, 21, 0, tzinfo=CPH))

    def test_same_departure_is_restored(self) -> None:
        r = self.eng._plan_vehicle(self.vehicle(), datetime(2026, 12, 10, 22, 10, tzinfo=CPH))
        self.assertEqual(r["plan_source"], "restored")

    def test_moved_departure_plans_again(self) -> None:
        r = self.eng._plan_vehicle(self.vehicle(smart_days={"4": "05:00"}), datetime(2026, 12, 10, 22, 10, tzinfo=CPH))
        self.assertEqual(r["plan_source"], "new")
        self.assertTrue(r["deadline"].startswith("2026-12-11T05:00"))


class RestoreBeforeATrip(_EngineCase):
    """A running plan before a trip is restored when it was made for the same departures (start/stop only at window
    edges), and planned again when an ordinary day before the trip changed."""

    def setUp(self) -> None:
        super().setUp()
        self.eng.prices.slots = prices(datetime(2026, 12, 10, 18, 0, tzinfo=CPH), 24 * 4, lambda t: 1.5)
        self.vehicle(ready_by="07:00", target_soc=80.0, soc=25.0,
                     one_time_deadline="2026-12-13T10:00:00+01:00", one_time_target_soc=90)

    def plan_at(self, when: datetime, **changes):
        return self.eng._plan_vehicle(self.vehicle(**changes), when)

    def test_running_block_is_restored_with_an_ordinary_day_before_the_trip(self) -> None:
        first = self.plan_at(datetime(2026, 12, 10, 20, 0, tzinfo=CPH))
        self.assertEqual(first["plan_source"], "new")
        r = self.plan_at(datetime(2026, 12, 10, 20, 30, tzinfo=CPH))
        self.assertEqual(r["plan_source"], "restored")
        self.assertEqual(r["blocks"][0]["start"], first["blocks"][0]["start"])

    def test_changed_ordinary_day_plans_again(self) -> None:
        self.plan_at(datetime(2026, 12, 10, 20, 0, tzinfo=CPH))
        r = self.plan_at(datetime(2026, 12, 10, 20, 30, tzinfo=CPH), smart_days={"4": "06:00"})
        self.assertEqual(r["plan_source"], "new")

    def test_restored_after_the_first_ordinary_departure_has_passed(self) -> None:
        first = self.plan_at(datetime(2026, 12, 11, 6, 0, tzinfo=CPH))  # Friday 07:00 is the first ordinary departure
        self.assertTrue(any(datetime.fromisoformat(b["end"]) > datetime(2026, 12, 11, 7, 30, tzinfo=CPH)
                            for b in first["blocks"]))
        r = self.plan_at(datetime(2026, 12, 11, 7, 30, tzinfo=CPH))
        self.assertEqual(r["plan_source"], "restored")

    def test_plan_saved_without_its_departures_is_not_restored_before_a_trip(self) -> None:
        self.plan_at(datetime(2026, 12, 10, 20, 0, tzinfo=CPH))
        saved = dict(self.db.get_archive("active_plan:veh1"))
        saved.pop("constraints")  # (an older version)
        self.db.set_archive("active_plan:veh1", saved)
        self.assertEqual(self.plan_at(datetime(2026, 12, 10, 20, 30, tzinfo=CPH))["plan_source"], "new")


class WeekStrategyKeepsTheNextDeparture(_EngineCase):
    def test_strategy_day_that_is_the_next_departure_is_not_skipped(self) -> None:
        now = datetime(2026, 12, 10, 23, 50, tzinfo=CPH)  # Thursday 23:50, the cheap day is Friday
        self.eng.prices.slots = prices(now - timedelta(hours=2), 30, lambda t: 1.0)
        adv = {"enabled": True, "action": "wait", "cheapest_option": {"date": "2026-12-11"},
               "safe_option": {"date": "2026-12-11"}}
        r = self.eng._plan_vehicle(self.vehicle(ready_by="05:40", plan_strategy="week_cheapest", soc=30.0), now,
                                   commute_advice=adv)
        self.assertTrue(r["deadline"].startswith("2026-12-11T05:40"), r["deadline"])


class GuardHoldFollowsMovedDeparture(_EngineBase):
    def test_hold_ends_at_the_new_departure_not_the_old(self) -> None:
        now = datetime.now(UTC)
        old, new = now + timedelta(hours=1), now + timedelta(hours=3)
        self.eng._plug_id["chg1"] = "plug-1"
        self.eng._set_deadline_state("chg1", fired=(now - timedelta(hours=1)).isoformat(), hold=True,
                                     deadline=old.isoformat())
        ch = self.db.get_row("chargers", "chg1")
        v = self.db.get_row("vehicles", "veh1")
        tel = ChargerTelemetry(state=ChargerState.CHARGING, power_w=11000.0, online=True)
        args = dict(ch=ch, vehicle=v, v_live={"deadline": new.isoformat()}, tel=tel, mode="smart",
                    status_text="deadline_guard", car_full=False, max_a=16.0, phases=3, dry_run=False)
        self.assertTrue(self.eng._deadline_guard(**args, now=now, now_ts=now.timestamp()))
        later = old + timedelta(minutes=5)  # past the old departure, before the new one: still held
        self.assertTrue(self.eng._deadline_guard(**args, now=later, now_ts=later.timestamp()))
        self.assertEqual(self.eng._deadline_state("chg1")["deadline"], new.isoformat())


# ------------------------------------------------------------------------------------------------ 5. isolation
class OneFaultDoesNotStopTheOthers(_EngineBase):
    def setUp(self) -> None:
        super().setUp()
        self.db.save_charger({"id": "chg2", "name": "Lader 2", "driver": "simulator", "enabled": 1, "phases": 3,
                              "max_current": 16.0, "min_current": 6.0, "active_vehicle_id": "veh2"})
        self.db.save_vehicle({"id": "veh2", "name": "Bil 2", "model_key": "custom", "capacity_kwh": 57.5,
                              "chemistry": "nmc", "charge_mode": "now", "target_soc": 80.0, "min_soc": 20.0,
                              "ready_by": "06:15", "soc": 50.0, "plugged": 1, "charging": 0}, "veh2")
        self.eng.reload_drivers()
        self.eng.charger_drivers["chg1"] = self.drv
        self.drv2 = self.charger_driver()
        self.eng.charger_drivers["chg2"] = self.drv2
        for cid in ("chg1", "chg2"):
            ctrl = self.eng.controllers[cid]
            ctrl.last_desired = True
            ctrl.desired_since = datetime.now(UTC) - timedelta(minutes=2)
        self.eng._online_since["chg2"] = time.time() - 600

    def test_a_failing_charger_leaves_the_other_charging(self) -> None:
        real = self.eng._detect_replug

        def detect(ch, tel, now_ts):
            if ch["id"] == "chg2":
                raise RuntimeError("boom")
            return real(ch, tel, now_ts)
        self.eng._detect_replug = detect
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)
        self.assertEqual(self.drv2.start.await_count, 0)
        self.assertEqual(self.notified(), ["Lader 2: fejl i EV Ledger"])

    def test_a_failing_car_leaves_the_other_charging(self) -> None:
        real = self.eng._plan_vehicle

        def plan(v, now_local, commute_advice=None):
            if v["id"] == "veh2":
                raise ValueError("bad data")
            return real(v, now_local, commute_advice=commute_advice)
        self.eng._plan_vehicle = plan
        for _ in range(3):
            run(self.eng.tick())
        self.assertEqual(self.drv.start.await_count, 1)
        self.assertEqual(self.drv2.start.await_count, 0)  # its car has no plan: nothing is sent to its charger
        self.assertIn("Bil 2: fejl i EV Ledger", self.notified())
        self.assertEqual(self.notified().count("Bil 2: fejl i EV Ledger"), 1)


# --------------------------------------------------------------------------------------------------- 6. restart
class RestartState(_EngineBase):
    def test_window_started_before_a_restart_is_still_ours(self) -> None:
        self.eng._set_edge("chg1", start="blk:2026-12-12T01:00:00+00:00", stopped=None,
                           start_end=(datetime.now(UTC) + timedelta(hours=2)).isoformat())
        ctrl = self.eng.controllers["chg1"] = Controller()
        self.eng._restore_control_state("chg1", datetime.now(UTC))
        self.assertEqual(ctrl.last_command, Action.START)
        # a brief 0 W and charging again is not a start from the app (it charged on past the window)
        t = datetime.now(UTC)
        events = []
        for s, st in [(0, ChargerState.CHARGING), (60, ChargerState.PAUSED), (90, ChargerState.CHARGING),
                      (400, ChargerState.CHARGING), (800, ChargerState.CHARGING)]:
            events.append(ctrl.observe(st, t + timedelta(seconds=s)))
        self.assertNotIn(Event.MANUAL_START, events)

    def test_a_stopped_or_ended_window_is_not_seeded(self) -> None:
        self.eng._set_edge("chg1", start="blk:x", stopped="blk:x|plan")
        ctrl = self.eng.controllers["chg1"] = Controller()
        self.eng._restore_control_state("chg1", datetime.now(UTC))
        self.assertEqual(ctrl.last_command, Action.NONE)
        self.eng._set_edge("chg1", start="blk:y", stopped=None,
                           start_end=(datetime.now(UTC) - timedelta(minutes=1)).isoformat())
        self.eng._restore_control_state("chg1", datetime.now(UTC))
        self.assertEqual(ctrl.last_command, Action.NONE)

    def test_guard_allowances_survive_a_restart(self) -> None:
        self.eng._plug_id["chg1"] = "plug-1"
        self.eng._set_edge("chg1")
        ch = self.db.get_row("chargers", "chg1")
        v = self.db.get_row("vehicles", "veh1")
        tel = ChargerTelemetry(state=ChargerState.READY, online=True)
        now = datetime.now(UTC)
        wanted = now - timedelta(minutes=10)
        self.eng._deadline_guard(ch, v, {"deadline": (now + timedelta(hours=8)).isoformat()}, tel, "smart", "waiting",
                                 False, 16.0, 3, now, now.timestamp(), False, wanted_since=wanted)
        idle = self.eng._idle_since["chg1"]
        # a new process
        eng2 = ChargingEngine(self.db, MagicMock())
        eng2._restore_control_state("chg1", now + timedelta(minutes=1))
        self.assertEqual(eng2._idle_since.get("chg1"), idle)
        self.assertTrue(eng2.controllers["chg1"].last_desired)
        self.assertEqual(eng2.controllers["chg1"].desired_since, wanted)

    def test_a_stop_held_back_by_the_startup_grace_is_not_recorded_as_sent(self) -> None:
        self.eng.charger_drivers["chg1"] = self.drv = self.charger_driver(ChargerState.CHARGING, power_w=11000.0,
                                                                          raw_mode="3")
        # Smart, dear now and cheap later: the plan waits (a stop the start-up grace holds back)
        now_local = datetime.now(CPH)
        self.eng.prices.slots = prices(now_local - timedelta(hours=1), 24,
                                       lambda t: 3.0 if t < now_local + timedelta(hours=4) else 0.5)
        self.db.save_vehicle({"charge_mode": "smart", "soc": 50.0,
                              "ready_by": (now_local + timedelta(hours=14)).strftime("%H:%M")}, "veh1")
        ctrl = self.eng.controllers["chg1"]
        ctrl.note_own_start(datetime.now(UTC) - timedelta(minutes=30))
        ctrl.state = ChargerState.CHARGING
        self.eng._startup_grace_until = time.time() + 25.0
        run(self.eng.tick())
        self.assertEqual(self.drv.stop.await_count, 0)
        self.assertEqual(ctrl.last_command, Action.START)
        self.eng._startup_grace_until = 0.0
        run(self.eng.tick())
        self.assertEqual(self.drv.stop.await_count, 1)  # right after the grace, not ~2 min later


if __name__ == "__main__":
    unittest.main()
