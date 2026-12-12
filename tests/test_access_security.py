"""Roles on the server, login throttle, uploads, cookie flags, docs and the updater's safety bits."""
from __future__ import annotations

import asyncio
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("EVLEDGER_DB_PATH", str(Path(tempfile.mkdtemp()) / "evledger-test.db"))

from fastapi.testclient import TestClient  # noqa: E402

from backend import app as app_module  # noqa: E402
from backend.auth import LoginThrottle  # noqa: E402

LAN = ("192.168.1.20", 50000)
PW = "pw123456!!"


def _login(client: TestClient, user: str) -> None:
    r = client.post("/api/auth/login", json={"username": user, "password": PW})
    assert r.status_code == 200, r.text


class RolesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        a = app_module
        for name, role in (("adm_t", "admin"), ("fam_t", "family"), ("gst_t", "guest")):
            try:
                a.auth.create_user(name, PW, role)
            except Exception:  # already there
                pass
        cls.vid = a.db.save_vehicle({"name": "T", "api_driver": "tesla_fleet",
                                     "api_config": {"accessToken": "S", "vin": "V"}})["id"]
        cls.clients = {}
        for key, name in (("admin", "adm_t"), ("family", "fam_t"), ("guest", "gst_t")):
            c = TestClient(a.app, client=LAN)
            _login(c, name)
            cls.clients[key] = c

    def _status(self, role: str, method: str, path: str, body=None) -> int:
        return self.clients[role].request(method, path, json=body if body is not None else {}).status_code

    def test_vehicle_patch_setup_fields_admin_only(self) -> None:
        path = f"/api/vehicles/{self.vid}"
        evil = {"api_config": {"command_proxy_url": "http://evil.example"}}
        self.assertEqual(self._status("guest", "PATCH", path, {"charge_mode": "smart"}), 403)
        self.assertEqual(self._status("family", "PATCH", path, evil), 403)
        self.assertEqual(self._status("family", "PATCH", path, {"charge_mode": "smart", "name": "x"}), 403)
        self.assertNotIn("evil", str(app_module.db.get_row("vehicles", self.vid)["api_config"]))
        self.assertEqual(self._status("family", "PATCH", path, {"target_soc": 70, "ready_by": "06:30",
                                                                "smart_days": []}), 200)
        self.assertEqual(self._status("admin", "PATCH", path, {"name": "T2"}), 200)

    def test_guest_is_read_only(self) -> None:
        g = self.clients["guest"]
        self.assertEqual(g.get("/api/vehicles").status_code, 200)
        for method, path in (("POST", f"/api/vehicles/{self.vid}/command"), ("POST", f"/api/vehicles/{self.vid}/sync"),
                             ("POST", "/api/trips"), ("POST", "/api/tyres"), ("POST", "/api/ha-bridge/push"),
                             ("POST", f"/api/vehicles/{self.vid}/image"), ("POST", "/api/sessions/consolidate")):
            self.assertEqual(self._status("guest", method, path), 403, path)
        for method, path in (("POST", "/api/simulator"), ("GET", "/api/backup/list"), ("GET", "/api/settings"),
                             ("POST", f"/api/chargers", ), ("GET", "/api/users")):
            self.assertEqual(self._status("family", method, path), 403, path)

    def test_family_may_send_car_commands(self) -> None:
        # Past the role check (the command itself may fail without a real car, but never with 403).
        self.assertNotEqual(self._status("family", "POST", f"/api/vehicles/{self.vid}/command", {"command": "x"}), 403)


