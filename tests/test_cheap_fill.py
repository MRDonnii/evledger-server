"""'Fyld op når det er billigt': a suggestion only, on real prices for the cheap night, one push per night, and an
accepted fill is a one-time target for that night that never lowers anything and gives one start and one stop."""
import asyncio
import logging
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("EVLEDGER_DB_PATH", str(Path(tempfile.mkdtemp()) / "evledger-test.db"))
for _opt in ("websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())

from backend.core import cheap_fill  # noqa: E402
from backend.core.plan import PriceSlot  # noqa: E402
from backend.db import LOCAL_TZ, Database  # noqa: E402
from backend.engine import ChargingEngine  # noqa: E402
from tests.night_sim import Car, Night  # noqa: E402

SAT = datetime(2026, 12, 12, 14, 0, tzinfo=LOCAL_TZ)  # a Saturday; tonight = the night to Sunday


def run(coro):
    return asyncio.run(coro)


def prices(tonight: float = 0.45, later: float = 2.0, tonight_estimated: bool = False) -> list[PriceSlot]:
    """Quarter prices from now for a week. Saturday evening 2.50, the night to Sunday `tonight`, every later night
    `later`. Real up to Monday 00:00 (today + tomorrow), estimated after that."""
    out, t = [], SAT.astimezone(UTC)
    real_until = datetime(2026, 12, 14, 0, 0, tzinfo=LOCAL_TZ)
    cheap_from, cheap_to = datetime(2026, 12, 12, 22, 0, tzinfo=LOCAL_TZ), datetime(2026, 12, 13, 7, 0, tzinfo=LOCAL_TZ)
    while t < (SAT + timedelta(days=7)).astimezone(UTC):
        loc = t.astimezone(LOCAL_TZ)
        if cheap_from <= loc < cheap_to:
            p, est = tonight, tonight_estimated
        elif loc < cheap_from:
            p, est = 2.5, False
        else:
            p, est = later, loc >= real_until
        out.append(PriceSlot(t, t + timedelta(minutes=15), p, est))
        t += timedelta(minutes=15)
    return out


def days(kwh: float = 8.0) -> list[dict]:
    """Saturday and Sunday free, a commute every weekday."""
    out = []
    for k in range(7):
        d = (SAT + timedelta(days=k)).date()
        out.append({"date": d.isoformat(), "kwh_day": kwh if d.weekday() < 5 else 0.0})
    return out


def car(**kw) -> dict:
    return {"id": "veh1", "name": "EnerGitte", "capacity_kwh": 57.5, "chemistry": "lfp", "target_soc": 80.0,
            "min_soc": 20.0, "soc": 80.0, "plugged": True, "ready_by": "07:00", **kw}


class Decision(unittest.TestCase):
    def test_cheap_tonight_vs_expensive_days_gives_a_suggestion(self):
        s = cheap_fill.suggest(car(), days(), prices(), SAT, 80.0)
        self.assertIsNotNone(s)
        self.assertEqual(s["night"], "2026-12-12")
        self.assertEqual(s["target_soc"], 100)  # LFP: 100 % is fine
        self.assertGreaterEqual(s["saving_kr"], 10)
        self.assertTrue(s["estimated"])  # Monday night's prices are estimates
        self.assertEqual(s["skip_names"], ["mandag"])
        self.assertTrue(s["text"].startswith("Natten til søndag er meget billig (0,45 kr/kWh). Lad op til 100 %"))
        self.assertIn("spring mandag over", s["text"])
        self.assertIn("sparer skønnet ca.", s["text"])

    def test_nmc_stays_at_its_upper_limit(self):
        s = cheap_fill.suggest(car(chemistry="nmc", bonus_soc=90.0, capacity_kwh=75.0), days(), prices(), SAT, 80.0)
        self.assertEqual(s["target_soc"], 90)
        self.assertIsNone(cheap_fill.suggest(car(chemistry="nmc", bonus_soc=90.0, capacity_kwh=75.0), days(), prices(), SAT, 90.0))

    def test_never_below_the_normal_target(self):
        s = cheap_fill.suggest(car(), days(), prices(), SAT, 95.0)
        self.assertTrue(s is None or s["target_soc"] > 95)

    def test_small_difference_gives_none(self):
        self.assertIsNone(cheap_fill.suggest(car(), days(), prices(tonight=0.45, later=0.55), SAT, 80.0))
        # and the thresholds are settings
        self.assertIsNone(cheap_fill.suggest(car(), days(), prices(), SAT, 80.0, min_kr=500.0))

    def test_only_estimates_for_the_cheap_night_gives_none(self):
        self.assertIsNone(cheap_fill.suggest(car(), days(), prices(tonight_estimated=True), SAT, 80.0))

    def test_unplugged_says_plug_in_tonight(self):
        s = cheap_fill.suggest(car(plugged=False), days(), prices(), SAT, 80.0)
        self.assertTrue(s["text"].startswith("Sæt EnerGitte til i aften – natten til søndag er meget billig "
                                             "(0,45 kr/kWh). Lad op til 100 %"), s["text"])

    def test_no_commute_need_gives_none(self):
        self.assertIsNone(cheap_fill.suggest(car(), days(kwh=0.0), prices(), SAT, 80.0))


class EngineSide(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.db.save_vehicle({"id": "veh1", "name": "EnerGitte", "capacity_kwh": 57.5, "chemistry": "lfp",
                              "target_soc": 80.0, "soc": 70.0, "plugged": 0, "charge_mode": "smart",
                              "ready_by": "07:00"}, "veh1")
        self.eng = ChargingEngine(self.db, MagicMock())
        self.eng.prices.slots = prices()
        self.sug = {**cheap_fill.suggest(car(), days(), prices(), SAT, 80.0), "accepted": False}
        self.eng.live_state = {"vehicles": {"veh1": {"name": "EnerGitte", "cheap_fill": self.sug}}}

    def v(self, **kw) -> dict:
        return {**self.db.get_row("vehicles", "veh1"), **kw}

    def test_setting_default_on_and_patchable(self):
        self.assertTrue(self.db.get_row("vehicles", "veh1")["notify_cheap_fill"])
        self.db.save_vehicle({"notify_cheap_fill": False}, "veh1")
        self.assertFalse(self.db.get_row("vehicles", "veh1")["notify_cheap_fill"])

    def test_one_push_per_night_with_buttons_icon_and_colour(self):
        sent = []

        async def notify(title, message, **kw):
            sent.append((title, message, kw))
            kw["on_delivered"]()
            return True

        self.eng._send_notification = notify
        now = SAT.astimezone(UTC)
        run(self.eng._check_cheap_fill_notification(self.v(), self.sug, now))
        run(self.eng._check_cheap_fill_notification(self.v(), self.sug, now + timedelta(minutes=5)))
        self.eng._notif_seen.clear()  # also after a restart (persisted when delivered)
        run(self.eng._check_cheap_fill_notification(self.v(), self.sug, now + timedelta(hours=2)))
        self.assertEqual(len(sent), 1)
        kw = sent[0][2]
        self.assertEqual((kw["icon"], kw["color"]), ("mdi:piggy-bank", "#16a34a"))
        self.assertEqual([a["title"] for a in kw["extra"]["actions"]], ["Ja, lad op", "Nej tak"])
        self.assertEqual(kw["extra"]["actions"][0]["action"], "EVL_CHEAP_FILL_YES|veh1|2026-12-12")
        # Web Push: same buttons as push actions, and the click opens Overblik with the card (iOS has no buttons).
        self.assertEqual([(a["action"], a["title"], a["target"]) for a in kw["push"]["actions"]],
                         [("cheap_fill_yes", "Ja, lad op", "veh1|2026-12-12"), ("cheap_fill_no", "Nej tak", "veh1|2026-12-12")])
        self.assertEqual(kw["push"]["url"], "./?cheap_fill=veh1")
        self.assertEqual(kw["push"]["tag"], "evl_cheap_fill_veh1")
        self.assertNotIn("url", kw["extra"])  # no address set up -> no link for Home Assistant

    def _click_url(self, settings: dict) -> str | None:
        self.db.set_settings(settings)
        sent = []

        async def notify(title, message, **kw):
            sent.append(kw)
            return True

        self.eng._send_notification = notify
        self.eng._notif_seen.clear()
        run(self.eng._check_cheap_fill_notification(self.v(), self.sug, SAT.astimezone(UTC)))
        return sent[0]["extra"].get("url")

    def test_click_url_uses_public_base_url_and_web_url_only_as_fallback(self):
        self.assertEqual(self._click_url({"web_url": "https://old.example.com/"}), "https://old.example.com/?cheap_fill=veh1")
        self.assertEqual(self._click_url({"public_base_url": "https://evl.example.ts.net"}),
                         "https://evl.example.ts.net/?cheap_fill=veh1")

    def test_quiet_at_night_and_setting_off(self):
        sent = []
        self.eng._send_notification = lambda *a, **k: sent.append(a) or asyncio.sleep(0, True)
        tomorrow = {**self.sug, "tonight": False, "night": "2026-12-13"}
        run(self.eng._check_cheap_fill_notification(self.v(), tomorrow, datetime(2026, 12, 12, 23, 0, tzinfo=LOCAL_TZ)))
        run(self.eng._check_cheap_fill_notification(self.v(), self.sug, datetime(2026, 12, 12, 6, 30, tzinfo=LOCAL_TZ)))
        run(self.eng._check_cheap_fill_notification(self.v(notify_cheap_fill=0), self.sug, SAT))
        self.assertEqual(sent, [])
        # tonight's night, late evening, before its window: allowed
        run(self.eng._check_cheap_fill_notification(self.v(), {**self.sug, "window_start": "2026-12-13T01:00:00+01:00"},
                                                    datetime(2026, 12, 12, 22, 45, tzinfo=LOCAL_TZ)))
        self.assertEqual(len(sent), 1)

    def test_decline_changes_nothing(self):
        run(self.eng.answer_cheap_fill("veh1", "2026-12-12", False))
        self.assertIsNone(self.eng._cheap_fill_pending("veh1"))
        self.assertIsNone(self.db.get_row("vehicles", "veh1")["session_target_soc"])

    def test_accept_unplugged_then_plug_in_applies_one_time_target_then_reverts(self):
        res = run(self.eng.answer_cheap_fill("veh1", "2026-12-12", True))
        self.assertTrue(res["ok"])
        at_18 = datetime(2026, 12, 12, 18, 0, tzinfo=LOCAL_TZ)
        v = self.v()
        plan = self.eng._plan_vehicle(v, at_18)
        self.assertFalse(self.eng._apply_cheap_fill(v, plan, at_18))  # not plugged in: nothing yet
        self.assertIsNone(self.db.get_row("vehicles", "veh1")["session_target_soc"])
        v = self.v(plugged=1)
        self.assertTrue(self.eng._apply_cheap_fill(v, plan, at_18))
        self.assertEqual(self.db.get_row("vehicles", "veh1")["session_target_soc"], 100.0)
        self.assertEqual(self.eng._plan_vehicle(self.v(plugged=1), at_18)["effective_target_soc"], 100.0)
        self.assertFalse(self.eng._apply_cheap_fill(self.v(plugged=1), plan, at_18))  # once
        # reached: the one-time target goes (existing mechanism) and the pending fill is done
        self.eng._end_one_time(self.v(), {}, "target")
        self.assertIsNone(self.db.get_row("vehicles", "veh1")["session_target_soc"])
        self.assertFalse(self.eng._apply_cheap_fill(self.v(plugged=1, soc=100.0), plan, at_18))
        self.assertIsNone(self.eng._cheap_fill_pending("veh1"))

    def test_pending_expires_after_the_night_and_never_lowers(self):
        run(self.eng.answer_cheap_fill("veh1", "2026-12-12", True))
        at_18 = datetime(2026, 12, 12, 18, 0, tzinfo=LOCAL_TZ)
        # a higher target for this night already (e.g. the week plan): left alone
        plan = {**self.eng._plan_vehicle(self.v(), at_18), "effective_target_soc": 100.0}
        self.assertFalse(self.eng._apply_cheap_fill(self.v(plugged=1), plan, at_18))
        later = datetime(2026, 12, 13, 8, 0, tzinfo=LOCAL_TZ)
        self.assertFalse(self.eng._apply_cheap_fill(self.v(plugged=1), plan, later))
        self.assertIsNone(self.eng._cheap_fill_pending("veh1"))
        self.assertIsNone(self.db.get_row("vehicles", "veh1")["session_target_soc"])

    def test_live_state_carries_the_suggestion(self):
        adv = {"enabled": True, "days": days()}
        plan = {"effective_target_soc": 80.0, "plan_power_kw": 11.0}
        s = self.eng._cheap_fill_suggestion(self.v(soc=80.0, plugged=1), plan, adv, SAT)
        self.assertEqual({"text", "night", "target_soc", "saving_kr", "estimated"} - set(s), set())
        run(self.eng.answer_cheap_fill("veh1", s["night"], False))
        self.assertIsNone(self.eng._cheap_fill_suggestion(self.v(soc=80.0, plugged=1), plan, adv, SAT))


class CheapFillNight(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_accepted_fill_one_start_one_stop_target_reached_then_back_to_normal(self):
        def accept(n: Night) -> None:
            n.db.set_archive("cheap_fill_pending:car", {"night": "2026-12-09", "target_soc": 95.0, "applied": False,
                                                        "until": "2026-12-10T06:15:00+01:00"})

        n = Night(name="EnerGitte", mode="smart", target=80, ready_by="06:15", chemistry="lfp",
                  car=Car(capacity_kwh=57.5, displayed_soc=62.0, gap=2.0, limit=100.0), tick_s=60.0,
                  events={"17:10": accept})
        self.addCleanup(n.close)
        n.run()
        self.assertEqual(len(n.starts()), 1, n.commands())
        self.assertLessEqual(len(n.stops()), 1, n.commands())
        self.assertEqual(n.current_changes(), [])
        self.assertGreaterEqual(n.car.displayed_soc, 94.4, n.soc_trace)
        self.assertIsNone(n.db.get_row("vehicles", "car")["session_target_soc"])  # one time only


if __name__ == "__main__":
    unittest.main()
