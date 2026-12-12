"""Tofaktor-login: kun udefra (Cloudflare-tunnel/https), aldrig hjemmefra. Se backend/twofactor.py."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("EVLEDGER_DB_PATH", str(Path(tempfile.mkdtemp()) / "evledger-test.db"))

from fastapi.testclient import TestClient  # noqa: E402

from backend import app as app_module  # noqa: E402
from backend import twofactor  # noqa: E402
from backend.twofactor import AttemptLimiter, is_external_request, verify_totp  # noqa: E402

LOCAL = ("10.0.0.20", 50000)
CF = {"CF-Connecting-IP": "203.0.113.7", "CF-Ray": "8abc-CPH", "X-Forwarded-Proto": "https"}
# RFC 6238 tillæg B: hemmeligheden "12345678901234567890" (ASCII) med SHA1.
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


class ExternalDetectionTest(unittest.TestCase):
    def test_local_without_headers(self) -> None:
        for ip in ("10.0.0.5", "172.16.3.4", "172.31.255.1", "192.168.1.10", "127.0.0.1", "169.254.1.1",
                   "::1", "fd12:3456::1", "fc00::1", "fe80::1", "fe80::1%eth0", "::ffff:10.0.0.5", None):
            self.assertFalse(is_external_request({}, ip), ip)

    def test_public_or_unknown_peer_is_external(self) -> None:
        for ip in ("8.8.8.8", "172.32.0.1", "100.64.0.1", "2001:db8::1", "2a00:1450::1", "::ffff:8.8.8.8",
                   "testclient", "", "0.0.0.0"):
            self.assertTrue(is_external_request({}, ip), ip)

    def test_cloudflare_headers_make_it_external_even_from_lan(self) -> None:
        for hdr in ({"CF-Connecting-IP": "10.0.0.9"}, {"cf-ray": "x"}, {"Cf-Visitor": '{"scheme":"https"}'}):
            self.assertTrue(is_external_request(hdr, "10.0.0.2"), hdr)

    def test_forwarded_proto(self) -> None:
        self.assertTrue(is_external_request({"X-Forwarded-Proto": "https"}, "127.0.0.1"))
        self.assertTrue(is_external_request({"x-forwarded-proto": "HTTPS"}, "127.0.0.1"))
        self.assertTrue(is_external_request({"X-Forwarded-Proto": "http, https"}, "127.0.0.1"))
        self.assertTrue(is_external_request({"Forwarded": "for=10.0.0.1;proto=https"}, "127.0.0.1"))
        self.assertFalse(is_external_request({"X-Forwarded-Proto": "http"}, "127.0.0.1"))

    def test_forwarded_for_only_makes_it_stricter(self) -> None:
        self.assertTrue(is_external_request({"X-Forwarded-For": "198.51.100.4, 10.0.0.1"}, "10.0.0.1"))
        self.assertTrue(is_external_request({"X-Real-IP": "2001:db8::5"}, "::1"))
        self.assertFalse(is_external_request({"X-Forwarded-For": "10.0.0.7"}, "192.168.1.2"))
        # En falsk lokal header gør aldrig en offentlig modpart lokal.
        self.assertTrue(is_external_request({"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "10.0.0.1"}, "8.8.8.8"))
        self.assertTrue(is_external_request({"X-Forwarded-For": "garbage"}, "10.0.0.1"))


class TailscaleIsExternalTest(unittest.TestCase):
    """Trafik gennem Tailscale (tailscale serve eller en sidecar-proxy) tæller som udefra."""

    def test_cgnat_tailnet_range_is_not_local(self) -> None:
        for ip in ("100.64.0.1", "100.100.100.100", "100.101.2.3", "100.127.255.254"):
            self.assertFalse(twofactor.is_local_ip(ip), ip)
            self.assertTrue(is_external_request({}, ip), ip)
        # Lige uden for 100.64.0.0/10 er heller ikke lokalt (offentligt) - kun RFC1918 m.fl. er lokalt.
        self.assertTrue(is_external_request({}, "100.63.255.255"))

    def test_tailscale_serve_from_loopback(self) -> None:
        from types import SimpleNamespace

        from backend.remote_access import request_via_tailscale

        hdrs = {"X-Forwarded-For": "100.101.2.3", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "evl.tail1234.ts.net",
                "Tailscale-User-Login": "someone@example.com"}
        req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={k.lower(): v for k, v in hdrs.items()})
        self.assertTrue(request_via_tailscale(req))
        self.assertTrue(is_external_request(hdrs, "127.0.0.1"))
        # https alene (serve uden brugerheadere, fx funnel) og 100.x alene giver samme svar.
        self.assertTrue(is_external_request({"X-Forwarded-Proto": "https"}, "127.0.0.1"))
        self.assertTrue(is_external_request({"X-Forwarded-For": "100.101.2.3"}, "127.0.0.1"))
        self.assertTrue(is_external_request({"Tailscale-User-Login": "someone@example.com"}, "127.0.0.1"))

    def test_sidecar_proxy_from_docker_bridge(self) -> None:
        # Sidecar-containeren proxyer fra en docker-bro-IP (lokal) med tailnet-klienten i X-Forwarded-For.
        self.assertTrue(is_external_request({"X-Forwarded-For": "100.88.1.2"}, "172.17.0.3"))
        self.assertTrue(is_external_request({"X-Forwarded-For": "100.88.1.2", "X-Forwarded-Proto": "http"}, "172.18.0.5"))
        self.assertFalse(is_external_request({"X-Forwarded-For": "192.168.1.20"}, "172.17.0.3"))


class TotpTest(unittest.TestCase):
    def test_rfc6238_vectors(self) -> None:
        # Tillæg B (8 cifre) - de sidste 6 cifre er 6-cifret TOTP for samme tidspunkt.
        for t, code8 in ((59, "94287082"), (1111111109, "07081804"), (1234567890, "89005924"), (2000000000, "69279037")):
            self.assertEqual(twofactor.totp_now(RFC_SECRET, t), code8[-6:])

    def test_window_plus_minus_one_step(self) -> None:
        t = 1_700_000_000
        prev, cur, nxt = (twofactor.hotp(RFC_SECRET, twofactor.totp_counter(t) + d) for d in (-1, 0, 1))
        self.assertIsNotNone(verify_totp(RFC_SECRET, cur, now=t))
        self.assertIsNotNone(verify_totp(RFC_SECRET, prev, now=t))
        self.assertIsNotNone(verify_totp(RFC_SECRET, nxt, now=t))
        too_old = twofactor.hotp(RFC_SECRET, twofactor.totp_counter(t) - 2)
        self.assertIsNone(verify_totp(RFC_SECRET, too_old, now=t))
        self.assertIsNone(verify_totp(RFC_SECRET, "12345", now=t))
        self.assertIsNone(verify_totp(RFC_SECRET, "abcdef", now=t))
        self.assertIsNotNone(verify_totp(RFC_SECRET, f"{cur[:3]} {cur[3:]}", now=t))  # mellemrum er ok

    def test_replay_is_rejected(self) -> None:
        t = 1_700_000_000
        code = twofactor.totp_now(RFC_SECRET, t)
        used = verify_totp(RFC_SECRET, code, now=t)
        self.assertIsNotNone(used)
        self.assertIsNone(verify_totp(RFC_SECRET, code, now=t, last_counter=used))
        self.assertIsNone(verify_totp(RFC_SECRET, code, now=t + 29, last_counter=used))

    def test_new_secret_and_uri(self) -> None:
        s = twofactor.new_totp_secret()
        self.assertEqual(len(s), 32)
        uri = twofactor.otpauth_uri(s, "john")
        self.assertTrue(uri.startswith("otpauth://totp/EV%20Ledger%20Smart%20Charge%3Ajohn?secret=" + s))


class LimiterTest(unittest.TestCase):
    def test_increasing_delay_and_lockout(self) -> None:
        now = [1000.0]
        lim = AttemptLimiter(max_failures=5, window_s=600, clock=lambda: now[0])
        keys = ("user:a", "ip:1.2.3.4")
        self.assertEqual(lim.wait_seconds(keys), 0)
        delays = []
        for _ in range(4):
            lim.record_failure(keys)
            delays.append(lim.wait_seconds(keys))
            now[0] += delays[-1]
        self.assertEqual(delays, [1, 2, 4, 8])
        lim.record_failure(keys)  # 5. forkerte: låst til det ældste forsøg er 10 min gammelt
        self.assertGreater(lim.wait_seconds(keys), 500)
        self.assertGreater(lim.wait_seconds(("ip:1.2.3.4",)), 500)  # også pr. IP for en anden bruger
        self.assertEqual(lim.wait_seconds(("user:b",)), 0)
        now[0] += 601
        self.assertEqual(lim.wait_seconds(keys), 0)


class TwoFactorApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.auth = app_module.auth
        cls.admin = cls.auth.create_user("tfa-admin", "hemmeligt1", role="admin")
        cls.fam = cls.auth.create_user("tfa-fam", "hemmeligt2", role="family")
        cls.ha_key = cls.auth.create_api_key("tfa-ha", "admin")["api_key"]

    def setUp(self) -> None:
        app_module.mfa_limiter.reset([])
        app_module.mfa_limiter._fails.clear()
        app_module.db.set_settings({"require_2fa_external": "0"})
        for u in (self.admin, self.fam):
            self.auth.disable_2fa(u["id"])

    def client(self) -> TestClient:
        return TestClient(app_module.app, client=LOCAL)

    def https_client(self) -> TestClient:
        # Through the tunnel the session cookie is Secure, so the test transport must be HTTPS too.
        return TestClient(app_module.app, client=LOCAL, base_url="https://testserver")

    def login(self, c: TestClient, user: str, pw: str, headers: dict | None = None):
        return c.post("/api/auth/login", json={"username": user, "password": pw}, headers=headers or {})

    def enrol(self, user_id: str) -> str:
        secret = self.auth.start_2fa_setup(user_id)
        codes = self.auth.confirm_2fa_setup(user_id, twofactor.totp_now(secret))
        self.assertEqual(len(codes), 10)
        # Bagefter: tidstrinnet er brugt, så næste kode skal komme fra et senere trin (testene "spoler frem").
        return secret

    def fresh_code(self, user_id: str, secret: str) -> str:
        """En kode fra det næste tidstrin (inden for ±1-vinduet), som ikke er brugt endnu."""
        row = self.auth._totp_row(user_id)
        nxt = max(twofactor.totp_counter(), (row["totp_last_counter"] or 0)) + 1
        return twofactor.hotp(secret, nxt)

    def test_local_login_never_asks_for_code(self) -> None:
        self.enrol(self.admin["id"])
        c = self.client()
        r = self.login(c, "tfa-admin", "hemmeligt1")
        self.assertEqual(r.status_code, 200)
        self.assertIn("user", r.json())
        self.assertEqual(c.get("/api/state").status_code, 200)

    def test_external_login_requires_code(self) -> None:
        secret = self.enrol(self.admin["id"])
        c = self.https_client()
        r = self.login(c, "tfa-admin", "hemmeligt1", CF)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["mfa_required"])
        self.assertNotIn("user", body)
        self.assertNotIn("evledger_session", r.cookies)
        bad = c.post("/api/auth/login/code", json={"ticket": body["ticket"], "code": "000000"}, headers=CF)
        self.assertEqual(bad.status_code, 401)
        app_module.mfa_limiter._fails.clear()
        ok = c.post("/api/auth/login/code", json={"ticket": body["ticket"], "code": self.fresh_code(self.admin["id"], secret)}, headers=CF)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(c.get("/api/state", headers=CF).status_code, 200)
        # Billetten kan ikke genbruges.
        again = c.post("/api/auth/login/code", json={"ticket": body["ticket"], "code": "123456"}, headers=CF)
        self.assertEqual(again.json()["detail"]["code"], "mfa_ticket_expired")

    def test_external_login_without_2fa_when_not_required(self) -> None:
        c = self.https_client()
        self.assertEqual(self.login(c, "tfa-fam", "hemmeligt2", CF).status_code, 200)
        self.assertEqual(c.get("/api/state", headers=CF).status_code, 200)

    def test_step_up_of_local_session_used_externally(self) -> None:
        secret = self.enrol(self.admin["id"])
        c = self.client()
        self.assertEqual(self.login(c, "tfa-admin", "hemmeligt1").status_code, 200)
        r = c.get("/api/state", headers=CF)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.json()["detail"]["code"], "mfa_step_up")
        me = c.get("/api/auth/me", headers=CF).json()
        self.assertIsNone(me["user"])
        self.assertEqual(me["mfa"]["code"], "mfa_step_up")
        self.assertEqual(c.get("/api/state").status_code, 200)  # hjemmefra stadig fint
        up = c.post("/api/auth/step-up", json={"code": self.fresh_code(self.admin["id"], secret)}, headers=CF)
        self.assertEqual(up.status_code, 200)
        self.assertEqual(c.get("/api/state", headers=CF).status_code, 200)

    def test_websocket_rejects_unconfirmed_session_externally(self) -> None:
        self.enrol(self.admin["id"])
        c = self.client()
        self.login(c, "tfa-admin", "hemmeligt1")
        with c.websocket_connect("/ws") as ws:
            self.assertEqual(ws.receive_json()["type"], "state")
        from starlette.websockets import WebSocketDisconnect
        with self.assertRaises(WebSocketDisconnect):
            with c.websocket_connect("/ws", headers=CF) as ws:
                ws.receive_json()

    def test_recovery_codes_are_single_use(self) -> None:
        secret = self.auth.start_2fa_setup(self.fam["id"])
        codes = self.auth.confirm_2fa_setup(self.fam["id"], twofactor.totp_now(secret))
        self.assertEqual(len(set(codes)), 10)
        self.assertEqual(self.auth.verify_2fa_code(self.fam["id"], codes[0].lower().replace("-", " ")), "recovery")
        self.assertIsNone(self.auth.verify_2fa_code(self.fam["id"], codes[0]))
        self.assertEqual(self.auth.mfa_status(self.fam["id"])["recovery_codes_left"], 9)
        # Gemmes kun som hash.
        with app_module.db.connect() as conn:
            stored = [r[0] for r in conn.execute("SELECT code_hash FROM mfa_recovery_codes WHERE user_id = ?", (self.fam["id"],))]
            secret_col = conn.execute("SELECT totp_secret FROM users WHERE id = ?", (self.fam["id"],)).fetchone()[0]
        self.assertFalse(any(c.replace("-", "") in "".join(stored) for c in codes))
        self.assertTrue(secret_col.startswith("enc:v1:"))
        self.assertNotIn(secret, secret_col)

    def test_totp_replay_via_api(self) -> None:
        secret = self.enrol(self.fam["id"])
        code = self.fresh_code(self.fam["id"], secret)
        self.assertEqual(self.auth.verify_2fa_code(self.fam["id"], code), "totp")
        self.assertIsNone(self.auth.verify_2fa_code(self.fam["id"], code))

    def test_rate_limit_on_login_code(self) -> None:
        self.enrol(self.admin["id"])
        c = self.client()
        ticket = self.login(c, "tfa-admin", "hemmeligt1", CF).json()["ticket"]
        statuses = []
        now = [5000.0]
        app_module.mfa_limiter.clock = lambda: now[0]
        try:
            for _ in range(6):
                r = c.post("/api/auth/login/code", json={"ticket": ticket, "code": "000000"}, headers=CF)
                statuses.append(r.status_code)
                if r.status_code == 401:
                    now[0] += 20  # vent pausen ud
            self.assertEqual(statuses, [401] * 5 + [429])
            # For tidligt efter et forkert forsøg -> 429 med ventetid.
            app_module.mfa_limiter._fails.clear()
            c.post("/api/auth/login/code", json={"ticket": ticket, "code": "000000"}, headers=CF)
            c.post("/api/auth/login/code", json={"ticket": ticket, "code": "000000"}, headers=CF)
            r = c.post("/api/auth/login/code", json={"ticket": ticket, "code": "000000"}, headers=CF)
            self.assertEqual(r.status_code, 429)
            self.assertEqual(r.json()["detail"]["code"], "mfa_rate_limited")
        finally:
            app_module.mfa_limiter.clock = __import__("time").monotonic

    def test_require_2fa_external(self) -> None:
        c = self.client()
        self.login(c, "tfa-admin", "hemmeligt1")
        # Kan ikke slås til, før administratoren selv har tofaktor.
        self.assertEqual(c.put("/api/auth/2fa/policy", json={"require_2fa_external": True}).status_code, 400)
        secret = self.enrol(self.admin["id"])
        st = c.get("/api/auth/2fa").json()
        self.assertTrue(st["recommend_require"])
        self.assertEqual(c.put("/api/auth/2fa/policy", json={"require_2fa_external": True}).status_code, 200)
        # Bruger uden tofaktor: udefra nej (med forklaring), hjemmefra ja.
        f = self.client()
        r = self.login(f, "tfa-fam", "hemmeligt2", CF)
        self.assertEqual(r.status_code, 403)
        self.assertIn("slå det til hjemmefra", r.json()["detail"]["message"])
        self.assertEqual(self.login(f, "tfa-fam", "hemmeligt2").status_code, 200)
        self.assertEqual(f.get("/api/state").status_code, 200)
        self.assertEqual(f.get("/api/state", headers=CF).json()["detail"]["code"], "mfa_setup_required")
        del secret

    def test_enrol_disable_flow_via_api(self) -> None:
        c = self.client()
        self.login(c, "tfa-fam", "hemmeligt2")
        setup = c.post("/api/auth/2fa/setup").json()
        self.assertTrue(setup["otpauth_uri"].startswith("otpauth://totp/"))
        self.assertFalse(c.get("/api/auth/2fa").json()["enabled"])  # ikke aktiv før bekræftet
        self.assertEqual(c.post("/api/auth/2fa/enable", json={"code": "000000"}).status_code, 400)
        self.assertEqual(c.post("/api/auth/2fa/enable", json={"code": "000000"}).status_code, 429)  # pause efter fejl
        app_module.mfa_limiter._fails.clear()
        r = c.post("/api/auth/2fa/enable", json={"code": twofactor.totp_now(setup["secret"])})
        self.assertEqual(r.status_code, 200)
        codes = r.json()["recovery_codes"]
        self.assertEqual(len(codes), 10)
        self.assertTrue(c.get("/api/auth/2fa").json()["enabled"])
        app_module.mfa_limiter._fails.clear()
        bad = c.post("/api/auth/2fa/disable", json={"password": "forkert", "code": codes[0]})
        self.assertEqual(bad.status_code, 401)
        app_module.mfa_limiter._fails.clear()
        ok = c.post("/api/auth/2fa/disable", json={"password": "hemmeligt2", "code": codes[0]})
        self.assertEqual(ok.status_code, 200)
        self.assertFalse(self.auth.has_2fa(self.fam["id"]))

    def test_admin_reset_only_from_home(self) -> None:
        self.enrol(self.fam["id"])
        c = self.client()
        self.login(c, "tfa-admin", "hemmeligt1")
        self.assertEqual(c.delete(f"/api/users/{self.fam['id']}/2fa", headers={"X-Forwarded-For": "8.8.8.8"}).status_code, 403)
        self.assertEqual(c.delete(f"/api/users/{self.fam['id']}/2fa").status_code, 200)
        self.assertFalse(self.auth.has_2fa(self.fam["id"]))

    def test_api_key_unaffected(self) -> None:
        self.enrol(self.admin["id"])
        app_module.db.set_settings({"require_2fa_external": "1"})
        c = self.client()
        for headers in ({}, CF):
            r = c.get("/api/state", headers={"Authorization": f"Bearer {self.ha_key}", **headers})
            self.assertEqual(r.status_code, 200, headers)


if __name__ == "__main__":
    unittest.main()
