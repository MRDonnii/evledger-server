"""Tests for fjernadgang via Tailscale: subprocesses are faked, nothing real is started."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("EVLEDGER_DB_PATH", str(Path(tempfile.mkdtemp()) / "evledger-test.db"))

from backend import remote_access as ra  # noqa: E402

LOGIN = "https://login.tailscale.com/a/abc123def"


class FakeDB:
    def __init__(self, **init: str) -> None:
        self.s: dict[str, str] = dict(init)

    def get_settings(self) -> dict[str, str]:
        return dict(self.s)

    def set_settings(self, updates: dict) -> None:
        self.s.update({k: str(v) for k, v in updates.items()})


class FakeStream:
    def __init__(self, lines: list[str]) -> None:
        self.lines = [ln.encode() for ln in lines]

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        if not self.lines:
            await asyncio.sleep(3600)  # `tailscale up` keeps waiting like the real one
        return self.lines.pop(0)


class FakeProc:
    def __init__(self, out: str = "", rc: int | None = 0, lines: list[str] | None = None) -> None:
        self._out, self._rc = out, rc
        self.returncode: int | None = None if rc is None else rc
        self.stdout = FakeStream(lines) if lines is not None else None
        self.signals: list[int] = []

    async def communicate(self):
        return self._out.encode(), b""

    async def wait(self):
        if self.returncode is None:
            self.returncode = -15
        return self.returncode

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        self.returncode = -sig

    def kill(self) -> None:
        self.returncode = -9


class FakeTailscale:
    """Answers like tailscale/tailscaled; `status` is set by the test."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.status: dict = {"BackendState": "NeedsLogin"}
        self.daemons: list[FakeProc] = []

    async def __call__(self, *argv: str, **_kw):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        name = Path(argv[0]).name
        if name == "tailscaled":
            p = FakeProc(rc=None)
            self.daemons.append(p)
            return p
        sub = [a for a in argv[1:] if not a.startswith("--socket=")]
        if sub[:1] == ["up"]:
            return FakeProc(rc=None, lines=["\n", "To authenticate, visit:\n", "\n", f"\t{LOGIN}\n"])
        if sub[:2] == ["status", "--json"]:
            return FakeProc(json.dumps(self.status))
        return FakeProc("")

    def cli(self, first: str) -> list[list[str]]:
        return [c for c in self.calls if Path(c[0]).name == "tailscale" and first in c]


RUNNING = {
    "BackendState": "Running",
    "Self": {"DNSName": "evledger.tail1234.ts.net."},
    "CurrentTailnet": {"Name": "user@example.com", "MagicDNSSuffix": "tail1234.ts.net"},
    "CertDomains": ["evledger.tail1234.ts.net"],
}


class RemoteAccessTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        bins = self.tmp / "bin"
        bins.mkdir()
        for b in ("tailscale", "tailscaled"):
            (bins / b).write_text("")
        self.env = mock.patch.dict(os.environ, {"EVLEDGER_TAILSCALE_BIN_DIR": str(bins)})
        self.env.start()
        self.ts = FakeTailscale()
        self.exec = mock.patch.object(ra, "_exec", self.ts)
        self.exec.start()
        self.db = FakeDB()
        self.r = ra.RemoteAccess(self.db, data_dir=self.tmp / "data", app_port=8780, base_path="")
        self.r.POLL_S = self.r.POLL_UP_S = 3600  # the loop runs one step; the test drives refresh()

    async def asyncTearDown(self) -> None:
        await self.r.shutdown()
        self.exec.stop()
        self.env.stop()

    async def _settle(self) -> None:
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_full_cycle(self) -> None:
        self.assertEqual(self.r.status()["state"], "off")
        st = await self.r.enable("EV Ledger")
        self.assertEqual(self.db.s["remote_access_enabled"], "1")
        self.assertEqual(self.db.s["remote_access_hostname"], "ev-ledger")
        await self._settle()
        st = self.r.status()
        self.assertEqual(st["state"], "needs_login")
        self.assertEqual(st["login_url"], LOGIN)
        up = self.ts.cli("up")[0]
        self.assertIn("--hostname=ev-ledger", up)
        self.assertFalse(any(a.startswith("--authkey") for a in up))

        self.ts.status = dict(RUNNING)
        await self.r.refresh()
        st = self.r.status()
        self.assertEqual(st["state"], "running")
        self.assertTrue(st["logged_in"])
        self.assertEqual(st["dns_name"], "evledger.tail1234.ts.net")
        self.assertEqual(st["url"], "https://evledger.tail1234.ts.net")
        self.assertEqual(st["login_url"], "")
        self.assertTrue(st["https_ok"])
        self.assertEqual(self.db.s["public_base_url"], "https://evledger.tail1234.ts.net")
        serve = self.ts.cli("serve")[0]
        self.assertEqual(serve[-4:], ["serve", "--bg", "--https=443", "http://127.0.0.1:8780"])

        await self.r.refresh()  # serve only once
        self.assertEqual(len(self.ts.cli("serve")), 1)

        daemon = self.ts.daemons[0]
        st = await self.r.disable()
        self.assertEqual(st["state"], "off")
        self.assertFalse(st["enabled"])
        self.assertIsNotNone(daemon.returncode)  # tailscaled stopped
        self.assertTrue(any("reset" in c for c in self.ts.cli("serve")))
        self.assertEqual(self.db.s["public_base_url"], "")

    async def test_no_https_certificates_gives_hint_and_no_serve(self) -> None:
        await self.r.enable("")
        self.ts.status = dict(RUNNING, CertDomains=None)
        await self.r.refresh()
        st = self.r.status()
        self.assertEqual(st["state"], "running")
        self.assertFalse(st["https_ok"])
        self.assertIn("HTTPS Certificates", st["https_hint"])
        self.assertEqual(st["url"], "")
        self.assertFalse(self.r.served)
        self.assertNotIn("public_base_url", self.db.s)
        self.ts.status = dict(RUNNING)  # user turned it on in the admin console
        await self.r.refresh()
        self.assertTrue(self.r.served)
        self.assertEqual(self.r.status()["https_hint"], "")

    async def test_public_base_url_not_overwritten_if_user_set(self) -> None:
        self.db.s["public_base_url"] = "https://ev.example.org"
        await self.r.enable("evledger")
        self.ts.status = dict(RUNNING)
        await self.r.refresh()
        self.assertEqual(self.db.s["public_base_url"], "https://ev.example.org")
        await self.r.disable()
        self.assertEqual(self.db.s["public_base_url"], "https://ev.example.org")

    async def test_own_public_base_url_follows_new_name(self) -> None:
        await self.r.enable("evledger")
        self.ts.status = dict(RUNNING)
        await self.r.refresh()
        self.ts.status = dict(RUNNING, Self={"DNSName": "bil.tail1234.ts.net."})
        await self.r.refresh()
        self.assertEqual(self.db.s["public_base_url"], "https://bil.tail1234.ts.net")

    async def test_no_clash_with_host_tailscale(self) -> None:
        await self.r.enable("evledger")
        argv = self.ts.calls[0]
        self.assertEqual(Path(argv[0]).name, "tailscaled")
        data = str(self.tmp / "data" / "tailscale")
        self.assertIn("--port=0", argv)
        self.assertIn("--tun=userspace-networking", argv)
        self.assertIn(f"--socket={data}/tailscaled.sock", argv)
        self.assertIn(f"--state={data}/tailscaled.state", argv)
        for c in self.ts.calls[1:]:
            self.assertIn(f"--socket={data}/tailscaled.sock", c)  # never the host's default socket

    async def test_base_path_is_respected(self) -> None:
        self.r.base_path = "/evl"
        await self.r.enable("evledger")
        self.ts.status = dict(RUNNING)
        await self.r.refresh()
        serve = self.ts.cli("serve")[0]
        self.assertIn("--set-path=/evl", serve)
        self.assertEqual(serve[-1], "http://127.0.0.1:8780/evl")
        self.assertEqual(self.r.status()["url"], "https://evledger.tail1234.ts.net/evl")

    async def test_logout_forgets_state(self) -> None:
        await self.r.enable("evledger")
        self.ts.status = dict(RUNNING)
        await self.r.refresh()
        (self.r.dir / "tailscaled.state").write_text("{}")
        st = await self.r.logout()
        self.assertTrue(self.ts.cli("logout"))
        self.assertFalse(self.r.dir.exists())
        self.assertFalse(st["enabled"])
        self.assertEqual(self.db.s["public_base_url"], "")

    async def test_autostart_only_when_enabled(self) -> None:
        await self.r.autostart()
        await self._settle()
        self.assertEqual(self.ts.calls, [])
        self.db.s["remote_access_enabled"] = "1"
        await self.r.autostart()
        await self._settle()
        self.assertEqual(Path(self.ts.calls[0][0]).name, "tailscaled")
        self.assertEqual(self.r.status()["state"], "needs_login")

    async def test_enable_with_running_loop_starts_one_daemon(self) -> None:
        self.r.POLL_S = 0
        await self.r.enable("evledger")
        await self._settle()
        self.assertEqual(len(self.ts.daemons), 1)

    async def test_daemon_is_restarted_if_it_dies(self) -> None:
        await self.r.enable("evledger")
        self.ts.daemons[0].returncode = 1
        self.r._next_daemon_start = 0
        await self.r.refresh()
        self.assertEqual(len(self.ts.daemons), 2)

    def _no_image(self):
        return mock.patch.dict(os.environ, {"EVLEDGER_TAILSCALE_BIN_DIR": str(self.tmp / "nope"), "PATH": ""})

    def _fake_fetch(self, calls: list):
        def fetch(arch, dest):
            calls.append(arch)
            dest.mkdir(parents=True, exist_ok=True)
            for b in ra.tailscale_fetch.BINARIES:
                (dest / b).write_text("")
            (dest / ra.tailscale_fetch.MARKER).write_text(ra.tailscale_fetch.VERSION)
        return mock.patch.object(ra.tailscale_fetch, "fetch", fetch)

    async def _until(self, cond) -> None:
        for _ in range(200):
            if cond():
                return
            await asyncio.sleep(0.01)
        self.fail("timeout")

    async def test_unsupported_machine(self) -> None:
        with self._no_image(), mock.patch.object(ra.platform, "machine", lambda: "armv7l"):
            st = await self.r.enable("evledger")
            self.assertEqual((st["state"], st["available"], st["enabled"]), ("missing", False, False))
            self.db.set_settings({ra.K_ENABLED: "1"})
            await self.r.autostart()
            self.assertIsNone(self.r._loop_task)
        self.assertEqual(self.ts.calls, [])

    async def test_old_image_downloads_tailscale_itself(self) -> None:
        """An in-app update never replaces the image: pressing the button fetches Tailscale and goes on to login."""
        calls: list = []
        with self._no_image(), self._fake_fetch(calls), mock.patch.object(ra.platform, "machine", lambda: "x86_64"):
            st = self.r.status()
            self.assertEqual((st["state"], st["available"]), ("off", True))
            self.assertEqual(calls, [])  # nothing is fetched before the button is pressed
            st = await self.r.enable("evledger")
            self.assertEqual((st["state"], st["enabled"]), ("installing", True))
            await self._until(lambda: self.r.status()["login_url"] == LOGIN)
            self.assertEqual(calls, ["amd64"])
            self.assertEqual(self.ts.calls[0][0], str(self.tmp / "data" / "tailscale-bin" / "tailscaled"))
            await self.r.logout()
            await self.r.enable("evledger")  # kept after "Log ud og glem": no second download
            self.assertEqual(calls, ["amd64"])
            await self.r.disable()

    async def test_download_failure_is_shown_and_retried(self) -> None:
        tries: list = []

        def broken(arch, dest):
            tries.append(arch)
            raise OSError("no network")
        with self._no_image(), mock.patch.object(ra.tailscale_fetch, "fetch", broken), \
                mock.patch.object(ra.platform, "machine", lambda: "aarch64"):
            await self.r.enable("evledger")
            await self._until(lambda: self.r.state == "error")
            self.assertEqual(self.r.status()["message"], ra.INSTALL_FAILED)
            await self.r.refresh()
            self.assertEqual(len(tries), 1)  # waits before the next attempt
            calls: list = []
            with self._fake_fetch(calls):
                self.r._next_install = 0.0
                await self.r.refresh()
                self.assertEqual(calls, ["arm64"])
                self.assertEqual(len(self.ts.daemons), 1)
            await self.r.disable()

    def test_bad_checksum_installs_nothing(self) -> None:
        import io
        dest = self.tmp / "x"
        with mock.patch.object(ra.tailscale_fetch.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"evil")):
            with self.assertRaises(ValueError):
                ra.tailscale_fetch.fetch("amd64", dest)
        self.assertFalse(dest.exists())

    async def test_https_off_shows_one_click_link(self) -> None:
        link = "https://login.tailscale.com/f/serve?node=abc"
        orig = self.ts.__class__.__call__

        async def call(ts, *argv, **kw):
            if "serve" in argv and "reset" not in argv and not ts.status.get("CertDomains"):
                ts.calls.append(list(argv))
                return FakeProc(rc=None, lines=["Serve is not enabled on your tailnet.\n", f"\t{link}\n"])
            return await orig(ts, *argv, **kw)
        with mock.patch.object(FakeTailscale, "__call__", call):
            self.ts.status = {**RUNNING, "CertDomains": None}
            await self.r.enable("evledger")
            await self._until(lambda: self.r.status()["https_url"] == link)
            await self.r.refresh()
            self.assertEqual(len(self.ts.cli("serve")), 1)  # one waiting process, not one per poll
            self.ts.status = RUNNING
            await self.r.refresh()
            st = self.r.status()
            self.assertEqual((st["https_url"], st["url"], st["served"]), ("", "https://evledger.tail1234.ts.net", True))

    def test_hostname_normalize(self) -> None:
        self.assertEqual(ra.normalize_hostname("Min Bil!"), "min-bil")
        self.assertEqual(ra.normalize_hostname(""), "evledger")
        self.assertEqual(ra.normalize_hostname("---"), "evledger")


