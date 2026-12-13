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


if __name__ == "__main__":
    unittest.main()
