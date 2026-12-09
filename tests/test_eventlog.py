import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.core import eventlog


class EventLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        # fresh module state for each test
        eventlog._configured = False
        eventlog._log_dir = None
        eventlog._recent.clear()
        eventlog._events_logger.handlers = []
        eventlog.setup_logging(Path(self.tmp.name))

    def tearDown(self) -> None:
        for h in eventlog._events_logger.handlers:
            h.close()
        eventlog._events_logger.handlers = []
        self.tmp.cleanup()

    def test_events_are_written_as_json_lines_and_read_back(self) -> None:
        eventlog.event("command", "Zaptec ResumeCharging", charger_id="c1", command=507, ok=True, password="hemmelig")
        eventlog.event("decision", "lad", charger_id="c1", desired=True)
        lines = (Path(self.tmp.name) / eventlog.EVENTS_FILE).read_text().splitlines()
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        self.assertEqual(first["kind"], "command")
        self.assertEqual(first["command"], 507)
        self.assertEqual(first["password"], "***")  # secrets never reach the log
        self.assertIn("ts", first)
        rows = eventlog.read_events(kind="command")
        self.assertEqual([r["msg"] for r in rows], ["Zaptec ResumeCharging"])
        self.assertEqual(len(eventlog.read_events(contains="lad")), 1)

    def test_rotated_files_are_read_too(self) -> None:
        d = Path(self.tmp.name)
        (d / f"{eventlog.EVENTS_FILE}.1").write_text(json.dumps({"ts": "2026-12-09T03:39:36", "kind": "fault", "msg": "gammel"}) + "\n")
        eventlog.event("fault", "ny")
        rows = eventlog.read_events(kind="fault")
        self.assertEqual([r["msg"] for r in rows], ["gammel", "ny"])
        self.assertEqual([r["msg"] for r in eventlog.read_events(kind="fault", since="2026-12-09T04:00")], ["ny"])

    def test_text_format(self) -> None:
        eventlog.event("watchdog", "burde lade", state="paused")
        txt = eventlog.format_text(eventlog.read_events())
        self.assertIn("watchdog", txt)
        self.assertIn('"state": "paused"', txt)


if __name__ == "__main__":
    unittest.main()
