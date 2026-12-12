"""Remote access via Tailscale (opt-in, admin only).

When it is switched on, EV Ledger runs its own little Tailscale node inside the
container:

    tailscaled --tun=userspace-networking --state=<data>/tailscale/tailscaled.state
               --socket=<data>/tailscale/tailscaled.sock --port=0

Userspace networking needs no /dev/net/tun and no extra container rights, and
``--port=0`` lets the OS pick the UDP port, so it never clashes with a Tailscale
that runs on the host itself. ``tailscale up`` is run without an auth key: the
login link it prints is shown in the UI, and the user logs in from the phone.
Once logged in, ``tailscale serve --bg --https=443`` puts the app on
https://<hostname>.<tailnet>.ts.net with a real certificate.

Nothing here touches charging. The daemon is a supervised child process; if it
dies it is started again with a growing pause. Login links are never logged at
INFO (they are one-time secrets until used).

The binaries come with the image; when they are missing (an older image that was
updated from inside the app) they are downloaded once to <data>/tailscale-bin,
checksum-verified, the first time remote access is switched on.
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import signal
import time
from pathlib import Path
from typing import Any

from . import tailscale_fetch

log = logging.getLogger("evledger.remote_access")

# Indirection so tests can replace the process launcher.
_exec = asyncio.create_subprocess_exec

DEFAULT_HOSTNAME = "evledger"
HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
URL_RE = re.compile(r"https://[^\s\"'<>]+")

# Settings keys (shared settings table).
K_ENABLED = "remote_access_enabled"
K_HOSTNAME = "remote_access_hostname"
K_OWN_URL = "remote_access_public_url"  # the public_base_url value this module set last
K_PUBLIC = "public_base_url"  # same key as the web-push branch uses

HTTPS_HINT = (
    "Slå \"HTTPS Certificates\" til i Tailscale: åbn login.tailscale.com → DNS → "
    "HTTPS Certificates → Enable. Så får adressen et gyldigt certifikat."
)
APPROVAL_HINT = "Enheden venter på at blive godkendt i Tailscale (login.tailscale.com → Machines)."
HTTPS_LINK_HINT = "Sidste trin: tryk på knappen og slå HTTPS til i Tailscale. Så laver EV Ledger selv adressen færdig."
MISSING_HINT = "Tailscale findes ikke til denne type computer, så fjernadgang kan ikke bruges her."
INSTALL_FAILED = "Tailscale kunne ikke hentes. Tjek, at EV Ledger har internet. Den prøver selv igen."


def _data_dir() -> Path:
    if os.environ.get("EVLEDGER_DATA_DIR"):
        return Path(os.environ["EVLEDGER_DATA_DIR"])
    return Path(os.environ.get("EVLEDGER_DB_PATH", "/data/evledger.db")).parent


def _base_path() -> str:
    raw = (os.environ.get("EVLEDGER_BASE_PATH") or os.environ.get("BASE_PATH") or "").strip()
    raw = "/" + raw.strip("/") if raw.strip("/") else ""
    return raw


def normalize_hostname(value: Any) -> str:
    h = str(value or "").strip().lower()
    h = re.sub(r"[^a-z0-9-]+", "-", h).strip("-")[:63].strip("-")
    return h or DEFAULT_HOSTNAME


def request_via_tailscale(request: Any) -> bool:
    """True when the request came in through our local ``tailscale serve`` proxy.

    The serve proxy connects from loopback and adds X-Forwarded-* (and, for
    tailnet users, Tailscale-User-*) headers. A browser on the LAN can never
    appear as 127.0.0.1, so the headers cannot be faked from outside.
    """
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client else ""
    try:
        if not ipaddress.ip_address(host).is_loopback:
            return False
    except ValueError:
        return False
    h = request.headers
    if h.get("tailscale-user-login") or h.get("tailscale-user-name"):
        return True
    return bool(h.get("x-forwarded-for") or h.get("x-forwarded-proto") or h.get("x-forwarded-host"))


class RemoteAccess:
    POLL_S = 4.0
    POLL_UP_S = 20.0

    def __init__(self, db: Any, data_dir: Path | None = None, app_port: int | None = None,
                 base_path: str | None = None) -> None:
        self.db = db
        self.dir = (data_dir or _data_dir()) / "tailscale"
        self.bin_dir = (data_dir or _data_dir()) / "tailscale-bin"  # outside self.dir: "Log ud og glem" keeps it
        self.https_url = ""
        self._consent: Any = None
        self._consent_reader: asyncio.Task | None = None
        self._next_consent = 0.0
        self._install_fails = 0
        self._next_install = 0.0
        self.app_port = int(app_port or os.environ.get("EVLEDGER_PORT", "8780"))
        self.base_path = _base_path() if base_path is None else base_path
        self.state = "off"
        self.auth_url = ""
        self.dns_name = ""
        self.tailnet = ""
        self.https_ok: bool | None = None
        self.served = False
        self.error = ""
        self._daemon: Any = None
        self._up: Any = None
        self._up_reader: asyncio.Task | None = None
        self._loop_task: asyncio.Task | None = None
        self._restarts = 0
        self._next_daemon_start = 0.0
        self._lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()

    # --- paths / commands ---
    @property
    def state_file(self) -> Path:
        return self.dir / "tailscaled.state"

    @property
    def socket(self) -> Path:
        return self.dir / "tailscaled.sock"

    def _image_bin(self, name: str) -> str | None:
        d = os.environ.get("EVLEDGER_TAILSCALE_BIN_DIR")
        if d and (Path(d) / name).exists():
            return str(Path(d) / name)
        return shutil.which(name)

    def _bin(self, name: str) -> str | None:
        found = self._image_bin(name)
        if found is None and tailscale_fetch.installed_version(self.bin_dir):
            found = str(self.bin_dir / name)
        return found

    @property
    def installed(self) -> bool:
        return bool(self._bin("tailscaled") and self._bin("tailscale"))

    @property
    def available(self) -> bool:
        """Can remote access run here: the binaries are present, or EV Ledger can download them."""
        return self.installed or tailscale_fetch.normalize_arch(platform.machine()) is not None

    def _needs_install(self) -> bool:
        if self._image_bin("tailscaled") and self._image_bin("tailscale"):
            return False
        return tailscale_fetch.installed_version(self.bin_dir) != tailscale_fetch.VERSION

    async def _install(self) -> bool:
        """Download Tailscale when it is missing or outdated. True when there are binaries to run."""
        arch = tailscale_fetch.normalize_arch(platform.machine())
        if arch is None:
            if not self.installed:
                self.state = "missing"
            return self.installed
        now = time.monotonic()
        if now < self._next_install:
            return self.installed
        if not self.installed:
            self.state = "installing"
        log.info("Fjernadgang: henter Tailscale %s", tailscale_fetch.VERSION)
        try:
            await asyncio.to_thread(tailscale_fetch.fetch, arch, self.bin_dir)
        except Exception as exc:  # network, disk, checksum: keep EV Ledger running and try again later
            self._install_fails += 1
            self._next_install = time.monotonic() + min(600.0, 15.0 * 2 ** min(self._install_fails, 6))
            log.warning("Fjernadgang: Tailscale kunne ikke hentes: %s: %s", type(exc).__name__, exc)
            if not self.installed:
                self.state, self.error = "error", INSTALL_FAILED
            return self.installed
        self._install_fails, self._next_install = 0, 0.0
        log.info("Fjernadgang: Tailscale er hentet")
        return True

    def daemon_argv(self) -> list[str]:
        return [self._bin("tailscaled") or "tailscaled", "--tun=userspace-networking",
                f"--state={self.state_file}", f"--statedir={self.dir}",
                f"--socket={self.socket}", "--port=0"]

    def cli_argv(self, *args: str) -> list[str]:
        return [self._bin("tailscale") or "tailscale", f"--socket={self.socket}", *args]

    def serve_argv(self) -> list[str]:
        target = f"http://127.0.0.1:{self.app_port}{self.base_path}"
        extra = [f"--set-path={self.base_path}"] if self.base_path else []
        return self.cli_argv("serve", "--bg", "--https=443", *extra, target)

    async def _cmd(self, *args: str, timeout: float = 20.0) -> tuple[int, str]:
        try:
            proc = await _exec(*self.cli_argv(*args), stdout=asyncio.subprocess.PIPE,
                               stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
            return proc.returncode or 0, (out or b"").decode("utf-8", "replace")
        except asyncio.TimeoutError:
            await _terminate(proc)
            return 1, "timeout"
        except OSError as exc:
            return 1, str(exc)

    # --- settings ---
    def _settings(self) -> dict[str, str]:
        return self.db.get_settings()

    @property
    def enabled(self) -> bool:
        return self._settings().get(K_ENABLED, "0") == "1"

    @property
    def hostname(self) -> str:
        return normalize_hostname(self._settings().get(K_HOSTNAME) or DEFAULT_HOSTNAME)

    def public_url(self) -> str:
        return f"https://{self.dns_name}{self.base_path}" if self.dns_name else ""

    def _sync_public_base_url(self) -> None:
        url = self.public_url()
        if not url or not self.https_ok:
            return
        s = self._settings()
        cur = (s.get(K_PUBLIC) or "").strip()
        ours = (s.get(K_OWN_URL) or "").strip()
        if cur == url:
            if ours != url:
                self.db.set_settings({K_OWN_URL: url})
            return
        if not cur or cur == ours:
            self.db.set_settings({K_PUBLIC: url, K_OWN_URL: url})
            log.info("Fjernadgang: offentlig adresse sat til Tailscale-adressen")

    def _clear_public_base_url(self) -> None:
        s = self._settings()
        ours = (s.get(K_OWN_URL) or "").strip()
        if ours and (s.get(K_PUBLIC) or "").strip() == ours:
            self.db.set_settings({K_PUBLIC: ""})
        if ours:
            self.db.set_settings({K_OWN_URL: ""})

    # --- status for the API ---
    def status(self) -> dict[str, Any]:
        enabled = self.enabled
        available = self.available
        state = "missing" if not available else (self.state if enabled else "off")
        if state == "missing" and available:
            state = "off"
        return {
            "enabled": enabled,
            "available": available,
            "hostname": self.hostname,
            "state": state,
            "logged_in": state == "running",
            "login_url": self.auth_url if state == "needs_login" else "",
            "dns_name": self.dns_name if state == "running" else "",
            "tailnet": self.tailnet if state == "running" else "",
            "url": self.public_url() if state == "running" and self.https_ok else "",
            "https_ok": self.https_ok,
            "https_hint": ((HTTPS_LINK_HINT if self.https_url else HTTPS_HINT)
                           if state == "running" and self.https_ok is False else ""),
            "https_url": self.https_url if state == "running" and self.https_ok is False else "",
            "served": self.served,
            "message": self._message(state),
        }

    def _message(self, state: str) -> str:
        return {
            "off": "Fjernadgang er slået fra.",
            "installing": "Henter Tailscale. Det tager normalt under et minut …",
            "starting": "Starter Tailscale …",
            "needs_login": "Log på Tailscale for at gøre EV Ledger klar.",
            "needs_approval": APPROVAL_HINT,
            "running": ("Klar. Åbn adressen på en enhed med Tailscale tændt." if self.https_ok
                        else "Logget på, men adressen mangler et certifikat."),
            "missing": MISSING_HINT,
            "error": self.error or "Tailscale svarer ikke lige nu.",
        }.get(state, "")

    # --- actions ---
    async def enable(self, hostname: str | None = None) -> dict[str, Any]:
        if not self.available:  # nothing to start - do not turn the setting on
            self.state = "missing"
            return self.status()
        async with self._lock:
            old = self.hostname
            h = normalize_hostname(hostname) if hostname else old
            self.db.set_settings({K_ENABLED: "1", K_HOSTNAME: h})
            from .core.eventlog import event as log_event
            log_event("remote_access", "Fjernadgang slået til", hostname=h)
            if h != old and self._daemon_alive() and self.state == "running":
                await self._cmd("set", f"--hostname={h}")
            if h != old and self._up is not None:
                await self._stop_up()
            self._next_install = 0.0  # pressing the button always tries right away
            installing = self._needs_install()
            if installing and not self.installed:
                self.state = "installing"
            self._ensure_loop()
        if not installing:  # a download runs in the background; the page follows it
            await self.refresh()
        return self.status()

    async def disable(self, remember: bool = True) -> dict[str, Any]:
        async with self._lock:
            if remember:
                self.db.set_settings({K_ENABLED: "0"})
                from .core.eventlog import event as log_event
                log_event("remote_access", "Fjernadgang slået fra")
                self._clear_public_base_url()
            await self._stop_loop()
            await self._refresh_lock.acquire()
            self._refresh_lock.release()
            if self._daemon_alive() and self.served:
                await self._cmd("serve", "reset", timeout=10)
            await self._stop_up()
            await self._stop_consent()
            await self._stop_daemon()
            self._reset_runtime("off")
        return self.status()

    async def logout(self) -> dict[str, Any]:
        async with self._lock:
            await self._stop_loop()
            if self._daemon_alive():
                if self.served:
                    await self._cmd("serve", "reset", timeout=10)
                await self._cmd("logout", timeout=20)
            await self._stop_up()
            await self._stop_consent()
            await self._stop_daemon()
            self.db.set_settings({K_ENABLED: "0"})
            self._clear_public_base_url()
            with contextlib.suppress(FileNotFoundError):
                shutil.rmtree(self.dir)
            self._reset_runtime("off")
            from .core.eventlog import event as log_event
            log_event("remote_access", "Fjernadgang: logget ud af Tailscale og glemt")
        return self.status()

    async def autostart(self) -> None:
        """Called at app start: bring remote access back up if it was on."""
        try:
            if self.enabled:
                if not self.available:
                    self.state = "missing"
                    log.warning("Fjernadgang er slået til, men Tailscale findes ikke til denne computer")
                    return
                self._ensure_loop()
        except Exception:  # never stop the app from starting
            log.exception("Fjernadgang: autostart fejlede")

    async def shutdown(self) -> None:
        """App is stopping: stop the processes but keep the setting."""
        with contextlib.suppress(Exception):
            await self.disable(remember=False)

    # --- supervision ---
    def _reset_runtime(self, state: str) -> None:
        self.state = state
        self.auth_url = ""
        self.dns_name = ""
        self.tailnet = ""
        self.https_ok = None
        self.https_url = ""
        self.served = False
        self.error = ""
        self._restarts = 0
        self._next_daemon_start = 0.0

    def _daemon_alive(self) -> bool:
        return self._daemon is not None and self._daemon.returncode is None

    def _ensure_loop(self) -> None:
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(self._run_loop(), name="remote-access")

    async def _stop_loop(self) -> None:
        t, self._loop_task = self._loop_task, None
        if t and not t.done() and t is not asyncio.current_task():
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    async def _run_loop(self) -> None:
        while True:
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep supervising
                self.state, self.error = "error", "Tailscale svarer ikke lige nu."
                log.warning("Fjernadgang: fejl i overvågning: %s", type(exc).__name__)
            if self.state == "missing" or not self.enabled:  # binaries gone or turned off: stop supervising
                return
            await asyncio.sleep(self.POLL_UP_S if self.state == "running" and self.served else self.POLL_S)

    async def _start_daemon(self) -> bool:
        now = time.monotonic()
        if now < self._next_daemon_start:
            return False
        if self._needs_install() and not await self._install():
            return False
        self.dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self.dir, 0o700)
        if self.socket.exists() and not self._daemon_alive():
            with contextlib.suppress(OSError):
                self.socket.unlink()
        try:
            self._daemon = await _exec(*self.daemon_argv(), stdout=asyncio.subprocess.DEVNULL,
                                       stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL)
        except OSError as exc:
            self.state, self.error = "error", "Tailscale kunne ikke startes."
            log.warning("Fjernadgang: tailscaled kunne ikke startes: %s", exc)
            return False
        self._restarts += 1
        # Back off if it keeps dying: 2, 4, 8 … max 300 s between attempts.
        self._next_daemon_start = now + min(300.0, 2.0 ** min(self._restarts, 9))
        if self._restarts > 1:
            log.warning("Fjernadgang: tailscaled startet igen (forsøg %d)", self._restarts)
        else:
            log.info("Fjernadgang: tailscaled startet")
        if self._restarts > 3:  # it keeps dying: say so instead of "starter" forever (still retried)
            self.state, self.error = "error", "Tailscale stopper med det samme, den startes. EV Ledger prøver selv igen."
        else:
            self.state = "starting"
        return True

    async def _stop_daemon(self) -> None:
        p, self._daemon = self._daemon, None
        await _terminate(p)

    async def _start_up(self) -> None:
        if self._up is not None and self._up.returncode is None:
            return
        self._up = await _exec(*self.cli_argv("up", f"--hostname={self.hostname}", "--reset"),
                               stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                               stdin=asyncio.subprocess.DEVNULL)
        self._up_reader = asyncio.create_task(self._read_up(self._up))

    async def _read_up(self, proc: Any) -> None:
        stream = getattr(proc, "stdout", None)
        if stream is None:
            return
        with contextlib.suppress(Exception):
            async for raw in stream:
                m = URL_RE.search(raw.decode("utf-8", "replace"))
                if m:
                    self.auth_url = m.group(0)
                    if self.state in ("starting", "needs_login", "error"):
                        self.state = "needs_login"
                    log.debug("Fjernadgang: login-link modtaget")

    async def _stop_up(self) -> None:
        p, self._up = self._up, None
        r, self._up_reader = self._up_reader, None
        await _terminate(p)
        if r and not r.done():
            r.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await r

    async def _start_consent(self) -> None:
        """HTTPS is off on the tailnet: ``tailscale serve`` then prints a one-click link that switches it on. Show
        that link on the page. The process waits for the click; a retry at most once a minute."""
        if self._consent is not None and self._consent.returncode is None:
            return
        now = time.monotonic()
        if now < self._next_consent:
            return
        self._next_consent = now + 60.0
        await self._stop_consent()
        self._consent = await _exec(*self.serve_argv(), stdout=asyncio.subprocess.PIPE,
                                    stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
        self._consent_reader = asyncio.create_task(self._read_consent(self._consent))

    async def _read_consent(self, proc: Any) -> None:
        stream = getattr(proc, "stdout", None)
        if stream is None:
            return
        with contextlib.suppress(Exception):
            async for raw in stream:
                m = URL_RE.search(raw.decode("utf-8", "replace"))
                if m and m.group(0).startswith("https://login.tailscale.com/"):
                    self.https_url = m.group(0)

    async def _stop_consent(self) -> None:
        p, self._consent = self._consent, None
        r, self._consent_reader = self._consent_reader, None
        await _terminate(p)
        if r and not r.done():
            r.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await r

    async def refresh(self) -> None:
        """One supervision step: keep the daemon alive and read its status."""
        async with self._refresh_lock:
            await self._refresh()

    async def _refresh(self) -> None:
        if not self.enabled:
            return
        if not self._daemon_alive():
            if self._daemon is not None:
                log.warning("Fjernadgang: tailscaled stoppede (kode %s)", self._daemon.returncode)
                self._daemon = None
                self.served = False
            await self._start_daemon()
            if not self._daemon_alive():
                return
        rc, out = await self._cmd("status", "--json", timeout=10)
        if rc != 0 and not out.strip().startswith("{"):
            if self.state != "needs_login" and self._restarts <= 3:
                self.state = "starting"
            return
        try:
            st = json.loads(out)
        except ValueError:
            self.state = "starting"
            return
        await self._apply_status(st)

    async def _apply_status(self, st: dict[str, Any]) -> None:
        backend = st.get("BackendState") or ""
        if st.get("AuthURL"):
            self.auth_url = st["AuthURL"]
        if backend == "Running":
            await self._stop_up()
            self._restarts = 0
            self.auth_url = ""
            self_ = st.get("Self") or {}
            self.dns_name = str(self_.get("DNSName") or "").rstrip(".")
            tn = st.get("CurrentTailnet") or {}
            self.tailnet = str(tn.get("Name") or tn.get("MagicDNSSuffix") or "")
            self.https_ok = bool(st.get("CertDomains"))
            if self.state != "running":
                from .core.eventlog import event as log_event
                log_event("remote_access", "Fjernadgang: logget på Tailscale", name=self.dns_name)
            self.state = "running"
            if not self.https_ok:
                await self._start_consent()
            elif self._consent is not None:
                await self._stop_consent()
                self.https_url = ""
            if self.https_ok and not self.served:
                rc, out = await self._cmd(*self.serve_argv()[2:], timeout=30)
                if rc == 0:
                    self.served = True
                    log.info("Fjernadgang: adressen er klar")
                else:
                    log.warning("Fjernadgang: tailscale serve fejlede: %s", URL_RE.sub("<link>", out.strip())[:200])
            self._sync_public_base_url()
        elif backend == "NeedsMachineAuth":
            self.state = "needs_approval"
        elif backend in ("NeedsLogin", "NoState", "Stopped", ""):
            self.served = False
            await self._start_up()
            self.state = "needs_login"
        else:  # Starting
            if self.state != "needs_login":
                self.state = "starting"


async def _terminate(proc: Any, wait_s: float = 5.0) -> None:
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.send_signal(signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), wait_s)
    except (asyncio.TimeoutError, Exception):
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 2.0)
