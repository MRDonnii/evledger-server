"""Whole nights through the real engine and the real Zaptec driver (tests/night_sim.py), with the faults that hit
real nights: Zaptec cloud outage, 429, a container restart, a car that takes no current, prices that change.

The two cars are modelled on the real plans of 9-10 Dec 2026: a 57.5 kWh LFP car in "Lad nu" to 100 % by 06:15 and a
75 kWh NMC car in "smart" to 80 % by 05:40 (its own limit 80 %), both behind a Zaptec that needs authorisation.
Each night must give one start and at most one stop, the current only as the plan says, and a car at its target.
"""
import logging
import unittest

from night_sim import Car, Night

TICK = 60.0  # the real loop runs every 10 s (the full rehearsal ran at 10 s); 60 s keeps the suite quick


def lfp_now(**kw) -> Night:
    car = {**dict(capacity_kwh=57.5, displayed_soc=65.0, gap=2.0, limit=100.0), **kw.pop("car", {})}
    return Night(name="Bil A", mode=kw.pop("mode", "now"), target=100, ready_by="06:15", chemistry="lfp",
                 car=Car(**car), tick_s=TICK, **kw)


def nmc_smart(**kw) -> Night:
    car = {**dict(capacity_kwh=75.0, displayed_soc=52.0, gap=2.0, limit=80.0, max_kw=10.7), **kw.pop("car", {})}
    kw.setdefault("start_local", "2026-12-09T22:00:00")
    kw.setdefault("plug_local", "2026-12-09T22:10:00")
    return Night(name="Bil B", mode=kw.pop("mode", "smart"), target=80, ready_by="05:40", chemistry="nmc",
                 car=Car(**car), tick_s=TICK, **kw)


def _set(attr, value):
    def f(n):
        obj, name = (n.cloud, attr) if hasattr(n.cloud, attr) else (n.car, attr)
        setattr(obj, name, value)
    return f


