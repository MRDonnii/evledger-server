"""Planning fixes of 11 Dec 2026 (track B): charging power, LFP calibration, week plan, price cap, stale prices,
ready-by with seconds, no false "throttled" blocks, plan stability, waiting for prices and an honest status."""
import sys
import tempfile
import unittest
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _opt in ("websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())

from backend.core import plan as plan_core
from backend.core.plan import PriceSlot, TimelineSlot
from backend.db import Database
from backend.drivers.prices import PriceProvider
from backend.engine import ChargingEngine

CPH = ZoneInfo("Europe/Copenhagen")


def prices(start: datetime, hours: int, price_of=lambda t: 1.0, estimated=False) -> list[PriceSlot]:
    """15-min price slots from start (UTC) for hours."""
    out = []
    t = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    for _ in range(hours * 4):
        out.append(PriceSlot(t, t + timedelta(minutes=15), price_of(t.astimezone(CPH)), estimated))
        t += timedelta(minutes=15)
    return out


class _EngineCase(unittest.TestCase):
    max_current = 16.0

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.save_charger({"id": "chg1", "name": "Lader", "driver": "simulator", "enabled": 1, "phases": 3,
                              "max_current": self.max_current, "min_current": 6.0, "active_vehicle_id": "veh1"})
        self.db.save_vehicle({"id": "veh1", "name": "Bil", "model_key": "custom", "capacity_kwh": 57.5,
                              "chemistry": "nmc", "nmc_top_up": 0, "charge_mode": "smart", "target_soc": 80.0,
                              "min_soc": 20.0, "ready_by": "06:15", "soc": 50.0, "plugged": 1, "charging": 0}, "veh1")
        self.eng = ChargingEngine(self.db, MagicMock())
        # 20:00 local, evening: dear until 22, cheap at night
        self.now = datetime(2026, 12, 10, 20, 0, tzinfo=CPH)
        self.eng.prices.slots = prices(self.now - timedelta(hours=2), 30, self.night_prices)

    @staticmethod
    def night_prices(t: datetime) -> float:
        return 3.0 if 17 <= t.hour < 22 else (1.0 if t.hour < 6 or t.hour >= 22 else 2.0)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def vehicle(self, **changes):
        if changes:
            self.db.save_vehicle(changes, "veh1")
        return self.db.get_row("vehicles", "veh1")

    def plan(self, **changes):
        return self.eng._plan_vehicle(self.vehicle(**changes), self.now)


class ChargePower(_EngineCase):
    def test_nominal_power_from_charger_and_car(self) -> None:
        self.assertAlmostEqual(plan_core.nominal_power_kw(16, 3), 11.04)
        self.assertAlmostEqual(plan_core.nominal_power_kw(16, 3, car_max_kw=7.4), 7.4)
        self.assertAlmostEqual(plan_core.nominal_power_kw(16, 3, car_phases=1), 3.68)
        self.assertAlmostEqual(plan_core.nominal_power_kw(10, 3), 6.9)

    def test_conservative_default_and_slower_near_full(self) -> None:
        low = plan_core.plan_power_kw(20, 80, 11.04)
        high = plan_core.plan_power_kw(80, 100, 11.04)
        self.assertLess(low, 11.04)       # a car charges a little below the nominal power
        self.assertLess(high, low)        # and slower near full

    def test_learned_power_per_band(self) -> None:
        store = None
        for _ in range(plan_core.RATE_MIN_SAMPLES + 5):
            store = plan_core.learn_rate(store, 60.0, 10.5)
        powers = plan_core.band_powers(11.04, store)
        self.assertAlmostEqual(powers[1], 10.5, places=2)       # learned band 50-80
        self.assertAlmostEqual(powers[3], 11.04 * 0.80, places=2)  # no data above 90: the default
        # a learned power is never above what the charger can give
        for _ in range(50):
            store = plan_core.learn_rate(store, 10.0, 15.0)
        self.assertLessEqual(plan_core.band_powers(11.04, store)[0], 11.04)

    def test_plan_uses_the_charger_power_and_still_finishes_on_a_slow_charger(self) -> None:
        self.db.save_charger({"max_current": 10.0}, "chg1")  # 6.9 kW
        res = self.plan(soc=40.0, target_soc=100.0)
        self.assertLess(res["plan_power_kw"], 6.9)
        self.assertTrue(all(b["kw"] < 7.0 for b in res["blocks"]))
        # 60 % of 57.5 kWh / 0.9 at under 6.9 kW needs over 5.5 h: the plan has it all before 06:15
        hours = sum((datetime.fromisoformat(b["end"]) - datetime.fromisoformat(b["start"])).total_seconds()
                    for b in res["blocks"]) / 3600
        self.assertGreater(hours, 5.5)
        deadline = datetime.fromisoformat(res["deadline"])
        self.assertTrue(all(datetime.fromisoformat(b["end"]) <= deadline for b in res["blocks"]))
        self.assertTrue(res["reaches_target"])


class LfpCalibration(_EngineCase):
    def test_unknown_last_full_is_not_due_every_night(self) -> None:
        res = self.plan(chemistry="lfp", lfp_calibration_days=7, last_full_at=None, target_soc=80.0)
        self.assertFalse(res["lfp_calibration_due"])
        self.assertEqual(res["effective_target_soc"], 80.0)

    def test_due_after_the_interval_and_not_again_once_full(self) -> None:
        old = (self.now.astimezone(UTC) - timedelta(days=8)).isoformat()  # relative to the test clock, not the wall clock
        res = self.plan(chemistry="lfp", lfp_calibration_days=7, last_full_at=old, target_soc=80.0)
        self.assertTrue(res["lfp_calibration_due"])
        self.assertEqual(res["effective_target_soc"], 100.0)
        res = self.plan(soc=99.0)  # the car reached about 100 %
        self.assertIsNotNone(self.vehicle()["last_full_at"])
        self.assertNotEqual(self.vehicle()["last_full_at"], old)
        res = self.plan(soc=70.0)
        self.assertFalse(res["lfp_calibration_due"])
        self.assertEqual(res["effective_target_soc"], 80.0)


class WeekPlanAndReadyBy(_EngineCase):
    def test_smart_mode_keeps_the_week_plan(self) -> None:
        self.vehicle(week_plan_enabled=True, week_plan={"4": {"enabled": True, "ready_by": "05:30", "target_soc": 90}})
        self.vehicle(charge_mode="now")
        self.vehicle(charge_mode="smart")
        self.assertTrue(self.vehicle()["week_plan_enabled"])
        self.vehicle(week_plan_enabled=False)
        self.assertFalse(self.vehicle()["week_plan_enabled"])

    def test_ready_by_with_seconds(self) -> None:
        self.assertEqual(plan_core.parse_clock("05:40:00"), time(5, 40))
        self.assertEqual(plan_core.parse_clock("5:40"), time(5, 40))
        self.assertEqual(plan_core.parse_clock("garbage"), time(7, 0))
        res = self.plan(ready_by="05:40:00")
        self.assertEqual(datetime.fromisoformat(res["deadline"]).strftime("%H:%M"), "05:40")
        self.assertEqual(self.vehicle()["ready_by"], "05:40")  # stored without seconds

    def test_week_plan_day_with_seconds(self) -> None:
        # 10 Dec 2026 is a Thursday (3); Friday (4) 05:30:00
        res = self.plan(week_plan_enabled=True,
                        week_plan={"4": {"enabled": True, "ready_by": "05:30:00", "target_soc": 90}})
        self.assertEqual(datetime.fromisoformat(res["deadline"]).strftime("%a %H:%M"), "Fri 05:30")


class PriceCap(_EngineCase):
    def test_estimated_prices_are_judged_by_their_value(self) -> None:
        now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
        timeline = [TimelineSlot(now + timedelta(minutes=15 * i), now + timedelta(minutes=15 * (i + 1)), 0.8, True)
                    for i in range(40)]
        sched = plan_core.build_schedule(plan_core.ScheduleInput(
            mode=plan_core.MODE_PRICE_CAP, soc=50, target_soc=80, capacity_kwh=57.5, efficiency=0.9, power_kw=11,
            price_factor=1.0, timeline=timeline, price_cap=1.5, min_soc=20,
            constraints=(plan_core.Constraint(now + timedelta(hours=10), 80),)), now)
        self.assertGreater(sched.energy_kwh, 15)
        self.assertEqual(sched.over_cap_kwh, 0.0)

    def test_only_the_energy_needed_for_the_departure_goes_over_the_cap(self) -> None:
        # under the cap only 22-00 (2 h ≈ 21 kWh); the target needs ≈ 19 + more: the rest over the cap
        self.eng.prices.slots = prices(self.now - timedelta(hours=2), 30,
                                       lambda t: 1.0 if 22 <= t.hour < 24 else 2.5)
        res = self.plan(charge_mode="price_cap", price_cap=1.5, soc=20.0, target_soc=80.0)
        need = 60 * 57.5 / 100 / 0.9
        self.assertGreater(res["over_cap_kwh"], 0)
        self.assertLess(res["over_cap_kwh"], need - 15)  # most of it under the cap
        self.assertIn("undtagen", res["price_cap_text"])
        self.assertTrue(res["reaches_target"])

    def test_merging_never_pulls_energy_over_the_cap(self) -> None:
        start = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)
        self.eng.prices.slots = prices(start, 4, lambda t: 3.0 if t.astimezone(UTC).hour == 1 else 1.0)
        blocks = [
            {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(), "kwh": 10.0, "cost": 10.0},
            {"start": (start + timedelta(hours=2)).isoformat(), "end": (start + timedelta(hours=3)).isoformat(),
             "kwh": 10.0, "cost": 10.0},
        ]
        settings = {"plan_merge_gap_min": "60", "plan_merge_max_kr": "10"}
        self.assertEqual(len(self.eng._merge_plan_windows(blocks, settings, power_kw=10.0)), 1)  # merging stays
        self.assertEqual(len(self.eng._merge_plan_windows(blocks, settings, power_kw=10.0, cap=1.5)), 2)


