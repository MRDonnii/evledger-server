"""Restart as a fix for charger-side faults, and the Zaptec page's commands (CLAUDE.md, "Ladesikkerhed" 12).

Whole nights through the real engine and the real Zaptec driver (tests/night_sim.py): the charger that will not leave
"waiting for authorisation", the charger stuck at 6 A (8 Dec 2026), a charger fault – and the car-side cable fault that
a restart must never be used for (9 Dec 2026: only an unplug cleared it).
"""
import asyncio
import logging
import unittest

from night_sim import Night
from test_night_rehearsal import _set, lfp_now, nmc_smart

from backend.core import eventlog
from backend.core.eventlog import read_events
from backend.drivers.chargers import zaptec_info_from

ON = {"auto_restart_charger_fault": "1"}
FIXED = "Genstarten hjalp – {car} lader igen."
REPLUG = "Genstarten hjalp ikke – tag kablet ud og sæt det i igen."


def stuck(**cloud):
    def f(n: Night) -> None:
        for k, v in cloud.items():
            setattr(n.cloud, k, v)
    return f


def user(command: str, value=None):
    def f(n: Night) -> None:
        res = asyncio.run(n.eng.charger_user_command("chg", command, value, user="test"))
        n.user_results = [*getattr(n, "user_results", []), (n.local_now(), command, res)]
    return f


def messages(n: Night) -> list[str]:
    return [m for _, _, m in n.notifications]


