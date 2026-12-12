"""Tests for the setup checks, the fixes with undo, the read-only self-test and their endpoints (track D)."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("EVLEDGER_DB_PATH", str(Path(tempfile.mkdtemp()) / "evledger-test.db"))

from fastapi.testclient import TestClient  # noqa: E402

from backend import app as app_module  # noqa: E402
from backend.core import checks  # noqa: E402
from backend.db import Database  # noqa: E402

NOW = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)  # 17:00 Danish time


def slots(hours_from: int = -2, hours_to: int = 40):
    return [{"start": NOW + timedelta(hours=h), "end": NOW + timedelta(hours=h + 1)} for h in range(hours_from, hours_to)]


def ctx(**over):
    base = {
        "now": NOW,
        "settings": {"notify_targets": "mobile_app_x", "fuse_protection_enabled": "0"},
        "vehicles": [],
        "chargers": [],
        "site": {"online": True, "grid_w": 100.0},
        "state_at": NOW - timedelta(seconds=5),
        "prices": {"slots": slots(), "last_fetch": NOW - timedelta(minutes=10)},
        "sessions": [],
    }
    base.update(over)
    return base


def car(**over):
    v = {"id": "v1", "name": "Bilen", "charge_mode": "smart", "plugged": True, "charging": False, "capacity_kwh": 60.0,
         "target_soc": 80.0, "soc": 55.0, "api_driver": "tesla_fleet", "last_api_sync": (NOW - timedelta(minutes=5)).isoformat(),
         "telemetry": {"charge_limit_soc": 80}, "supports_commands": True, "week_plan_enabled": False, "week_plan": {}}
    v.update(over)
    return v


def ids(findings):
    return [f["id"] for f in findings]


class FindingsTest(unittest.TestCase):
    def test_clean_setup_has_no_findings(self):
        self.assertEqual(checks.compute_findings(ctx(vehicles=[car()])), [])

    def test_car_limit_below_target_with_fix(self):
        fs = checks.compute_findings(ctx(vehicles=[car(telemetry={"charge_limit_soc": 70})]))
        f = next(f for f in fs if f["id"] == "car_limit:v1")
        self.assertEqual(f["fix"]["action"], "raise_car_limit")
        self.assertIn("70 %", f["text"])
        self.assertIn("80 %", f["text"])

    def test_car_limit_not_flagged_when_off_or_unplugged(self):
        self.assertEqual(checks.compute_findings(ctx(vehicles=[car(charge_mode="off", telemetry={"charge_limit_soc": 50})])), [])
        self.assertEqual(checks.compute_findings(ctx(vehicles=[car(plugged=False, telemetry={"charge_limit_soc": 50})])), [])

    def test_car_limit_without_command_support_has_no_fix(self):
        fs = checks.compute_findings(ctx(vehicles=[car(telemetry={"charge_limit_soc": 70}, supports_commands=False)]))
        self.assertNotIn("fix", fs[0])

    def test_prices_missing_stale_and_tomorrow(self):
        self.assertEqual(ids(checks.compute_findings(ctx(prices={"slots": [], "last_fetch": None}))), ["prices_missing"])
        old = ctx(prices={"slots": slots(), "last_fetch": NOW - timedelta(hours=9)})
        self.assertEqual(ids(checks.compute_findings(old)), ["prices_old"])
        today_only = ctx(prices={"slots": slots(-20, 6), "last_fetch": NOW - timedelta(minutes=5)})
        self.assertEqual(ids(checks.compute_findings(today_only)), ["prices_tomorrow"])

    def test_charger_offline_and_old(self):
        ch = {"id": "c1", "name": "Laderen", "enabled": True, "online": False, "max_current": 16, "min_current": 6, "main_fuse_a": 25}
        self.assertEqual(ids(checks.compute_findings(ctx(chargers=[ch]))), ["charger_offline:c1"])
        ch2 = {**ch, "online": True}
        old = ctx(chargers=[ch2], state_at=NOW - timedelta(minutes=20))
        self.assertEqual(ids(checks.compute_findings(old)), ["charger_old:c1"])

    def test_car_data_old(self):
        v = car(last_api_sync=(NOW - timedelta(hours=8)).isoformat())
        self.assertEqual(ids(checks.compute_findings(ctx(vehicles=[v]))), ["car_old:v1"])

    def test_battery_size_from_sessions(self):
        sess = [{"vehicle_id": "v1", "start_soc": 20, "end_soc": 80, "kwh": 55.0} for _ in range(4)]  # ~82 kWh implied
        fs = checks.compute_findings(ctx(vehicles=[car(capacity_kwh=50.0)], sessions=sess))
        self.assertEqual(ids(fs), ["battery_size:v1"])
        self.assertEqual(fs[0]["fix"]["action"], "set_capacity")
        ok = checks.compute_findings(ctx(vehicles=[car(capacity_kwh=82.0)], sessions=sess))
        self.assertEqual(ok, [])
        few = checks.compute_findings(ctx(vehicles=[car(capacity_kwh=50.0)], sessions=sess[:2]))
        self.assertEqual(few, [])

    def test_fuse_inconsistent(self):
        ch = {"id": "c1", "name": "Laderen", "enabled": True, "online": True, "max_current": 32, "min_current": 6, "main_fuse_a": 25}
        self.assertEqual(ids(checks.compute_findings(ctx(chargers=[ch]))), ["fuse_charger:c1"])
        ch_b = {**ch, "max_current": 10, "min_current": 12}
        self.assertEqual(ids(checks.compute_findings(ctx(chargers=[ch_b]))), ["fuse_minmax:c1"])
        prot = ctx(settings={"notify_targets": "x", "fuse_protection_enabled": "1"}, site={"online": False, "grid_w": None})
        f = checks.compute_findings(prot)
        self.assertEqual(ids(f), ["fuse_no_meter"])
        self.assertEqual(f[0]["fix"]["action"], "fuse_protection_off")

    def test_no_notify_target(self):
        fs = checks.compute_findings(ctx(settings={"notify_targets": ""}))
        self.assertEqual(ids(fs), ["notify_target"])
        self.assertNotIn("fix", fs[0])

    def test_week_plan_off_while_smart(self):
        v = car(week_plan={"0": {"enabled": True, "ready_by": "07:00", "target_soc": 80}})
        fs = checks.compute_findings(ctx(vehicles=[v]))
        self.assertEqual(ids(fs), ["week_plan_off:v1"])
        on = car(week_plan={"0": {"enabled": True}}, week_plan_enabled=True)
        self.assertEqual(checks.compute_findings(ctx(vehicles=[on])), [])

    def test_hidden_returns_when_values_change(self):
        f1 = checks.compute_findings(ctx(vehicles=[car(telemetry={"charge_limit_soc": 70})]))
        hidden = {f1[0]["id"]: f1[0]["sig"]}
        shown, n = checks.apply_hidden(f1, hidden)
        self.assertEqual((shown, n), ([], 1))
        f2 = checks.compute_findings(ctx(vehicles=[car(telemetry={"charge_limit_soc": 60})]))
        shown, n = checks.apply_hidden(f2, hidden)
        self.assertEqual((len(shown), n), (1, 0))


class FakeEngine:
    def _notify_configured(self) -> bool:
        return True

    def __init__(self, db):
        self.db = db
        self.live_state = {}
        self.vehicle_drivers = {}
        self.charger_drivers = {}
        self.commands = []

        class P:
            slots = []
            last_fetch = None
            last_source = "none"
            last_error = None
            refreshed = 0

            async def refresh_if_due(self_inner, settings, force=False):
                self_inner.refreshed += 1
                return []

        self.prices = P()

    async def send_vehicle_command(self, vid, cmd, params=None, source="user", reason=""):
        self.commands.append((vid, cmd, params))
        return {"ok": True}

    async def sync_vehicle(self, vid, force_wake=False):
        return {"ok": True}


class FixTest(unittest.TestCase):
    def setUp(self):
        self.db = Database(Path(tempfile.mkdtemp()) / "t.db")
        self.engine = FakeEngine(self.db)

    def run_async(self, coro):
        return asyncio.new_event_loop().run_until_complete(coro)

    def test_week_plan_fix_and_undo(self):
        v = self.db.save_vehicle({"name": "Bil", "charge_mode": "smart", "week_plan": {"0": {"enabled": True}}})
        res = self.run_async(checks.apply_fix(self.engine, f"week_plan_off:{v['id']}"))
        self.assertTrue(res["ok"], res)
        self.assertTrue(self.db.get_row("vehicles", v["id"])["week_plan_enabled"])
        self.assertEqual(self.engine.commands, [])
        undo = self.run_async(checks.undo_fix(self.engine, res["undo_token"]))
        self.assertTrue(undo["ok"])
        self.assertFalse(self.db.get_row("vehicles", v["id"])["week_plan_enabled"])
        again = self.run_async(checks.undo_fix(self.engine, res["undo_token"]))
        self.assertFalse(again["ok"])

    def test_undo_expires_after_two_minutes(self):
        v = self.db.save_vehicle({"name": "Bil", "charge_mode": "smart", "week_plan": {"0": {"enabled": True}}})
        res = self.run_async(checks.apply_fix(self.engine, f"week_plan_off:{v['id']}"))
        store = self.db.get_archive(checks.UNDO_KEY)
        store[res["undo_token"]]["until"] = time.time() - 1
        self.db.set_archive(checks.UNDO_KEY, store)
        self.assertFalse(self.run_async(checks.undo_fix(self.engine, res["undo_token"]))["ok"])
        self.assertTrue(self.db.get_row("vehicles", v["id"])["week_plan_enabled"])

    def test_fuse_fix_sends_no_commands(self):
        self.db.set_settings({"fuse_protection_enabled": "1", "notify_targets": "x"})
        res = self.run_async(checks.apply_fix(self.engine, "fuse_no_meter"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.db.get_settings()["fuse_protection_enabled"], "0")
        self.assertEqual(self.engine.commands, [])
        self.run_async(checks.undo_fix(self.engine, res["undo_token"]))
        self.assertEqual(self.db.get_settings()["fuse_protection_enabled"], "1")

    def test_raise_car_limit_is_one_vehicle_command(self):
        v = self.db.save_vehicle({"name": "Bil", "charge_mode": "smart", "target_soc": 80, "plugged": True,
                                  "api_driver": "tesla_fleet"})
        self.engine.live_state = {"vehicles": {v["id"]: {"supports_commands": True, "telemetry": {"charge_limit_soc": 70}}},
                                  "updated_at": datetime.now(UTC).isoformat()}
        res = self.run_async(checks.apply_fix(self.engine, f"car_limit:{v['id']}"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.engine.commands, [(v["id"], "set_charge_limit", {"percent": 80})])
        self.run_async(checks.undo_fix(self.engine, res["undo_token"]))
        self.assertEqual(self.engine.commands[-1], (v["id"], "set_charge_limit", {"percent": 70}))

    def test_unknown_fix(self):
        self.assertFalse(self.run_async(checks.apply_fix(self.engine, "nope"))["ok"])

    def test_hide_and_unhide(self):
        checks.hide(self.db, "x", "s")
        self.assertEqual(self.db.get_archive(checks.HIDDEN_KEY), {"x": "s"})
        checks.unhide_all(self.db)
        self.assertEqual(self.db.get_archive(checks.HIDDEN_KEY), {})


class SelfTestTest(unittest.TestCase):
    def test_lines_ok_and_problems(self):
        ch = {"id": "c1", "name": "Laderen", "enabled": True, "online": True, "max_current": 16, "min_current": 6, "main_fuse_a": 25}
        lines = checks.self_test_lines(ctx(chargers=[ch], vehicles=[car()]), {})
        self.assertTrue(all(l["status"] == "ok" for l in lines), lines)
        areas = {l["area"] for l in lines}
        self.assertTrue({"Ladere", "Biler", "Elpriser", "Husmåler", "Sikring"} <= areas)
        bad = checks.self_test_lines(ctx(chargers=[ch], prices={"slots": [], "last_fetch": None}), {"c1": {"error": "ingen forbindelse"}})
        self.assertTrue(any(l["status"] == "error" and l["area"] == "Ladere" for l in bad))
        self.assertTrue(any(l["status"] == "error" and l["area"] == "Elpriser" for l in bad))

    def test_self_test_only_polls(self):
        class Tel:
            online = True

        class Drv:
            polled = 0

            async def poll(self):
                Drv.polled += 1
                return Tel()

            async def start(self):
                raise AssertionError("never send start")

            async def stop(self):
                raise AssertionError("never send stop")

            async def set_current(self, a):
                raise AssertionError("never set current")

        db = Database(Path(tempfile.mkdtemp()) / "t.db")
        eng = FakeEngine(db)
        c = db.save_charger({"name": "L", "driver": "simulator"})
        eng.charger_drivers[c["id"]] = Drv()
        res = asyncio.new_event_loop().run_until_complete(checks.self_test(eng))
        self.assertEqual(Drv.polled, 1)
        self.assertIn(res["status"], ("ok", "warning", "error"))
        self.assertTrue(res["lines"])


class EndpointTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app_module.app)
        if not app_module.auth.has_users():
            app_module.auth.create_user("admin", "hemmeligt1", role="admin")
        cls.key = app_module.auth.create_api_key("chk-admin", "admin")["api_key"]
        cls.h = {"Authorization": f"Bearer {cls.key}"}

    def test_checks_selftest_and_hide(self):
        r = self.client.get("/api/checks", headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn("findings", body)
        fid = next(f["id"] for f in body["findings"])  # at least "prices_missing" in an empty test db
        f0 = next(f for f in body["findings"] if f["id"] == fid)
        self.assertEqual(self.client.post(f"/api/checks/{fid}/hide", json={"sig": f0["sig"]}, headers=self.h).status_code, 200)
        after = self.client.get("/api/checks", headers=self.h).json()
        self.assertNotIn(fid, [f["id"] for f in after["findings"]])
        self.assertGreaterEqual(after["hidden_count"], 1)
        self.assertEqual(self.client.post("/api/checks/unhide", headers=self.h).status_code, 200)
        st = self.client.post("/api/selftest", headers=self.h)
        self.assertEqual(st.status_code, 200, st.text)
        self.assertIn("lines", st.json())
        self.assertFalse(self.client.post("/api/checks/undo", json={"token": "nope"}, headers=self.h).json()["ok"])

    def test_default_charge_mode_passes_through(self):
        v = self.client.post("/api/vehicles", json={"name": "Teststjerne"}, headers=self.h).json()
        self.assertEqual(v.get("default_charge_mode"), "smart")  # a new car's normal mode is the one it starts in
        r = self.client.patch(f"/api/vehicles/{v['id']}", json={"default_charge_mode": "price_cap"}, headers=self.h)
        self.assertEqual(r.json()["default_charge_mode"], "price_cap")
        r = self.client.patch(f"/api/vehicles/{v['id']}", json={"charge_mode": "now"}, headers=self.h)
        self.assertEqual(r.json()["default_charge_mode"], "price_cap")

    def test_unauthenticated_blocked(self):
        self.assertIn(self.client.get("/api/checks").status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
