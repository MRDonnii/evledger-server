"""Structured, rotating decision/command log for EV Ledger.

Every decision and action the engine takes (commands to the charger and the car with their result,
plan recomputes, state changes seen from the charger and the car, watchdog/fault events) is written
as one JSON object per line to ``<data>/logs/events.jsonl``. The files rotate (size based) and live on
the /data volume, so they survive container restarts and image updates.

Ordinary Python log records (warnings, errors, tracebacks) go to stdout (``docker logs``) and to
``<data>/logs/evledger.log``.

Nothing here may ever raise into the charging engine: logging failures are swallowed.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import threading
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVENTS_FILE = "events.jsonl"
TEXT_LOG_FILE = "evledger.log"
EVENT_MAX_BYTES = 5 * 1024 * 1024
EVENT_BACKUPS = 10  # ~50 MB of history, weeks of normal operation
TEXT_MAX_BYTES = 5 * 1024 * 1024
TEXT_BACKUPS = 5
_SECRET_HINTS = ("token", "password", "secret", "api_key", "apikey", "authorization", "cookie")

_LOGGER = logging.getLogger(__name__)
_lock = threading.Lock()
_events_logger = logging.getLogger("evledger.events")
_recent: deque[dict[str, Any]] = deque(maxlen=2000)
_log_dir: Path | None = None
_configured = False


def default_log_dir() -> Path:
    env = os.environ.get("EVLEDGER_LOG_DIR", "").strip()
    if env:
        return Path(env)
    db_path = Path(os.environ.get("EVLEDGER_DB_PATH", "/data/evledger.db"))
    return db_path.parent / "logs"


class _JsonLineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = getattr(record, "evl_event", None)
        if isinstance(payload, dict):
            return json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))
        return json.dumps({"ts": _iso(record.created), "kind": "log", "msg": record.getMessage()}, ensure_ascii=False)


def _iso(ts: float | None = None) -> str:
    d = datetime.fromtimestamp(ts, UTC) if ts is not None else datetime.now(UTC)
    return d.isoformat(timespec="milliseconds")


def setup_logging(log_dir: Path | str | None = None, level: int = logging.INFO) -> Path | None:
    """Configure stdout + rotating files. Safe to call more than once (only the first call acts)."""
    global _configured, _log_dir
    with _lock:
        if _configured:
            return _log_dir
        _configured = True
        root = logging.getLogger()
        for noisy in ("httpx", "httpcore", "websockets", "pymodbus", "tesla_fleet_api"):
            logging.getLogger(noisy).setLevel(logging.WARNING)  # every 10 s poll would flood the log
        if root.level > level or root.level == logging.NOTSET:
            root.setLevel(level)
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        has_stream = any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) and getattr(h, "stream", None) is not None and getattr(h.stream, "name", "") in ("<stdout>", "<stderr>") for h in root.handlers)
        if not has_stream:
            sh = logging.StreamHandler()
            sh.setLevel(level)
            sh.setFormatter(fmt)
            root.addHandler(sh)
        target = Path(log_dir) if log_dir else default_log_dir()
        try:
            target.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                target / TEXT_LOG_FILE, maxBytes=TEXT_MAX_BYTES, backupCount=TEXT_BACKUPS, encoding="utf-8"
            )
            fh.setLevel(level)
            fh.setFormatter(fmt)
            root.addHandler(fh)
            eh = logging.handlers.RotatingFileHandler(
                target / EVENTS_FILE, maxBytes=EVENT_MAX_BYTES, backupCount=EVENT_BACKUPS, encoding="utf-8"
            )
            eh.setFormatter(_JsonLineFormatter())
            _events_logger.handlers = [eh]
            _events_logger.setLevel(logging.INFO)
            _events_logger.propagate = False  # stdout gets a short text line from event() instead
            _log_dir = target
        except Exception as err:  # read-only volume etc.: keep running with stdout only
            _LOGGER.warning("Kan ikke skrive logfiler i %s: %s", target, err)
            _log_dir = None
        return _log_dir


def _clean(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return str(value)[:200]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if any(h in str(k).lower() for h in _SECRET_HINTS):
                out[k] = "***"
            else:
                out[k] = _clean(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_clean(v, depth + 1) for v in list(value)[:50]]
    if isinstance(value, float):
        return round(value, 3)
    if isinstance(value, (str, int, bool)) or value is None:
        return value[:500] if isinstance(value, str) else value
    return str(value)[:200]


def event(kind: str, msg: str, level: int = logging.INFO, **fields: Any) -> dict[str, Any]:
    """Record one structured event. kind: command | decision | plan | charger_state | vehicle_state |
    watchdog | fault | notify | startup | session."""
    rec: dict[str, Any] = {"ts": _iso(), "kind": kind, "msg": msg}
    try:
        rec.update(_clean(fields))
        _recent.append(rec)
        _events_logger.log(level, msg, extra={"evl_event": rec})
        # One readable line in `docker logs` too.
        short = " ".join(f"{k}={rec[k]}" for k in list(rec)[3:12])
        logging.getLogger("evledger.event").log(level, "[%s] %s %s", kind, msg, short)
    except Exception:  # pragma: no cover - logging must never break charging
        pass
    return rec


def read_events(limit: int = 500, kind: str | None = None, since: str | None = None, contains: str | None = None) -> list[dict[str, Any]]:
    """Newest-last list of events from the files (falls back to memory when no file is configured)."""
    limit = max(1, min(int(limit or 500), 20000))
    kinds = {k.strip() for k in (kind or "").split(",") if k.strip()}
    needle = (contains or "").lower()

    def keep(rec: dict[str, Any]) -> bool:
        if kinds and rec.get("kind") not in kinds:
            return False
        if since and str(rec.get("ts", "")) < since:
            return False
        if needle and needle not in json.dumps(rec, ensure_ascii=False).lower():
            return False
        return True

    if _log_dir is None:
        return [r for r in list(_recent) if keep(r)][-limit:]
    files = [_log_dir / EVENTS_FILE] + [_log_dir / f"{EVENTS_FILE}.{i}" for i in range(1, EVENT_BACKUPS + 1)]
    out: list[dict[str, Any]] = []
    for path in files:  # newest file first
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        chunk = []
        for line in lines:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if keep(rec):
                chunk.append(rec)
        out = chunk + out
        if len(out) >= limit:
            break
        if since and lines:
            try:
                if str(json.loads(lines[0]).get("ts", "")) < since:
                    break
            except Exception:
                pass
    return out[-limit:]


def format_text(events: list[dict[str, Any]]) -> str:
    rows = []
    for e in events:
        extra = {k: v for k, v in e.items() if k not in ("ts", "kind", "msg")}
        rows.append(f"{e.get('ts', '')}  {e.get('kind', ''):<14} {e.get('msg', '')}  {json.dumps(extra, ensure_ascii=False)}")
    return "\n".join(rows) + ("\n" if rows else "")
