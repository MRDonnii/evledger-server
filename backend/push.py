"""EV Ledger's own notifications via standard Web Push (VAPID) to the installed app (PWA).

Works with iOS 16.4+ (app on the home screen), Android Chrome and desktop Chrome/Edge.

- VAPID keys are made on first start and stored encrypted in the data dir (`vapid.json`, next to the DB).
- Subscriptions are stored per user and device (`push_subscriptions`).
- Each user picks where EV Ledger's messages go (`notify_channel`): "ha" (Home Assistant, the default and the
  old behaviour), "push" (EV Ledger itself) or "both".
- A push counts as delivered when at least one device accepted it. A device the push service no longer knows
  (404/410) is removed.

Endpoints and keys are never logged; only the push service's host name is.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .core.eventlog import event
from .db import Database, utcnow_iso

_LOGGER = logging.getLogger(__name__)

CHANNELS = ("ha", "push", "both")
DEFAULT_CHANNEL = "ha"
NOTIFY_ROLES = ("admin", "family")  # who gets EV Ledger's automatic messages (no per-user HA mapping exists)
ICON_PATH = "static/icon-192.png"
BADGE_PATH = "static/badge-72.png"
PUSH_TTL_S = 12 * 3600
MAX_DEVICES_PER_USER = 20
VAPID_FILE = "vapid.json"
DEFAULT_VAPID_SUB = "https://github.com"  # the VAPID "sub" must be a bare https origin or a mailto: address


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def endpoint_host(endpoint: str) -> str:
    try:
        return urlparse(endpoint).hostname or "?"
    except Exception:
        return "?"


def public_base_url(settings: dict[str, Any]) -> str:
    """The configured public https address (setting `public_base_url`), without a trailing slash, or ""."""
    url = str(settings.get("public_base_url") or "").strip().rstrip("/")
    return url if url.startswith(("https://", "http://")) else ""


# ------------------------------------------------------------------------------------------------ actions
@dataclass
class PushAction:
    """An action button in a notification. `validate(target)` must return True for a target the action may touch;
    `handler(user, target)` does the work (it runs with the logged-in user's session)."""
    name: str
    handler: Callable[[dict[str, Any], str], Awaitable[dict[str, Any]] | dict[str, Any]]
    validate: Callable[[str], bool] = field(default=lambda target: True)
    roles: tuple[str, ...] = NOTIFY_ROLES


ACTIONS: dict[str, PushAction] = {}


def register_action(action: PushAction) -> None:
    ACTIONS[action.name] = action


# "open" just opens the app (used by notifications whose only button is "Åbn").
register_action(PushAction("open", lambda user, target: {"ok": True}))


# ------------------------------------------------------------------------------------------------ service
class PushService:
    def __init__(self, db: Database, data_dir: str | os.PathLike[str] | None = None) -> None:
        self.db = db
        self.data_dir = os.fspath(data_dir or db.path.parent)
        self._vapid: Any = None
        self._public_key: str = ""
        self._init_schema()
        self.ensure_keys()

    # -------------------------------------------------------------- storage
    def _init_schema(self) -> None:
        with self.db.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    endpoint TEXT UNIQUE NOT NULL,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    last_ok TEXT,
                    fail_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_push_subscriptions_user ON push_subscriptions(user_id);
                CREATE TABLE IF NOT EXISTS push_user_settings (
                    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                    notify_channel TEXT NOT NULL DEFAULT 'ha'
                );
            """)

    def ensure_keys(self) -> str:
        """Load the VAPID key pair, or make one on first start. Returns the public key (base64url, raw point)."""
        if self._vapid is not None:
            return self._public_key
        from py_vapid import Vapid02

        path = os.path.join(self.data_dir, VAPID_FILE)
        raw_priv: bytes | None = None
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    stored = json.load(fh)
                raw_priv = _unb64url(self.db.secrets.decrypt_str(stored["private"]))
            except Exception:
                _LOGGER.error("VAPID-nøglen kunne ikke læses - laver en ny (telefonerne skal slå beskeder til igen)")
                raw_priv = None
        if raw_priv is None:
            key = ec.generate_private_key(ec.SECP256R1())
            raw_priv = key.private_numbers().private_value.to_bytes(32, "big")
            os.makedirs(self.data_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"private": self.db.secrets.encrypt_str(_b64url(raw_priv)), "created_at": utcnow_iso()}, fh)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
            event("notify", "Nye nøgler til EV Ledgers egne beskeder er lavet")
        self._vapid = Vapid02(ec.derive_private_key(int.from_bytes(raw_priv, "big"), ec.SECP256R1()))
        pub = self._vapid.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self._public_key = _b64url(pub)
        return self._public_key

    @property
    def public_key(self) -> str:
        return self.ensure_keys()

    # -------------------------------------------------------------- per-user channel
    def get_channel(self, user_id: str) -> str:
        with self.db.connect() as conn:
            row = conn.execute("SELECT notify_channel FROM push_user_settings WHERE user_id = ?", (user_id,)).fetchone()
        ch = row["notify_channel"] if row else DEFAULT_CHANNEL
        return ch if ch in CHANNELS else DEFAULT_CHANNEL

    def ha_configured(self) -> bool:
        """Can messages go through Home Assistant at all: a receiver and a connection are set up."""
        s = self.db.get_settings()
        return all(str(s.get(k) or "").strip() for k in ("notify_targets", "ha_url", "ha_token"))

    def effective_channel(self, user_id: str) -> str:
        """The channel really used. "ha" is only the default until something is chosen: when Home Assistant has no
        receiver and the user switched messages on for a device, they go to the device (else they went nowhere)."""
        ch = self.get_channel(user_id)
        if ch == "ha" and not self.ha_configured() and self.device_count([user_id]):
            return "push"
        return ch

    def set_channel(self, user_id: str, channel: str) -> str:
        if channel not in CHANNELS:
            raise ValueError("notify_channel skal være ha, push eller both")
        with self.db.connect() as conn:
            conn.execute("INSERT INTO push_user_settings (user_id, notify_channel) VALUES (?, ?) "
                         "ON CONFLICT(user_id) DO UPDATE SET notify_channel = excluded.notify_channel", (user_id, channel))
        return channel

    def route(self) -> dict[str, Any]:
        """Who gets EV Ledger's automatic messages, and how. The HA targets (`notify_targets`) are one shared list,
        so HA is used unless every admin/family user chose "push"; push goes to the users who chose push/both."""
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id FROM users WHERE role IN (?, ?)", NOTIFY_ROLES).fetchall()
        chans = {r["id"]: self.effective_channel(r["id"]) for r in rows}
        return {
            "ha": not chans or any(c in ("ha", "both") for c in chans.values()),
            "push_users": [uid for uid, c in chans.items() if c in ("push", "both")],
        }

    # -------------------------------------------------------------- subscriptions
    def subscribe(self, user_id: str, subscription: dict[str, Any], label: str = "") -> dict[str, Any]:
        endpoint = str((subscription or {}).get("endpoint") or "").strip()
        keys = (subscription or {}).get("keys") or {}
        p256dh, auth = str(keys.get("p256dh") or "").strip(), str(keys.get("auth") or "").strip()
        if not endpoint.startswith("https://") or len(endpoint) > 2048:
            raise ValueError("Ugyldig enhed")
        host = (urlparse(endpoint).hostname or "").strip().lower()
        if not host or host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal")):
            raise ValueError("Ugyldig enhed")
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                raise ValueError("Ugyldig enhed")
        except ValueError as exc:
            if str(exc) == "Ugyldig enhed":
                raise
        if not p256dh or not auth or len(p256dh) > 200 or len(auth) > 100:
            raise ValueError("Ugyldig enhed")
        label = str(label or "").strip()[:80] or "Enhed"
        now = utcnow_iso()
        with self.db.connect() as conn:
            row = conn.execute("SELECT id FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).fetchone()
            if row:  # same browser again (maybe after another login): it now belongs to this user
                conn.execute("UPDATE push_subscriptions SET user_id = ?, p256dh = ?, auth = ?, label = ?, fail_count = 0 "
                             "WHERE id = ?", (user_id, p256dh, auth, label, row["id"]))
                sid = row["id"]
            else:
                n = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id = ?", (user_id,)).fetchone()[0]
                if n >= MAX_DEVICES_PER_USER:
                    raise ValueError("For mange enheder - fjern en først")
                sid = uuid.uuid4().hex
                conn.execute("INSERT INTO push_subscriptions (id, user_id, endpoint, p256dh, auth, label, created_at) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)", (sid, user_id, endpoint, p256dh, auth, label, now))
        event("notify", f"Beskeder slået til på {label}", user_id=user_id, host=endpoint_host(endpoint))
        return {"id": sid, "label": label}

    def unsubscribe(self, user_id: str, endpoint: str) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM push_subscriptions WHERE user_id = ? AND endpoint = ?", (user_id, str(endpoint or "")))
        return cur.rowcount > 0

    def list_devices(self, user_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT id, endpoint, label, created_at, last_ok, fail_count FROM push_subscriptions "
                                "WHERE user_id = ? ORDER BY created_at", (user_id,)).fetchall()
        return [{"id": r["id"], "label": r["label"], "service": endpoint_host(r["endpoint"]),
                 "key": hashlib.sha256(r["endpoint"].encode()).hexdigest()[:16],  # lets the app spot "this device"
                 "created_at": r["created_at"],
                 "last_ok": r["last_ok"], "fail_count": r["fail_count"]} for r in rows]

    def delete_device(self, user_id: str, device_id: str) -> bool:
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM push_subscriptions WHERE id = ? AND user_id = ?", (device_id, user_id))
        return cur.rowcount > 0

    def device_count(self, user_ids: list[str]) -> int:
        if not user_ids:
            return 0
        marks = ",".join("?" * len(user_ids))
        with self.db.connect() as conn:
            return conn.execute(f"SELECT COUNT(*) FROM push_subscriptions WHERE user_id IN ({marks})", user_ids).fetchone()[0]

    def _subs_for(self, user_ids: list[str]) -> list[dict[str, Any]]:
        if not user_ids:
            return []
        marks = ",".join("?" * len(user_ids))
        with self.db.connect() as conn:
            rows = conn.execute(f"SELECT id, user_id, endpoint, p256dh, auth, label FROM push_subscriptions "
                                f"WHERE user_id IN ({marks})", user_ids).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- sending
    def build_payload(self, title: str, message: str, *, url: str = "", tag: str = "", actions: list[dict[str, Any]] | None = None,
                      color: str = "", data: dict[str, Any] | None = None) -> dict[str, Any]:
        """The JSON the service worker shows. Relative paths are resolved against the app's own address on the phone,
        so it works behind any BASE_PATH; with `public_base_url` they are absolute."""
        base = public_base_url(self.db.get_settings())

        def absolute(path: str) -> str:
            if not path or path.startswith(("https://", "http://")):
                return path
            return f"{base}/{path.lstrip('./')}" if base else path

        clean_actions = []
        for a in actions or []:
            name = str(a.get("action") or "")
            if name in ACTIONS:
                clean_actions.append({"action": name, "title": str(a.get("title") or name)[:40],
                                      "target": str(a.get("target") or "")[:120]})
        return {
            "title": str(title)[:120],
            "body": str(message)[:1000],
            "icon": absolute(ICON_PATH),
            "badge": absolute(BADGE_PATH),
            "tag": str(tag or "")[:64],
            "color": color,
            "url": absolute(url or "./"),
            "actions": clean_actions[:2],
            "data": data or {},
        }

    def _vapid_claims(self) -> dict[str, Any]:
        base = public_base_url(self.db.get_settings())
        host = urlparse(base).netloc if base.startswith("https://") else ""
        return {"sub": f"https://{host}" if host else DEFAULT_VAPID_SUB}

    def _send_one(self, sub: dict[str, Any], body: str) -> tuple[bool, int | None, str]:
        from pywebpush import WebPushException, webpush

        try:
            webpush({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                    data=body, vapid_private_key=self._vapid, vapid_claims=self._vapid_claims(),
                    ttl=PUSH_TTL_S, timeout=10)
            return True, None, ""
        except WebPushException as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            return False, code, f"HTTP {code}" if code else exc.__class__.__name__
        except Exception as exc:
            return False, None, exc.__class__.__name__

    async def send_to_users(self, user_ids: list[str], payload: dict[str, Any]) -> dict[str, int]:
        """Send to every device of these users. Returns counts; delivered means `accepted >= 1`."""
        self.ensure_keys()
        subs = self._subs_for(list(dict.fromkeys(user_ids)))
        body = json.dumps(payload, ensure_ascii=False)
        res = {"devices": len(subs), "accepted": 0, "removed": 0, "failed": 0}
        results = await asyncio.gather(*(asyncio.to_thread(self._send_one, s, body) for s in subs))
        now = utcnow_iso()
        with self.db.connect() as conn:
            for sub, (ok, code, err) in zip(subs, results):
                host = endpoint_host(sub["endpoint"])
                if ok:
                    res["accepted"] += 1
                    conn.execute("UPDATE push_subscriptions SET last_ok = ?, fail_count = 0 WHERE id = ?", (now, sub["id"]))
                elif code in (404, 410):
                    res["removed"] += 1
                    conn.execute("DELETE FROM push_subscriptions WHERE id = ?", (sub["id"],))
                    event("notify", f"Enheden {sub['label']} findes ikke længere - fjernet", user_id=sub["user_id"], host=host)
                else:
                    res["failed"] += 1
                    conn.execute("UPDATE push_subscriptions SET fail_count = fail_count + 1 WHERE id = ?", (sub["id"],))
                    event("notify", f"Besked til {sub['label']} blev ikke modtaget", level=logging.WARNING,
                          user_id=sub["user_id"], host=host, error=err)
        event("notify", f"EV Ledger-besked: {payload.get('title')}", level=logging.INFO if res["accepted"] else logging.WARNING,
              title=payload.get("title"), ok=res["accepted"] > 0, **res)
        return res
