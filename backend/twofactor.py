"""Tofaktor-login (TOTP, RFC 6238) og reglen for, hvornår en forespørgsel kommer "udefra".

Tofaktor kræves KUN udefra (gennem brugerens Cloudflare-tunnel over https). Direkte adgang på
det lokale net spørger aldrig om en kode. Se `is_external_request` for den præcise regel.

Alt her er rene funktioner/klasser uden database, så de kan testes direkte
(`tests/test_two_factor.py`).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import secrets
import struct
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from urllib.parse import quote

# --- Udefra eller hjemmefra? -------------------------------------------------------------------

# Headere som kun Cloudflare (tunnelen) sætter. Er én af dem der, kom forespørgslen gennem tunnelen.
CLOUDFLARE_HEADERS = ("cf-connecting-ip", "cf-ray", "cf-visitor")

# Headere som `tailscale serve` sætter for brugere på tailnettet. Trafik gennem Tailscale er udefra.
TAILSCALE_HEADERS = ("tailscale-user-login", "tailscale-user-name")

# Headere med klientens "rigtige" IP, sat af en proxy foran os. De bruges kun til at gøre reglen
# strengere: en offentlig IP i en af dem gør forespørgslen ekstern, en privat IP gør aldrig noget lokalt.
FORWARDED_IP_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip", "true-client-ip")

# Lokale net: RFC1918, loopback, link-local og IPv6 unique-local. Alt andet regnes som udefra.
# 100.64.0.0/10 (CGNAT, som Tailscale bruger til tailnettet) er IKKE med: en klient derfra er udefra.
# (Bevidst en fast liste i stedet for ipaddress.is_private, som også tæller fx dokumentations- og
# reserverede net med, og hvis betydning har skiftet mellem Python-versioner.)
LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",  # IPv4 link-local
        "::1/128",
        "fc00::/7",  # IPv6 unique-local
        "fe80::/10",  # IPv6 link-local
    )
)


def is_local_ip(value: str | None) -> bool:
    """True når `value` er en IP på det lokale net. Alt der ikke kan læses som en IP er IKKE lokalt."""
    if not value:
        return False
    text = value.strip()
    if text.startswith("[") and "]" in text:  # "[::1]:443"
        text = text[1 : text.index("]")]
    elif text.count(":") == 1:  # "10.0.0.5:51234" (IPv4 med port)
        text = text.split(":", 1)[0]
    text = text.split("%", 1)[0]  # IPv6 zone-id, fx fe80::1%eth0
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:  # ::ffff:10.0.0.5
        ip = ip.ipv4_mapped
    return any(ip in net for net in LOCAL_NETWORKS)


def _header(headers: Mapping[str, str], name: str) -> str:
    # Starlette-headere er allerede case-insensitive; almindelige dicts (tests) gøres det her.
    val = headers.get(name)
    if val is None:
        for k, v in headers.items():
            if k.lower() == name:
                return v or ""
        return ""
    return val or ""


def is_external_request(headers: Mapping[str, str], client_host: str | None) -> bool:
    """Kommer forespørgslen udefra (og skal derfor have tofaktor)?

    Udefra, hvis BLOT ÉN af disse gælder:
      1. Der er en Cloudflare-header: `CF-Connecting-IP`, `CF-Ray` eller `Cf-Visitor`, eller en
         Tailscale-header (`Tailscale-User-Login`/`-Name`, sat af `tailscale serve`).
      2. `X-Forwarded-Proto` (eller `Forwarded: proto=`) siger `https` - en proxy foran os tog imod https.
      3. Den rigtige klient-IP er ikke lokal. Det tjekkes både for TCP-modparten (`client_host`) og for
         hver IP i `CF-Connecting-IP`, `X-Forwarded-For`, `X-Real-IP` og `True-Client-IP`.

    cloudflared kører på det lokale net, så TCP-modparten er lokal for tunnel-trafik; det er headerne,
    der afgør det. En forfalsket header kan kun gøre reglen STRENGERE (kræve en kode), aldrig slække den:
    ingen header kan få en offentlig TCP-modpart til at tælle som lokal.

    `client_host` er None for en Unix-socket (en lokal proces) og tæller så som lokal. Står der noget,
    som ikke er en IP (fx "testclient"), tæller det som udefra.
    """
    for name in CLOUDFLARE_HEADERS + TAILSCALE_HEADERS:
        if _header(headers, name).strip():
            return True

    proto = _header(headers, "x-forwarded-proto")
    if any(p.strip().lower() == "https" for p in proto.split(",")):
        return True
    forwarded = _header(headers, "forwarded").lower()
    if forwarded:
        for part in forwarded.replace(",", ";").split(";"):
            key, _, val = part.strip().partition("=")
            if key == "proto" and val.strip().strip('"') == "https":
                return True

    if client_host is not None and not is_local_ip(client_host):
        return True

    for name in FORWARDED_IP_HEADERS:
        raw = _header(headers, name)
        for item in raw.split(","):
            item = item.strip()
            if item and not is_local_ip(item):
                return True
    return False


# --- TOTP (RFC 6238 oven på HOTP, RFC 4226) -------------------------------------------------------

TOTP_STEP_S = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1  # accepter koden fra ét tidstrin før og efter (urforskel mellem telefon og server)


def new_totp_secret() -> str:
    """Ny hemmelighed: 160 tilfældige bit som base32 uden '='-udfyldning (32 tegn)."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _secret_bytes(secret_b32: str) -> bytes:
    s = secret_b32.strip().replace(" ", "").upper()
    s += "=" * (-len(s) % 8)
    return base64.b32decode(s)


