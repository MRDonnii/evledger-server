"""The command governor is the one gate for every charger and car command (see CLAUDE.md, "Ladesikkerhed")."""
import asyncio
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
for _opt in ("websockets", "websockets.asyncio", "websockets.asyncio.server"):
    sys.modules.setdefault(_opt, MagicMock())

from backend.core.governor import CommandGovernor
from backend.db import Database
from backend.engine import ChargingEngine


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def gov() -> tuple[CommandGovernor, Clock]:
    clock = Clock()
    g = CommandGovernor(clock=clock)
    g.note_health("charger:c", True, True)
    return g, clock


def send(g: CommandGovernor, cmd: str, value=None, target: str = "charger:c") -> bool:
    d = g.check(target, cmd, value)
    if d.allowed:
        g.record(target, cmd, value)
    return d.allowed


class GovernorRules(unittest.TestCase):
    def test_refuses_while_offline_or_stale(self) -> None:
        g, _ = gov()
        g.note_health("charger:c", False, True)
        self.assertEqual(g.check("charger:c", "start").rule, "offline")
        g.note_health("charger:c", True, False)
        self.assertEqual(g.check("charger:c", "set_current", 16).rule, "stale")
        self.assertEqual(CommandGovernor().check("charger:new", "start").rule, "offline")  # unknown until seen

    def test_no_opposite_command_within_two_minutes(self) -> None:
        g, clock = gov()
        self.assertTrue(send(g, "stop"))
        clock.t += 60
        self.assertEqual(g.check("charger:c", "start").rule, "opposite")
        clock.t += 61
        self.assertTrue(send(g, "start"))

    def test_same_command_cooldown_and_spacing(self) -> None:
        g, clock = gov()
        self.assertTrue(send(g, "start"))
        clock.t += 5
        self.assertEqual(g.check("charger:c", "stop").rule, "spacing")
        clock.t += 30
        self.assertEqual(g.check("charger:c", "authorize").rule, "repeat")

    def test_toggle_windows(self) -> None:
        g, clock = gov()
        self.assertTrue(send(g, "start"))
        clock.t += 121
        self.assertTrue(send(g, "stop"))
        clock.t += 121  # 4 min after the first: a third within 5 min is refused
        self.assertFalse(send(g, "start"))
        sent = 2
        for _ in range(40):
            clock.t += 121
            if send(g, "start" if sent % 2 == 0 else "stop"):
                sent += 1
        toggles = [t for t, c, _ in g.history("charger:c")]
        for t in toggles:  # never more than 6 in any 30 min, never more than 2 in any 5 min
            self.assertLessEqual(sum(1 for u in toggles if t <= u < t + 1800), 6)
            self.assertLessEqual(sum(1 for u in toggles if t <= u < t + 300), 2)

    def test_current_changes(self) -> None:
        g, clock = gov()
        self.assertTrue(send(g, "set_current", 8))
        clock.t += 30
        self.assertEqual(g.check("charger:c", "set_current", 16).rule, "spacing")
        clock.t += 31
        self.assertTrue(send(g, "set_current", 16))
        clock.t += 120
        self.assertEqual(g.check("charger:c", "set_current", 16).rule, "repeat")

    def test_restart_is_a_toggle_and_at_most_one_per_30_min(self) -> None:
        g, clock = gov()
        self.assertTrue(send(g, "restart"))
        clock.t += 10
        self.assertEqual(g.check("charger:c", "start").rule, "spacing")
        clock.t += 300
        self.assertTrue(send(g, "start"))  # the one start after the restart
        clock.t += 600
        self.assertEqual(g.check("charger:c", "restart").rule, "restart")
        self.assertEqual(g.check("charger:c", "firmware_update").rule, "restart")
        clock.t += 1800
        self.assertTrue(send(g, "restart"))

    def test_restart_refused_while_offline_or_stale(self) -> None:
        g, _ = gov()
        g.note_health("charger:c", False, True)
        self.assertEqual(g.check("charger:c", "restart").rule, "offline")
        g.note_health("charger:c", True, False)
        self.assertEqual(g.check("charger:c", "restart").rule, "stale")

    def test_replug_starts_clean(self) -> None:
        g, clock = gov()
        send(g, "start")
        g.reset("charger:c")
        clock.t += 1
        self.assertTrue(send(g, "stop"))