class AutomaticRestart(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)

    def night(self, make, cloud=None, **kw) -> Night:
        n = make(**kw)
        for k, v in (cloud or {}).items():
            setattr(n.cloud, k, v)
        return n.run()

    # ---- normal nights: the setting on changes nothing
    def test_normal_nights_with_the_setting_on_never_restart(self) -> None:
        for make in (lfp_now, nmc_smart):
            with self.subTest(car=make.__name__):
                n = self.night(make, settings=ON)
                self.assertEqual(n.restarts(), [])
                self.assertEqual(len(n.starts()), 1, n.commands())
                self.assertEqual(n.current_changes(), [])
                self.assertTrue(n.reached())
                self.assertEqual(n.notifications, [])

    def test_no_restart_while_the_car_charges_normally_even_with_a_charger_warning(self) -> None:
        # The charger reports an internal fault all night, but the car charges: nothing is restarted.
        for make in (lfp_now, nmc_smart):
            with self.subTest(car=make.__name__):
                n = self.night(make, settings=ON, cloud={"warnings": 512})
                self.assertEqual(n.restarts(), [])
                self.assertEqual(len(n.starts()), 1)
                self.assertTrue(n.reached())

    # ---- charger-side faults: one restart, one start after it, the result told
    def test_charger_that_stays_waiting_for_authorisation_is_restarted_once(self) -> None:
        for make, car in ((lfp_now, "Bil A"), (nmc_smart, "Bil B")):
            with self.subTest(car=make.__name__):
                n = self.night(make, settings=ON, cloud={"stuck_auth": True})
                self.assertEqual(len(n.restarts()), 1, n.commands())
                self.assertEqual(len(n.starts()), 2, n.commands())  # the plan's start and the one start after the restart
                self.assertEqual(n.stops(), [])
                self.assertTrue(n.reached())
                self.assertEqual([t for _, t, _ in n.notifications], ["Laderen genstartes", "Laderen virker igen"])
                self.assertIn("reagerer ikke på starten", messages(n)[0])
                self.assertEqual(messages(n)[1], FIXED.format(car=car))
                plan_start, restart, after = n.starts()[0][0], n.restarts()[0][0], n.starts()[1][0]
                self.assertGreaterEqual(_min(restart) - _min(plan_start), 10)   # the start had 10 min to take
                self.assertGreaterEqual(_min(after) - _min(restart), 5)        # nothing while it reboots

    def test_charger_stuck_at_6_a_is_restarted_and_the_plan_sets_16_a_once_more(self) -> None:
        n = self.night(lfp_now, settings=ON, cloud={"setpoint": 6.0, "stuck_current": True})
        self.assertEqual(len(n.restarts()), 1, n.commands())
        # once at start-up (no car yet), once with the window's start, and once more after the restart – never resent
        self.assertEqual([c for _, c in n.current_changes()], ['chargers/z1/update {"maxChargeCurrent": 16.0}'] * 3)
        self.assertGreater(n.current_changes()[2][0], n.restarts()[0][0])
        self.assertEqual(n.cloud.setpoint, 16.0)
        self.assertTrue(n.reached())
        self.assertIn("vil ikke skifte ladestrøm – den står på 6 A, men planen siger 16 A", messages(n)[0])
        self.assertEqual(messages(n)[1], FIXED.format(car="Bil A"))

    def test_charger_fault_with_no_start_is_restarted_for_the_fault(self) -> None:
        n = self.night(nmc_smart, settings=ON, cloud={"stuck_auth": True, "warnings": 512})
        self.assertEqual(len(n.restarts()), 1)
        self.assertIn("melder en fejl (intern forbindelse svarer ikke)", messages(n)[0])
        self.assertTrue(n.reached())

    # ---- at most once per plug-in, also over a container restart; then replug, nothing more
    def test_a_restart_that_does_not_help_asks_for_a_replug_once_and_tries_nothing_more(self) -> None:
        for make in (lfp_now, nmc_smart):
            with self.subTest(car=make.__name__):
                n = self.night(make, settings=ON, cloud={"stuck_auth": True, "restart_fixes": False})
                self.assertEqual(len(n.restarts()), 1, n.commands())
                self.assertEqual(len(n.starts()), 2, n.commands())  # no deadline-guard start on top
                self.assertEqual(n.stops(), [])
                self.assertEqual(messages(n).count(REPLUG), 1)
                self.assertEqual(len(n.notifications), 2, n.notifications)  # before the restart, and the result

    def test_once_per_plug_in_over_a_container_restart(self) -> None:
        n = self.night(nmc_smart, settings=ON, cloud={"stuck_auth": True, "restart_fixes": False},
                       events={"02:43": lambda x: x.restart(), "03:30": lambda x: x.restart()})
        self.assertEqual(len(n.restarts()), 1, n.commands())
        self.assertEqual(len(n.starts()), 2, n.commands())
        self.assertEqual(messages(n).count(REPLUG), 1)

    def test_a_new_plug_in_may_be_restarted_again(self) -> None:
        def replug(x: Night) -> None:
            x.cloud.unplug()

        def plug_stuck(x: Night) -> None:
            x.cloud.plug()
            x.cloud.stuck_auth = True
        n = self.night(lfp_now, settings=ON, cloud={"stuck_auth": True},
                       events={"19:00": replug, "19:10": plug_stuck})
        self.assertEqual(len(n.restarts()), 2, n.commands())
        self.assertEqual(messages(n).count(FIXED.format(car="Bil A")), 2)

    # ---- never for a car-side fault
    def test_car_side_cable_fault_is_never_restarted(self) -> None:
        for make in (lfp_now, nmc_smart):
            with self.subTest(car=make.__name__):
                n = self.night(make, settings=ON, car={"accepts": False})
                self.assertEqual(n.restarts(), [], n.commands())
                self.assertLessEqual(len(n.starts()), 2, n.commands())
                self.assertFalse(any("genstart" in m.lower() for m in messages(n)))

    def test_car_side_signal_warning_is_never_restarted(self) -> None:
        for warn in (64, 256, 8388608, 16):  # signal towards the car, cable not answering, too many session restarts
            with self.subTest(warnings=warn):
                n = self.night(nmc_smart, settings=ON, cloud={"stuck_auth": True, "warnings": warn | 512})
                self.assertEqual(n.restarts(), [], n.commands())

    # ---- offline and stale data: nothing is sent
    def test_no_restart_while_the_charger_is_offline_and_only_on_fresh_data(self) -> None:
        n = self.night(nmc_smart, settings=ON, cloud={"stuck_auth": True},
                       events={"02:35": _set("online", False), "03:30": _set("online", True)})
        self.assertEqual(len(n.restarts()), 1, n.commands())
        self.assertFalse(any("102" in c and "offline" in c for _, c in n.commands()))
        self.assertGreaterEqual(n.restarts()[0][0], "03:31")  # after a minute of fresh data at the earliest

    def test_cloud_outage_sends_no_restart(self) -> None:
        n = self.night(nmc_smart, settings=ON, cloud={"stuck_auth": True},
                       events={"02:35": _set("cloud_down", True), "05:00": _set("cloud_down", False)})
        for t, _ in n.restarts():
            self.assertGreaterEqual(t, "05:01")

    # ---- the setting off (the default): told, never restarted
    def test_setting_off_is_the_default_and_restarts_nothing(self) -> None:
        n = self.night(nmc_smart, cloud={"stuck_auth": True})
        self.assertEqual(n.restarts(), [])
        self.assertEqual(n.eng.db.get_settings().get("auto_restart_charger_fault"), "0")

    def test_setting_off_stuck_current_is_told_once_and_not_resent(self) -> None:
        n = self.night(lfp_now, cloud={"setpoint": 6.0, "stuck_current": True})
        self.assertEqual(n.restarts(), [])
        self.assertEqual(len(n.current_changes()), 2, n.current_changes())  # at start-up and with the window's start
        self.assertEqual([t for _, t, _ in n.notifications], ["Laderen vil ikke skifte ladestrøm"])
        self.assertIn("Zaptec-siden", messages(n)[0])