class StalePrices(unittest.TestCase):
    def test_no_price_covering_now_is_unknown(self) -> None:
        p = PriceProvider()
        now = datetime(2026, 12, 11, 18, 0, tzinfo=UTC)
        p.slots = prices(now - timedelta(days=2), 24)
        self.assertIsNone(p.current_price(now))
        p.slots = prices(now - timedelta(hours=1), 4, lambda t: 2.25)
        self.assertEqual(p.current_price(now), 2.25)


class NoFalseThrottle(_EngineCase):
    def test_short_block_is_full_current_not_throttled(self) -> None:
        res = self.plan(soc=75.0, target_soc=80.0)  # a short block: the car's wake-up minutes are part of it
        self.assertTrue(res["blocks"])
        for blk in res["blocks"]:
            self.assertEqual(blk["amps"], 16)
            self.assertFalse(blk["throttled"])
            self.assertNotIn("reduced_amps", blk)
        amps, why = ChargingEngine._plan_block_amps(
            res["blocks"], datetime.fromisoformat(res["blocks"][0]["start"]).astimezone(UTC) + timedelta(minutes=1),
            6.0, 16.0)
        self.assertEqual((amps, why), (16.0, "plan: fuld strøm"))


class PlanStability(_EngineCase):
    def test_rule(self) -> None:
        t = datetime(2026, 12, 11, 3, 0, tzinfo=UTC)
        self.assertFalse(plan_core.new_plan_wins(20.0, 19.7, t, t))          # 0.30 kr: keep
        self.assertFalse(plan_core.new_plan_wins(100.0, 99.0, t, t))         # 1 kr but 1 %: keep
        self.assertTrue(plan_core.new_plan_wins(20.0, 19.0, t, t))           # 1 kr and 5 %: new
        self.assertTrue(plan_core.new_plan_wins(20.0, 20.03, t, t - timedelta(hours=1)))   # earlier, 3 øre more
        self.assertFalse(plan_core.new_plan_wins(20.0, 20.30, t, t - timedelta(hours=1)))  # earlier, 30 øre more
        self.assertTrue(plan_core.new_plan_wins(20.0, 19.9, t, t, min_kr=0, min_pct=0))  # thresholds off

    def test_prefers_the_window_that_finishes_first_among_equal_prices(self) -> None:
        now = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)
        timeline = [TimelineSlot(now + timedelta(minutes=15 * i), now + timedelta(minutes=15 * (i + 1)), 1.0, False)
                    for i in range(40)]
        args = dict(mode=plan_core.MODE_SMART, soc=70, target_soc=80, capacity_kwh=57.5, efficiency=0.9, power_kw=11,
                    price_factor=1.0, timeline=timeline, constraints=(plan_core.Constraint(now + timedelta(hours=10), 80),))
        late = plan_core.build_schedule(plan_core.ScheduleInput(**args), now)
        early = plan_core.build_schedule(plan_core.ScheduleInput(**args, prefer_early=True), now)
        self.assertLess(early.blocks[0].start, late.blocks[0].start)
        self.assertEqual(early.blocks[0].start, now)

    def test_a_small_price_change_keeps_the_plan_a_big_one_moves_it(self) -> None:
        first = self.plan(soc=60.0, target_soc=80.0)
        self.assertEqual(first["plan_source"], "new")
        start = first["blocks"][0]["start"]
        # new prices: one hour two hours later is 0.5 øre/kWh cheaper (saves well under 0.50 kr): the plan stays
        cheap_at = datetime.fromisoformat(start).astimezone(CPH) + timedelta(hours=2)
        self.eng.prices.slots = prices(self.now - timedelta(hours=2), 30,
                                       lambda t: self.night_prices(t) - (0.005 if t >= cheap_at else 0.0))
        again = self.plan()
        self.assertEqual(again["blocks"][0]["start"], start)
        # the night gets much cheaper later: the new plan
        self.eng.prices.slots = prices(self.now - timedelta(hours=2), 30,
                                       lambda t: self.night_prices(t) - (0.6 if t >= cheap_at else 0.0))
        moved = self.plan()
        self.assertEqual(moved["plan_source"], "new")
        self.assertNotEqual(moved["blocks"][0]["start"], start)

    def test_a_kept_plan_that_no_longer_reaches_the_target_is_replaced(self) -> None:
        first = self.plan(soc=60.0, target_soc=80.0)
        self.assertTrue(first["blocks"])
        res = self.plan(soc=30.0)  # far less in the battery than planned for: the old windows are too short
        self.assertEqual(res["plan_source"], "new")
        self.assertTrue(res["reaches_target"])

    def test_window_merging_stays(self) -> None:
        # two cheap periods with a short dear gap: one window
        self.eng.prices.slots = prices(self.now - timedelta(hours=2), 30,
                                       lambda t: 1.1 if (t.hour == 1 and t.minute < 30) else self.night_prices(t))
        res = self.plan(soc=20.0, target_soc=80.0)
        self.assertEqual(len(res["blocks"]), 1)


