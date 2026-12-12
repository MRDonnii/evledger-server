"""EV Ledger's own notifications (Web Push): keys, subscriptions, sending, channel routing and action endpoint."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("EVLEDGER_DB_PATH", str(Path(tempfile.mkdtemp()) / "evledger-test.db"))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pywebpush import WebPushException  # noqa: E402

from backend import push as push_mod  # noqa: E402
from backend.auth import AuthManager  # noqa: E402
from backend.db import Database  # noqa: E402
from backend.engine import ChargingEngine  # noqa: E402
from backend.push import PushAction, PushService, register_action  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def fake_sub(n: int) -> dict:
    return {"endpoint": f"https://push.example.com/send/{n}", "keys": {"p256dh": f"p{n}", "auth": f"a{n}"}}


def push_error(code: int) -> WebPushException:
    return WebPushException(f"Push failed: {code}", response=MagicMock(status_code=code))


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.auth = AuthManager(self.db)
        self.admin = self.auth.create_user("far", "hemmeligt1", role="admin")
        self.family = self.auth.create_user("mor", "hemmeligt1", role="family")
        self.guest = self.auth.create_user("gaest", "hemmeligt1", role="guest")
        self.push = PushService(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()


class KeyTests(Base):
    def test_keys_made_once_and_kept(self) -> None:
        pub = self.push.public_key
        raw = push_mod._unb64url(pub)
        self.assertEqual(len(raw), 65)  # uncompressed P-256 point
        self.assertEqual(raw[0], 4)
        self.assertEqual(PushService(self.db).public_key, pub)  # same key after a restart

    def test_private_key_stored_encrypted_in_data_dir(self) -> None:
        path = Path(self.tmp.name) / "vapid.json"
        self.assertTrue(path.exists())
        stored = json.loads(path.read_text())
        self.assertTrue(stored["private"].startswith("enc:v1:"))
        priv = self.push._vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
        self.assertNotIn(base64.urlsafe_b64encode(priv).rstrip(b"=").decode(), path.read_text())

    def test_unreadable_file_gives_new_key(self) -> None:
        (Path(self.tmp.name) / "vapid.json").write_text("{bad")
        self.assertEqual(len(PushService(self.db).public_key), 87)


class SubscriptionTests(Base):
    def test_subscribe_list_delete(self) -> None:
        d = self.push.subscribe(self.admin["id"], fake_sub(1), "iPhone")
        self.push.subscribe(self.admin["id"], fake_sub(1), "iPhone")  # same browser again: no duplicate
        self.assertEqual(len(self.push.list_devices(self.admin["id"])), 1)
        dev = self.push.list_devices(self.admin["id"])[0]
        self.assertEqual(dev["service"], "push.example.com")
        self.assertNotIn("endpoint", dev)
        self.assertFalse(self.push.delete_device(self.family["id"], d["id"]))  # not mine
        self.assertTrue(self.push.delete_device(self.admin["id"], d["id"]))
        self.assertEqual(self.push.list_devices(self.admin["id"]), [])

    def test_invalid_subscription_refused(self) -> None:
        for bad in ({}, {"endpoint": "http://x/1", "keys": {"p256dh": "p", "auth": "a"}},
                    {"endpoint": "https://x/1", "keys": {"p256dh": "p"}}):
            with self.assertRaises(ValueError):
                self.push.subscribe(self.admin["id"], bad)

    def test_unsubscribe_only_own(self) -> None:
        self.push.subscribe(self.admin["id"], fake_sub(1))
        self.assertFalse(self.push.unsubscribe(self.family["id"], fake_sub(1)["endpoint"]))
        self.assertTrue(self.push.unsubscribe(self.admin["id"], fake_sub(1)["endpoint"]))


class SendTests(Base):
    def test_send_counts_and_removes_gone_devices(self) -> None:
        for n in (1, 2, 3, 4):
            self.push.subscribe(self.admin["id"], fake_sub(n), f"dev{n}")
        outcomes = {1: None, 2: push_error(410), 3: push_error(404), 4: push_error(500)}

        def fake_webpush(sub, **kw):
            err = outcomes[int(sub["endpoint"].rsplit("/", 1)[1])]
            if err:
                raise err
            return MagicMock(status_code=201)

        with patch("pywebpush.webpush", side_effect=fake_webpush) as wp:
            res = run(self.push.send_to_users([self.admin["id"]], self.push.build_payload("T", "M")))
        self.assertEqual(res, {"devices": 4, "accepted": 1, "removed": 2, "failed": 1})
        left = {d["label"]: d for d in self.push.list_devices(self.admin["id"])}
        self.assertEqual(set(left), {"dev1", "dev4"})
        self.assertIsNotNone(left["dev1"]["last_ok"])
        self.assertEqual(left["dev4"]["fail_count"], 1)
        body = json.loads(wp.call_args_list[0].kwargs["data"])
        self.assertEqual(body["icon"], "static/icon-192.png")
        self.assertEqual(body["url"], "./")

    def test_payload_uses_public_base_url(self) -> None:
        self.db.set_settings({"public_base_url": "https://evledger.example.dk/"})
        p = self.push.build_payload("T", "M", url="./?x=1", tag="t1",
                                    actions=[{"action": "open", "title": "Åbn"}, {"action": "nope", "title": "x"}])
        self.assertEqual(p["icon"], "https://evledger.example.dk/static/icon-192.png")
        self.assertEqual(p["url"], "https://evledger.example.dk/?x=1")
        self.assertEqual(p["tag"], "t1")
        self.assertEqual([a["action"] for a in p["actions"]], ["open"])  # unknown actions are dropped

    def test_real_encryption_and_vapid_signing(self) -> None:
        """pywebpush really encrypts and signs with our stored key; only the HTTP call is faked."""
        client_key = ec.generate_private_key(ec.SECP256R1())
        p256dh = base64.urlsafe_b64encode(client_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).rstrip(b"=").decode()
        auth = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode()
        self.push.subscribe(self.admin["id"], {"endpoint": "https://fcm.googleapis.com/fcm/send/x",
                                               "keys": {"p256dh": p256dh, "auth": auth}})
        with patch("pywebpush.requests.post", return_value=MagicMock(status_code=201)) as post:
            res = run(self.push.send_to_users([self.admin["id"]], self.push.build_payload("T", "M")))
        self.assertEqual(res["accepted"], 1)
        headers = post.call_args.kwargs["headers"]
        self.assertTrue(headers["Authorization"].startswith("vapid t="))
        self.assertIn(self.push.public_key, headers["Authorization"])


class ChannelRoutingTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.db.set_settings({"notify_targets": "mobile_app_x", "ha_url": "http://ha", "ha_token": "t"})
        self.eng = ChargingEngine(self.db, MagicMock())
        self.eng.push = self.push
        self.eng._deliver_ha_notification = AsyncMock(return_value=True)
        self.push.subscribe(self.admin["id"], fake_sub(1))
        self.push.subscribe(self.family["id"], fake_sub(2))
        self.push.subscribe(self.guest["id"], fake_sub(3))
        self.sent: list[str] = []

    def fake_webpush(self, fail=()):
        def f(sub, **kw):
            n = sub["endpoint"].rsplit("/", 1)[1]
            if n in fail:
                raise push_error(500)
            self.sent.append(n)
            return MagicMock(status_code=201)
        return f

    def test_default_is_home_assistant_only(self) -> None:
        with patch("pywebpush.webpush", side_effect=self.fake_webpush()):
            self.assertTrue(run(self.eng._send_notification("t", "m", retry=False)))
        self.eng._deliver_ha_notification.assert_awaited_once()
        self.assertEqual(self.sent, [])

    def test_device_gets_messages_when_home_assistant_has_no_receiver(self) -> None:
        """Switching messages on for a phone is enough; the untouched "Home Assistant" default must not swallow them."""
        self.db.set_settings({"notify_targets": ""})
        with patch("pywebpush.webpush", side_effect=self.fake_webpush()):
            self.assertTrue(run(self.eng._send_notification("t", "m", retry=False)))
        self.eng._deliver_ha_notification.assert_not_awaited()
        self.assertEqual(sorted(self.sent), ["1", "2"])
        self.assertEqual(self.push.effective_channel(self.admin["id"]), "push")

    def test_setup_check_knows_every_way_to_get_messages(self) -> None:
        from backend.core import checks

        def warned() -> bool:
            return any(f["id"] == "notify_target" for f in checks.list_checks(self.eng)["findings"])
        self.assertFalse(warned())  # Home Assistant receiver
        self.db.set_settings({"notify_targets": ""})
        self.assertFalse(warned())  # phones with EV Ledger messages
        for u in (self.admin, self.family):
            for d in self.push.list_devices(u["id"]):
                self.push.delete_device(u["id"], d["id"])
        self.assertTrue(warned())  # only a guest's phone is left: nobody is told

    def test_push_only_when_everyone_chose_push(self) -> None:
        self.push.set_channel(self.admin["id"], "push")
        self.push.set_channel(self.family["id"], "push")
        with patch("pywebpush.webpush", side_effect=self.fake_webpush()):
            self.assertTrue(run(self.eng._send_notification("t", "m", retry=False)))
        self.eng._deliver_ha_notification.assert_not_awaited()
        self.assertEqual(sorted(self.sent), ["1", "2"])  # guests get no automatic messages

    def test_both(self) -> None:
        self.push.set_channel(self.admin["id"], "both")
        with patch("pywebpush.webpush", side_effect=self.fake_webpush()):
            self.assertTrue(run(self.eng._send_notification("t", "m", retry=False)))
        self.eng._deliver_ha_notification.assert_awaited_once()
        self.assertEqual(self.sent, ["1"])  # family is still on HA only

    def test_one_accepting_device_is_delivered(self) -> None:
        self.push.set_channel(self.admin["id"], "push")
        self.push.set_channel(self.family["id"], "push")
        done = []
        with patch("pywebpush.webpush", side_effect=self.fake_webpush(fail=("2",))):
            self.assertTrue(run(self.eng._send_notification("t", "m", retry=False, on_delivered=lambda: done.append(1))))
        self.assertEqual(done, [1])

    def test_no_device_accepting_is_not_delivered_and_retried_once(self) -> None:
        self.push.set_channel(self.admin["id"], "push")
        self.push.set_channel(self.family["id"], "push")
        done = []

        async def go():
            with patch("pywebpush.webpush", side_effect=self.fake_webpush(fail=("1", "2"))), \
                    patch("backend.engine.NOTIFY_RETRY_S", 0.01):
                ok = await self.eng._send_notification("t", "m", on_delivered=lambda: done.append(1))
                self.assertFalse(ok)
                self.assertEqual(done, [])
            with patch("pywebpush.webpush", side_effect=self.fake_webpush()), patch("backend.engine.NOTIFY_RETRY_S", 0.01):
                await asyncio.sleep(0.1)
        run(go())
        self.assertEqual(done, [1])
        self.assertEqual(sorted(self.sent), ["1", "2"])

    def test_retry_only_resends_failed_channel(self) -> None:
        self.push.set_channel(self.admin["id"], "both")
        self.eng._deliver_ha_notification = AsyncMock(side_effect=[False, True])
        done = []

        async def go():
            with patch("pywebpush.webpush", side_effect=self.fake_webpush()), patch("backend.engine.NOTIFY_RETRY_S", 0.01):
                self.assertFalse(await self.eng._send_notification("t", "m", on_delivered=lambda: done.append(1)))
                await asyncio.sleep(0.1)
        run(go())
        self.assertEqual(done, [1])
        self.assertEqual(self.eng._deliver_ha_notification.await_count, 2)
        self.assertEqual(self.sent, ["1"])  # the push that worked was not sent twice

    def test_push_options_reach_payload(self) -> None:
        self.push.set_channel(self.admin["id"], "push")
        self.push.set_channel(self.family["id"], "push")
        with patch("pywebpush.webpush", return_value=MagicMock(status_code=201)) as wp:
            run(self.eng._send_notification("t", "m", retry=False, push={"tag": "night", "url": "./#plan"}))
        body = json.loads(wp.call_args.kwargs["data"])
        self.assertEqual((body["tag"], body["url"], body["title"]), ("night", "./#plan", "t"))

    def test_ha_payload_gets_icon_image_with_public_url(self) -> None:
        eng = ChargingEngine(self.db, MagicMock())
        self.db.set_settings({"public_base_url": "https://evledger.example.dk"})
        posted = []

        class FakeClient:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def post(self, url, headers=None, json=None):
                posted.append(json)
                return MagicMock(status_code=200, text="")

        with patch("backend.engine.httpx.AsyncClient", FakeClient):
            self.assertTrue(run(eng._send_notification("t", "m", retry=False)))
        self.assertEqual(posted[0]["data"]["image"], "https://evledger.example.dk/static/icon-192.png")
        self.assertEqual(posted[0]["data"]["notification_icon"], "mdi:ev-station")


class ApiTests(unittest.TestCase):
    """Through the real app (shared test database)."""

    @classmethod
    def setUpClass(cls) -> None:
        from backend import app as app_module
        cls.app_module = app_module
        auth = app_module.auth
        cls.users = {}
        for name, role in (("push-admin", "admin"), ("push-familie", "family"), ("push-gaest", "guest")):
            try:
                cls.users[role] = auth.create_user(name, "hemmeligt1", role=role)
            except Exception:
                cls.users[role] = next(u for u in auth.list_users() if u["username"] == name)
        cls.clients = {}
        for name, role in (("push-admin", "admin"), ("push-familie", "family"), ("push-gaest", "guest")):
            c = TestClient(app_module.app)
            r = c.post("/api/auth/login", json={"username": name, "password": "hemmeligt1"})
            assert r.status_code == 200, r.text
            cls.clients[role] = c
        cls.anon = TestClient(app_module.app)

    def test_everything_needs_login(self) -> None:
        for method, path in (("GET", "/api/push/vapid-public-key"), ("POST", "/api/push/subscribe"),
                             ("POST", "/api/push/unsubscribe"), ("GET", "/api/push/devices"),
                             ("DELETE", "/api/push/devices/x"), ("POST", "/api/push/test"),
                             ("POST", "/api/push/action"), ("GET", "/api/push/settings")):
            r = self.anon.request(method, path, json={})
            self.assertEqual(r.status_code, 401, f"{method} {path}")

    def test_subscribe_list_delete_and_isolation(self) -> None:
        fam, adm = self.clients["family"], self.clients["admin"]
        self.assertEqual(len(fam.get("/api/push/vapid-public-key").json()["public_key"]), 87)
        r = fam.post("/api/push/subscribe", json={"subscription": fake_sub(901), "label": "Android · Chrome"})
        self.assertEqual(r.status_code, 200, r.text)
        dev_id = r.json()["id"]
        self.assertIn(dev_id, [d["id"] for d in fam.get("/api/push/devices").json()])
        self.assertNotIn(dev_id, [d["id"] for d in adm.get("/api/push/devices").json()])
        self.assertEqual(adm.delete(f"/api/push/devices/{dev_id}").status_code, 404)  # not the admin's device
        self.assertEqual(fam.post("/api/push/subscribe", json={"subscription": {"endpoint": "nope"}}).status_code, 400)
        self.assertTrue(fam.post("/api/push/unsubscribe", json={"endpoint": fake_sub(901)["endpoint"]}).json()["ok"])
        self.assertEqual(fam.get("/api/push/devices").json(), [])

    def test_test_push(self) -> None:
        adm = self.clients["admin"]
        self.assertEqual(adm.post("/api/push/test").status_code, 400)  # no devices yet
        adm.post("/api/push/subscribe", json={"subscription": fake_sub(902)})
        with patch("pywebpush.webpush", return_value=MagicMock(status_code=201)) as wp:
            r = adm.post("/api/push/test")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(wp.call_count, 1)
        with patch("pywebpush.webpush", side_effect=push_error(410)):
            r = adm.post("/api/push/test")
        self.assertFalse(r.json()["ok"])
        self.assertEqual(adm.get("/api/push/devices").json(), [])  # gone device removed

    def test_channel_and_public_url_settings(self) -> None:
        fam, adm = self.clients["family"], self.clients["admin"]
        self.assertEqual(fam.get("/api/push/settings").json()["notify_channel"], "ha")
        self.assertEqual(fam.put("/api/push/settings", json={"notify_channel": "both"}).json()["notify_channel"], "both")
        self.assertEqual(fam.put("/api/push/settings", json={"notify_channel": "sms"}).status_code, 400)
        self.assertEqual(fam.put("/api/push/settings", json={"public_base_url": "https://x.dk"}).status_code, 403)
        self.assertEqual(adm.put("/api/push/settings", json={"public_base_url": "http://x.dk"}).status_code, 400)
        r = adm.put("/api/push/settings", json={"public_base_url": "https://evledger.example.dk/"})
        self.assertEqual(r.json()["public_base_url"], "https://evledger.example.dk")
        adm.put("/api/push/settings", json={"public_base_url": ""})
        fam.put("/api/push/settings", json={"notify_channel": "ha"})

    def test_action_endpoint(self) -> None:
        calls = []
        register_action(PushAction("test_ack", lambda user, target: calls.append((user["username"], target)) or {"done": 1},
                                   validate=lambda target: target == "veh1"))
        try:
            fam, guest = self.clients["family"], self.clients["guest"]
            self.assertEqual(self.anon.post("/api/push/action", json={"action": "test_ack", "target": "veh1"}).status_code, 401)
            self.assertEqual(fam.post("/api/push/action", json={"action": "rm_rf", "target": "veh1"}).status_code, 400)
            self.assertEqual(fam.post("/api/push/action", json={"action": "test_ack", "target": "other"}).status_code, 400)
            self.assertEqual(guest.post("/api/push/action", json={"action": "test_ack", "target": "veh1"}).status_code, 403)
            r = fam.post("/api/push/action", content='{"action": "test_ack", "target": "veh1"}',
                         headers={"Content-Type": "text/plain"})
            self.assertIn(r.status_code, (415, 422))  # a plain cross-site form cannot trigger it
            r = fam.post("/api/push/action", json={"action": "test_ack", "target": "veh1"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(calls, [("push-familie", "veh1")])
        finally:
            push_mod.ACTIONS.pop("test_ack", None)

    def test_service_worker_and_manifest(self) -> None:
        r = self.anon.get("/sw.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn("javascript", r.headers["content-type"])
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertNotIn("caches.", r.text)  # the worker must not cache anything
        m = self.anon.get("/manifest.json").json()
        self.assertEqual(m["display"], "standalone")
        self.assertEqual((m["start_url"], m["scope"], m["id"]), ("./", "./", "./"))
        self.assertTrue(all(not i["src"].startswith("/") for i in m["icons"]))  # works under any BASE_PATH
        self.assertEqual(self.anon.get("/static/badge-72.png").status_code, 200)
        # Also from outside (tunnel / Tailscale serve headers, where two-factor applies): reachable without login,
        # while the API still needs it. The worker has no fetch handler, so API answers are never cached.
        ext = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "100.101.2.3", "CF-Ray": "x"}
        for path in ("/sw.js", "/manifest.json", "/static/icon-192.png", "/static/badge-72.png"):
            self.assertEqual(self.anon.get(path, headers=ext).status_code, 200, path)
        self.assertEqual(self.anon.get("/api/state", headers=ext).status_code, 401)
        self.assertNotIn("addEventListener(\"fetch\"", r.text)


if __name__ == "__main__":
    unittest.main()
