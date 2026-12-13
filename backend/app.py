"""FastAPI application for EV Ledger – Smart Charge: REST API, WebSocket, Auth, OCPP, and Web-UI."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .afir_map import afir_map
import logging

from .agent_api import RingLogHandler, register_agent_routes
from .auth import (
    MFA_MESSAGES,
    SESSION_COOKIE,
    AuthManager,
    agent_request_allowed,
    LoginThrottle,
    make_auth_deps,
    request_client_host,
    request_is_external,
)
from . import twofactor
from .catalog.car_images import resolve_default_car_image
from .catalog import (
    catalog_summary,
    search_chargers,
    search_ev_models,
    search_meters,
    search_vehicle_apis,
)
from .commute import calculate_commute_route, search_places
from .db import VEHICLE_CATALOG, Database
from .drivers.chargers import GoeChargerDriver, SimulatorChargerDriver, discover_chargers
from .drivers.ocpp_server import OcppCentralSystem
from .drivers.prices import discover_stromligning
from .drivers.solar_meters import (
    EnphaseLocalDriver,
    FroniusHttpDriver,
    GrowattCloudDriver,
    HaBridgeSolarDriver,
    HomeWizardP1Driver,
    ModbusHuaweiDriver,
    ModbusSunSpecDriver,
    Shelly3EMDriver,
    SimulatorSolarDriver,
    SolarEdgeCloudDriver,
    SolaXCloudDriver,
)
from .drivers.vehicles import TeslaFleetDriver, TeslaOwnerReadOnlyDriver
from .engine import ChargingEngine
from .push import ACTIONS as PUSH_ACTIONS, CHANNELS as PUSH_CHANNELS, PushAction, PushService
from .push import register_action as register_push_action
from .remote_access import RemoteAccess, request_via_tailscale
from .core import checks as setup_checks
from .core.eventlog import event as log_event, format_text as format_events, read_events, setup_logging

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
UPLOADS_DIR = Path(os.environ.get("EVLEDGER_DB_PATH", "/data/evledger.db")).parent / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

setup_logging()  # stdout + rotating files in /data/logs (survive restarts)
db = Database()
if os.environ.get("EVLEDGER_SEED_DEMO", "0").lower() in ("1", "true", "yes"):
    db.seed_demo_if_empty()
auth = AuthManager(db)
current_user, require_admin = make_auth_deps(auth)

# Roles: admin = setup + daily use; family = daily use (charge mode, targets, plans, car commands, own push);
# guest = read only. Enforced here on the server, not only by hiding buttons in the UI.
WRITER_ROLES = ("admin", "family")


def require_writer(user: dict = Depends(current_user)) -> dict:
    if user.get("role") not in WRITER_ROLES:
        raise HTTPException(status_code=403, detail="Kun husstandens brugere kan ændre noget her")
    return user


# The only vehicle fields a family user may change (daily use). Everything else (driver/API setup, name, battery,
# owner, image, ...) is setup and needs an admin.
FAMILY_VEHICLE_FIELDS = frozenset({
    "charge_mode", "default_charge_mode", "target_soc", "min_soc", "ready_by", "price_cap", "nmc_top_up", "top_up_soc",
    "top_up_window_h", "week_plan_enabled", "week_plan", "smart_days", "one_time_deadline", "one_time_target_soc",
    "session_target_soc", "bonus_soc", "commute_config", "plan_strategy", "cheap_price_limit",
    "notify_morning_receipt", "notify_evening_warning", "notify_cheap_fill",
})
ocpp_port = int(os.environ.get("EVLEDGER_OCPP_PORT", db.get_settings().get("ocpp_port", "8887")))
ocpp_server = OcppCentralSystem(port=ocpp_port)
engine = ChargingEngine(db, ocpp_server)
push_service = PushService(db)  # VAPID keys are made here on first start (data dir, encrypted)
engine.push = push_service
remote_access = RemoteAccess(db)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log_event("startup", "EV Ledger – Smart Charge starter", version="0.28.1")
    await ocpp_server.start()
    await engine.start()
    await remote_access.autostart()  # opt-in Tailscale; never blocks or touches charging
    try:
        yield
    finally:
        await remote_access.shutdown()
        await engine.stop()
        await ocpp_server.stop()


app = FastAPI(title="EV Ledger – Smart Charge", version="0.28.1", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)  # served below, behind login

_agent_log = RingLogHandler()
logging.getLogger().addHandler(_agent_log)


@app.middleware("http")
async def mark_tailscale_requests(request: Request, call_next):
    """Requests through our local `tailscale serve` proxy are marked (login rules are unchanged)."""
    request.state.via_tailscale = request_via_tailscale(request)
    return await call_next(request)


@app.middleware("http")
async def agent_key_guard(request: Request, call_next):
    """En 'agent'-nøgle er skrivebeskyttet og må kun læse agent-endpoints (se agent_api.py)."""
    if request.headers.get("authorization", "").lower().startswith("bearer "):
        user = auth.resolve_request_user(request)
        if user and user.get("role") == "agent" and not agent_request_allowed(request.method, request.url.path):
            return JSONResponse(status_code=403, content={"detail": "Agent-nøglen er skrivebeskyttet"})
    return await call_next(request)


# --- Models ---
class SetupRequest(BaseModel):
    username: str
    password: str
    display_name: str = ""


class LoginRequest(BaseModel):
    username: str
    password: str


class CreateUserRequest(BaseModel):
    username: str
    password: str
    role: str = "family"
    display_name: str = ""
    rfid_tag: str | None = None


class ApiKeyRequest(BaseModel):
    name: str
    role: str = "admin"


# --- Health (public) ---
@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": app.version,
        "setup_required": not auth.has_users(),
        "ocpp_port": ocpp_port,
        "ocpp_connected": len(ocpp_server.points),
        "ha_connected": bool(engine.live_state.get("ha", {}).get("connected")),
        "price_source": engine.prices.last_source,
        "catalog": catalog_summary(),
    }


@app.post("/api/ha/test")
async def test_ha_connection(_: dict = Depends(require_admin)) -> dict[str, Any]:
    res = await engine.check_ha_connection(force=True)
    await engine.tick()
    return res


# --- Auth ---
@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    user = auth.resolve_request_user(request)
    out: dict[str, Any] = {"setup_required": not auth.has_users(), "user": user}
    if user and user.get("auth") == "session" and request_is_external(request):
        block = auth.external_block(user["id"], bool(user.get("mfa")))
        if block:  # sessionen må ikke bruges udefra endnu: frontenden beder om koden (step-up)
            out["user"] = None
            out["mfa"] = {"code": block, "message": MFA_MESSAGES[block], "username": user["username"]}
    return out


_setup_lock = threading.Lock()


@app.post("/api/auth/setup")
def auth_setup(body: SetupRequest, request: Request, response: Response) -> dict[str, Any]:
    with _setup_lock:  # check + create as one step: only the first setup may succeed
        if auth.has_users():
            raise HTTPException(status_code=400, detail="Administrator er allerede oprettet")
        try:
            auth.create_user(body.username, body.password, role="admin", display_name=body.display_name or body.username)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err)) from err
    res = auth.authenticate(body.username, body.password)
    assert res is not None
    user, token = res
    _set_session_cookie(response, token, request)
    return {"user": user}


@app.post("/api/auth/login")
def auth_login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    """Adgangskoden først. Udefra (se twofactor.is_external_request) kræves derefter en tofaktor-kode,
    hvis brugeren har tofaktor: svaret er så {"mfa_required": true, "ticket": ...} uden session, og
    koden sendes til /api/auth/login/code. Hjemmefra spørges der aldrig om en kode."""
    keys = _login_keys(request, body.username)
    wait = login_throttle.wait_seconds(keys)
    if wait > 0:
        raise HTTPException(status_code=429, detail=_login_wait_text(wait), headers={"Retry-After": str(int(wait) + 1)})
    user = auth.check_password(body.username, body.password)
    if not user:
        login_throttle.record_failure(keys)
        raise HTTPException(status_code=401, detail="Forkert brugernavn eller adgangskode")
    login_throttle.reset(keys)
    if request_is_external(request):
        if auth.has_2fa(user["id"]):
            return {"mfa_required": True, "ticket": _new_login_ticket(user["id"])}
        if auth.require_2fa_external():
            log_event("auth", "Login udefra afvist: tofaktor kræves, men brugeren har det ikke",
                      level=logging.WARNING, user=user["username"], ip=_client_ip(request))
            raise HTTPException(status_code=403, detail={"code": "mfa_setup_required",
                                                         "message": MFA_MESSAGES["mfa_setup_required"]})
    user, token = auth.create_session(user, mfa=False)
    _set_session_cookie(response, token, request)
    return {"user": user}


# --- Tofaktor (TOTP) ---
# Ventende logins (adgangskoden er godkendt, koden mangler): ticket-hash -> (bruger-id, udløb).
LOGIN_TICKET_TTL_S = 300
_login_tickets: dict[str, tuple[str, float]] = {}
_login_tickets_lock = threading.Lock()
# Højst 5 forkerte koder pr. 10 min pr. bruger og pr. IP, med stigende pause mellem forsøgene.
mfa_limiter = twofactor.AttemptLimiter(max_failures=5, window_s=600)


class CodeRequest(BaseModel):
    code: str


class LoginCodeRequest(BaseModel):
    ticket: str
    code: str


class Disable2faRequest(BaseModel):
    password: str
    code: str


class MfaPolicyRequest(BaseModel):
    require_2fa_external: bool


def _request_is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _set_session_cookie(response: Response, token: str, request: Request) -> None:
    # Secure only over HTTPS (direct or forwarded as HTTPS), so plain LAN HTTP keeps working.
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", max_age=14 * 86400,
                        secure=_request_is_https(request))


# Password login throttle: per username and per client address (the address comes from forwarded headers and can be
# faked, so the username counter is the one that really protects). Waits are capped, so the owner is never locked out
# for long.
login_throttle = LoginThrottle()


def _login_keys(request: Request, username: str) -> list[str]:
    return ["u:" + (username or "").strip().lower()[:64], "ip:" + _client_ip(request)]


def _login_wait_text(wait: float) -> str:
    mins = int(wait // 60) + (1 if wait % 60 else 0)
    if wait < 60:
        return f"For mange forkerte forsøg. Vent {int(wait) + 1} sekunder, og prøv igen."
    return f"For mange forkerte forsøg. Vent {mins} minutter, og prøv igen."


def _client_ip(request: Request) -> str:
    """Bedste bud på klientens IP - kun til log og forsøgsbegrænsning, aldrig til adgang."""
    for name in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip"):
        val = request.headers.get(name, "").split(",")[0].strip()
        if val:
            return val[:64]
    return request_client_host(request) or "ukendt"


def _new_login_ticket(user_id: str) -> str:
    raw = secrets.token_urlsafe(24)
    now = time.time()
    with _login_tickets_lock:
        for k in [k for k, (_, exp) in _login_tickets.items() if exp < now]:
            _login_tickets.pop(k, None)
        _login_tickets[hashlib.sha256(raw.encode()).hexdigest()] = (user_id, now + LOGIN_TICKET_TTL_S)
    return raw


def _ticket_user(raw: str, consume: bool = False) -> str | None:
    key = hashlib.sha256((raw or "").encode()).hexdigest()
    with _login_tickets_lock:
        item = _login_tickets.get(key)
        if not item or item[1] < time.time():
            _login_tickets.pop(key, None)
            return None
        if consume:
            _login_tickets.pop(key, None)
        return item[0]


def _check_code(request: Request, user_id: str, code: str) -> str:
    """Tjek en tofaktor-kode med forsøgsbegrænsning. Giver 'totp'/'recovery' eller rejser 401/429."""
    keys = (f"user:{user_id}", f"ip:{_client_ip(request)}")
    wait = mfa_limiter.wait_seconds(keys)
    if wait > 0:
        mins = max(1, round(wait / 60)) if wait >= 60 else 0
        msg = (f"For mange forkerte koder. Prøv igen om {mins} min." if mins
               else f"Vent {int(wait) + 1} sekunder, og prøv igen.")
        raise HTTPException(status_code=429, detail={"code": "mfa_rate_limited", "message": msg,
                                                     "retry_after": int(wait) + 1})
    kind = auth.verify_2fa_code(user_id, code)
    if not kind:
        mfa_limiter.record_failure(keys)
        u = auth.get_user(user_id) or {}
        log_event("auth", "Forkert tofaktor-kode", level=logging.WARNING,
                  user=u.get("username", "?"), ip=_client_ip(request))
        raise HTTPException(status_code=401, detail={"code": "mfa_invalid",
                                                     "message": "Koden passer ikke. Prøv igen med en ny kode."})
    mfa_limiter.reset((f"user:{user_id}",))
    if kind == "recovery":
        log_event("auth", "Reservekode brugt", user=(auth.get_user(user_id) or {}).get("username", "?"),
                  ip=_client_ip(request))
    return kind


def session_user(request: Request) -> dict[str, Any]:
    """Login-session uden tofaktor-tjekket udefra - kun til de endpoints, der selv laver tjekket
    (step-up). API-nøgler kan ikke bruges her."""
    user = auth.resolve_session_token(request.cookies.get(SESSION_COOKIE))
    if not user:
        raise HTTPException(status_code=401, detail="Login påkrævet")
    return user


def _personal_user(user: dict[str, Any]) -> dict[str, Any]:
    if user.get("auth") != "session":
        raise HTTPException(status_code=400, detail="Tofaktor gælder kun brugere, der logger ind - ikke API-nøgler")
    return user


@app.post("/api/auth/login/code")
def auth_login_code(body: LoginCodeRequest, request: Request, response: Response) -> dict[str, Any]:
    """Andet trin af login udefra: koden fra godkender-appen (eller en reservekode)."""
    user_id = _ticket_user(body.ticket)
    if not user_id:
        raise HTTPException(status_code=401, detail={"code": "mfa_ticket_expired",
                                                     "message": "Det tog for lang tid. Log ind igen."})
    _check_code(request, user_id, body.code)
    _ticket_user(body.ticket, consume=True)
    user = auth.get_user(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Login påkrævet")
    user, token = auth.create_session(user, mfa=True)
    _set_session_cookie(response, token, request)
    return {"user": user}


@app.post("/api/auth/step-up")
def auth_step_up(body: CodeRequest, request: Request, user: dict = Depends(session_user)) -> dict[str, Any]:
    """En session lavet hjemmefra (uden kode) bruges udefra: bekræft med en kode, så må den bruges udefra."""
    if not auth.has_2fa(user["id"]):
        raise HTTPException(status_code=400, detail={"code": "mfa_setup_required",
                                                     "message": MFA_MESSAGES["mfa_setup_required"]})
    _check_code(request, user["id"], body.code)
    auth.mark_session_mfa(request.cookies.get(SESSION_COOKIE))
    user["mfa"] = True
    return {"user": user}


@app.get("/api/auth/2fa")
def mfa_status(request: Request, user: dict = Depends(current_user)) -> dict[str, Any]:
    _personal_user(user)
    out = auth.mfa_status(user["id"])
    out["external"] = request_is_external(request)
    out["require_2fa_external"] = auth.require_2fa_external()
    if user.get("role") == "admin":
        out["users"] = auth.users_2fa_overview()
        # Anbefal at kræve tofaktor udefra, så snart administratoren selv har det.
        out["recommend_require"] = out["enabled"] and not out["require_2fa_external"]
    return out


@app.post("/api/auth/2fa/setup")
def mfa_setup(user: dict = Depends(current_user)) -> dict[str, Any]:
    _personal_user(user)
    if auth.has_2fa(user["id"]):
        raise HTTPException(status_code=400, detail="Tofaktor er allerede slået til. Slå det fra først.")
    secret = auth.start_2fa_setup(user["id"])
    return {"secret": secret, "otpauth_uri": twofactor.otpauth_uri(secret, user["username"])}


@app.post("/api/auth/2fa/enable")
def mfa_enable(body: CodeRequest, request: Request, user: dict = Depends(current_user)) -> dict[str, Any]:
    _personal_user(user)
    keys = (f"user:{user['id']}", f"ip:{_client_ip(request)}")
    wait = mfa_limiter.wait_seconds(keys)
    if wait > 0:
        raise HTTPException(status_code=429, detail={"code": "mfa_rate_limited", "retry_after": int(wait) + 1,
                                                     "message": "For mange forkerte koder. Vent lidt, og prøv igen."})
    codes = auth.confirm_2fa_setup(user["id"], body.code)
    if codes is None:
        mfa_limiter.record_failure(keys)
        raise HTTPException(status_code=400, detail={"code": "mfa_invalid",
                                                     "message": "Koden passer ikke. Tjek at uret på telefonen er rigtigt, og prøv med en ny kode."})
    auth.mark_session_mfa(request.cookies.get(SESSION_COOKIE))  # brugeren har lige vist koden
    log_event("auth", "Tofaktor slået til", user=user["username"])
    return {"enabled": True, "recovery_codes": codes}


@app.post("/api/auth/2fa/recovery-codes")
def mfa_new_recovery_codes(body: CodeRequest, request: Request, user: dict = Depends(current_user)) -> dict[str, Any]:
    _personal_user(user)
    _check_code(request, user["id"], body.code)
    return {"recovery_codes": auth.regenerate_recovery_codes(user["id"])}


@app.post("/api/auth/2fa/disable")
def mfa_disable(body: Disable2faRequest, request: Request, user: dict = Depends(current_user)) -> dict[str, Any]:
    _personal_user(user)
    if not auth.has_2fa(user["id"]):
        return {"enabled": False}
    keys = (f"user:{user['id']}", f"ip:{_client_ip(request)}")
    wait = mfa_limiter.wait_seconds(keys)
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "retry_after": wait, "message": f"For mange forsøg – vent {wait} sek."},
        )
    if not auth.check_password(user["username"], body.password):
        mfa_limiter.record_failure(keys)
        raise HTTPException(status_code=401, detail={"code": "bad_password", "message": "Forkert adgangskode"})
    _check_code(request, user["id"], body.code)
    auth.disable_2fa(user["id"])
    log_event("auth", "Tofaktor slået fra", user=user["username"])
    return {"enabled": False}


@app.delete("/api/users/{user_id}/2fa")
def mfa_admin_reset(user_id: str, request: Request, admin: dict = Depends(require_admin)) -> dict[str, Any]:
    """Administrator nulstiller en brugers tofaktor (mistet telefon og reservekoder). Kun hjemmefra."""
    if request_is_external(request):
        raise HTTPException(status_code=403, detail="Tofaktor kan kun nulstilles hjemmefra (på det lokale net).")
    target = auth.get_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Brugeren findes ikke")
    auth.disable_2fa(user_id)
    log_event("auth", "Tofaktor nulstillet af administrator", user=target["username"], admin=admin["username"])
    return {"enabled": False}


@app.put("/api/auth/2fa/policy")
def mfa_policy(body: MfaPolicyRequest, user: dict = Depends(require_admin)) -> dict[str, Any]:
    """Indstillingen require_2fa_external. Kan først slås til, når administratoren selv har tofaktor."""
    if body.require_2fa_external and not auth.has_2fa(user["id"]):
        raise HTTPException(status_code=400, detail="Slå først tofaktor til for dig selv.")
    db.set_settings({"require_2fa_external": "1" if body.require_2fa_external else "0"})
    log_event("auth", "Tofaktor udefra " + ("krævet" if body.require_2fa_external else "ikke krævet"),
              admin=user["username"])
    return {"require_2fa_external": auth.require_2fa_external()}


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response) -> dict[str, bool]:
    auth.logout(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/users")
def list_users(_: dict = Depends(require_admin)) -> list[dict[str, Any]]:
    return auth.list_users()


@app.post("/api/users")
def create_user(body: CreateUserRequest, _: dict = Depends(require_admin)) -> dict[str, Any]:
    try:
        return auth.create_user(body.username, body.password, body.role, body.display_name, body.rfid_tag)
    except Exception as err:
        raise HTTPException(status_code=400, detail=str(err)) from err


@app.delete("/api/users/{user_id}")
def delete_user(user_id: str, user: dict = Depends(require_admin)) -> dict[str, bool]:
    if user["id"] == user_id:
        raise HTTPException(status_code=400, detail="Du kan ikke slette dig selv")
    return {"deleted": db.delete_row("users", user_id)}


# --- API Keys (for Home Assistant integration) ---
register_agent_routes(app, engine, db, app.version, current_user, _agent_log)


# --- Decision / command log (rotating files in /data/logs, survives restarts) ---
@app.get("/api/events")
def list_events(
    limit: int = 500, kind: str = "", since: str = "", q: str = "", format: str = "json",
    _: dict = Depends(current_user),
):
    """Every command, decision, plan change, state change and fault with timestamp and inputs.
    kind: comma list (command,decision,plan,charger_state,vehicle_state,watchdog,fault,notify,session,startup);
    since: ISO time (UTC); q: free text filter; format=text gives one line per event."""
    rows = read_events(limit=limit, kind=kind or None, since=since or None, contains=q or None)
    if format == "text":
        return PlainTextResponse(format_events(rows))
    return rows


@app.get("/api/agent/events")
def agent_events(limit: int = 500, kind: str = "", since: str = "", q: str = "", user: dict = Depends(current_user)):
    if user.get("role") not in ("admin", "agent"):
        raise HTTPException(status_code=403, detail="Kræver administrator eller agent-nøgle")
    return read_events(limit=limit, kind=kind or None, since=since or None, contains=q or None)


@app.get("/api/api-keys")
def list_api_keys(_: dict = Depends(require_admin)) -> list[dict[str, Any]]:
    return auth.list_api_keys()


@app.post("/api/api-keys")
def create_api_key(body: ApiKeyRequest, _: dict = Depends(require_admin)) -> dict[str, Any]:
    try:
        return auth.create_api_key(body.name, body.role)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/api-keys/{key_id}")
def delete_api_key(key_id: str, _: dict = Depends(require_admin)) -> dict[str, bool]:
    return {"deleted": auth.delete_api_key(key_id)}


# --- Live state & prices ---
@app.get("/api/state")
def get_state(_: dict = Depends(current_user)) -> dict[str, Any]:
    return engine.live_state


@app.get("/api/catalog")
def get_catalog(_: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return VEHICLE_CATALOG


# --- Expanded EVCC-derived Device & EV Catalogs ---
@app.get("/api/catalog/summary")
def api_catalog_summary(_: dict = Depends(current_user)) -> dict[str, Any]:
    return catalog_summary()


@app.get("/api/catalog/ev-models")
def api_catalog_ev_models(q: str = "", brand: str = "", chemistry: str = "", _: dict = Depends(current_user)) -> list[dict[str, Any]]:
    rows = search_ev_models(q=q, brand=brand, chemistry=chemistry)
    return [
        {**m, "image_url": resolve_default_car_image(m.get("key", ""), f"{m.get('brand', '')} {m.get('model', '')}", m.get("body_style", "sedan"))}
        for m in rows
    ]


@app.get("/api/catalog/chargers")
def api_catalog_chargers(q: str = "", native_only: bool = False, _: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return search_chargers(q=q, native_only=native_only)


@app.get("/api/catalog/meters")
def api_catalog_meters(q: str = "", usage: str = "", native_only: bool = False, _: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return search_meters(q=q, usage=usage, native_only=native_only)


@app.get("/api/catalog/vehicle-apis")
def api_catalog_vehicle_apis(q: str = "", native_only: bool = False, _: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return search_vehicle_apis(q=q, native_only=native_only)


# --- Public API Login / OAuth2 & Auto-Discovery ---
@app.post("/api/discover/chargers")
async def api_discover_chargers(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    driver = str(payload.get("driver") or "").lower()
    if driver not in ("zaptec", "easee"):
        raise HTTPException(status_code=400, detail="Auto-discovery understøtter pt. zaptec og easee")
    try:
        found = await discover_chargers(driver, payload)
        return {"ok": True, "chargers": found}
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Login fejlede: {err}")


@app.post("/api/discover/tesla")
async def api_discover_tesla(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    try:
        mode = str(payload.get("driver") or payload.get("mode") or "tesla_owner").lower()
        drv = TeslaOwnerReadOnlyDriver(payload) if mode == "tesla_owner" else TeslaFleetDriver(payload)
        found = await drv.discover_vehicles()
        return {"ok": True, "vehicles": found}
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Tesla API fejlede: {err}")


@app.post("/api/oauth/tesla/url")
def api_tesla_oauth_url(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, str]:
    client_id = str(payload.get("clientId") or "").strip()
    redirect_uri = str(payload.get("redirectUri") or "").strip()
    if not client_id or not redirect_uri:
        raise HTTPException(status_code=400, detail="clientId og redirectUri skal udfyldes")
    return {"url": TeslaFleetDriver.build_oauth_url(client_id, redirect_uri)}


@app.post("/api/oauth/tesla/exchange")
async def api_tesla_oauth_exchange(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    try:
        tokens = await TeslaFleetDriver.exchange_code(
            client_id=str(payload.get("clientId") or ""),
            client_secret=str(payload.get("clientSecret") or ""),
            code=str(payload.get("code") or ""),
            redirect_uri=str(payload.get("redirectUri") or ""),
            region=str(payload.get("region") or "EU"),
        )
        return {"ok": True, **tokens}
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Token-udveksling fejlede: {err}")


@app.get("/api/commute/suggest")
async def api_commute_suggest(q: str = "", _: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return await search_places(q, limit=6)


@app.post("/api/commute/route")
async def api_commute_route(payload: dict[str, Any], _: dict = Depends(current_user)) -> dict[str, Any]:
    s = db.get_settings()
    try:
        fb_lat = float(s["stromligning_lat"]) if s.get("stromligning_lat") else None
        fb_lon = float(s["stromligning_lon"]) if s.get("stromligning_lon") else None
        res = await calculate_commute_route(
            home_address=str(payload.get("home_address") or ""),
            dest_address=str(payload.get("dest_address") or ""),
            fallback_home_lat=fb_lat,
            fallback_home_lon=fb_lon,
        )
        return {"ok": True, **res}
    except Exception as err:
        raise HTTPException(status_code=400, detail=str(err))


# --- Strømligning (all Danish grid operators & electricity providers) ---
@app.post("/api/prices/stromligning/discover")
async def api_stromligning_discover(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    try:
        res = await discover_stromligning(
            postal_code=str(payload.get("postal_code") or "").strip(),
            lat=payload.get("lat"),
            lon=payload.get("lon"),
            api_key=str(payload.get("api_key") or "").strip(),
        )
        return {"ok": True, **res}
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Strømligning opslag fejlede: {err}")


# --- 1-click Live Device Connection Tester ---
@app.post("/api/test/device")
async def api_test_device(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    driver = str(payload.get("driver") or "").lower()
    cfg = payload.get("config") or payload
    try:
        if driver == "shelly_3em":
            tel = await Shelly3EMDriver(
                str(cfg.get("host") or ""),
                str(cfg.get("username") or "admin"),
                str(cfg.get("password") or ""),
            ).poll()
            if not tel.online:
                raise ValueError("Shelly svarede ikke på angivne IP")
            return {"ok": True, "summary": f"Forbundet! Elnet: {tel.grid_w} W · Faser: {tel.phase_a} A"}
        if driver == "homewizard_p1":
            tel = await HomeWizardP1Driver(str(cfg.get("host") or "")).poll()
            if not tel.online:
                raise ValueError("HomeWizard P1 svarede ikke på angivne IP")
            return {"ok": True, "summary": f"Forbundet! Elnet: {tel.grid_w} W · Faser: {tel.phase_a}"}
        if driver == "fronius_http":
            tel = await FroniusHttpDriver(str(cfg.get("host") or "")).poll()
            if not tel.online:
                raise ValueError("Fronius svarede ikke på angivne IP")
            return {"ok": True, "summary": f"Forbundet! Sol: {tel.pv_w} W · Net: {tel.grid_w} W · Batteri SoC: {tel.battery_soc}%"}
        if driver == "modbus_huawei":
            tel = await ModbusHuaweiDriver(cfg).poll()
            if not tel.online:
                raise ValueError("Huawei Modbus TCP svarede ikke")
            return {"ok": True, "summary": f"Forbundet! Sol: {tel.pv_w} W · Net: {tel.grid_w} W · Batteri: {tel.battery_soc}%"}
        if driver == "modbus_sunspec":
            tel = await ModbusSunSpecDriver(cfg).poll()
            if not tel.online:
                raise ValueError("SunSpec Modbus TCP svarede ikke")
            return {"ok": True, "summary": f"Forbundet! Sol: {tel.pv_w} W · Net: {tel.grid_w} W"}
        if driver == "solax_cloud":
            tel = await SolaXCloudDriver(cfg).poll()
            if not tel.online:
                raise ValueError("SolaX Cloud afviste Token ID / Dongle SN")
            return {"ok": True, "summary": f"Forbundet til SolaX Cloud! Sol: {tel.pv_w} W · Net: {tel.grid_w} W · Batteri: {tel.battery_soc}%"}
        if driver == "solaredge_cloud":
            tel = await SolarEdgeCloudDriver(cfg).poll()
            if not tel.online:
                raise ValueError("SolarEdge Cloud afviste Site ID / API-nøgle")
            return {"ok": True, "summary": f"Forbundet til SolarEdge! Sol: {tel.pv_w} W · Net: {tel.grid_w} W · Batteri: {tel.battery_soc}%"}
        if driver == "enphase_local":
            tel = await EnphaseLocalDriver(cfg).poll()
            if not tel.online:
                raise ValueError("Enphase IQ Gateway svarede ikke")
            return {"ok": True, "summary": f"Forbundet til Enphase! Sol: {tel.pv_w} W · Net: {tel.grid_w} W"}
        if driver == "growatt_cloud":
            tel = await GrowattCloudDriver(cfg).poll()
            if not tel.online:
                raise ValueError("Growatt Cloud afviste API Token / Serie-nr")
            return {"ok": True, "summary": f"Forbundet til Growatt Cloud! Sol: {tel.pv_w} W · Net: {tel.grid_w} W · Batteri: {tel.battery_soc}%"}
        if driver == "ha_bridge":
            s = db.get_settings()
            tel = await HaBridgeSolarDriver(str(s.get("ha_url") or ""), str(s.get("ha_token") or ""), cfg).poll()
            if not tel.online:
                raise ValueError("Ingen gyldig aflæsning fra Home Assistant-sensorerne (tjek HA URL/Token og entity-ID)")
            return {"ok": True, "summary": f"Forbundet via HA! Sol: {tel.pv_w} W · Net: {tel.grid_w} W · Batteri: {tel.battery_soc}%"}
        if driver == "goe":
            tel = await GoeChargerDriver(str(cfg.get("host") or "")).poll()
            if not tel.online:
                raise ValueError("go-e / Wattpilot svarede ikke på angivne IP")
            return {"ok": True, "summary": f"Forbundet! Status: {tel.state.value} · Effekt: {tel.power_w} W"}
        if driver in ("zaptec", "easee"):
            found = await discover_chargers(driver, cfg)
            return {"ok": True, "summary": f"Login OK! Fandt {len(found)} lader(e).", "chargers": found}
        return {"ok": True, "summary": f"Konfiguration for '{driver}' ser gyldig ud."}
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Test fejlede: {err}")


@app.get("/api/ha/solar-entities")
async def api_ha_solar_entities(_: dict = Depends(require_admin)) -> dict[str, Any]:
    """List power/solar/battery/phase sensors from Home Assistant for easy solar site setup."""
    import httpx
    s = db.get_settings()
    ha_url = str(s.get("ha_url") or "").strip().rstrip("/")
    ha_token = str(s.get("ha_token") or "").strip()
    if not ha_url or not ha_token:
        raise HTTPException(400, "Home Assistant URL og Token er ikke konfigureret under Indstillinger.")
    async with httpx.AsyncClient(timeout=8.0) as client:
        r = await client.get(f"{ha_url}/api/states", headers={"Authorization": f"Bearer {ha_token}"})
        r.raise_for_status()
        states = r.json()
    kws = ("solar", "pv", "sol", "solax", "huawei", "fronius", "growatt", "enphase", "solaredge", "sungrow", "goodwe", "grid", "net", "elmast", "elmåler", "maler", "måler", "effekt", "energi", "strom", "strøm", "forbrug", "husforbrug", "power", "watt", "battery", "batteri", "soc", "phase", "fase", "l1", "l2", "l3", "inverter")
    items = []
    for st in states:
        eid = str(st.get("entity_id") or "")
        if not eid.startswith("sensor."):
            continue
        attrs = st.get("attributes") or {}
        unit = str(attrs.get("unit_of_measurement") or "")
        dclass = str(attrs.get("device_class") or "").lower()
        name = str(attrs.get("friendly_name") or eid)
        hay = f"{eid} {name}".lower()
        if (unit.lower() in ("w", "kw", "%", "a") and any(k in hay for k in kws)) or dclass == "power":
            items.append({"entity_id": eid, "name": name, "state": st.get("state"), "unit": unit})
    items.sort(key=lambda x: x["entity_id"])
    return {"ok": True, "entities": items[:300]}


# --- Custom Vehicle Photo Upload ---
@app.post("/api/vehicles/{vehicle_id}/image")
async def upload_vehicle_image(
    vehicle_id: str,
    file: UploadFile = File(...),
    _: dict = Depends(require_writer),
) -> dict[str, Any]:
    if not db.get_row("vehicles", vehicle_id):
        raise HTTPException(status_code=404, detail="Bil ikke fundet")
    ext = Path(file.filename or "car.webp").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
        raise HTTPException(status_code=400, detail="Kun PNG, JPG, WEBP eller SVG tilladt")
    data = await file.read()
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Billedet må maks være 5 MB")
    fname = f"veh_{vehicle_id}{ext}"
    (UPLOADS_DIR / fname).write_bytes(data)
    url = f"/api/uploads/{fname}"
    v = db.save_vehicle({"image_url": url}, vehicle_id=vehicle_id)
    await engine.tick()
    return {"ok": True, "image_url": url, "vehicle": db.mask_row(v)}


@app.delete("/api/vehicles/{vehicle_id}/image")
async def delete_vehicle_image(vehicle_id: str, _: dict = Depends(require_writer)) -> dict[str, Any]:
    if not db.get_row("vehicles", vehicle_id):
        raise HTTPException(status_code=404, detail="Bil ikke fundet")
    db.save_vehicle({"image_url": ""}, vehicle_id=vehicle_id)
    await engine.tick()
    return {"ok": True}


@app.get("/api/uploads/{filename}")
def get_upload(filename: str) -> FileResponse:
    safe = Path(filename).name
    target = UPLOADS_DIR / safe
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Fil ikke fundet")
    # Uploads are served from the app's own origin: never let a browser guess a type, and block scripts in SVG.
    headers = {"X-Content-Type-Options": "nosniff"}
    if target.suffix.lower() == ".svg":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    return FileResponse(target, headers=headers)


@app.get("/api/prices")
def get_prices(_: dict = Depends(current_user)) -> dict[str, Any]:
    return {
        "source": engine.prices.last_source,
        "currency": db.get_settings().get("currency", "DKK"),
        "slots": [
            {"start": s.start.isoformat(), "end": s.end.isoformat(), "price": s.price, "estimated": s.estimated}
            for s in engine.prices.slots
        ],
    }


# --- Setup checks and self-test (read-only; fixes change settings only) ---
@app.get("/api/checks")
def api_checks(_: dict = Depends(current_user)) -> dict[str, Any]:
    return setup_checks.list_checks(engine)


@app.post("/api/checks/{check_id}/fix")
async def api_check_fix(check_id: str, user: dict = Depends(current_user)) -> dict[str, Any]:
    if user.get("role") not in ("admin", "family"):
        raise HTTPException(status_code=403, detail="Kun husstandens brugere kan rette opsætningen")
    res = await setup_checks.apply_fix(engine, check_id, is_admin=user.get("role") == "admin")
    await engine.tick()
    return res


@app.post("/api/checks/{check_id}/hide")
def api_check_hide(check_id: str, payload: dict[str, Any], _: dict = Depends(require_writer)) -> dict[str, bool]:
    setup_checks.hide(db, check_id, str(payload.get("sig") or ""))
    return {"ok": True}


@app.post("/api/checks/unhide")
def api_check_unhide(_: dict = Depends(require_writer)) -> dict[str, bool]:
    setup_checks.unhide_all(db)
    return {"ok": True}


@app.post("/api/checks/undo")
async def api_check_undo(payload: dict[str, Any], user: dict = Depends(current_user)) -> dict[str, Any]:
    if user.get("role") not in ("admin", "family"):
        raise HTTPException(status_code=403, detail="Kun husstandens brugere kan rette opsætningen")
    res = await setup_checks.undo_fix(engine, str(payload.get("token") or ""))
    await engine.tick()
    return res


@app.post("/api/selftest")
async def api_selftest(_: dict = Depends(require_writer)) -> dict[str, Any]:
    """"Test opsætning": reads only, sends no charge commands."""
    return await setup_checks.self_test(engine)


# --- Remote access via Tailscale (admin only) ---
class RemoteAccessEnableRequest(BaseModel):
    hostname: str = ""


@app.get("/api/remote-access/status")
def remote_access_status(_: dict = Depends(require_admin)) -> dict[str, Any]:
    return remote_access.status()


@app.post("/api/remote-access/enable")
async def remote_access_enable(payload: RemoteAccessEnableRequest | None = None,
                               _: dict = Depends(require_admin)) -> dict[str, Any]:
    return await remote_access.enable((payload.hostname if payload else "") or None)


@app.post("/api/remote-access/disable")
async def remote_access_disable(_: dict = Depends(require_admin)) -> dict[str, Any]:
    return await remote_access.disable()


@app.post("/api/remote-access/logout")
async def remote_access_logout(_: dict = Depends(require_admin)) -> dict[str, Any]:
    return await remote_access.logout()


# --- Settings ---
@app.get("/api/settings")
def get_settings(_: dict = Depends(require_admin)) -> dict[str, str]:
    s = db.get_settings()
    for secret_k in ("ha_token", "stromligning_api_key"):
        if s.get(secret_k):
            s[secret_k] = ""
            s[f"{secret_k}_set"] = "true"
        else:
            s[f"{secret_k}_set"] = "false"
    return s


@app.put("/api/settings")
async def update_settings(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, str]:
    allowed = {
        "price_area", "currency", "vat_rate", "tariff_dkk", "price_source",
        "ha_url", "ha_token", "site_name",
        "phase_switch_enabled", "phase_switch_delay_s", "battery_grid_lock", "solar_cloud_buffer_s",
        "stromligning_postal", "stromligning_lat", "stromligning_lon",
        "stromligning_supplier", "stromligning_company_id", "stromligning_company_name",
        "stromligning_forecasts", "stromligning_api_key",
        "notify_targets", "public_base_url",
        "fuse_protection_enabled", "auto_restart_charger_fault",
        "cheap_fill_min_kr", "cheap_fill_min_pct",
        "plan_merge_gap_min", "plan_merge_max_kr",  # join plan windows with a gap up to N min or costing up to N kr  # "1" = main-fuse/circuit load balancing may lower the current (default off)  # HA notify services for charging faults, e.g. "mobile_app_my_phone, mobile_app_partner_phone"
    }
    clean = {}
    for k, v in payload.items():
        if k not in allowed:
            continue
        if k == "ha_token" and not str(v).strip():
            if "ha_url" in payload and not str(payload.get("ha_url", "")).strip():
                clean[k] = ""  # explicitly clear token when disconnecting HA
            continue
        if k == "stromligning_api_key" and not str(v).strip():
            continue
        clean[k] = str(v).strip()
    db.set_settings(clean)
    engine.reload_drivers()
    await engine.prices.refresh_if_due(db.get_settings(), force=True)
    await engine.tick()
    return get_settings()


# --- EV Ledger's own notifications (Web Push to the installed app) ---
def _push_user_id(user: dict[str, Any]) -> str:
    uid = str(user.get("id") or "")
    if uid.startswith("apikey:"):  # API keys are not a person with devices
        raise HTTPException(status_code=403, detail="Kun for brugere, der er logget ind")
    return uid


@app.get("/api/push/vapid-public-key")
def push_vapid_public_key(_: dict = Depends(current_user)) -> dict[str, str]:
    return {"public_key": push_service.public_key}


@app.get("/api/push/settings")
def push_get_settings(user: dict = Depends(current_user)) -> dict[str, Any]:
    uid = _push_user_id(user)
    s = db.get_settings()
    return {"notify_channel": push_service.effective_channel(uid), "channels": list(PUSH_CHANNELS),
            "public_base_url": s.get("public_base_url", ""),
            "ha_configured": push_service.ha_configured()}


@app.put("/api/push/settings")
def push_put_settings(payload: dict[str, Any], user: dict = Depends(current_user)) -> dict[str, Any]:
    uid = _push_user_id(user)
    if "notify_channel" in payload:
        try:
            push_service.set_channel(uid, str(payload["notify_channel"]))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if "public_base_url" in payload:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Kun administrator")
        url = str(payload["public_base_url"] or "").strip().rstrip("/")
        if url and not url.startswith("https://"):
            raise HTTPException(status_code=400, detail="Adressen skal starte med https://")
        db.set_settings({"public_base_url": url})
    return push_get_settings(user)


@app.post("/api/push/subscribe")
def push_subscribe(payload: dict[str, Any], user: dict = Depends(current_user)) -> dict[str, Any]:
    uid = _push_user_id(user)
    try:
        return push_service.subscribe(uid, payload.get("subscription") or {}, str(payload.get("label") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/push/unsubscribe")
def push_unsubscribe(payload: dict[str, Any], user: dict = Depends(current_user)) -> dict[str, bool]:
    return {"ok": push_service.unsubscribe(_push_user_id(user), str(payload.get("endpoint") or ""))}


@app.get("/api/push/devices")
def push_devices(user: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return push_service.list_devices(_push_user_id(user))


@app.delete("/api/push/devices/{device_id}")
def push_delete_device(device_id: str, user: dict = Depends(current_user)) -> dict[str, bool]:
    if not push_service.delete_device(_push_user_id(user), device_id):
        raise HTTPException(status_code=404, detail="Enheden findes ikke")
    return {"ok": True}


@app.post("/api/push/test")
async def push_test(user: dict = Depends(current_user)) -> dict[str, Any]:
    uid = _push_user_id(user)
    if not push_service.list_devices(uid):
        raise HTTPException(status_code=400, detail="Slå først beskeder til på en enhed")
    payload = push_service.build_payload("EV Ledger – Smart Charge", "Det virker! Her kommer beskederne fra EV Ledger.", tag="evl-test")
    res = await push_service.send_to_users([uid], payload)
    return {"ok": res["accepted"] > 0, **res}


@app.post("/api/push/action")
async def push_action(request: Request, payload: dict[str, Any], user: dict = Depends(current_user)) -> dict[str, Any]:
    """An action button from a notification. Needs the logged-in session (or a confirmed click in the app), a known
    action, a role that may use it and a target the action accepts."""
    _push_user_id(user)
    if not request.headers.get("content-type", "").startswith("application/json"):
        raise HTTPException(status_code=415, detail="JSON påkrævet")
    action = PUSH_ACTIONS.get(str(payload.get("action") or ""))
    if action is None:
        raise HTTPException(status_code=400, detail="Ukendt handling")
    if user.get("role") not in action.roles:
        raise HTTPException(status_code=403, detail="Ikke tilladt for din bruger")
    target = str(payload.get("target") or "")[:120]
    try:
        valid = bool(action.validate(target))
    except Exception:
        valid = False
    if not valid:
        raise HTTPException(status_code=400, detail="Ugyldigt mål for handlingen")
    log_event("notify", f"Handling fra besked: {action.name}", user=user.get("username"), action=action.name, target=target)
    result = action.handler(user, target)
    if hasattr(result, "__await__"):
        result = await result
    return {"ok": True, "action": action.name, **(result or {})}


# --- Vehicles ---
@app.get("/api/vehicles")
def list_vehicles(_: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return [db.mask_row(v) for v in db.list_rows("vehicles")]


@app.post("/api/vehicles")
async def create_vehicle(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    v = db.save_vehicle(payload)
    engine.reload_drivers()
    await engine.tick()
    return db.mask_row(v)


@app.patch("/api/vehicles/{vehicle_id}")
async def update_vehicle(vehicle_id: str, payload: dict[str, Any], user: dict = Depends(require_writer)) -> dict[str, Any]:
    if not db.get_row("vehicles", vehicle_id):
        raise HTTPException(status_code=404, detail="Bil ikke fundet")
    if user.get("role") != "admin":
        extra = sorted(k for k in payload if k not in FAMILY_VEHICLE_FIELDS)
        if extra:
            raise HTTPException(status_code=403, detail="Kun administrator kan ændre bilens opsætning")
    v = db.save_vehicle(payload, vehicle_id=vehicle_id)
    engine.reload_drivers()
    await engine.tick()
    return db.mask_row(v)


async def _answer_cheap_fill(vehicle_id: str, night: str, answer: str) -> dict[str, Any]:
    """Shared by the Overblik buttons (POST below) and the Web Push buttons ("Ja, lad op" / "Nej tak")."""
    if not db.get_row("vehicles", vehicle_id):
        raise HTTPException(status_code=404, detail="Bil ikke fundet")
    if len(night) != 10 or answer not in ("yes", "no"):
        raise HTTPException(status_code=400, detail="Mangler 'night' eller 'answer' (yes/no)")
    res = await engine.answer_cheap_fill(vehicle_id, night, answer == "yes")
    await engine.tick()
    return res


@app.post("/api/vehicles/{vehicle_id}/cheap-fill")
async def answer_cheap_fill(vehicle_id: str, payload: dict[str, Any], user: dict = Depends(require_writer)) -> dict[str, Any]:
    """"Fyld op når det er billigt": {"night": "YYYY-MM-DD", "answer": "yes" | "no"}. Admin and family only."""
    if user.get("role") not in ("admin", "family"):
        raise HTTPException(status_code=403, detail="Ikke tilladt for din bruger")
    return await _answer_cheap_fill(vehicle_id, str(payload.get("night") or "").strip(),
                                    str(payload.get("answer") or "").strip().lower())


def _cheap_fill_target(target: str) -> tuple[str, str] | None:
    """Push action target "<vehicle id>|<YYYY-MM-DD>" -> (vehicle id, night), or None when it is not valid."""
    vid, sep, night = str(target or "").partition("|")
    if not sep or not vid or not db.get_row("vehicles", vid):
        return None
    try:
        date.fromisoformat(night)
    except ValueError:
        return None
    return (vid, night) if len(night) == 10 else None


def _cheap_fill_push_handler(answer: str):
    async def handler(user: dict[str, Any], target: str) -> dict[str, Any]:
        parsed = _cheap_fill_target(target)
        if parsed is None:
            raise HTTPException(status_code=400, detail="Ugyldigt mål for handlingen")
        res = await _answer_cheap_fill(parsed[0], parsed[1], answer)
        if res.get("ok") is False:
            raise HTTPException(status_code=409, detail=res.get("error") or "Forslaget gælder ikke længere")
        return {"pending": res.get("pending")}
    return handler


# Web Push buttons on the cheap fill message. Only admin and family (NOTIFY_ROLES) may answer.
register_push_action(PushAction("cheap_fill_yes", _cheap_fill_push_handler("yes"),
                                validate=lambda t: _cheap_fill_target(t) is not None, roles=("admin", "family")))
register_push_action(PushAction("cheap_fill_no", _cheap_fill_push_handler("no"),
                                validate=lambda t: _cheap_fill_target(t) is not None, roles=("admin", "family")))


@app.post("/api/vehicles/{vehicle_id}/sync")
async def sync_vehicle(vehicle_id: str, wake: bool = False, _: dict = Depends(require_writer)) -> dict[str, Any]:
    if not db.get_row("vehicles", vehicle_id):
        raise HTTPException(status_code=404, detail="Bil ikke fundet")
    res = await engine.sync_vehicle(vehicle_id, force_wake=wake)
    await engine.tick()
    return res


@app.post("/api/vehicles/{vehicle_id}/command")
async def vehicle_command(vehicle_id: str, payload: dict[str, Any], _: dict = Depends(require_writer)) -> dict[str, Any]:
    if not db.get_row("vehicles", vehicle_id):
        raise HTTPException(status_code=404, detail="Bil ikke fundet")
    cmd = str(payload.get("command") or "").strip()
    if not cmd:
        raise HTTPException(status_code=400, detail="Mangler 'command'")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {
        k: v for k, v in payload.items() if k != "command"
    }
    res = await engine.send_vehicle_command(vehicle_id, cmd, params)
    await engine.tick()
    return res


@app.delete("/api/vehicles/{vehicle_id}")
async def delete_vehicle(vehicle_id: str, _: dict = Depends(require_admin)) -> dict[str, bool]:
    ok = db.delete_row("vehicles", vehicle_id)
    engine.reload_drivers()
    await engine.tick()
    return {"deleted": ok}


# --- Chargers ---
@app.get("/api/chargers")
def list_chargers(_: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return [db.mask_row(c) for c in db.list_rows("chargers")]


@app.post("/api/chargers")
async def create_charger(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    ch = db.save_charger(payload)
    engine.reload_drivers()
    await engine.tick()
    return db.mask_row(ch)


@app.patch("/api/chargers/{charger_id}")
async def update_charger(charger_id: str, payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    if not db.get_row("chargers", charger_id):
        raise HTTPException(status_code=404, detail="Lader ikke fundet")
    ch = db.save_charger(payload, charger_id=charger_id)
    engine.reload_drivers()
    await engine.tick()
    return db.mask_row(ch)


@app.get("/api/chargers/{charger_id}/zaptec")
async def charger_zaptec_info(charger_id: str, _: dict = Depends(current_user)) -> dict[str, Any]:
    """The Zaptec page: the charger's state, settings, firmware and recent commands (read-only)."""
    info = await engine.charger_info(charger_id)
    if info is None:
        raise HTTPException(status_code=404, detail="Lader ikke fundet")
    return info


