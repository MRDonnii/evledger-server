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
from backend.core import plan as plan_core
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
                    # (the same departure as the plan's: a plan for another departure is never restored)
                    "deadline": plan_core.next_deadline(now, plan_core.parse_clock("06:15")).isoformat(),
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

    # The old watchdog tests (re-authorise loop, 507->501->10001 escalation) were removed on purpose:
    # that behaviour faulted the car on 7 and 9 Dec 2026. See tests/test_safe_start.py.

if __name__ == "__main__":
    unittest.main()
