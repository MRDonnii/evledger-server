import asyncio
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _opt in ("httpx", "cryptography", "cryptography.fernet", "websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())
if isinstance(sys.modules["cryptography.fernet"], MagicMock):
    _f = sys.modules["cryptography.fernet"].Fernet
    _f.generate_key.return_value = b"0" * 32
    _f.return_value.encrypt.side_effect = lambda b: b
    _f.return_value.decrypt.side_effect = lambda b: b

from backend.core.control import Action, ChargerState, Controller
from backend.drivers.chargers import ChargerTelemetry, ZaptecChargerDriver
from backend.db import Database
from backend.engine import ChargingEngine


class WatchdogTests(unittest.TestCase):
    def test_restored_active_plan_sets_charge_now_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            now = datetime.now(timezone.utc)
            db.set_archive(
                "active_plan:veh1",
                {
                    "mode": "smart",
                    "target_soc": 100.0,
                    "deadline": (now + timedelta(hours=4)).isoformat(),
                    "blocks": [
                        {
                            "start": (now - timedelta(minutes=5)).isoformat(),
                            "end": (now + timedelta(minutes=40)).isoformat(),
                            "kwh": 8.25,
                            "cost": 13.5,
                            "kw": 11.0,
                            "amps": 16,
                            "throttled": False,
                        }
                    ],
                },
            )
            eng = ChargingEngine(db, MagicMock())
            eng.prices.refresh_if_due = AsyncMock()
            eng.prices.current_price = MagicMock(return_value=1.5)
            eng.prices.all_slots = MagicMock(return_value=[])
            eng.prices.current_price = MagicMock(return_value=1.5)
            eng.prices.all_slots = MagicMock(return_value=[])
            vehicle = {
                "id": "veh1",
                "name": "TestCar",
                "model_key": "tesla_m3_rwd_lfp_60",
                "capacity_kwh": 57.5,
                "chemistry": "lfp",
                "charge_mode": "smart",
                "target_soc": 100.0,
                "min_soc": 20.0,
                "ready_by": "06:15",
                "soc": 73.0,
                "plugged": 1,
                "charging": 0,
                "lfp_calibration_days": 7,
                "last_full_at": now.isoformat(),
                "plan_strategy": "daily",
            }
            res = eng._plan_vehicle(vehicle, now, {})
            self.assertTrue(res["charge_now"])
            self.assertEqual(res["planned_kwh"], 8.25)
            self.assertEqual(res["planned_cost"], 13.5)

    def test_failed_start_resets_backoff_and_watchdog_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            db.save_charger(
                {
                    "id": "chg1",
                    "name": "Zaptec",
                    "driver": "simulator",
                    "enabled": 1,
                    "phases": 3,
                    "max_current": 16.0,
                    "min_current": 6.0,
                    "active_vehicle_id": "veh1",
                }
            )
            db.save_vehicle(
                {
                    "id": "veh1",
                    "name": "EnerGitte",
                    "model_key": "tesla_m3_rwd_lfp_60",
                    "capacity_kwh": 57.5,
                    "chemistry": "lfp",
                    "charge_mode": "now",
                    "target_soc": 100.0,
                    "min_soc": 20.0,
                    "ready_by": "06:15",
                    "soc": 73.0,
                    "plugged": 1,
                    "charging": 0,
                },
                "veh1",
            )
            db.set_archive("watchdog_charge:chg1", {"desired": True, "vehicle_id": "veh1", "status": "charging_now"})

            eng = ChargingEngine(db, MagicMock())
            eng.prices.refresh_if_due = AsyncMock()
            eng.prices.current_price = MagicMock(return_value=1.5)
            eng.prices.all_slots = MagicMock(return_value=[])
            drv = MagicMock()
            drv.poll = AsyncMock(
                return_value=ChargerTelemetry(state=ChargerState.PAUSED, power_w=0.0, current_a=16.0, phases=3, online=True)
            )
            drv.set_current = AsyncMock(return_value=True)
            drv.start = AsyncMock(side_effect=[False, True])
            drv.stop = AsyncMock(return_value=True)
            eng.charger_drivers["chg1"] = drv
            eng.controllers["chg1"] = Controller()
            eng._watchdog_until = time.time() + 120.0
            eng._watchdog_pending["chg1"] = {"desired": True, "vehicle_id": "veh1", "status": "charging_now"}

            asyncio.run(eng.tick())
            self.assertEqual(drv.start.await_count, 1)
            self.assertIsNone(eng.controllers["chg1"].last_command)

            # Second tick should immediately retry start() because backoff was reset
            asyncio.run(eng.tick())
            self.assertEqual(drv.start.await_count, 2)
            self.assertEqual(eng.controllers["chg1"].last_command, Action.START)

    def test_zaptec_mode5_escalates_507_to_501_then_reauthorize(self) -> None:
        drv = ZaptecChargerDriver({"charger_id": "z1", "user": "u", "password": "p"})
        drv._mode = "5"
        sent = []
        drv._send_command = AsyncMock(side_effect=lambda cid: sent.append(cid) or True)
        drv._authorize_charge = AsyncMock(side_effect=lambda: sent.append("auth") or True)

        asyncio.run(drv.start())
        asyncio.run(drv.start())
        asyncio.run(drv.start())

        self.assertEqual(sent, [507, 501, 10001, "auth"])


if __name__ == "__main__":
    unittest.main()