@app.post("/api/chargers/{charger_id}/zaptec/command")
async def charger_zaptec_command(charger_id: str, payload: dict[str, Any], user: dict = Depends(current_user)) -> dict[str, Any]:
    """A button on the Zaptec page. Every command goes through the command governor and is logged ("brugeren")."""
    if user.get("role") not in ("admin", "family"):
        raise HTTPException(status_code=403, detail="Kun husstandens brugere kan styre laderen")
    if not db.get_row("chargers", charger_id):
        raise HTTPException(status_code=404, detail="Lader ikke fundet")
    cmd = str(payload.get("command") or "").strip()
    if not cmd:
        raise HTTPException(status_code=400, detail="Mangler 'command'")
    return await engine.charger_user_command(charger_id, cmd, payload.get("value"),
                                             user=str(user.get("username") or user.get("name") or ""))


@app.delete("/api/chargers/{charger_id}")
async def delete_charger(charger_id: str, _: dict = Depends(require_admin)) -> dict[str, bool]:
    ok = db.delete_row("chargers", charger_id)
    engine.reload_drivers()
    await engine.tick()
    return {"deleted": ok}


# --- Solar sites ---
@app.get("/api/solar")
def list_solar(_: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return [db.mask_row(s) for s in db.list_rows("solar_sites")]


@app.post("/api/solar")
async def create_solar(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    s = db.save_solar(payload)
    engine.reload_drivers()
    await engine.tick()
    return db.mask_row(s)


@app.patch("/api/solar/{site_id}")
async def update_solar(site_id: str, payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    if not db.get_row("solar_sites", site_id):
        raise HTTPException(status_code=404, detail="Solcelleanlæg ikke fundet")
    s = db.save_solar(payload, site_id=site_id)
    engine.reload_drivers()
    await engine.tick()
    return db.mask_row(s)


@app.delete("/api/solar/{site_id}")
async def delete_solar(site_id: str, _: dict = Depends(require_admin)) -> dict[str, bool]:
    ok = db.delete_row("solar_sites", site_id)
    engine.reload_drivers()
    await engine.tick()
    return {"deleted": ok}


# --- Circuits (hierarchical load balancing) ---
@app.get("/api/circuits")
def list_circuits(_: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return db.list_rows("circuits")


@app.post("/api/circuits")
async def create_circuit(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    c = db.save_circuit(payload)
    await engine.tick()
    return c


@app.delete("/api/circuits/{circuit_id}")
async def delete_circuit(circuit_id: str, _: dict = Depends(require_admin)) -> dict[str, bool]:
    ok = db.delete_row("circuits", circuit_id)
    await engine.tick()
    return {"deleted": ok}


# --- Simulator live controls (for easy testing in Web-UI) ---
@app.post("/api/simulator")
async def update_simulator(payload: dict[str, Any], _: dict = Depends(require_admin)) -> dict[str, Any]:
    for drv in engine.solar_drivers.values():
        if isinstance(drv, SimulatorSolarDriver):
            if "pv_w" in payload:
                drv.pv_w = float(payload["pv_w"])
            if "house_w" in payload:
                drv.house_w = float(payload["house_w"])
            if "battery_w" in payload:
                drv.battery_w = float(payload["battery_w"])
            if "battery_soc" in payload:
                drv.battery_soc = float(payload["battery_soc"])
    for drv in engine.charger_drivers.values():
        if isinstance(drv, SimulatorChargerDriver):
            if "plugged" in payload:
                drv.plugged = bool(payload["plugged"])
            if "rfid_tag" in payload:
                drv.rfid_tag = payload["rfid_tag"] or None
    return await engine.tick()


# --- Home Assistant Bridge push endpoint ---
@app.post("/api/ha-bridge/push")
async def ha_bridge_push(payload: dict[str, Any], _: dict = Depends(require_writer)) -> dict[str, Any]:
    """Allows the Home Assistant integration to push fresh car SoC, plug status, or price slots."""
    for v_upd in payload.get("vehicles") or []:
        vid = v_upd.get("id")
        if vid and db.get_row("vehicles", vid):
            allowed = {k: v_upd[k] for k in ("soc", "plugged", "charging", "charge_mode", "target_soc") if k in v_upd}
            if allowed:
                db.save_vehicle(allowed, vehicle_id=vid)
    if payload.get("prices"):
        engine.prices.set_ha_prices(payload["prices"])
    return await engine.tick()


# --- Sessions, Trips & CSV export ---
@app.get("/api/sessions")
def list_sessions(limit: int = 500, _: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return db.list_sessions(min(max(limit, 1), 2000))


@app.post("/api/sessions/consolidate")
def consolidate_sessions_endpoint(_: dict = Depends(require_writer)) -> dict[str, int]:
    return db.consolidate_sessions()


@app.get("/api/trips")
def list_trips(limit: int = 1000, _: dict = Depends(current_user)) -> list[dict[str, Any]]:
    return db.list_trips(min(max(limit, 1), 5000))


@app.post("/api/trips")
def create_trip(payload: dict[str, Any], _: dict = Depends(require_writer)) -> dict[str, Any]:
    """Create a manual trip (e.g. business driving log) with optional reimbursement & electricity cost."""
    s = db.get_settings()
    default_rate = float(s.get("business_rate_kr") or 3.81)
    km = float(payload.get("distance_km") or 0.0)
    is_biz = bool(payload.get("is_business", True))
    rate = float(payload["reimbursement_rate_kr"]) if payload.get("reimbursement_rate_kr") not in (None, "") else default_rate
    ret = float(payload["reimbursement_kr"]) if payload.get("reimbursement_kr") not in (None, "") else (round(km * rate, 2) if is_biz else None)
    trip_data = {
        **payload,
        "is_business": is_biz,
        "is_manual": True,
        "reimbursement_rate_kr": rate if is_biz else payload.get("reimbursement_rate_kr"),
        "reimbursement_kr": ret,
    }
    if trip_data.get("trip_cost_kr") in (None, "") and is_biz:
        trip_data["trip_cost_kr"] = db.estimate_trip_cost_kr(trip_data)
    return db.add_trip(trip_data)


@app.patch("/api/trips/{trip_id}")
def patch_trip(trip_id: str, payload: dict[str, Any], _: dict = Depends(require_writer)) -> dict[str, Any]:
    res = db.update_trip(trip_id, payload)
    if not res:
        raise HTTPException(404, "Køretur ikke fundet")
    return res


@app.delete("/api/trips/{trip_id}")
def remove_trip(trip_id: str, _: dict = Depends(require_writer)) -> dict[str, Any]:
    if not db.delete_trip(trip_id):
        raise HTTPException(404, "Køretur ikke fundet")
    return {"ok": True}


@app.get("/api/history/summary")
def history_summary(_: dict = Depends(current_user)) -> dict[str, Any]:
    return db.history_summary()


@app.post("/api/tyres")
def save_tyres(payload: dict[str, Any], _: dict = Depends(require_writer)) -> dict[str, Any]:
    """Add a tyre set or log a tyre change directly from Web-UI or Home Assistant."""
    cur = db.get_archive("tyres") or {"sets": [], "changes": [], "notified": None}
    action = str(payload.get("action") or "add_set")
    if action == "add_set":
        new_id = secrets.token_hex(6)
        new_set = {
            "id": new_id,
            "name": str(payload.get("name") or "Nyt dæksæt").strip(),
            "kind": str(payload.get("kind") or "summer"),
            "brand": payload.get("brand") or None,
            "model": payload.get("model") or None,
            "rim_inch": float(payload["rim_inch"]) if payload.get("rim_inch") else None,
            "km_before": float(payload.get("km_before") or 0.0),
            "note": payload.get("note") or None,
            "retired": False,
            "treads": [],
        }
        cur.setdefault("sets", []).append(new_set)
        if payload.get("mount_now"):
            cur.setdefault("changes", []).append({
                "id": secrets.token_hex(6),
                "set_id": new_id,
                "at": datetime.now(UTC).isoformat(),
                "odometer_km": float(payload["odometer_km"]) if payload.get("odometer_km") else db.history_summary().get("odometer_km"),
                "note": payload.get("note") or None,
            })
    elif action == "mount":
        sid = str(payload.get("set_id") or "")
        if not any(s.get("id") == sid for s in cur.get("sets") or []):
            raise HTTPException(404, "Dæksæt ikke fundet")
        cur.setdefault("changes", []).append({
            "id": secrets.token_hex(6),
            "set_id": sid,
            "at": datetime.now(UTC).isoformat(),
            "odometer_km": float(payload["odometer_km"]) if payload.get("odometer_km") else db.history_summary().get("odometer_km"),
            "note": payload.get("note") or None,
        })
    db.set_archive("tyres", cur)
    return db.history_summary().get("tyres_summary") or {}


@app.get("/api/export/trips.csv")
def export_trips_csv(_: dict = Depends(current_user)) -> PlainTextResponse:
    buf = io.StringIO()
    cols = ["id", "started_at", "ended_at", "vehicle_name", "distance_km", "start_odometer_km", "end_odometer_km", "start_soc", "end_soc", "outside_temp_c"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for row in db.list_trips(5000):
        w.writerow(row)
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="evledger-trips.csv"'},
    )


@app.post("/api/sessions")
def add_session(payload: dict[str, Any], _: dict = Depends(require_writer)) -> dict[str, Any]:
    return db.add_session(payload)


@app.get("/api/export/sessions.csv")
def export_csv(_: dict = Depends(current_user)) -> PlainTextResponse:
    buf = io.StringIO()
    cols = ["id", "started_at", "ended_at", "vehicle_name", "charger_name", "kind", "rfid_tag", "kwh", "cost", "currency", "solar_share_pct", "avg_co2_g", "note"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for row in db.list_sessions(2000):
        w.writerow(row)
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="evledger-sessions.csv"'},
    )


@app.get("/api/reports/monthly")
def get_monthly_report(month: str | None = None, _: dict = Depends(current_user)) -> dict[str, Any]:
    s = db.get_settings()
    rate = float(s["refund_rate_kr"]) if s.get("refund_rate_kr") is not None else 0.89
    enabled = str(s.get("refund_enabled") or "0").lower() in ("1", "true", "yes")
    return db.monthly_refund_report(month_ym=month, refund_rate_kr=rate, refund_enabled=enabled)


@app.get("/api/reports/monthly.csv")
def export_monthly_report_csv(month: str | None = None, _: dict = Depends(current_user)) -> PlainTextResponse:
    s = db.get_settings()
    rate = float(s["refund_rate_kr"]) if s.get("refund_rate_kr") is not None else 0.89
    enabled = str(s.get("refund_enabled") or "0").lower() in ("1", "true", "yes")
    rep = db.monthly_refund_report(month_ym=month, refund_rate_kr=rate, refund_enabled=enabled)
    buf = io.StringIO()
    cols = ["vehicle_name", "kind", "rfid_tag", "sessions", "kwh", "grid_kwh", "solar_kwh", "cost_kr", "refund_kr", "net_cost_kr"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for g in rep["groups"]:
        w.writerow(g)
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="evledger-afregning-{rep["month"]}.csv"'},
    )


@app.get("/api/reports/monthly/print")
def print_monthly_report(month: str | None = None, _: dict = Depends(current_user)) -> Response:
    from html import escape
    s = db.get_settings()
    rate = float(s["refund_rate_kr"]) if s.get("refund_rate_kr") is not None else 0.89
    enabled = str(s.get("refund_enabled") or "0").lower() in ("1", "true", "yes")
    rep = db.monthly_refund_report(month_ym=month, refund_rate_kr=rate, refund_enabled=enabled)
    rows_html = "".join(
        f"<tr><td>{escape(g['vehicle_name'])}</td><td>{escape(g['kind'])}</td><td>{escape(g['rfid_tag'] or '–')}</td>"
        f"<td>{g['sessions']}</td><td>{g['kwh']:.1f} kWh</td><td>{g['grid_kwh']:.1f} kWh</td>"
        f"<td>{g['cost_kr']:.2f} kr</td><td style='color:#16a34a;font-weight:700'>-{g['refund_kr']:.2f} kr</td>"
        f"<td><strong>{g['net_cost_kr']:.2f} kr</strong></td></tr>"
        for g in rep["groups"]
    ) or "<tr><td colspan='9'>Ingen opladninger i denne måned.</td></tr>"
    html = f"""<!doctype html><html lang='da'><head><meta charset='utf-8'><title>EV Ledger – Smart Charge: Afregning {escape(rep['month'])}</title>
    <style>body{{font-family:system-ui,sans-serif;max-width:920px;margin:28px auto;color:#0f172a;padding:0 16px}}
    h1{{margin:0 0 4px}}table{{width:100%;border-collapse:collapse;margin-top:18px}}th,td{{border-bottom:1px solid #cbd5e1;padding:8px;text-align:left;font-size:13px}}
    th{{background:#f1f5f9}}.kpis{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:16px}}
    .kpi{{border:1px solid #cbd5e1;border-radius:10px;padding:12px}}.kpi span{{font-size:12px;color:#475569;display:block}}.kpi strong{{font-size:20px}}
    @media print{{.noprint{{display:none}}}}</style></head><body>
    <div style='display:flex;justify-content:space-between;align-items:center'><div><h1>⚡ EV Ledger – Smart Charge: Månedlig afregning &amp; elrefusion</h1>
    <div style='color:#475569'>Periode: <strong>{escape(rep['month'])}</strong> · Refusionssats: <strong>{f"{rep['refund_rate_kr']:.2f} kr/kWh (elnet-kWh)" if rep.get('refund_enabled') else "Slået fra (suspend. i DK frem til 2028)"}</strong></div></div>
    <button class='noprint' onclick='window.print()' style='padding:8px 14px;border-radius:8px;border:0;background:#0284c7;color:#fff;font-weight:700;cursor:pointer'>🖨️ Udskriv / Gem PDF</button></div>
    <div class='kpis'>
      <div class='kpi'><span>Total opladet</span><strong>{rep['total_kwh']:.1f} kWh</strong></div>
      <div class='kpi'><span>Heraf elnet (refusionsberettiget)</span><strong>{rep['total_grid_kwh']:.1f} kWh</strong></div>
      <div class='kpi'><span>Beregnet elrefusion</span><strong style='color:#16a34a'>{rep['total_refund_kr']:.2f} kr</strong></div>
      <div class='kpi'><span>Netto udgift efter refusion</span><strong>{rep['net_cost_kr']:.2f} kr</strong></div>
    </div>
    <table><thead><tr><th>Bil</th><th>Type</th><th>RFID</th><th>Ladninger</th><th>Total kWh</th><th>Elnet kWh</th><th>Brutto</th><th>Elrefusion</th><th>Netto</th></tr></thead>
    <tbody>{rows_html}</tbody></table></body></html>"""
    return Response(content=html, media_type="text/html; charset=utf-8")


@app.get("/api/reports/business")
def get_business_report(
    month: str | None = None,
    cutoff_day: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    _: dict = Depends(current_user),
) -> dict[str, Any]:
    s = db.get_settings()
    rate = float(s.get("business_rate_kr") or 3.81)
    cday = int(cutoff_day) if cutoff_day is not None else int(s.get("business_cutoff_day") or 0)
    return db.business_trips_report(from_date=from_date, to_date=to_date, month_ym=month, cutoff_day=cday, default_rate_kr=rate)


@app.get("/api/reports/business.csv")
def export_business_report_csv(
    month: str | None = None,
    cutoff_day: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    _: dict = Depends(current_user),
) -> PlainTextResponse:
    s = db.get_settings()
    rate = float(s.get("business_rate_kr") or 3.81)
    cday = int(cutoff_day) if cutoff_day is not None else int(s.get("business_cutoff_day") or 0)
    rep = db.business_trips_report(from_date=from_date, to_date=to_date, month_ym=month, cutoff_day=cday, default_rate_kr=rate)
    buf = io.StringIO()
    cols = ["started_at", "vehicle_name", "employer", "business_purpose", "start_label", "end_label", "distance_km", "reimbursement_rate_kr", "reimbursement_kr", "trip_cost_kr", "net_kr", "note"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for t in rep["trips"]:
        w.writerow(t)
    return PlainTextResponse(
        buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="evledger-firmakoersel-{rep["period_from"]}_{rep["period_to"]}.csv"'},
    )


@app.get("/api/reports/business/print")
def print_business_report(
    month: str | None = None,
    cutoff_day: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    _: dict = Depends(current_user),
) -> Response:
    from html import escape
    s = db.get_settings()
    rate = float(s.get("business_rate_kr") or 3.81)
    cday = int(cutoff_day) if cutoff_day is not None else int(s.get("business_cutoff_day") or 0)
    rep = db.business_trips_report(from_date=from_date, to_date=to_date, month_ym=month, cutoff_day=cday, default_rate_kr=rate)
    tot = rep["totals"]
    rows_html = "".join(
        f"<tr><td>{escape(str(t.get('started_at') or '')[:16].replace('T', ' '))}</td>"
        f"<td>{escape(t.get('vehicle_name') or 'Elbil')}</td>"
        f"<td>{escape(t.get('employer') or '–')}</td>"
        f"<td>{escape(t.get('business_purpose') or '–')}</td>"
        f"<td>{escape((t.get('start_label') or '') + (' → ' + t.get('end_label') if t.get('end_label') else '')) or '–'}</td>"
        f"<td style='text-align:right'>{float(t.get('distance_km') or 0):.1f} km</td>"
        f"<td style='text-align:right'>{float(t.get('reimbursement_rate_kr') or 0):.2f} kr</td>"
        f"<td style='text-align:right'>{float(t.get('trip_cost_kr') or 0):.2f} kr</td>"
        f"<td style='text-align:right;color:#16a34a;font-weight:700'>{float(t.get('reimbursement_kr') or 0):.2f} kr</td>"
        f"<td style='text-align:right;font-weight:700'>{float(t.get('net_kr') or 0):.2f} kr</td></tr>"
        for t in rep["trips"]
    ) or "<tr><td colspan='10'>Ingen firmature registreret i denne periode.</td></tr>"
    cutoff_txt = f" · Skæringsdag: d. {rep['cutoff_day']}." if rep["cutoff_day"] else " · Fuld kalendermåned"
    html = f"""<!doctype html><html lang='da'><head><meta charset='utf-8'><title>EV Ledger – Smart Charge: Kørselsrapport {escape(rep['period_from'])} til {escape(rep['period_to'])}</title>
    <style>body{{font-family:system-ui,sans-serif;max-width:980px;margin:28px auto;color:#0f172a;padding:0 16px}}
    h1{{margin:0 0 4px}}table{{width:100%;border-collapse:collapse;margin-top:18px}}th,td{{border-bottom:1px solid #cbd5e1;padding:7px 8px;text-align:left;font-size:12px}}
    th{{background:#f1f5f9}}.kpis{{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-top:16px}}
    .kpi{{border:1px solid #cbd5e1;border-radius:10px;padding:10px 12px}}.kpi span{{font-size:11px;color:#475569;display:block}}.kpi strong{{font-size:18px}}
    .sign{{display:grid;grid-template-columns:1fr 1fr;gap:32px;margin-top:36px;padding-top:16px}}
    .sign div{{border-top:1px solid #94a3b8;padding-top:6px;font-size:12px;color:#475569}}
    @media print{{.noprint{{display:none}}@page{{size:A4 landscape;margin:12mm}}}}</style></head><body>
    <div style='display:flex;justify-content:space-between;align-items:center'><div><h1>💼 EV Ledger – Smart Charge: Kørselsregnskab &amp; Godtgørelse</h1>
    <div style='color:#475569'>Periode: <strong>{escape(rep['period_from'])}</strong> til <strong>{escape(rep['period_to'])}</strong>{escape(cutoff_txt)} · Standardsats: <strong>{rep['default_rate_kr']:.2f} kr/km</strong></div></div>
    <button class='noprint' onclick='window.print()' style='padding:8px 14px;border-radius:8px;border:0;background:#0284c7;color:#fff;font-weight:700;cursor:pointer'>🖨️ Udskriv / Gem PDF</button></div>
    <div class='kpis'>
      <div class='kpi'><span>Firmature</span><strong>{tot['trips']}</strong></div>
      <div class='kpi'><span>Firmakilometer</span><strong>{tot['km']:.1f} km</strong></div>
      <div class='kpi'><span>Fået retur (godtgørelse)</span><strong style='color:#16a34a'>{tot['reimbursement_kr']:.2f} kr</strong></div>
      <div class='kpi'><span>Strømudgift (kørsel)</span><strong style='color:#dc2626'>{tot['cost_kr']:.2f} kr</strong></div>
      <div class='kpi'><span>Netto overskud</span><strong>{tot['net_kr']:.2f} kr</strong></div>
    </div>
    <table><thead><tr><th>Dato</th><th>Bil</th><th>Arbejdsgiver</th><th>Formål</th><th>Rute</th><th style='text-align:right'>Km</th><th style='text-align:right'>Sats</th><th style='text-align:right'>Strøm</th><th style='text-align:right'>Retur</th><th style='text-align:right'>Netto</th></tr></thead>
    <tbody>{rows_html}</tbody></table>
    <div class='sign'><div>Dato &amp; Medarbejders underskrift</div><div>Dato &amp; Arbejdsgivers godkendelse</div></div>
    </body></html>"""
    return Response(content=html, media_type="text/html; charset=utf-8")


@app.get("/api/backup/list")
def list_backups(_: dict = Depends(require_admin)) -> dict[str, Any]:
    return {"backups": db.list_backups()}


@app.post("/api/backup/now")
def trigger_backup(_: dict = Depends(require_admin)) -> dict[str, Any]:
    p = db.create_backup(keep=14)
    return {"ok": True, "name": p.name, "backups": db.list_backups()}


@app.get("/api/backup/download")
def download_backup(_: dict = Depends(require_admin)) -> Response:
    data = db.build_backup_zip()
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="evledger-backup-{stamp}.zip"'},
    )


# --- System self-update (GitHub MRDonnii/evledger-server) ---
GITHUB_REPO = "MRDonnii/evledger-server"
INSTALLED_COMMIT_FILE = Path("/data/.installed_commit")


def _get_installed_commit() -> str:
    if INSTALLED_COMMIT_FILE.is_file():
        return INSTALLED_COMMIT_FILE.read_text(encoding="utf-8").strip()[:12]
    try:
        import subprocess
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(Path(__file__).resolve().parent.parent),
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return out.decode("utf-8").strip()[:12]
    except Exception:
        return ""


_UPDATE_CACHE: tuple[float, list[dict[str, str]]] | None = None


async def _fetch_github_commits(client: httpx.AsyncClient, limit: int = 6) -> list[dict[str, str]]:
    global _UPDATE_CACHE
    import time as _time
    import xml.etree.ElementTree as ET

    now_ts = _time.time()
    if _UPDATE_CACHE and (now_ts - _UPDATE_CACHE[0]) < 60.0 and len(_UPDATE_CACHE[1]) >= min(limit, 1):
        return _UPDATE_CACHE[1][:limit]

    try:
        r = await client.get(
            f"https://api.github.com/repos/{GITHUB_REPO}/commits",
            params={"sha": "main", "per_page": limit},
        )
        if r.status_code == 200:
            rows = r.json() or []
            commits = [
                {
                    "sha": str(c.get("sha") or "")[:7],
                    "message": str(((c.get("commit") or {}).get("message") or "").splitlines()[0]),
                    "date": str((((c.get("commit") or {}).get("author") or {}).get("date") or "")),
                }
                for c in rows
            ]
            if commits:
                _UPDATE_CACHE = (now_ts, commits)
                return commits[:limit]
    except Exception:
        pass

    # Fallback to public Atom feed (not subject to GitHub REST API 60 req/h limit)
    ar = await client.get(f"https://github.com/{GITHUB_REPO}/commits/main.atom")
    ar.raise_for_status()
    root = ET.fromstring(ar.text)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    commits: list[dict[str, str]] = []
    for entry in root.findall("a:entry", ns)[:limit]:
        eid = (entry.findtext("a:id", "", ns) or "").strip()
        sha = eid.rsplit("/", 1)[-1][:7] if "/" in eid else eid[:7]
        title = (entry.findtext("a:title", "", ns) or "").strip().splitlines()[0]
        upd = (entry.findtext("a:updated", "", ns) or "").strip()
        if sha:
            commits.append({"sha": sha, "message": title, "date": upd})
    if commits:
        _UPDATE_CACHE = (now_ts, commits)
    return commits[:limit]


@app.get("/api/system/update/check")
async def system_update_check(_: dict = Depends(current_user)) -> dict[str, Any]:
    installed = _get_installed_commit()
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers={"User-Agent": "EVLedgerServer"}) as client:
            commits = await _fetch_github_commits(client, limit=6)
        latest = commits[0]["sha"] if commits else ""
        update_available = bool(latest and (not installed or not latest.startswith(installed[:7])))
        return {
            "ok": True,
            "repo": GITHUB_REPO,
            "current_version": app.version,
            "installed_commit": installed or "ukendt",
            "latest_commit": latest,
            "latest_date": commits[0]["date"] if commits else "",
            "update_available": update_available,
            "commits": commits,
        }
    except Exception as err:
        return {
            "ok": False,
            "repo": GITHUB_REPO,
            "current_version": app.version,
            "installed_commit": installed or "ukendt",
            "update_available": False,
            "commits": [],
            "error": str(err)[:200],
        }


@app.post("/api/system/update/apply")
async def system_update_apply(_: dict = Depends(require_admin)) -> dict[str, Any]:
    import asyncio
    import shutil
    import subprocess
    import tarfile
    import tempfile

    app_root = Path(__file__).resolve().parent.parent
    latest_sha = ""
    pip_error = ""
    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers={"User-Agent": "EVLedgerServer"}) as client:
            try:
                commits = await _fetch_github_commits(client, limit=1)
                if commits:
                    latest_sha = commits[0]["sha"][:7]
            except Exception:
                latest_sha = ""
            tar_resp = await client.get(f"https://github.com/{GITHUB_REPO}/archive/refs/heads/main.tar.gz")
            tar_resp.raise_for_status()

        with tempfile.TemporaryDirectory(prefix="evl-upd-") as tmp:
            tmp_path = Path(tmp)
            tgz = tmp_path / "main.tar.gz"
            tgz.write_bytes(tar_resp.content)
            with tarfile.open(tgz, "r:gz") as tf:
                tf.extractall(tmp_path, filter="data")
            extracted_dirs = [p for p in tmp_path.iterdir() if p.is_dir()]
            if not extracted_dirs:
                raise RuntimeError("Kunne ikke udpakke opdateringsarkiv")
            src = extracted_dirs[0]

            old_req = (app_root / "requirements.txt").read_text(encoding="utf-8") if (app_root / "requirements.txt").is_file() else ""
            for sub in ("backend", "frontend", "ha_custom_component"):
                sdir = src / sub
                ddir = app_root / sub
                if sdir.is_dir():
                    shutil.copytree(sdir, ddir, dirs_exist_ok=True)
            if (src / "requirements.txt").is_file():
                new_req = (src / "requirements.txt").read_text(encoding="utf-8")
                shutil.copy2(src / "requirements.txt", app_root / "requirements.txt")
                if new_req.strip() != old_req.strip():
                    try:
                        pip = subprocess.run(
                            ["pip", "install", "--no-cache-dir", "-q", "-r", str(app_root / "requirements.txt")],
                            check=False,
                            timeout=180,
                            capture_output=True,
                            text=True,
                        )
                        if pip.returncode != 0:
                            pip_error = (pip.stderr or pip.stdout or "").strip()[-300:] or f"kode {pip.returncode}"
                    except Exception as err:
                        pip_error = str(err)[:300]
                    if pip_error:
                        log_event("update", "Opdatering: installation af pakker fejlede", level=logging.WARNING,
                                  error=pip_error)

        if latest_sha and Path("/data").is_dir():
            INSTALLED_COMMIT_FILE.write_text(latest_sha, encoding="utf-8")

        async def _restart_soon() -> None:
            await asyncio.sleep(1.5)
            os._exit(0)

        asyncio.create_task(_restart_soon())
        result: dict[str, Any] = {"ok": True, "restarting": True, "commit": latest_sha or "main"}
        if pip_error:
            result["warning"] = "Opdateringen er lagt ind, men nye pakker kunne ikke installeres. Se loggen."
            result["pip_error"] = pip_error
        return result
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Opdatering fejlede: {err}") from err


# --- Interactive Map: Live Vehicles, Trips & Danish AFIR Public Chargers ---
@app.get("/api/map/chargers")
async def map_chargers(
    lat: float = 56.15,
    lon: float = 10.2,
    radius_km: float = 25.0,
    fast_only: bool = False,
    q: str = "",
    limit: int = 180,
    _: dict = Depends(current_user),
) -> dict[str, Any]:
    return await afir_map.stations_around(lat, lon, radius_km=radius_km, fast_only=fast_only, search=q, limit=min(400, max(10, limit)))


@app.post("/api/map/chargers/refresh")
async def map_chargers_refresh(_: dict = Depends(require_writer)) -> dict[str, Any]:
    import asyncio
    if not afir_map.refreshing():
        afir_map._task = asyncio.create_task(afir_map.refresh(force=True), name="evledger_afir_force_refresh")
    return {"ok": True, "afir": afir_map.status()}


@app.get("/api/map/trips")
def map_trips(limit: int = 100, _: dict = Depends(current_user)) -> dict[str, Any]:
    trips = db.list_trips(limit=min(500, max(1, limit)))
    for t in trips:
        try:
            t["route"] = json.loads(t.get("route_json") or "[]")
        except Exception:
            t["route"] = []
    live = engine.live_state or {}
    vehicles = []
    for vid, v in (live.get("vehicles") or {}).items():
        tel = v.get("telemetry") or {}
        vehicles.append({
            "id": vid,
            "name": v.get("name"),
            "soc": v.get("soc"),
            "range_km": v.get("range_km"),
            "charging": v.get("charging"),
            "plugged": v.get("plugged"),
            "shift_state": tel.get("shift_state"),
            "latitude": tel.get("latitude"),
            "longitude": tel.get("longitude"),
            "inside_temp_c": tel.get("inside_temp_c"),
            "outside_temp_c": tel.get("outside_temp_c"),
            "last_api_sync": v.get("last_api_sync"),
            "active_trip_route": v.get("active_trip_route") or [],
        })
    return {"vehicles": vehicles, "trips": trips, "afir": afir_map.status()}


# --- WebSocket for real-time UI ---
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    # Samme regel som REST: en gyldig session, og udefra skal den være lavet/bekræftet med tofaktor.
    user = auth.resolve_session_token(ws.cookies.get(SESSION_COOKIE))
    if not user or (
        twofactor.is_external_request(ws.headers, ws.client.host if ws.client else None)
        and auth.external_block(user["id"], bool(user.get("mfa")))
    ):
        await ws.close(code=4401)
        return
    await ws.accept()
    engine._ws_clients.add(ws)
    try:
        await ws.send_json({"type": "state", "data": engine.live_state})
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        engine._ws_clients.discard(ws)


# --- API docs (behind login) ---
@app.get("/openapi.json", include_in_schema=False)
def openapi_json(_: dict = Depends(current_user)) -> JSONResponse:
    return JSONResponse(app.openapi())


@app.get("/docs", include_in_schema=False)
def swagger_docs(_: dict = Depends(current_user)):
    from fastapi.openapi.docs import get_swagger_ui_html
    return get_swagger_ui_html(openapi_url="openapi.json", title="EV Ledger – Smart Charge - API")


# --- Frontend static serving ---
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    def serve_favicon():
        p = FRONTEND_DIR / "favicon.ico"
        return FileResponse(p if p.exists() else FRONTEND_DIR / "icon.png")

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    def serve_apple_icon():
        p = FRONTEND_DIR / "apple-touch-icon.png"
        return FileResponse(p if p.exists() else FRONTEND_DIR / "icon.png")

    @app.get("/manifest.json", include_in_schema=False)
    def serve_manifest():
        return FileResponse(FRONTEND_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    def serve_service_worker():
        # Served from the app's root (under any BASE_PATH) so its scope covers the whole app. Never cached.
        return FileResponse(FRONTEND_DIR / "sw.js", media_type="application/javascript",
                            headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

    @app.get("/log", include_in_schema=False)
    def serve_event_log_page():
        return FileResponse(FRONTEND_DIR / "log.html")

    @app.get("/tailscale", include_in_schema=False)
    def serve_tailscale_page():
        return FileResponse(FRONTEND_DIR / "tailscale.html")

    @app.get("/zaptec", include_in_schema=False)
    def serve_zaptec_page():
        return FileResponse(FRONTEND_DIR / "zaptec.html")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404)
        return FileResponse(FRONTEND_DIR / "index.html", headers={"Cache-Control": "no-cache"})