def _req(host: str, **headers: str):
    return SimpleNamespace(client=SimpleNamespace(host=host), headers={k.lower().replace("_", "-"): v for k, v in headers.items()})


class ViaTailscaleTest(unittest.TestCase):
    def test_detection(self) -> None:
        self.assertTrue(ra.request_via_tailscale(_req("127.0.0.1", x_forwarded_for="100.64.0.5")))
        self.assertTrue(ra.request_via_tailscale(_req("::1", tailscale_user_login="a@b")))
        self.assertFalse(ra.request_via_tailscale(_req("127.0.0.1")))
        self.assertFalse(ra.request_via_tailscale(_req("192.168.1.20", x_forwarded_for="100.64.0.5")))
        self.assertFalse(ra.request_via_tailscale(_req("testclient")))


class RemoteAccessApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from fastapi.testclient import TestClient

        from backend import app as app_module

        cls.app = app_module
        cls.client = TestClient(app_module.app)
        cls.admin = app_module.auth.create_api_key("ra-admin", "admin")["api_key"]
        cls.family = app_module.auth.create_api_key("ra-family", "family")["api_key"]

    def h(self, key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"}

    def test_admin_only(self) -> None:
        for method, path in (("GET", "/api/remote-access/status"), ("POST", "/api/remote-access/enable"),
                             ("POST", "/api/remote-access/disable"), ("POST", "/api/remote-access/logout")):
            r = self.client.request(method, path)
            self.assertEqual(r.status_code, 401, path)
            r = self.client.request(method, path, headers=self.h(self.family))
            self.assertEqual(r.status_code, 403, path)

    def test_endpoints_call_module(self) -> None:
        ra_obj = self.app.remote_access
        fake = {"state": "needs_login", "enabled": True}
        with mock.patch.object(ra_obj, "enable", mock.AsyncMock(return_value=fake)) as en, \
                mock.patch.object(ra_obj, "disable", mock.AsyncMock(return_value={"state": "off"})) as dis, \
                mock.patch.object(ra_obj, "logout", mock.AsyncMock(return_value={"state": "off"})) as lo:
            r = self.client.post("/api/remote-access/enable", json={"hostname": "bil"}, headers=self.h(self.admin))
            self.assertEqual(r.json(), fake)
            en.assert_awaited_once_with("bil")
            self.assertEqual(self.client.post("/api/remote-access/disable", headers=self.h(self.admin)).status_code, 200)
            self.assertEqual(self.client.post("/api/remote-access/logout", headers=self.h(self.admin)).status_code, 200)
            dis.assert_awaited_once()
            lo.assert_awaited_once()
        r = self.client.get("/api/remote-access/status", headers=self.h(self.admin))
        self.assertEqual(r.status_code, 200)
        self.assertIn("state", r.json())

    def test_page_is_served(self) -> None:
        r = self.client.get("/tailscale")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Log på Tailscale", r.text)
        self.assertIn("Kun dine egne enheder på dit Tailscale-net kan nå EV Ledger", r.text)


if __name__ == "__main__":
    unittest.main()