class ZaptecPageCommands(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)
        # read the events from memory (another test module may have pointed the event log at a folder)
        saved = eventlog._log_dir
        eventlog._log_dir = None
        self.addCleanup(setattr, eventlog, "_log_dir", saved)

    def test_user_restart_through_the_governor_with_reason_brugeren_and_one_start_after(self) -> None:
        n = lfp_now(events={"19:00": user("restart"), "19:10": user("restart")}).run()
        res = {t: r for t, c, r in n.user_results}
        self.assertTrue(res["19:00:00"]["ok"])
        self.assertTrue(res["19:10:00"].get("refused"))  # at most one restart per 30 min
        self.assertEqual(len(n.restarts()), 1)
        self.assertEqual(len(n.starts()), 2)  # the plan's start and the one start after the restart
        self.assertTrue(n.reached())
        self.assertEqual(n.notifications, [])  # the user's own restart: no phone messages
        logged = [e for e in read_events(limit=5000, kind="command") if e.get("command") == "restart" and "reason" in e]
        self.assertTrue(logged and logged[-1]["reason"] == "brugeren")

    def test_user_commands_are_refused_while_the_charger_is_offline(self) -> None:
        n = lfp_now(events={"19:00": _set("online", False), "19:05": user("restart"), "19:06": user("stop"),
                            "19:30": _set("online", True)}).run()
        for _, _, res in n.user_results:
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("refused"))
        self.assertEqual(n.restarts(), [])
        self.assertEqual(n.stops(), [])

    def test_user_full_current_is_set_by_the_plan_once_with_reason_brugeren(self) -> None:
        n = lfp_now(events={"19:00": user("max_current", 10), "19:01": user("max_current", 40)}).run()
        res = [r for _, _, r in n.user_results]
        self.assertTrue(res[0]["ok"])
        self.assertFalse(res[1]["ok"])  # outside 6-32 A
        self.assertEqual([c for _, c in n.current_changes()], ['chargers/z1/update {"maxChargeCurrent": 10.0}'])
        self.assertEqual(float(n.eng.db.get_row("chargers", "chg")["max_current"]), 10.0)
        logged = [e for e in read_events(limit=5000, kind="command") if e.get("command") == "set_current" and "reason" in e]
        self.assertTrue(logged[-1]["reason"].startswith("brugeren: fuld strøm 10 A"))


class ZaptecInfo(unittest.TestCase):
    def test_state_reading_to_page_facts(self) -> None:
        obs = {710: "3", 501: "231.2", 502: "230.0", 503: "229.1", 507: "15.9", 508: "15.8", 509: "16.0", 513: "10900",
               201: "24.5", 270: "41", 510: "16", 511: "6", 708: "16", 151: "1", 553: "12.345", 804: "520",
               911: "4.2.1"}
        info = zaptec_info_from(obs, {"IsAuthorizationRequired": True, "SignedMeterValueKwh": 4321.5, "Name": "Carport"},
                                {"currentVersion": "4.2.1", "availableVersion": "4.3.0", "isUpToDate": False}, online=True)
        self.assertEqual(info["mode"], "3")
        self.assertEqual(info["current"], [15.9, 15.8, 16.0])
        self.assertEqual(info["voltage"][0], 231.2)
        self.assertEqual((info["power_w"], info["temperature_c"], info["humidity"]), (10900.0, 24.5, 41.0))
        self.assertEqual((info["max_current_a"], info["min_current_a"]), (16.0, 6.0))
        self.assertTrue(info["cable_lock"])
        self.assertTrue(info["auth_required"])
        self.assertEqual((info["session_kwh"], info["total_kwh"]), (12.345, 4321.5))
        self.assertEqual((info["firmware"], info["firmware_available"], info["firmware_up_to_date"]), ("4.2.1", "4.3.0", False))
        self.assertEqual(info["warning_texts"], ["Elmåleren svarer ikke", "Intern forbindelse svarer ikke"])


def _min(hhmmss: str) -> int:
    h, m, _ = map(int, hhmmss.split(":"))
    return h * 60 + m + (24 * 60 if h < 12 else 0)


if __name__ == "__main__":
    unittest.main()
