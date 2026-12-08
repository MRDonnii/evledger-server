"""Authentication, roles (admin/family/guest), HTTP-only sessions, and API keys."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, HTTPException, Request, status

from .db import Database, utcnow_iso

SESSION_COOKIE = "evledger_session"
SESSION_TTL_DAYS = 14

# API-nøgler: 'agent' er skrivebeskyttet og kun til AI-agenter (se agent_api.py).
API_KEY_ROLES = ("admin", "family", "guest", "agent")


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

    def authenticate(self, username: str, password: str) -> tuple[dict[str, Any], str] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
            if not row or not verify_password(password, row["password_hash"]):
                return None
            now = datetime.now(UTC)
            conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (now.isoformat(), row["id"]))
            raw_token = secrets.token_urlsafe(32)
            expires = (now + timedelta(days=SESSION_TTL_DAYS)).isoformat()
            conn.execute(
                "INSERT INTO auth_sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
                (_sha256(raw_token), row["id"], expires, now.isoformat()),
            )
            user = {k: row[k] for k in ("id", "username", "role", "display_name", "rfid_tag", "created_at")}
            user["last_login"] = now.isoformat()
            return user, raw_token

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
        raw_token = request.cookies.get(SESSION_COOKIE)
        if not raw_token:
            return None
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT s.expires_at, u.id, u.username, u.role, u.display_name, u.rfid_tag
                   FROM auth_sessions s JOIN users u ON u.id = s.user_id
                   WHERE s.token_hash = ?""",
                (_sha256(raw_token),),
            ).fetchone()
            if not row:
                return None
            if datetime.fromisoformat(row["expires_at"]) < datetime.now(UTC):
                conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (_sha256(raw_token),))
                return None
            return {k: row[k] for k in ("id", "username", "role", "display_name", "rfid_tag")}


def make_auth_deps(auth: AuthManager):
    def current_user(request: Request) -> dict[str, Any]:
        user = auth.resolve_request_user(request)
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login påkrævet")
        return user

    def require_admin(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if user.get("role") != "admin":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Kun administrator")
        return user

    return current_user, require_admin
