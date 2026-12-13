"""'Bilen er færdig': the report of a finished charge (backend/core/charge_report.py) and how the engine shows it."""
import logging
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from backend.core import charge_report as cr  # noqa: E402

T0 = datetime(2026, 12, 13, 1, 30, tzinfo=UTC)  # 02:30 local


def q(minutes: int, kwh: float, price: float) -> dict:
    return {"t": (T0 + timedelta(minutes=minutes)).isoformat(), "kwh": kwh, "cost": round(kwh * price, 4)}


def session(**kw) -> dict:
    base = {"id": "s1", "started_at": (T0 + timedelta(minutes=1)).isoformat(),
            "ended_at": (T0 + timedelta(minutes=152)).isoformat(), "kwh": 24.5, "cost": 32.41,
            "start_soc": 63.0, "end_soc": 100.0, "solar_share_pct": 0.0, "avg_co2_g": None}
    return {**base, **kw}


QUARTERS = [q(m, 2.7, 1.32) for m in range(0, 150, 15)] + [q(150, 0.2, 1.32)]
SLOTS = [(T0 - timedelta(hours=4) + timedelta(minutes=15 * i), T0 - timedelta(hours=4) + timedelta(minutes=15 * (i + 1)),
          2.4 if i < 16 else 1.3) for i in range(40)]  # dear in the evening, cheap from 02:30


def build(**kw) -> dict | None:
    args = dict(session=session(), quarters=QUARTERS, vehicle_name="Bil A", plugged=True, charging=False, done=True,
                plug_at=T0 - timedelta(hours=3, minutes=30), unplug=None, now=T0 + timedelta(hours=4),
                target_soc=100.0, deadline=T0 + timedelta(hours=5, minutes=30), price_slots=SLOTS)
    args.update(kw)
    return cr.build_report(**args)


class ReportContent(unittest.TestCase):
    def test_finished_charge_with_the_cable_in(self) -> None:
        r = build()
        self.assertEqual(r["phase"], "plugged")
        self.assertIsNone(r["hide_at"])
        self.assertEqual((r["kwh"], r["cost"], r["avg_price"]), (24.5, 32.41, 1.32))
        self.assertEqual((r["soc_start"], r["soc_end"], r["reached"]), (63.0, 100.0, True))
        self.assertEqual(r["starts"], 1)
        self.assertEqual(r["started_at"], (T0 + timedelta(minutes=1)).isoformat())   # the car, not the quarter
        self.assertEqual(r["finished_at"], (T0 + timedelta(minutes=152)).isoformat())
        self.assertEqual(r["margin_min"], 330 - 152)
        self.assertEqual(r["max_kw"], 10.8)
        self.assertEqual(len(r["quarters"]), 11)
        # charged at once from the plug-in (22:00 local) it would have run in the dear evening hours
        self.assertGreater(r["cost_now"], r["cost"])
        self.assertAlmostEqual(r["saved"], r["cost_now"] - r["cost"], places=2)

    def test_two_periods_are_two_starts(self) -> None:
        qs = [q(0, 2.7, 1.3), q(15, 2.7, 1.3), q(90, 2.7, 1.2), q(105, 2.7, 1.2)]
        r = build(quarters=qs, session=session(ended_at=(T0 + timedelta(minutes=110)).isoformat(), kwh=10.8))
        self.assertEqual(r["starts"], 2)
        self.assertEqual(r["periods"][1]["start"], (T0 + timedelta(minutes=90)).isoformat())
        self.assertEqual(r["periods"][1]["end"], (T0 + timedelta(minutes=110)).isoformat())

    def test_not_reached_when_unplugged_early(self) -> None:
        r = build(plugged=False, done=False, session=session(end_soc=81.0),
                  unplug={"at": (T0 + timedelta(minutes=153)).isoformat(), "plug": (T0 - timedelta(hours=3)).isoformat()},
                  now=T0 + timedelta(minutes=158))
        self.assertEqual(r["phase"], "unplugged")
        self.assertFalse(r["reached"])
        self.assertEqual(r["hide_at"], (T0 + timedelta(minutes=163)).isoformat())

    def test_no_comparison_without_prices_or_with_sun(self) -> None:
        self.assertIsNone(build(price_slots=[])["saved"])
        self.assertIsNone(build(session=session(solar_share_pct=40.0))["cost_now"])
        self.assertIsNone(build(plug_at=None)["cost_now"])

    def test_cost_if_now(self) -> None:
        slots = [(T0, T0 + timedelta(hours=1), 1.0), (T0 + timedelta(hours=1), T0 + timedelta(hours=2), 2.0)]
        self.assertEqual(cr.cost_if_now(T0, 15.0, 10.0, slots), 20.0)       # 10 kWh at 1 kr + 5 kWh at 2 kr
        self.assertIsNone(cr.cost_if_now(T0, 30.0, 10.0, slots))           # the third hour has no price
        self.assertIsNone(cr.cost_if_now(T0 - timedelta(hours=1), 5.0, 10.0, slots))