class LoginTest(unittest.TestCase):
    def test_throttle_grows_and_resets(self) -> None:
        now = [0.0]
        t = LoginThrottle(clock=lambda: now[0])
        keys = ["u:a", "ip:1"]
        for _ in range(5):
            self.assertEqual(t.wait_seconds(keys), 0)
            t.record_failure(keys)
        t.record_failure(keys)  # 6th failure -> first wait
        self.assertGreater(t.wait_seconds(keys), 0)
        w1 = t.wait_seconds(keys)
        for _ in range(20):
            t.record_failure(keys)
        self.assertLessEqual(t.wait_seconds(keys), 900)
        self.assertGreater(t.wait_seconds(keys), w1)
        now[0] += 901
        self.assertEqual(t.wait_seconds(keys), 0)  # the owner is never locked out for long
        t.record_failure(keys)
        t.reset(keys)
        self.assertEqual(t.wait_seconds(keys), 0)

    def test_login_endpoint_blocks_after_failures_even_with_new_address(self) -> None:
        a = app_module
        try:
            a.auth.create_user("thr_t", PW, "family")
        except Exception:
            pass
        c = TestClient(a.app, client=LAN)
        codes = []
        for i in range(8):
            r = c.post("/api/auth/login", json={"username": "thr_t", "password": "wrong"},
                       headers={"X-Forwarded-For": f"203.0.113.{i}"})
            codes.append(r.status_code)
        self.assertEqual(codes[:5], [401] * 5)
        self.assertEqual(codes[-1], 429)
        r = c.post("/api/auth/login", json={"username": "thr_t", "password": PW})
        self.assertEqual(r.status_code, 429)
        self.assertIn("Vent", r.json()["detail"])
        a.login_throttle.reset(["u:thr_t", "ip:192.168.1.20"])
        self.assertEqual(c.post("/api/auth/login", json={"username": "thr_t", "password": PW}).status_code, 200)

    def test_cookie_secure_only_over_https(self) -> None:
        a = app_module
        c = TestClient(a.app, client=LAN)
        r = c.post("/api/auth/login", json={"username": "adm_t", "password": PW})
        self.assertNotIn("secure", r.headers["set-cookie"].lower())
        r = c.post("/api/auth/login", json={"username": "adm_t", "password": PW},
                   headers={"X-Forwarded-Proto": "https"})
        self.assertIn("secure", r.headers["set-cookie"].lower())

    def test_setup_only_once(self) -> None:
        c = TestClient(app_module.app, client=LAN)
        r = c.post("/api/auth/setup", json={"username": "x", "password": PW})
        self.assertEqual(r.status_code, 400)  # users already exist


class UploadsAndDocsTest(unittest.TestCase):
    def test_upload_headers_and_docs(self) -> None:
        a = app_module
        (a.UPLOADS_DIR / "t_sec.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
        (a.UPLOADS_DIR / "t_sec.png").write_bytes(b"\x89PNG")
        c = TestClient(a.app, client=LAN)
        r = c.get("/api/uploads/t_sec.svg")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertIn("sandbox", r.headers["content-security-policy"])
        r = c.get("/api/uploads/t_sec.png")
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertEqual(c.get("/docs").status_code, 401)
        self.assertEqual(c.get("/openapi.json").status_code, 401)
        _login(c, "adm_t")
        self.assertEqual(c.get("/openapi.json").status_code, 200)
        self.assertEqual(c.get("/docs").status_code, 200)
        self.assertEqual(c.get("/").headers.get("cache-control"), "no-cache")


class _FakeResp:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def raise_for_status(self) -> None:
        pass


class _FakeClient:
    content = b""

    def __init__(self, *a, **k) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a) -> None:
        return None

    async def get(self, url):
        return _FakeResp(self.content)


def _tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (("repo-main/backend/newfile.py", b"X = 1\n"), ("repo-main/requirements.txt", b"foo==2\n")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class UpdaterTest(unittest.TestCase):
    def _run(self, pip_rc: int) -> dict:
        a = app_module
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "backend").mkdir()
            (Path(root) / "requirements.txt").write_text("foo==1\n")
            _FakeClient.content = _tarball()
            closed = []

            def fake_task(coro):
                closed.append(1)
                coro.close()

            fake_run = mock.Mock(return_value=subprocess.CompletedProcess([], pip_rc, "", "boom" if pip_rc else ""))
            with mock.patch.object(a, "__file__", str(Path(root) / "backend" / "app.py")), \
                    mock.patch.object(a.httpx, "AsyncClient", _FakeClient), \
                    mock.patch.object(a, "_fetch_github_commits", mock.AsyncMock(return_value=[])), \
                    mock.patch("subprocess.run", fake_run), \
                    mock.patch("asyncio.create_task", fake_task):
                res = asyncio.run(a.system_update_apply({}))
            self.assertTrue((Path(root) / "backend" / "newfile.py").is_file())
            self.assertEqual((Path(root) / "requirements.txt").read_text(), "foo==2\n")
            fake_run.assert_called_once()
            return res

    def test_happy_path(self) -> None:
        res = self._run(0)
        self.assertTrue(res["ok"])
        self.assertNotIn("warning", res)

    def test_pip_failure_is_visible(self) -> None:
        res = self._run(1)
        self.assertTrue(res["ok"])
        self.assertIn("warning", res)
        self.assertIn("boom", res["pip_error"])


if __name__ == "__main__":
    unittest.main()
