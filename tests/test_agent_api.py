"""Tester for agent-nøgler: skrivebeskyttet adgang, ingen hemmeligheder, MCP-protokol."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("EVLEDGER_DB_PATH", str(Path(tempfile.mkdtemp()) / "evledger-test.db"))

from fastapi.testclient import TestClient  # noqa: E402

from backend import app as app_module  # noqa: E402
from backend.auth import agent_request_allowed  # noqa: E402


class AgentAccessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app_module.app)
        app_module.auth.create_user("admin", "hemmeligt1", role="admin")
        cls.agent_key = app_module.auth.create_api_key("test-agent", "agent")["api_key"]
        cls.admin_key = app_module.auth.create_api_key("test-admin", "admin")["api_key"]

    def hdr(self, key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"}

    def test_allowlist_rules(self) -> None:
        self.assertTrue(agent_request_allowed("GET", "/api/agent/overview"))
        self.assertTrue(agent_request_allowed("GET", "/api/health"))
        self.assertFalse(agent_request_allowed("POST", "/api/agent/overview"))
        self.assertFalse(agent_request_allowed("GET", "/api/settings"))
        self.assertFalse(agent_request_allowed("GET", "/api/vehicles"))
        self.assertFalse(agent_request_allowed("DELETE", "/api/vehicles/x"))

    def test_agent_reads_overview_without_secrets(self) -> None:
        r = self.client.get("/api/agent/overview", headers=self.hdr(self.agent_key))
        self.assertEqual(r.status_code, 200)
        body = r.text.lower()
        for secret in ("accesstoken", "refreshtoken", "ha_token", "api_key", "password"):
            self.assertNotIn(secret, body)

    def test_agent_diagnostics_and_logs(self) -> None:
        self.assertEqual(self.client.get("/api/agent/diagnostics", headers=self.hdr(self.agent_key)).status_code, 200)
        self.assertEqual(self.client.get("/api/agent/logs", headers=self.hdr(self.agent_key)).status_code, 200)
        self.assertEqual(self.client.get("/api/agent/sessions?limit=3", headers=self.hdr(self.agent_key)).status_code, 200)

    def test_agent_is_blocked_everywhere_else(self) -> None:
        for method, path in (("GET", "/api/settings"), ("GET", "/api/state"), ("GET", "/api/vehicles"),
                             ("GET", "/api/api-keys"), ("POST", "/api/sessions/consolidate"),
                             ("POST", "/api/vehicles/x/command"), ("DELETE", "/api/vehicles/x"),
                             ("PUT", "/api/settings"), ("GET", "/api/backup/download")):
            r = self.client.request(method, path, headers=self.hdr(self.agent_key))
            self.assertEqual(r.status_code, 403, f"{method} {path} burde være 403, var {r.status_code}")

    def test_no_key_is_rejected_and_admin_still_works(self) -> None:
        self.assertEqual(self.client.get("/api/agent/overview").status_code, 401)
        self.assertEqual(self.client.get("/api/agent/overview", headers=self.hdr(self.admin_key)).status_code, 200)
        self.assertEqual(self.client.get("/api/state", headers=self.hdr(self.admin_key)).status_code, 200)

    def test_invalid_role_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            app_module.auth.create_api_key("x", "superuser")

    def test_mcp_protocol(self) -> None:
        script = ROOT / "scripts" / "evledger_mcp.py"
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "evledger_overview", "arguments": {}}},
        ]
        out = subprocess.run([sys.executable, str(script)], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                             capture_output=True, text=True, timeout=20, env={"PATH": os.environ.get("PATH", "")})
        replies = [json.loads(line) for line in out.stdout.splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        names = {t["name"] for t in replies[1]["result"]["tools"]}
        self.assertIn("evledger_diagnostics", names)
        self.assertTrue(replies[2]["result"]["isError"])  # uden URL/nøgle skal den fejle pænt


if __name__ == "__main__":
    unittest.main()