class WhenShown(unittest.TestCase):
    def test_hidden_while_charging_or_not_done(self) -> None:
        self.assertIsNone(build(charging=True))
        self.assertIsNone(build(done=False))

    def test_hidden_for_a_charge_from_an_earlier_plug_in(self) -> None:
        self.assertIsNone(build(plug_at=T0 + timedelta(hours=3)))

    def test_hidden_for_noise(self) -> None:
        self.assertIsNone(build(session=session(kwh=0.1)))
        self.assertIsNone(build(session=None))

    def test_ten_minutes_after_the_cable_is_out(self) -> None:
        out = T0 + timedelta(hours=4)
        unplug = {"at": out.isoformat(), "plug": (T0 - timedelta(hours=3, minutes=30)).isoformat()}
        self.assertEqual(build(plugged=False, unplug=unplug, now=out + timedelta(minutes=9))["phase"], "unplugged")
        self.assertIsNone(build(plugged=False, unplug=unplug, now=out + timedelta(minutes=11)))
        self.assertIsNone(build(plugged=False, unplug=None, now=out + timedelta(minutes=1)))

    def test_unplug_of_an_earlier_plug_in_does_not_show_this_charge(self) -> None:
        unplug = {"at": (T0 - timedelta(hours=1)).isoformat(), "plug": (T0 - timedelta(hours=5)).isoformat()}
        self.assertIsNone(build(plugged=False, unplug=unplug, now=T0 - timedelta(minutes=55)))


class ThroughTheEngine(unittest.TestCase):
    """A whole night through the real engine: the report appears when the car is done, stays while the cable is in,
    and is gone ten minutes after the cable is taken out."""

    def setUp(self) -> None:
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_report_over_a_night(self) -> None:
        from night_sim import Car, Night
        seen: dict[str, object] = {}

        def look(tag):
            def f(n):
                seen[tag] = ((n.eng.live_state.get("vehicles") or {}).get("car") or {}).get("charge_report")
            return f

        def unplug(n):
            n.cloud.unplug()

        n = Night(name="Bil B", mode="smart", target=80, ready_by="05:40", chemistry="nmc", tick_s=60.0,
                  car=Car(capacity_kwh=75.0, displayed_soc=52.0, gap=2.0, limit=80.0, max_kw=10.7),
                  start_local="2026-12-09T22:00:00", plug_local="2026-12-09T22:10:00",
                  events={"23:00": look("before"), "05:35": look("done"), "05:50": unplug, "05:55": look("out"),
                          "06:02": look("gone")})
        n.run(until_local="2026-12-10T06:03:00")
        self.assertIsNone(seen["before"])
        done = seen["done"]
        self.assertIsNotNone(done, n.soc_trace)
        self.assertEqual(done["phase"], "plugged")
        self.assertGreater(done["kwh"], 10)
        self.assertGreaterEqual(done["starts"], 1)
        self.assertTrue(done["quarters"])
        self.assertIsNotNone(done["deadline"])
        out = seen["out"]
        self.assertIsNotNone(out)
        self.assertEqual(out["phase"], "unplugged")
        self.assertEqual(out["session_id"], done["session_id"])
        self.assertIsNone(seen["gone"])


if __name__ == "__main__":
    unittest.main()