def hotp(secret_b32: str, counter: int, digits: int = TOTP_DIGITS) -> str:
    digest = hmac.new(_secret_bytes(secret_b32), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)


def totp_counter(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // TOTP_STEP_S)


def totp_now(secret_b32: str, now: float | None = None) -> str:
    return hotp(secret_b32, totp_counter(now))


def normalize_code(code: str | None) -> str:
    return "".join(ch for ch in str(code or "") if ch.isalnum()).upper()


def verify_totp(
    secret_b32: str, code: str | None, now: float | None = None, last_counter: int | None = None,
    window: int = TOTP_WINDOW,
) -> int | None:
    """Tjek en 6-cifret kode. Giver tidstrinnet (counter) der passede, ellers None.

    Gentagelsesbeskyttelse: et tidstrin, der er <= `last_counter` (det sidst brugte), afvises, så den
    samme kode ikke kan bruges to gange, mens den stadig er gyldig. Kalderen gemmer det returnerede trin.
    """
    c = normalize_code(code)
    if len(c) != TOTP_DIGITS or not c.isdigit() or not secret_b32:
        return None
    current = totp_counter(now)
    for counter in range(current - window, current + window + 1):
        if last_counter is not None and counter <= last_counter:
            continue
        if hmac.compare_digest(hotp(secret_b32, counter), c):
            return counter
    return None


def otpauth_uri(secret_b32: str, account: str, issuer: str = "EV Ledger Smart Charge") -> str:
    label = quote(f"{issuer}:{account}", safe="")
    return (f"otpauth://totp/{label}?secret={secret_b32}&issuer={quote(issuer, safe='')}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP_S}")


# --- Reservekoder --------------------------------------------------------------------------------

RECOVERY_CODE_COUNT = 10
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # uden 0/O og 1/I, som er lette at forveksle


def new_recovery_codes(n: int = RECOVERY_CODE_COUNT) -> list[str]:
    """n engangskoder som 'XXXX-XXXX' (40 bit hver). Vises én gang; kun en hash gemmes."""
    out = []
    for _ in range(n):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(8))
        out.append(f"{raw[:4]}-{raw[4:]}")
    return out


def hash_recovery_code(code: str) -> str:
    return hashlib.sha256(("evl-recovery:" + normalize_code(code)).encode("utf-8")).hexdigest()


def looks_like_recovery_code(code: str | None) -> bool:
    return len(normalize_code(code)) == 8  # TOTP-koder er 6 cifre; reservekoder 8 tegn


# --- Begrænsning af kodeforsøg --------------------------------------------------------------------


class AttemptLimiter:
    """Højst `max_failures` forkerte koder pr. nøgle (bruger eller IP) inden for `window_s`, med en
    stigende pause mellem forsøgene (1, 2, 4, 8 s ...). Ligger i hukommelsen (én server-proces)."""

    def __init__(self, max_failures: int = 5, window_s: float = 600, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_failures = max_failures
        self.window_s = window_s
        self.clock = clock
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        lst = [t for t in self._fails.get(key, []) if now - t < self.window_s]
        if lst:
            self._fails[key] = lst
        else:
            self._fails.pop(key, None)
        return lst

    def wait_seconds(self, keys: Iterable[str]) -> float:
        """0 = et forsøg er tilladt nu; ellers hvor mange sekunder der skal ventes."""
        now = self.clock()
        wait = 0.0
        with self._lock:
            for key in keys:
                lst = self._recent(key, now)
                if not lst:
                    continue
                if len(lst) >= self.max_failures:
                    wait = max(wait, lst[0] + self.window_s - now)  # til det ældste forsøg udløber
                else:
                    delay = float(2 ** (len(lst) - 1))
                    wait = max(wait, lst[-1] + delay - now)
        return max(0.0, wait)

    def record_failure(self, keys: Iterable[str]) -> None:
        now = self.clock()
        with self._lock:
            for key in keys:
                self._fails.setdefault(key, []).append(now)

    def reset(self, keys: Iterable[str]) -> None:
        with self._lock:
            for key in keys:
                self._fails.pop(key, None)