class WaitingForPrices(_EngineCase):
    def test_tomorrow_unknown_still_ready_in_time(self) -> None:
        # it is 10:00 and prices are only out until midnight
        self.now = datetime(2026, 12, 10, 10, 0, tzinfo=CPH)
        midnight = datetime(2026, 12, 11, 0, 0, tzinfo=CPH)
        self.eng.prices.slots = [s for s in prices(self.now - timedelta(hours=2), 30, self.night_prices)
                                 if s.end <= midnight.astimezone(UTC)]
        res = self.plan(soc=30.0, target_soc=80.0, ready_by="05:40")
        self.assertTrue(res["waiting_for_prices"])
        self.assertIn("morgendagens priser", res["prices_text"])
        self.assertTrue(res["reaches_target"])
        self.assertEqual(res["ready_text"], "Klar kl. 05:40")

    def test_no_prices_at_all_still_plans(self) -> None:
        self.eng.prices.slots = []
        res = self.plan(soc=30.0, target_soc=80.0)
        self.assertTrue(res["waiting_for_prices"])
        self.assertTrue(res["blocks"])
        self.assertTrue(res["reaches_target"])


class HonestStatus(_EngineCase):
    def test_ready_when_a_charge_is_planned(self) -> None:
        res = self.plan(soc=50.0, target_soc=80.0, ready_by="05:40")
        self.assertTrue(res["reaches_target"])
        self.assertEqual(res["ready_text"], "Klar kl. 05:40")
        self.assertEqual(res["shortfall_pct"], 0.0)

    def test_enough_when_no_charge_is_needed(self) -> None:
        res = self.plan(soc=85.0, target_soc=80.0, ready_by="05:40")
        self.assertTrue(res["reaches_target"])
        self.assertEqual(res["ready_text"], "Har nok til 05:40")

    def test_cannot_reach(self) -> None:
        self.now = datetime(2026, 12, 11, 3, 0, tzinfo=CPH)  # 2 h 40 min before 05:40: ~29 kWh at most
        res = self.plan(soc=10.0, target_soc=100.0, ready_by="05:40")
        self.assertFalse(res["reaches_target"])
        self.assertGreater(res["shortfall_pct"], 10)
        self.assertTrue(res["ready_text"].startswith("Når ikke målet – mangler ca. "))

    def test_off_mode_is_not_ready(self) -> None:
        res = self.plan(soc=50.0, target_soc=80.0, charge_mode="off")
        self.assertFalse(res["reaches_target"])
        self.assertEqual(res["ready_text"], "Når ikke målet – mangler ca. 30 %")


