"""Regnskab og beskeder: ingen dobbelttælling, sen energi til rigtig kvarterpris, lokal døgngrænse,
beskeder markeret sendt først ved levering, morgenkvittering og aftenadvarsel."""
import asyncio
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _opt in ("websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())

from backend.core.control import ChargerState
from backend.core.plan import PriceSlot
from backend.db import LOCAL_TZ, Database
from backend.drivers.chargers import ChargerTelemetry
from backend.engine import ChargingEngine


def run(coro):
    return asyncio.run(coro)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.db.save_vehicle({"id": "veh1", "name": "EnerGitte", "capacity_kwh": 57.5, "target_soc": 80.0,
                              "soc": 50.0, "plugged": 1, "charge_mode": "smart"}, "veh1")
        self.eng = ChargingEngine(self.db, MagicMock())
        self.ch = {"id": "chg1", "name": "TH.Charger"}
        self.veh = {"id": "veh1", "name": "EnerGitte", "soc": 50.0, "plugged": True}

    def tel(self, state, kwh, power=11000.0, online=True):
        return ChargerTelemetry(state=state, power_w=power, energy_kwh=kwh, online=online)

    def track(self, state, kwh, price=1.0, power=11000.0, online=True):
        self.eng._track_session(self.ch, self.tel(state, kwh, power, online), self.veh, price, None, 0.0, "DKK")

    def total(self):
        return self.db.list_sessions()[0]


class LedgerTests(Base):
    def test_no_double_count_when_counter_dips_to_zero_and_returns(self):
        C = ChargerState.CHARGING
        self.track(C, 0.0)
        self.track(C, 4.0)
        self.track(C, 0.0)   # one bad reading (offline charger)
        self.track(C, 4.0)   # the counter is back: nothing new
        self.track(C, 5.0)
        self.assertAlmostEqual(self.total()["kwh"], 5.0, places=2)

    def test_real_counter_reset_is_counted_from_zero(self):
        C = ChargerState.CHARGING
        self.track(C, 0.0)
        self.track(C, 6.0)
        self.track(C, 0.5)   # first low reading: wait
        self.track(C, 1.0)   # confirmed: new counter
        self.assertAlmostEqual(self.total()["kwh"], 7.0, places=2)

    def test_late_energy_priced_at_the_quarter_it_was_used_in(self):
        C, P = ChargerState.CHARGING, ChargerState.PAUSED
        t0 = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
        self.eng.prices.slots = [
            PriceSlot(t0, t0 + timedelta(minutes=15), 0.50),
            PriceSlot(t0 + timedelta(minutes=15), t0 + timedelta(hours=10), 3.00),
        ]
        self.track(C, 0.0)
        s = self.eng._active_sessions["chg1"]
        s["_last_energy_ts"] = t0 + timedelta(minutes=2)
        s["_last_charge_ts"] = t0 + timedelta(minutes=2)
        s["_pause_seen_ts"] = t0 + timedelta(minutes=5)
        self.track(P, 10.0, price=3.0, power=0.0)  # arrives late; the price right now is 3.00
        self.assertAlmostEqual(self.total()["kwh"], 10.0, places=2)
        self.assertAlmostEqual(self.total()["cost"], 5.0, places=2)  # 10 kWh * 0.50, not 30 kr

    def test_today_is_local_day_and_follows_energy_not_session_start(self):
        # session started the evening before, but ran 04:15-04:44 local on the 10th (the bug: "today 0 kWh")
        now = datetime(2026, 12, 10, 9, 0, tzinfo=LOCAL_TZ)
        sid = self.db.add_session({"vehicle_id": "veh1", "started_at": "2026-12-09T22:30:00+00:00",
                                   "kwh": 12.0, "cost": 20.0})["id"]
        self.db.add_energy(sid, "veh1", datetime(2026, 12, 10, 4, 20, tzinfo=LOCAL_TZ), 12.0, 20.0)
        with patch("backend.db.datetime") as dt:
            dt.now.return_value = now.astimezone(UTC)
            dt.min = datetime.min
            dt.fromisoformat = datetime.fromisoformat
            stats = self.db.session_stats()
        self.assertEqual(stats["by_vehicle"]["veh1"]["energy_today_kwh"], 12.0)
        self.assertEqual(stats["totals"]["cost_today"], 20.0)

    def test_local_midnight_with_dst(self):
        # 23:30 UTC on 9 Dec is 00:30 on 10 Dec in Denmark (winter time)
        self.assertEqual(datetime(2026, 12, 9, 23, 30, tzinfo=UTC).astimezone(LOCAL_TZ).day, 10)
        sid = self.db.add_session({"vehicle_id": "veh1", "started_at": "2026-12-09T23:30:00+00:00",
                                   "kwh": 3.0, "cost": 4.0})["id"]
        with patch("backend.db.datetime") as dt:
            dt.now.return_value = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
            dt.fromisoformat = datetime.fromisoformat
            dt.min = datetime.min
            stats = self.db.session_stats()
        self.assertEqual(stats["totals"]["energy_today_kwh"], 3.0)  # UTC would have said yesterday
        self.assertTrue(sid)

    def test_consolidate_keeps_energy_bookings(self):
        a = self.db.add_session({"vehicle_id": "veh1", "charger_id": "chg1", "started_at": "2026-12-09T22:00:00+00:00",
                                 "ended_at": "2026-12-09T23:00:00+00:00", "kwh": 5.0, "cost": 5.0})["id"]
        b = self.db.add_session({"vehicle_id": "veh1", "charger_id": "chg1", "started_at": "2026-12-10T01:00:00+00:00",
                                 "ended_at": "2026-12-10T02:00:00+00:00", "kwh": 5.0, "cost": 5.0})["id"]
        self.db.add_energy(a, "veh1", datetime(2026, 12, 9, 22, 30, tzinfo=UTC), 5.0, 5.0)
        self.db.add_energy(b, "veh1", datetime(2026, 12, 10, 1, 30, tzinfo=UTC), 5.0, 5.0)
        self.db.consolidate_sessions()
        with self.db.connect() as conn:
            rows = conn.execute("SELECT session_id, SUM(kwh) k FROM charge_energy GROUP BY session_id").fetchall()
        self.assertEqual([(r["session_id"], r["k"]) for r in rows], [(a, 10.0)])


class NotifyTests(Base):
    def setUp(self):
        super().setUp()
        self.db.set_settings({"notify_targets": "mobile_app_x", "ha_url": "http://ha", "ha_token": "t"})

    def test_failed_send_not_marked_and_retried_once(self):
        calls = []

        async def go():
            async def deliver(title, msg, icon, color):
                calls.append((title, icon, color))
                return len(calls) > 1  # first fails, second ok
            self.eng._deliver_notification = deliver
            with patch("backend.engine.NOTIFY_RETRY_S", 0.01):
                done = []
                ok = await self.eng._send_notification("t", "m", on_delivered=lambda: done.append(1))
                self.assertFalse(ok)
                self.assertEqual(done, [])  # not marked as sent
                await asyncio.sleep(0.1)
                self.assertEqual(done, [1])
                self.assertEqual(len(calls), 2)
        run(go())

    def test_two_failures_give_two_attempts_only(self):
        calls = []

        async def go():
            async def deliver(*a):
                calls.append(a)
                return False
            self.eng._deliver_notification = deliver
            with patch("backend.engine.NOTIFY_RETRY_S", 0.01):
                await self.eng._send_notification("t", "m")
                await asyncio.sleep(0.1)
        run(go())
        self.assertEqual(len(calls), 2)

    def _plan(self, **kw):
        return {"effective_target_soc": 80.0, "planned_kwh": 5.0, "deadline": "2026-12-11T07:00:00+01:00", **kw}

    def test_evening_warning_once_with_warning_icon(self):
        sent = []

        async def go():
            self.eng._send_notification = AsyncMock(side_effect=lambda *a, **k: sent.append((a, k)) or True)
            v = {**self.db.get_row("vehicles", "veh1"), "charging": False}
            now = datetime(2026, 12, 11, 21, 5, tzinfo=LOCAL_TZ).astimezone(UTC)
            await self.eng._check_night_notifications(v, self._plan(), now)  # 50 % + 5 kWh -> ~65 % < 80 %
            await self.eng._check_night_notifications(v, self._plan(), now + timedelta(minutes=5))
        run(go())
        self.assertEqual(len(sent), 1)
        self.assertIn("når ikke 80 %", sent[0][0][1])
        self.assertEqual(sent[0][1]["icon"], "mdi:alert")

    def test_evening_silent_when_target_reached_or_setting_off(self):
        sent = []

        async def go():
            self.eng._send_notification = AsyncMock(side_effect=lambda *a, **k: sent.append(a) or True)
            now = datetime(2026, 12, 11, 21, 5, tzinfo=LOCAL_TZ).astimezone(UTC)
            v = {**self.db.get_row("vehicles", "veh1"), "charging": False}
            await self.eng._check_night_notifications(v, self._plan(reaches_target=True), now)
            self.db.save_vehicle({"notify_evening_warning": False}, "veh1")
            v2 = {**self.db.get_row("vehicles", "veh1"), "charging": False}
            await self.eng._check_night_notifications(v2, self._plan(reaches_target=False), now)
        run(go())
        self.assertEqual(sent, [])

    def test_morning_receipt_ready_and_only_once(self):
        sent = []

        async def go():
            self.eng._send_notification = AsyncMock(side_effect=lambda *a, **k: sent.append((a, k)) or True)
            self.db.add_session({"vehicle_id": "veh1", "kind": "home", "started_at": "2026-12-11T01:00:00+00:00",
                                 "ended_at": "2026-12-11T03:44:00+00:00", "kwh": 12.3, "cost": 18.4, "end_soc": 80.0})
            v = {**self.db.get_row("vehicles", "veh1"), "charging": False}
            now = datetime(2026, 12, 11, 7, 0, tzinfo=LOCAL_TZ).astimezone(UTC)
            await self.eng._check_night_notifications(v, self._plan(), now)
            await self.eng._check_night_notifications(v, self._plan(), now + timedelta(minutes=1))
        run(go())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0][1], "EnerGitte er klar: 80 % · 12,3 kWh · 18,40 kr")
        self.assertEqual(sent[0][1]["icon"], "mdi:car-electric")

    def test_morning_receipt_warns_when_target_missed(self):
        sent = []

        async def go():
            self.eng._send_notification = AsyncMock(side_effect=lambda *a, **k: sent.append((a, k)) or True)
            self.db.add_session({"vehicle_id": "veh1", "kind": "home", "started_at": "2026-12-11T01:00:00+00:00",
                                 "ended_at": "2026-12-11T03:44:00+00:00", "kwh": 4.0, "cost": 6.0, "end_soc": 62.0})
            v = {**self.db.get_row("vehicles", "veh1"), "charging": False}
            await self.eng._check_night_notifications(
                v, self._plan(), datetime(2026, 12, 11, 7, 0, tzinfo=LOCAL_TZ).astimezone(UTC))
        run(go())
        self.assertIn("nåede ikke", sent[0][0][0])
        self.assertEqual(sent[0][1]["icon"], "mdi:alert")

    def test_vehicle_settings_default_on_and_patchable(self):
        row = self.db.get_row("vehicles", "veh1")
        self.assertTrue(row["notify_morning_receipt"] and row["notify_evening_warning"])
        self.db.save_vehicle({"notify_morning_receipt": False}, "veh1")
        row = self.db.get_row("vehicles", "veh1")
        self.assertFalse(row["notify_morning_receipt"])
        self.assertTrue(row["notify_evening_warning"])


if __name__ == "__main__":
    unittest.main()