class NightRehearsal(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.WARNING)  # a whole night of engine log lines
        self.addCleanup(logging.disable, logging.NOTSET)

    def check_normal(self, n: Night) -> None:
        self.assertEqual(len(n.starts()), 1, n.commands())
        self.assertLessEqual(len(n.stops()), 1, n.commands())
        self.assertEqual(n.current_changes(), [])
        self.assertTrue(n.reached(), f"{n.car.displayed_soc:.1f} % at departure")

    def test_lfp_car_charge_now_one_start_and_full_by_morning(self) -> None:
        n = lfp_now().run()
        self.check_normal(n)
        self.assertEqual(n.notifications, [])

    def test_nmc_car_smart_one_window_one_start(self) -> None:
        n = nmc_smart().run()
        self.check_normal(n)
        self.assertEqual(n.notifications, [])

    def test_car_wakes_slowly_and_reports_a_lower_soc_than_it_shows(self) -> None:
        n = nmc_smart(car={"wake_min": 12.0, "gap": 3.0}).run()
        self.check_normal(n)
        self.assertEqual(n.notifications, [])

    def test_two_hour_cloud_outage_mid_session_sends_nothing_and_tells_once_over_a_restart(self) -> None:
        n = nmc_smart(events={"03:00": _set("cloud_down", True), "03:30": lambda x: x.restart(),
                              "05:00": _set("cloud_down", False)}).run()
        self.check_normal(n)
        self.assertEqual([t for _, t, _ in n.notifications], ["Laderen har mistet forbindelsen"])

    def test_outage_over_the_window_start_gives_no_commands_until_fresh_data(self) -> None:
        n = nmc_smart(events={"02:00": _set("cloud_down", True), "04:00": _set("cloud_down", False)}).run()
        self.assertEqual(len(n.starts()), 1)
        self.assertGreaterEqual(n.starts()[0][0], "04:01")  # first command only after a minute of fresh data
        self.assertLessEqual(len(n.stops()), 1)

    def test_429_at_the_window_start_delays_the_one_start(self) -> None:
        n = nmc_smart(events={"02:30": _set("ratelimit_next", 3)}).run()
        self.check_normal(n)

    def test_restart_mid_window_sends_nothing_new(self) -> None:
        for at in ("02:30", "03:15"):
            with self.subTest(at=at):
                n = nmc_smart(events={at: lambda x: x.restart()}).run()
                self.check_normal(n)

    def test_price_change_at_a_quarter_boundary(self) -> None:
        from dataclasses import replace
        from datetime import UTC, datetime

        def shift(k):
            def f(n):
                cut = datetime.now(UTC)
                sl = n.eng.prices.slots
                n.prices = n.eng.prices.slots = [replace(x, price=sl[i + k].price) if x.start >= cut and 0 <= i + k < len(sl)
                                                 else x for i, x in enumerate(sl)]
            return f

        for at, k in (("22:30", 8), ("22:30", -8), ("03:00", -4)):
            with self.subTest(at=at, shift=k):
                self.check_normal(nmc_smart(events={at: shift(k)}).run())

    def test_a_charge_now_window_planned_again_is_not_started_again(self) -> None:
        # The car's SoC never reaches EV Ledger (car API down): "Lad nu" re-plans a new window each time the old one
        # runs out. 0.25.38 sent ResumeCharging to the full car every ~2 h; a re-planned window is the same window.
        n = lfp_now(car={"soc_report_s": 1e9}).run()
        self.assertEqual(len(n.starts()), 1, n.commands())
        self.assertEqual(n.stops(), [])

    def test_only_the_plan_sets_the_current(self) -> None:
        n = lfp_now()
        n.cloud.setpoint = 6.0  # left at 6 A by an old version
        n.run()
        self.assertEqual([c for _, c in n.current_changes()], ['chargers/z1/update {"maxChargeCurrent": 16.0}'])
        self.assertEqual(len(n.starts()), 1)

    # ---- the deadline guard: fail-safe towards charging
    def test_guard_starts_a_car_whose_start_was_lost(self) -> None:
        n = nmc_smart(events={"02:00": _set("drop_next_start", 1)}).run()
        self.assertEqual(len(n.starts()), 2, n.commands())  # the plan's start (lost) and the guard's one start
        self.assertEqual(n.stops(), [])
        self.assertTrue(n.reached())
        self.assertEqual([m for _, _, m in n.notifications if "startet" in m],
                         ["Bilen var ikke i gang – jeg har startet ladningen nu."])
        self.assertFalse(any("kunne ikke" in m for _, _, m in n.notifications))

    def test_guard_start_survives_a_restart_and_is_not_stopped(self) -> None:
        n = nmc_smart(events={"02:00": _set("drop_next_start", 1), "03:20": lambda x: x.restart()}).run()
        self.assertEqual(len(n.starts()), 2, n.commands())
        self.assertEqual(n.stops(), [])
        self.assertTrue(n.reached())

    def test_guard_gives_one_start_then_one_message_and_no_more(self) -> None:
        for make in (lfp_now, nmc_smart):
            with self.subTest(car=make.__name__):
                n = make(car={"accepts": False}).run()
                self.assertLessEqual(len(n.starts()), 2, n.commands())
                msgs = [m for _, _, m in n.notifications]
                self.assertEqual(msgs.count("Bilen var ikke i gang – jeg har startet ladningen nu."), 1)
                self.assertEqual(msgs.count("Ladningen kunne ikke startes – tag kablet ud og sæt det i igen."), 1)
                self.assertLessEqual(len(n.notifications), 3)

    def test_guard_does_not_pre_empt_a_late_plan_window(self) -> None:
        # Cheap hours late in the night: the plan's own window starts close to the last moment; the guard must
        # leave it alone (no early start, no "was not charging" message).
        from dataclasses import replace
        from datetime import UTC, datetime

        def late(n):
            cut = datetime.now(UTC)
            sl = n.eng.prices.slots
            n.prices = n.eng.prices.slots = [replace(x, price=sl[i - 8].price) if x.start >= cut and i >= 8 else x
                                             for i, x in enumerate(sl)]
        n = nmc_smart(events={"22:30": late}).run()
        self.check_normal(n)
        self.assertEqual(n.notifications, [])


    # ---- 9 Dec 2026: the Zaptec cloud showed "ready, 0 W" for hours while the car charged at 11 kW. The car's own
    # fresh "charging" is the authority: no start/authorise on top of a charging car, no false "lader ikke".
    # A disagreement that lasts while the plan wants charging is told once (no commands are sent meanwhile).
    DISAGREE = "Bil B og Laderen er uenige"

    def test_cloud_stuck_at_ready_while_the_car_charges_sends_nothing_more(self) -> None:
        n = nmc_smart(events={"03:20": lambda n: n.cloud.stick("2", 0.0)}).run()
        self.check_normal(n)
        self.assertEqual([t for _, t, _ in n.notifications], [self.DISAGREE])

    def test_cloud_stuck_at_ready_from_the_window_start(self) -> None:
        # the plan's one start reaches the charger, but the cloud never shows it: one start, no guard start on top
        n = nmc_smart(events={"02:40": lambda n: n.cloud.stick("2", 0.0)}).run()
        self.check_normal(n)
        self.assertEqual([t for _, t, _ in n.notifications], [self.DISAGREE])

    def test_cloud_stuck_at_ready_far_below_target_no_guard_start(self) -> None:
        # a low car whose deadline guard is armed for most of the night (like Gokarten 9-10 Dec at 31 %)
        n = nmc_smart(car={"displayed_soc": 33.0}, start_local="2026-12-09T16:00:00", plug_local="2026-12-09T16:17:00",
                      events={"16:29": lambda n: n.db.save_vehicle({"session_target_soc": 100.0}, "car"),
                              "00:30": lambda n: n.cloud.stick("2", 0.0)}).run()
        self.assertEqual(len(n.starts()), 1, n.commands())
        self.assertEqual(n.stops(), [])
        self.assertEqual(n.current_changes(), [])
        self.assertGreaterEqual(n.car.displayed_soc, 79.4)
        # the car's own limit (80 %) is below the target for this time (100 %) and EV Ledger cannot change it here: told
        # once, instead of the car silently stopping at 80 %
        self.assertEqual([t for _, t, _ in n.notifications], ["Bil B: ladegrænsen er for lav", self.DISAGREE])

    def test_502_around_the_window_start_gives_one_start_after_fresh_data(self) -> None:
        n = nmc_smart(events={"02:40": _set("cloud_down", True), "02:50": _set("cloud_down", False)}).run()
        self.check_normal(n)

    def test_cloud_stuck_at_charging_while_the_car_does_not_sends_nothing_extra(self) -> None:
        # unchanged behaviour (no new logic tonight): the cloud says charging, so nothing is sent on top
        n = nmc_smart(events={"02:40": lambda n: (n.cloud.stick("3", 10800.0), setattr(n.car, "accepts", False))}).run()
        self.assertLessEqual(len(n.starts()), 1, n.commands())
        self.assertEqual(n.current_changes(), [])