if __name__ == "__main__":
    unittest.main()


class LearnChargeRate(_EngineCase):
    def test_learns_only_at_full_current_with_fresh_data(self) -> None:
        from types import SimpleNamespace

        from backend.core.control import ChargerState
        v = self.vehicle(soc=60.0, last_api_sync=datetime.now(UTC).isoformat())
        tel = SimpleNamespace(online=True, state=ChargerState.CHARGING, power_w=10200.0, setpoint_a=16.0)
        for i in range(plan_core.RATE_MIN_SAMPLES):
            self.eng._learn_charge_rate("chg1", v, tel, "scheduled_charging", 16.0, False, 1000.0 + i)
        self.assertAlmostEqual(self.eng._rate_cache["veh1"]["1"]["kw"], 10.2, places=2)
        self.assertEqual(self.eng._rate_cache["veh1"]["1"]["n"], plan_core.RATE_MIN_SAMPLES)
        self.assertIsNotNone(self.db.get_archive("charge_rate:veh1"))
        # a planned lower current, a fuse limit or an old SoC teaches nothing
        self.eng._learn_charge_rate("chg1", v, SimpleNamespace(**{**tel.__dict__, "setpoint_a": 8.0}),
                                    "scheduled_charging", 16.0, False, 2000.0)
        self.eng._learn_charge_rate("chg1", v, tel, "scheduled_charging", 16.0, True, 2001.0)
        old = self.vehicle(last_api_sync=(datetime.now(UTC) - timedelta(hours=1)).isoformat())
        self.eng._learn_charge_rate("chg1", old, tel, "scheduled_charging", 16.0, False, 2002.0)
        self.assertEqual(self.eng._rate_cache["veh1"]["1"]["n"], plan_core.RATE_MIN_SAMPLES)
        # the plan now uses the learned power in that band
        self.db.set_archive("charge_rate:veh1", self.eng._rate_cache["veh1"])
        res = self.plan(soc=55.0, target_soc=78.0)
        self.assertAlmostEqual(res["plan_power_kw"], 10.2, places=1)
        self.assertTrue(res["plan_power_learned"])
