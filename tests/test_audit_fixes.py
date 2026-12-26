"""Regression tests for bugs found in the v0.28.1 full code audit."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("EVLEDGER_DB_PATH", str(Path(tempfile.mkdtemp()) / "evledger-test.db"))

from backend.core.control import ChargerState  # noqa: E402
from backend.db import Database  # noqa: E402
from backend.drivers.chargers import ChargerTelemetry, ZaptecChargerDriver  # noqa: E402
from backend.drivers.prices import PriceProvider, SLOT  # noqa: E402
from backend.drivers.vehicles import TeslaFleetDriver, VehicleTelemetry, _asleep_telemetry  # noqa: E402
from backend.engine import ChargingEngine  # noqa: E402
from backend.push import PushService  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class AuditFixesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.db = Database(self.tmp / "evl.db")

    def test_db_estimate_trip_cost_uses_capacity_kwh(self) -> None:
        v = self.db.save_vehicle({"name": "TestEV", "capacity_kwh": 60.0})
        cost = self.db.estimate_trip_cost_kr({
            "vehicle_id": v["id"],
            "distance_km": 100.0,
            "start_soc": 80.0,
            "end_soc": 60.0,
        })
        # 20% of 60 kWh = 12 kWh * default 2.0 kr/kWh = 24.0 kr
        self.assertAlmostEqual(cost, 24.0, places=2)

    def test_db_connect_closes_fd(self) -> None:
        conns = []
        for _ in range(25):
            with self.db.connect() as conn:
                conns.append(conn)
                conn.execute("SELECT 1").fetchone()
        # Every exited connection should be closed and refuse further queries
        with self.assertRaises(Exception):
            conns[-1].execute("SELECT 1")

    def test_tesla_fleet_poll_backs_off_on_error(self) -> None:
        drv = TeslaFleetDriver({"vin": "TESTVIN123", "accessToken": "tok"})
        calls = 0

        async def boom(*args, **kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("429 Too Many Requests")

        with patch("httpx.AsyncClient.get", side_effect=boom):
            r1 = run(drv.poll())
            r2 = run(drv.poll())
        self.assertFalse(r1.online)
        self.assertFalse(r2.online)
        self.assertEqual(calls, 1)  # second poll must be held back by backoff
        self.assertGreater(drv._backoff_until, time.time() + 30)

    def test_asleep_telemetry_clears_driving_and_climate(self) -> None:
        cached = VehicleTelemetry(
            soc=75.0,
            plugged=True,
            charging=False,
            awake=True,
            online=True,
            extra={"charging_state": "disconnected", "charger_power_kw": 0.0, "shift_state": "D", "climate_on": True},
        )
        asleep = _asleep_telemetry(cached)
        self.assertFalse(asleep.awake)
        self.assertIsNone(asleep.read_at)
        self.assertEqual(asleep.extra["shift_state"], "P")
        self.assertFalse(asleep.extra["climate_on"])

    def test_zaptec_offline_sets_120s_next_poll(self) -> None:
        drv = ZaptecChargerDriver({"username": "u", "password": "p", "charger_id": "cid"})
        drv._token = "tok"
        drv._token_exp = time.time() + 3600
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = [{"StateId": -2, "ValueAsString": "0"}, {"StateId": 710, "ValueAsString": "1"}]
        resp.raise_for_status = MagicMock()
        with patch("httpx.AsyncClient.get", new=AsyncMock(return_value=resp)):
            tel = run(drv.poll())
        self.assertFalse(tel.online)
        self.assertGreater(drv._next_regular_poll, time.time() + 100.0)

    def test_prices_build_slots_15m_tail_and_zero_vat(self) -> None:
        pp = PriceProvider()
        t0 = datetime(2026, 12, 13, 22, 30, tzinfo=UTC)
        recs = [
            {"TimeUTC": t0.isoformat(), "DayAheadPriceDKK": 1000.0},
            {"TimeUTC": (t0 + SLOT).isoformat(), "DayAheadPriceDKK": 2000.0},
        ]
        slots = pp._build_slots(recs, vat=0.0, tariff=0.0)
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[-1].end - slots[-1].start, SLOT)
        self.assertAlmostEqual(slots[0].price, 1.0, places=3)

    def test_push_subscribe_rejects_local_ssrf_targets(self) -> None:
        ps = PushService(self.db, self.tmp)
        for bad in (
            "https://127.0.0.1/push",
            "https://10.255.0.1/push",
            "https://172.16.0.1/push",
            "https://localhost/push",
            "https://ha.local/push",
        ):
            with self.assertRaises(ValueError):
                ps.subscribe("u1", {"endpoint": bad, "keys": {"p256dh": "a" * 20, "auth": "b" * 16}})

    def test_solar_mode_creates_no_grid_blocks_and_none_soc_no_emergency(self) -> None:
        v = self.db.save_vehicle({"name": "SolarEV", "charge_mode": "solar", "soc": None, "min_soc": 20.0, "target_soc": 80.0})
        ch = self.db.save_charger({"name": "Ch1", "driver": "simulator", "active_vehicle_id": v["id"]})
        eng = ChargingEngine(self.db, MagicMock())
        drv = MagicMock()
        drv.poll = AsyncMock(return_value=ChargerTelemetry(state=ChargerState.READY, online=True, power_w=0.0))
        drv.start = AsyncMock(return_value=True)
        drv.stop = AsyncMock(return_value=True)
        drv.set_current = AsyncMock(return_value=True)
        eng.charger_drivers[ch["id"]] = drv
        eng._startup_grace_until = 0.0
        eng._online_since[ch["id"]] = time.time() - 300
        run(eng._tick())
        v_live = eng.live_state["vehicles"][v["id"]]
        self.assertEqual(v_live["blocks"], [])
        self.assertNotEqual(v_live["charge_status"], "emergency_min_soc")
        drv.start.assert_not_called()

    def test_preheat_and_user_started_do_not_poison_charge_rate(self) -> None:
        from backend.core import plan as plan_core
        v = self.db.save_vehicle({
            "name": "FrostEV",
            "charge_mode": "smart",
            "soc": 78.0,
            "target_soc": 80.0,
            "capacity_kwh": 75.0,
            "last_api_sync": datetime.now(UTC).isoformat(),
        })
        ch = self.db.save_charger({"name": "Ch1", "driver": "simulator", "max_current": 16.0, "phases": 3, "active_vehicle_id": v["id"]})
        eng = ChargingEngine(self.db, MagicMock())
        # 2.1 kW cabin preheating under user_started or scheduled_charging must never be learned
        tel_preheat = ChargerTelemetry(state=ChargerState.CHARGING, online=True, power_w=2100.0, setpoint_a=16.0)
        for i in range(40):
            eng._learn_charge_rate(ch["id"], v, tel_preheat, "user_started", 16.0, False, 1000.0 + i)
            eng._learn_charge_rate(ch["id"], v, tel_preheat, "scheduled_charging", 16.0, False, 2000.0 + i)
        # Even at 10 kW, active cabin climate must not pollute charge rate learning
        tel_full = ChargerTelemetry(state=ChargerState.CHARGING, online=True, power_w=10500.0, setpoint_a=16.0)
        v_climate = {**v, "climate_on": True}
        eng._learn_charge_rate(ch["id"], v_climate, tel_full, "scheduled_charging", 16.0, False, 3000.0)
        self.assertNotIn(v["id"], eng._rate_cache)
        # Poisoned DB entry from earlier version is ignored by planner and self-heals on real charge
        self.db.set_archive(f"charge_rate:{v['id']}", {"1": {"kw": 2.0, "n": 120}})
        p_kw = plan_core.plan_power_kw(40.0, 80.0, 11.04, self.db.get_archive(f"charge_rate:{v['id']}"))
        self.assertGreater(p_kw, 10.0)
        eng._learn_charge_rate(ch["id"], v, tel_full, "scheduled_charging", 16.0, False, 4000.0)
        self.assertAlmostEqual(eng._rate_cache[v["id"]]["1"]["kw"], 10.5, places=1)
        self.assertEqual(eng._rate_cache[v["id"]]["1"]["n"], 1)

    def test_poisoned_saved_active_plan_is_not_restored(self) -> None:
        from backend.drivers.prices import PriceSlot
        now_local = datetime.now(UTC).astimezone()
        base = now_local.replace(minute=0, second=0, microsecond=0)
        # Expensive right now (2.50 kr), cheap 8-12 hours later (1.40 kr)
        slots = []
        for i in range(72):
            st = (base + timedelta(minutes=15 * i)).astimezone(UTC)
            price = 1.40 if 28 <= i < 48 else 2.50
            slots.append(PriceSlot(start=st, end=st + timedelta(minutes=15), price=price))
        ready_dt = base + timedelta(hours=13)
        v = self.db.save_vehicle({
            "name": "TestEV",
            "charge_mode": "smart",
            "soc": 40.0,
            "target_soc": 80.0,
            "capacity_kwh": 75.0,
            "plugged": True,
            "ready_by": ready_dt.strftime("%H:%M"),
        })
        self.db.save_charger({"name": "Ch1", "driver": "simulator", "max_current": 16.0, "phases": 3, "active_vehicle_id": v["id"]})
        # Simulate poisoned learned rate + poisoned live active_plan starting now at 2.7 kW
        self.db.set_archive(f"charge_rate:{v['id']}", {"1": {"kw": 2.0, "n": 120}})
        self.db.set_archive(f"active_plan:{v['id']}", {
            "mode": "smart",
            "target_soc": 80.0,
            "deadline": ready_dt.astimezone(UTC).isoformat(),
            "blocks": [{
                "start": (now_local - timedelta(minutes=10)).isoformat(),
                "end": (ready_dt - timedelta(minutes=20)).isoformat(),
                "kwh": 35.0,
                "cost": 75.3,
                "kw": 2.7,
                "amps": 16,
                "throttled": False,
            }],
        })
        eng = ChargingEngine(self.db, MagicMock())
        eng.prices.slots = slots
        res = eng._plan_vehicle(v, now_local)
        self.assertNotEqual(res["plan_source"], "restored")
        self.assertGreater(res["plan_power_kw"], 10.0)
        self.assertFalse(res["charge_now"])

    def test_commute_best_hour_uses_contiguous_cheapest_window(self):
        from zoneinfo import ZoneInfo
        from backend.commute import compute_commute_advice
        from backend.drivers.prices import PriceSlot

        tz = ZoneInfo("Europe/Copenhagen")
        now_local = datetime(2026, 12, 26, 19, 30, tzinfo=tz)
        # Tomorrow 00:00-06:00: 00:30 is a single slightly cheaper outlier (0.285),
        # while the real cheapest 3h window is 03:00-06:00 (0.263-0.276).
        base = datetime(2026, 12, 27, 0, 0, tzinfo=tz)
        slots = []
        for i in range(48):
            st = base + timedelta(minutes=15 * i)
            hhmm = st.strftime("%H:%M")
            if hhmm == "00:30":
                price = 0.285
            elif "03:00" <= hhmm < "05:30":
                price = 0.265
            elif "00:00" <= hhmm < "06:00":
                price = 0.290
            else:
                price = 0.70
            slots.append(PriceSlot(start=st.astimezone(UTC), end=(st + timedelta(minutes=15)).astimezone(UTC), price=price))

        v = {
            "id": "v1",
            "name": "TestEV",
            "chemistry": "lfp",
            "capacity_kwh": 60.0,
            "soc": 60.0,
            "target_soc": 100.0,
            "min_soc": 20.0,
            "commute_config": {"enabled": True, "round_trip_km": 60.0, "days": [0, 1, 2, 3, 4, 5, 6]},
        }
        adv = compute_commute_advice(v, slots, now_local)
        self.assertIsNotNone(adv)
        tomorrow = next(d for d in adv["days"] if d["date"] == "2026-12-27")
        # Must anchor the 3h window inside the actual cheapest block (02:30-03:00), NOT 00:30.
        self.assertGreaterEqual(tomorrow["best_hour"], "02:30")
        self.assertLessEqual(tomorrow["best_hour"], "03:00")


if __name__ == "__main__":
    unittest.main()