class NightRehearsalControl(unittest.TestCase):
    """The control fixes of 11 Dec 2026 through whole nights: at most one start and one stop per window (and plug-in),
    and the car at its target by departure."""

    def setUp(self) -> None:
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)

    def per_window(self, n: Night, starts: int = 1, max_stops: int = 1) -> None:
        self.assertEqual(len(n.starts()), starts, n.commands())
        self.assertLessEqual(len(n.stops()), max_stops, n.commands())
        self.assertTrue(n.reached(), f"{n.car.displayed_soc:.1f} % at departure")

    def mode(self, n: Night) -> str:
        return n.db.get_row("vehicles", "car")["charge_mode"]

    def test_zaptec_cloud_stuck_with_old_reports_sends_nothing(self) -> None:
        # the cloud keeps showing "charging 10.8 kW" with old timestamps (8-9 Dec 2026): no commands on it, told once
        n = nmc_smart(events={"03:20": lambda n: n.cloud.stick("3", 10800.0)}).run()
        self.per_window(n)
        self.assertFalse([c for c in n.commands() if c[0] >= "03:20" and c[0] < "12:00"], n.commands())
        self.assertLessEqual([t for _, t, _ in n.notifications].count("Laderen sender gamle data"), 1)
        self.assertEqual([t for _, t, _ in n.notifications if t != "Laderen sender gamle data"], [])

    def test_fast_replug_is_a_new_plug_in_with_its_own_one_start(self) -> None:
        # (the car's normal mode is "Lad nu" here: a replug ends one-time choices, and this test is about the start)
        n = lfp_now(default_mode="now", events={"19:00": lambda n: n.cloud.replug()}).run()
        self.per_window(n, starts=2)
        self.assertGreaterEqual(n.starts()[1][0], "19:00")
        self.assertEqual(n.stops(), [])
        self.assertEqual(n.notifications, [])

    def test_charge_now_goes_back_to_the_default_at_the_target(self) -> None:
        n = lfp_now(default_mode="smart").run()
        self.per_window(n)
        self.assertEqual(self.mode(n), "smart")
        self.assertEqual(n.notifications, [])

    def test_charge_now_left_on_then_unplugged_goes_back_to_the_default(self) -> None:
        def unplug(n):
            n.cloud.unplug()

        def plug_again(n):
            n.cloud.plug()

        n = lfp_now(default_mode="smart", events={"18:30": unplug, "19:00": plug_again}).run()
        self.assertEqual(self.mode(n), "smart")
        # one start in "Lad nu", then (after the unplug) the smart plan's one window: one start, at most one stop
        self.per_window(n, starts=2, max_stops=1)
        self.assertLess(n.starts()[0][0], "18:30")
        self.assertFalse([c for c in n.commands() if "18:30" <= c[0] < "19:00"])  # nothing while unplugged

    def test_one_time_100_percent_then_back_to_the_normal_target(self) -> None:
        n = nmc_smart(car_control=True,
                      events={"22:15": lambda n: n.db.save_vehicle({"session_target_soc": 100.0}, "car")}).run()
        self.assertEqual(len(n.starts()), 1, n.commands())
        self.assertLessEqual(len(n.stops()), 1, n.commands())
        self.assertGreaterEqual(n.car.displayed_soc, 99.4)
        self.assertIsNone(n.db.get_row("vehicles", "car")["session_target_soc"])
        limits = [p["percent"] for _, c, p in n.vehicle_cmds if c == "set_charge_limit"]
        self.assertEqual(limits, [100, 80])  # up for this time, down again when it was reached: one command each
        self.assertEqual(n.notifications, [])

    def test_car_limit_below_the_target(self) -> None:
        with self.subTest("EV Ledger can set it"):
            n = lfp_now(car={"limit": 80.0}, car_control=True).run()
            self.per_window(n)
            self.assertEqual([p["percent"] for _, c, p in n.vehicle_cmds if c == "set_charge_limit"], [100])
            self.assertEqual(n.notifications, [])
        with self.subTest("it cannot be set: told once, no loop"):
            n = lfp_now(car={"limit": 80.0}).run()
            self.assertEqual(len(n.starts()), 1, n.commands())
            self.assertGreaterEqual(n.car.displayed_soc, 79.4)
            self.assertEqual([t for _, t, _ in n.notifications], ["Bil A: ladegrænsen er for lav"])

    def test_charger_that_flips_back_to_waiting_is_not_a_replug(self) -> None:
        # safety review 11 Dec 2026: the charger fell back from 3 (0 W) to 2 every 6 min without any cable change (same
        # session). That must not be taken for a replug each time (it gave 8 starts in 48 min): the plan's one start,
        # plus at most the deadline guard's one documented start (CLAUDE.md, "Ladesikkerhed" 11), then one message to
        # replug and nothing more.
        def flip(n):
            if n.cloud.mode in ("3", "5"):
                n.cloud.mode, n.cloud.authorised = "2", False

        events = {"02:40": _set("accepts", False)}
        for i in range(1, 30):
            events[f"{2 + (40 + 6 * i) // 60:02d}:{(40 + 6 * i) % 60:02d}"] = flip
        n = nmc_smart(events=events).run()
        self.assertLessEqual(len(n.starts()), 2, n.commands())
        self.assertEqual(n.stops(), [])
        titles = [t for _, t, _ in n.notifications]
        self.assertEqual(sum(1 for t in titles if "kunne ikke startes" in t or "lader ikke" in t), 1, titles)
        self.assertFalse([t for t in titles if "tog ikke imod" in t])

    def test_server_restart_mid_saving_period_restores_full_current_once(self) -> None:
        def restart_on_reduced(n):
            n.cloud.setpoint = 10.0  # the charger was left on a reduced current from a saving period
            n.db.set_archive("held_current:chg", {"amps": 10.0, "full": 16.0})
            n.restart()

        n = nmc_smart(events={"01:00": restart_on_reduced}).run()
        self.per_window(n)
        self.assertEqual(len(n.current_changes()), 1, n.commands())
        self.assertIn('"maxChargeCurrent": 16', n.current_changes()[0][1])
        self.assertEqual(n.notifications, [])


if __name__ == "__main__":
    unittest.main()
