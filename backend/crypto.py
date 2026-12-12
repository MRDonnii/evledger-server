"""Encrypted credential and OAuth2 token store for EV Ledger – Smart Charge.

Uses Fernet (AES-128-CBC + HMAC-SHA256) with a locally persisted 256-bit key
in /data/.secret_key (mode 0600). Sensitive fields are encrypted at rest in SQLite
and masked whenever returned over the REST API.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

SECRET_FIELD_HINTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "api_key",
    "akey",
    "pin",
    "private",
    "auth",
    "cookie",
    "bearer",
    "refresh",
    "access",
)

MASK_PLACEHOLDER = "••••••••"


def is_secret_field(name: str) -> bool:
    low = (name or "").lower()
    return any(h in low for h in SECRET_FIELD_HINTS)


class SecretBox:
    def __init__(self, key_path: str | Path) -> None:
        self.key_path = Path(key_path)
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        self._fernet = Fernet(self._load_or_create_key())

    def _load_or_create_key(self) -> bytes:
        env_key = os.environ.get("EVLEDGER_SECRET_KEY", "").strip()
        if env_key:
            return env_key.encode("utf-8")
        if self.key_path.exists():
            return self.key_path.read_bytes().strip()
        key = Fernet.generate_key()
        self.key_path.write_bytes(key)
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass
        return key

    def encrypt_str(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return "enc:v1:" + self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt_str(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        if not ciphertext.startswith("enc:v1:"):
            return ciphertext
        try:
            return self._fernet.decrypt(ciphertext[7:].encode("ascii")).decode("utf-8")
        except InvalidToken:
            return ""

    def encrypt_dict(self, data: dict[str, Any]) -> str:
        raw = json.dumps(data or {}, ensure_ascii=False, separators=(",", ":"))
        return self.encrypt_str(raw)

    def decrypt_dict(self, blob: str | None) -> dict[str, Any]:
        if not blob:
            return {}
        plain = self.decrypt_str(blob)
        if not plain:
            return {}
        try:
            parsed = json.loads(plain)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}

    def mask_config(self, config: dict[str, Any], secret_keys: set[str] | None = None) -> dict[str, Any]:
        """Return a shallow copy with secret fields masked for safe API responses."""
        out: dict[str, Any] = {}
        extra = secret_keys or set()
        for k, v in (config or {}).items():
            if (k in extra or is_secret_field(k)) and isinstance(v, str) and v:
                out[k] = MASK_PLACEHOLDER
            elif isinstance(v, dict):
                out[k] = self.mask_config(v, extra)
            else:
                out[k] = v
        return out

    def merge_masked_update(
        self, existing: dict[str, Any], incoming: dict[str, Any]
    ) -> dict[str, Any]:
        """Preserve existing secrets when the UI submits the mask placeholder."""
        merged = dict(existing or {})
        for k, v in (incoming or {}).items():
            if v == MASK_PLACEHOLDER and k in merged:
                continue
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k] = self.merge_masked_update(merged[k], v)
            else:
                merged[k] = v
        return merged
