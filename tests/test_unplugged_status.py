"""A car that is not plugged in: EV Ledger still shows what would happen if it is plugged in, but reports it as
"not_plugged" with the plan marked plan_if_plugged – never "waiting for cheap power" as if it will charge.
Reporting only: the control decisions are the same as before (no commands while unplugged, one start once plugged)."""
import logging
import unittest

from test_night_rehearsal import nmc_smart


class UnpluggedStatus(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_unplugged_car_is_reported_not_plugged_with_a_plan_if_plugged(self) -> None:
        n = nmc_smart(plug_local="2026-12-10T03:00:00").run(until_local="2026-12-09T23:00:00")
        v = n.plan_at_end
        self.assertEqual(v.get("charge_status"), "not_plugged")
        self.assertTrue(v.get("plan_if_plugged"))
        self.assertFalse(v.get("plugged"))
        self.assertIsNotNone(v.get("next_start"))  # the expected plan is still there
        ch = n.eng.live_state["chargers"]["chg"]
        self.assertEqual(ch["status"], "not_plugged")
        self.assertTrue(ch["status_explain"].startswith("Ikke sat til. Sæt den til – så lader den kl. "),
                        ch["status_explain"])
        self.assertEqual(n.commands(), [])

    def test_plugged_in_car_waits_for_cheap_power_and_charges_once(self) -> None:
        n = nmc_smart().run(until_local="2026-12-09T22:40:00")
        v = n.plan_at_end
        self.assertIn(v.get("charge_status"), ("waiting_cheap", "scheduled_charging"))
        self.assertFalse(v.get("plan_if_plugged"))
        n2 = nmc_smart().run()
        self.assertEqual(len(n2.starts()), 1, n2.commands())
        self.assertTrue(n2.reached())


if __name__ == "__main__":
    unittest.main()