class GovernorInTheEngine(unittest.TestCase):
    def test_car_commands_pass_the_governor_and_refusals_are_told_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "t.db")
            db.save_vehicle({"id": "veh1", "name": "Testbil", "model_key": "x", "capacity_kwh": 60.0, "chemistry": "lfp",
                             "charge_mode": "now", "target_soc": 80.0}, "veh1")
            eng = ChargingEngine(db, MagicMock())
            clock = Clock()
            eng.governor.clock = clock
            drv = MagicMock(supports_commands=True)
            drv.send_command = AsyncMock(return_value={"ok": True})
            eng.vehicle_drivers["veh1"] = drv
            eng._send_notification = AsyncMock(return_value=True)
            run = asyncio.run
            self.assertTrue(run(eng.send_vehicle_command("veh1", "charge_start"))["ok"])
            res = run(eng.send_vehicle_command("veh1", "charge_stop"))
            self.assertTrue(res.get("refused"))
            run(eng.send_vehicle_command("veh1", "charge_stop"))
            self.assertEqual(drv.send_command.await_count, 1)
            self.assertEqual(eng._send_notification.await_count, 1)


class OnlyThroughTheGovernor(unittest.TestCase):
    """Lint: no code outside the drivers may call a charger or car command directly."""

    DIRECT = re.compile(
        r"\.(start|stop|set_current|set_phases|send_command|remote_start|remote_stop|_send_command|_authorize_charge"
        r"|restart|resume|authorize|deauthorize|upgrade_firmware|set_cable_lock)\("
    )
    ALLOWED = {
        ("backend/engine.py", "drv.send_command("),  # inside send_vehicle_command, after governor.check
    }

    def test_no_direct_command_calls(self) -> None:
        offenders = []
        for path in sorted((ROOT / "backend").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel.startswith("backend/drivers/") or rel == "backend/core/governor.py":
                continue
            for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                for m in self.DIRECT.finditer(code):
                    obj = code[: m.start()].split()[-1] if code[: m.start()].split() else ""
                    call = f"{obj.split('(')[-1].split('=')[-1]}.{m.group(1)}("
                    if call.startswith(("engine.", "ocpp_server.", "self._task", "afir_map", "asyncio")):
                        continue  # the engine's own lifecycle (engine.start()/stop()), not a device command
                    if (rel, call) in self.ALLOWED:
                        continue
                    offenders.append(f"{rel}:{no}: {line.strip()}")
        self.assertEqual(offenders, [], "charger/car commands must go through the governor (_charger_cmd/send_vehicle_command)")

    def test_no_raw_device_api_outside_the_drivers(self) -> None:
        hosts = re.compile(r"api\\.zaptec\\.com|api\.zaptec\.com|owner-api\.teslamotors|fleet-api\.prd|api\.easee\.com|wallbox\.com")
        bad = [p.relative_to(ROOT).as_posix() for p in (ROOT / "backend").rglob("*.py")
               if not p.relative_to(ROOT).as_posix().startswith(("backend/drivers/", "backend/catalog/"))
               and hosts.search(p.read_text(encoding="utf-8"))]
        self.assertEqual(bad, [])

    def test_both_gates_check_the_governor(self) -> None:
        src = (ROOT / "backend/engine.py").read_text(encoding="utf-8")
        for fn in ("async def _charger_cmd", "async def send_vehicle_command"):
            body = src[src.index(fn): src.index("\n    async def ", src.index(fn) + 10)]
            self.assertIn("self.governor.check(", body, fn)
            self.assertLess(body.index("self.governor.check("), body.index("await "), fn)


if __name__ == "__main__":
    unittest.main()
