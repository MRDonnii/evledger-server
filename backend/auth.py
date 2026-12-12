"""Authentication, roles (admin/family/guest), HTTP-only sessions, and API keys."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, HTTPException, Request, status

from . import twofactor
from .db import Database, utcnow_iso

SESSION_COOKIE = "evledger_session"
SESSION_TTL_DAYS = 14

# API-nøgler: 'agent' er skrivebeskyttet og kun til AI-agenter (se agent_api.py).
API_KEY_ROLES = ("admin", "family", "guest", "agent")


class LoginThrottle:
    """Slows repeated failed password logins (in memory, one server process). The first `free` failures per key are
    free; after that every failure adds a growing wait (30 s, 1, 2, 4 ... min), capped at `max_wait_s`. Failures are
    forgotten after `forget_s` without a new one, and a correct login resets the keys, so the real owner is never
    locked out for long. Keys are a username and a client address."""

    def __init__(self, free: int = 5, max_wait_s: float = 900, forget_s: float = 1800, clock=None) -> None:
        import threading
        import time
        self.free = free
        self.max_wait_s = max_wait_s
        self.forget_s = forget_s
        self.clock = clock or time.monotonic
        self._state: dict[str, tuple[int, float]] = {}  # key -> (failures, time of last failure)
        self._lock = threading.Lock()

    def _wait_for(self, count: int, last: float, now: float) -> float:
        if count <= self.free:
            return 0.0
        delay = min(self.max_wait_s, 30.0 * (2 ** (count - self.free - 1)))
        return max(0.0, last + delay - now)

    def wait_seconds(self, keys) -> float:
        now = self.clock()
        wait = 0.0
        with self._lock:
            for key in keys:
                st = self._state.get(key)
                if not st:
                    continue
                if now - st[1] > self.forget_s:
                    self._state.pop(key, None)
                    continue
                wait = max(wait, self._wait_for(st[0], st[1], now))
        return wait

    def record_failure(self, keys) -> None:
        now = self.clock()
        with self._lock:
            if len(self._state) > 5000:  # forwarded addresses can be faked: keep memory bounded
                self._state = {k: v for k, v in self._state.items() if now - v[1] <= self.forget_s}
                if len(self._state) > 5000:
                    self._state.clear()
            for key in keys:
                st = self._state.get(key)
                count = 0 if not st or now - st[1] > self.forget_s else st[0]
                self._state[key] = (count + 1, now)

    def reset(self, keys) -> None:
        with self._lock:
            for key in keys:
                self._state.pop(key, None)


def agent_request_allowed(method: str, path: str) -> bool:
    """Hvad en agent-nøgle må: kun læsning af agent-endpoints, health og /auth/me."""
    if method.upper() not in ("GET", "HEAD"):
        return False
    return path in ("/api/health", "/api/auth/me") or path.startswith("/api/agent/")


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, dk_hex = stored.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class AuthManager:
    def __init__(self, db: Database) -> None:
        self.db = db

    def has_users(self) -> bool:
        with self.db.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
            return bool(row and row["c"] > 0)

    def create_user(
        self, username: str, password: str, role: str = "family", display_name: str = "", rfid_tag: str | None = None
    ) -> dict[str, Any]:
        username = username.strip().lower()
        if not username or len(password) < 6:
            raise ValueError("Brugernavn er påkrævet og adgangskode skal være mindst 6 tegn.")
        if role not in ("admin", "family", "guest"):
            raise ValueError("Ugyldig rolle.")
        uid = uuid.uuid4().hex[:12]
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO users (id, username, password_hash, role, display_name, rfid_tag, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (uid, username, hash_password(password), role, display_name or username, rfid_tag, utcnow_iso()),
            )
        return self.get_user(uid) or {}

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id, username, role, display_name, rfid_tag, created_at, last_login FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, username, role, display_name, rfid_tag, created_at, last_login FROM users ORDER BY created_at"
            ).fetchall()
            return [dict(r) for r in rows]

    def check_password(self, username: str, password: str) -> dict[str, Any] | None:
        """Brugeren (uden hash) hvis brugernavn og adgangskode passer - opretter ingen session."""
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return None
        return {k: row[k] for k in ("id", "username", "role", "display_name", "rfid_tag", "created_at")}

    def create_session(self, user: dict[str, Any], mfa: bool = False) -> tuple[dict[str, Any], str]:
        """Ny login-session. `mfa=True` når den er oprettet med en tofaktor-kode (må bruges udefra)."""
        now = datetime.now(UTC)
        raw_token = secrets.token_urlsafe(32)
        expires = (now + timedelta(days=SESSION_TTL_DAYS)).isoformat()
        with self.db.connect() as conn:
            conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (now.isoformat(), user["id"]))
            conn.execute(
                "INSERT INTO auth_sessions (token_hash, user_id, expires_at, created_at, mfa) VALUES (?, ?, ?, ?, ?)",
                (_sha256(raw_token), user["id"], expires, now.isoformat(), 1 if mfa else 0),
            )
        out = dict(user)
        out["last_login"] = now.isoformat()
        return out, raw_token

    def authenticate(self, username: str, password: str) -> tuple[dict[str, Any], str] | None:
        user = self.check_password(username, password)
        if not user:
            return None
        return self.create_session(user, mfa=False)

    def mark_session_mfa(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        with self.db.connect() as conn:
            conn.execute("UPDATE auth_sessions SET mfa = 1 WHERE token_hash = ?", (_sha256(raw_token),))

    # --- Tofaktor (TOTP) -------------------------------------------------------------------------
    def _totp_row(self, user_id: str) -> Any:
        with self.db.connect() as conn:
            return conn.execute(
                "SELECT id, username, password_hash, totp_secret, totp_pending, totp_last_counter, totp_enabled_at "
                "FROM users WHERE id = ?", (user_id,),
            ).fetchone()

    def has_2fa(self, user_id: str) -> bool:
        row = self._totp_row(user_id)
        return bool(row and row["totp_secret"])

    def mfa_status(self, user_id: str) -> dict[str, Any]:
        row = self._totp_row(user_id)
        with self.db.connect() as conn:
            left = conn.execute("SELECT COUNT(*) AS c FROM mfa_recovery_codes WHERE user_id = ?", (user_id,)).fetchone()["c"]
        return {
            "enabled": bool(row and row["totp_secret"]),
            "enabled_at": row["totp_enabled_at"] if row else None,
            "recovery_codes_left": int(left),
        }

    def require_2fa_external(self) -> bool:
        return str(self.db.get_settings().get("require_2fa_external", "0")).strip() in ("1", "true", "yes", "on")

    def external_block(self, user_id: str, session_mfa: bool) -> str | None:
        """Må en session bruges udefra? None = ja. Ellers grunden:
        'mfa_step_up'         - brugeren har tofaktor, men sessionen er lavet uden kode (fx hjemmefra).
        'mfa_setup_required'  - tofaktor kræves udefra (require_2fa_external), og brugeren har det ikke.
        """
        if self.has_2fa(user_id):
            return None if session_mfa else "mfa_step_up"
        if self.require_2fa_external():
            return "mfa_setup_required"
        return None

    def start_2fa_setup(self, user_id: str) -> str:
        secret = twofactor.new_totp_secret()
        with self.db.connect() as conn:
            conn.execute("UPDATE users SET totp_pending = ? WHERE id = ?", (self.db.secrets.encrypt_str(secret), user_id))
        return secret

    def confirm_2fa_setup(self, user_id: str, code: str) -> list[str] | None:
        """Slår tofaktor til, hvis koden passer til den ventende hemmelighed. Giver reservekoderne (vises én gang)."""
        row = self._totp_row(user_id)
        if not row or not row["totp_pending"]:
            return None
        secret = self.db.secrets.decrypt_str(row["totp_pending"])
        counter = twofactor.verify_totp(secret, code)
        if counter is None:
            return None
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE users SET totp_secret = totp_pending, totp_pending = '', totp_last_counter = ?, "
                "totp_enabled_at = ? WHERE id = ?", (counter, utcnow_iso(), user_id),
            )
        return self.regenerate_recovery_codes(user_id)

    def regenerate_recovery_codes(self, user_id: str) -> list[str]:
        codes = twofactor.new_recovery_codes()
        now = utcnow_iso()
        with self.db.connect() as conn:
            conn.execute("DELETE FROM mfa_recovery_codes WHERE user_id = ?", (user_id,))
            conn.executemany(
                "INSERT INTO mfa_recovery_codes (user_id, code_hash, created_at) VALUES (?, ?, ?)",
                [(user_id, twofactor.hash_recovery_code(c), now) for c in codes],
            )
        return codes

    def verify_2fa_code(self, user_id: str, code: str) -> str | None:
        """Tjek en kode fra godkender-appen eller en reservekode. Giver 'totp'/'recovery' eller None.

        Begge kan kun bruges én gang: et brugt tidstrin gemmes (samme kode afvises, mens den stadig er
        gyldig), og en reservekode slettes. Opdateringen er betinget, så to samtidige forsøg ikke begge
        kan bruge den samme kode.
        """
        row = self._totp_row(user_id)
        if not row or not row["totp_secret"]:
            return None
        if twofactor.looks_like_recovery_code(code):
            with self.db.connect() as conn:
                cur = conn.execute(
                    "DELETE FROM mfa_recovery_codes WHERE user_id = ? AND code_hash = ?",
                    (user_id, twofactor.hash_recovery_code(code)),
                )
                return "recovery" if cur.rowcount > 0 else None
        secret = self.db.secrets.decrypt_str(row["totp_secret"])
        counter = twofactor.verify_totp(secret, code, last_counter=row["totp_last_counter"])
        if counter is None:
            return None
        with self.db.connect() as conn:
            cur = conn.execute(
                "UPDATE users SET totp_last_counter = ? WHERE id = ? AND (totp_last_counter IS NULL OR totp_last_counter < ?)",
                (counter, user_id, counter),
            )
            return "totp" if cur.rowcount > 0 else None

    def disable_2fa(self, user_id: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE users SET totp_secret = '', totp_pending = '', totp_last_counter = NULL, totp_enabled_at = NULL "
                "WHERE id = ?", (user_id,),
            )
            conn.execute("DELETE FROM mfa_recovery_codes WHERE user_id = ?", (user_id,))

    def users_2fa_overview(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, username, display_name, role, totp_secret != '' AS enabled FROM users ORDER BY created_at"
            ).fetchall()
        return [{"id": r["id"], "username": r["username"], "display_name": r["display_name"], "role": r["role"],
                 "enabled": bool(r["enabled"])} for r in rows]

    def logout(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        with self.db.connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (_sha256(raw_token),))

    def create_api_key(self, name: str, role: str = "admin") -> dict[str, Any]:
        if role not in API_KEY_ROLES:
            raise ValueError("Ugyldig rolle til API-nøgle.")
        raw = f"evl_{secrets.token_urlsafe(28)}"
        kid = uuid.uuid4().hex[:12]
        prefix = raw[:10]
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO api_keys (id, name, key_hash, prefix, role, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (kid, name.strip() or "Home Assistant", _sha256(raw), prefix, role, utcnow_iso()),
            )
        return {"id": kid, "name": name, "prefix": prefix, "role": role, "api_key": raw}

    def list_api_keys(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, name, prefix, role, created_at, last_used FROM api_keys ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_api_key(self, key_id: str) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
            return cur.rowcount > 0

    def resolve_request_user(self, request: Request) -> dict[str, Any] | None:
        # 1. Bearer API key (for Home Assistant integration and scripts)
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            raw_key = auth_header.split(" ", 1)[1].strip()
            with self.db.connect() as conn:
                row = conn.execute("SELECT * FROM api_keys WHERE key_hash = ?", (_sha256(raw_key),)).fetchone()
                if row:
                    conn.execute("UPDATE api_keys SET last_used = ? WHERE id = ?", (utcnow_iso(), row["id"]))
                    return {"id": f"apikey:{row['id']}", "username": row["name"], "role": row["role"], "display_name": row["name"]}

        # 2. HTTP-only session cookie
        return self.resolve_session_token(request.cookies.get(SESSION_COOKIE))

    def resolve_session_token(self, raw_token: str | None) -> dict[str, Any] | None:
        """Brugeren bag en session-cookie. `mfa` siger, om sessionen er lavet/bekræftet med tofaktor."""
        if not raw_token:
            return None
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT s.expires_at, s.mfa, u.id, u.username, u.role, u.display_name, u.rfid_tag
                   FROM auth_sessions s JOIN users u ON u.id = s.user_id
                   WHERE s.token_hash = ?""",
                (_sha256(raw_token),),
            ).fetchone()
            if not row:
                return None
            if datetime.fromisoformat(row["expires_at"]) < datetime.now(UTC):
                conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (_sha256(raw_token),))
                return None
            user = {k: row[k] for k in ("id", "username", "role", "display_name", "rfid_tag")}
            user["mfa"] = bool(row["mfa"])
            user["auth"] = "session"
            return user


MFA_MESSAGES = {
    "mfa_step_up": "Indtast koden fra din godkender-app for at fortsætte udefra.",
    "mfa_setup_required": "Tofaktor kræves udefra – slå det til hjemmefra under Indstillinger → Sikkerhed.",
}


def request_client_host(request: Request) -> str | None:
    return request.client.host if request.client else None


def request_is_external(request: Request) -> bool:
    return twofactor.is_external_request(request.headers, request_client_host(request))


def make_auth_deps(auth: AuthManager):
    def current_user(request: Request) -> dict[str, Any]:
        user = auth.resolve_request_user(request)
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login påkrævet")
        # Tofaktor udefra. API-nøgler (Home Assistant, agenter) berøres ikke; kun login-sessioner.
        if user.get("auth") == "session" and request_is_external(request):
            block = auth.external_block(user["id"], bool(user.get("mfa")))
            if block:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                    detail={"code": block, "message": MFA_MESSAGES[block]})
        return user

    def require_admin(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if user.get("role") != "admin":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Kun administrator")
        return user

    return current_user, require_admin
