"""Vehicle API & OAuth2 drivers for EV Ledger – Smart Charge.

Supports:
- Tesla Fleet API (EU/NA, OAuth2 token refresh, auto-discovery, wake-up)
- Mercedes-Benz Connected Vehicle API (EMEA/APAC/AMERICAS, OAuth2 token refresh)
- Generic OAuth2 / Cloud vehicle APIs (VW Group, Hyundai/Kia, BMW/MINI, Volvo/Polestar)
- Home Assistant Bridge (reads existing HA SoC/range/plugged/charging entities)
- Manual / Simulator fallback
"""
from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

_LOGGER = logging.getLogger(__name__)


@dataclass
class VehicleTelemetry:
    soc: float | None = None
    range_km: float | None = None
    plugged: bool | None = None
    charging: bool | None = None
    charge_limit_soc: float | None = None
    odometer_km: float | None = None
    awake: bool = True
    online: bool = False
    error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    # When this reading was really taken from an awake car (epoch seconds). None for a cached/asleep/offline snapshot:
    # its "charging" is only the last thing the car said and must never decide control (CLAUDE.md, "Ladesikkerhed" 7).
    read_at: float | None = None


def _asleep_telemetry(cached: VehicleTelemetry | None) -> VehicleTelemetry:
    """Return an asleep telemetry snapshot without stale driving state."""
    if not cached:
        return VehicleTelemetry(awake=False, online=True, extra={"awake": False, "shift_state": "P", "speed_kmh": 0.0})
    extra = dict(cached.extra or {})
    extra["awake"] = False
    extra["shift_state"] = "P"
    extra["speed_kmh"] = 0.0
    extra["climate_on"] = False
    extra["defrost_on"] = False
    if not cached.charging:
        extra["charging_state"] = "disconnected"
        extra["charger_power_kw"] = 0.0
        extra["charge_rate_kmh"] = 0.0
    return VehicleTelemetry(
        soc=cached.soc,
        range_km=cached.range_km,
        plugged=cached.plugged,
        charging=cached.charging,
        charge_limit_soc=cached.charge_limit_soc,
        odometer_km=cached.odometer_km,
        awake=False,
        online=True,
        error="",
        extra=extra,
    )


def _ha_time(value: Any) -> float | None:
    """An HA state timestamp (ISO 8601) as epoch seconds, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return None


def _poll_cache_ttl(cached: VehicleTelemetry | None) -> float:
    """Poll more frequently (30s) while driving so parking is detected promptly."""
    if cached and cached.awake:
        shift = str((cached.extra or {}).get("shift_state") or "").upper()
        if shift in ("D", "R", "N"):
            return 30.0
    return 300.0


FAST_POLL_S = 60.0           # right after a command to the car (or its charger): read it every minute ...
FAST_POLL_FOR_S = 600.0      # ... for ten minutes, then back to the normal interval


class VehicleDriver:
    supports_commands: bool = False
    fast_poll_until: float = 0.0
    _backoff_until: float = 0.0
    _fail_count: int = 0
    _last_error: str = ""
    _refresh_lock: asyncio.Lock | None = None

    def _get_refresh_lock(self) -> asyncio.Lock:
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        return self._refresh_lock

    def _note_poll_success(self) -> None:
        self._fail_count = 0
        self._backoff_until = 0.0
        self._last_error = ""

    def _note_poll_failure(self, err: Exception) -> VehicleTelemetry:
        self._fail_count += 1
        wait_s = min(900.0, 60.0 * (2 ** min(self._fail_count - 1, 4)))
        if isinstance(err, httpx.HTTPStatusError) and err.response is not None and err.response.status_code == 429:
            ra = err.response.headers.get("Retry-After")
            if ra:
                try:
                    wait_s = max(60.0, min(900.0, float(ra)))
                except ValueError:
                    pass
        self._backoff_until = time.time() + wait_s
        self._last_error = str(err)
        return VehicleTelemetry(online=False, error=self._last_error)

    def poll_fast(self, seconds: float = FAST_POLL_FOR_S) -> None:
        """We just sent the car (or its charger) a command: see the result quickly, for a while."""
        self.fast_poll_until = max(self.fast_poll_until, time.time() + seconds)

    def _ttl(self, normal: float) -> float:
        """The cache time of a reading: the normal one, or FAST_POLL_S for a while after a command."""
        return min(normal, FAST_POLL_S) if time.time() < self.fast_poll_until else normal

    async def poll(self) -> VehicleTelemetry:
        return VehicleTelemetry(online=False)

    async def wake_up(self) -> bool:
        return False

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"ok": False, "error": "Driver understøtter ikke bilkommandoer"}

    async def set_charge_limit(self, percent: int) -> dict[str, Any]:
        return await self.send_command("set_charge_limit", {"percent": max(50, min(100, int(percent)))})


class ManualVehicleDriver(VehicleDriver):
    async def poll(self) -> VehicleTelemetry:
        return VehicleTelemetry(online=True)


class HaBridgeVehicleDriver(VehicleDriver):
    def __init__(self, ha_url: str, ha_token: str, cfg: dict[str, Any]) -> None:
        self.ha_url = ha_url.rstrip("/")
        self.ha_token = ha_token
        self.cfg = cfg

    async def _get(self, client: httpx.AsyncClient, entity_id: str | None) -> str | None:
        return (await self._get_with_time(client, entity_id))[0]

    async def _get_with_time(self, client: httpx.AsyncClient, entity_id: str | None) -> tuple[str | None, float | None]:
        """The entity's state and when HA last got a report for it (last_reported, else last_updated), epoch s."""
        if not entity_id or not self.ha_url or not self.ha_token:
            return None, None
        r = await client.get(
            f"{self.ha_url}/api/states/{entity_id}",
            headers={"Authorization": f"Bearer {self.ha_token}"},
        )
        if r.status_code != 200:
            return None, None
        body = r.json()
        val = body.get("state")
        if val in (None, "unknown", "unavailable", ""):
            return None, None
        return str(val), _ha_time(body.get("last_reported") or body.get("last_updated"))

    async def poll(self) -> VehicleTelemetry:
        if not self.ha_url or not self.ha_token:
            return VehicleTelemetry(online=False, error="HA URL/token mangler")
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                soc_s = await self._get(client, self.cfg.get("soc_entity"))
                rng_s = await self._get(client, self.cfg.get("range_entity"))
                plg_s = await self._get(client, self.cfg.get("plugged_entity"))
                chg_s, chg_at = await self._get_with_time(client, self.cfg.get("charging_entity"))
            return VehicleTelemetry(
                soc=float(soc_s) if soc_s is not None else None,
                range_km=float(rng_s) if rng_s is not None else None,
                plugged=(plg_s.lower() in ("on", "true", "connected", "charging")) if plg_s else None,
                charging=(chg_s.lower() in ("on", "true", "charging")) if chg_s else None,
                online=soc_s is not None,
                # An entity that stopped updating still reads "on": its "charging" is only as fresh as HA's last report.
                read_at=chg_at,
            )
        except Exception as err:
            return VehicleTelemetry(online=False, error=str(err))


class TeslaFleetDriver(VehicleDriver):
    """Official Tesla Fleet API driver with automatic OAuth2 refresh & wake-up."""

    REGION_BASES = {
        "EU": "https://fleet-api.prd.eu.vn.cloud.tesla.com",
        "NA": "https://fleet-api.prd.na.vn.cloud.tesla.com",
        "CN": "https://fleet-api.prd.cn.vn.cloud.tesla.cn",
    }
    TOKEN_URL = "https://auth.tesla.com/oauth2/v3/token"
    AUTH_URL = "https://auth.tesla.com/oauth2/v3/authorize"

    supports_commands: bool = True

    def __init__(
        self,
        cfg: dict[str, Any],
        on_token_refresh: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.cfg = dict(cfg or {})
        self.on_token_refresh = on_token_refresh
        self._last_poll = 0.0
        self._cached: VehicleTelemetry | None = None

    @property
    def base_url(self) -> str:
        region = str(self.cfg.get("region") or "EU").upper()
        return self.REGION_BASES.get(region, self.REGION_BASES["EU"])

    @property
    def command_base_url(self) -> str:
        proxy = str(self.cfg.get("command_proxy_url") or self.cfg.get("proxyUrl") or "").strip().rstrip("/")
        return proxy or self.base_url

    @property
    def verify_ssl(self) -> bool:
        val = self.cfg.get("verify_ssl")
        if val is False or str(val).lower() in ("false", "0", "no"):
            return False
        return True

    @classmethod
    def build_oauth_url(cls, client_id: str, redirect_uri: str, state: str = "evledger") -> str:
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "openid offline_access vehicle_device_data vehicle_cmds vehicle_charging_cmds vehicle_location",
            "state": state,
        }
        return f"{cls.AUTH_URL}?{urllib.parse.urlencode(params)}"

    @classmethod
    async def exchange_code(
        cls, client_id: str, client_secret: str, code: str, redirect_uri: str, region: str = "EU"
    ) -> dict[str, Any]:
        audience = cls.REGION_BASES.get(region.upper(), cls.REGION_BASES["EU"])
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                cls.TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "audience": audience,
                },
            )
            r.raise_for_status()
            d = r.json()
            return {
                "accessToken": d.get("access_token", ""),
                "refreshToken": d.get("refresh_token", ""),
                "expires_at": int(time.time()) + int(d.get("expires_in", 28800)),
            }

    async def _refresh_if_needed(self, client: httpx.AsyncClient, force: bool = False) -> str:
        async with self._get_refresh_lock():
            access = str(self.cfg.get("accessToken") or "")
            refresh = str(self.cfg.get("refreshToken") or "")
            client_id = str(self.cfg.get("clientId") or "")
            expires_at = float(self.cfg.get("expires_at") or 0)
            if not force and access and (expires_at == 0 or time.time() < expires_at - 120):
                return access
            if not refresh or not client_id:
                return access
            r = await client.post(
                self.TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": refresh,
                },
            )
            if r.status_code == 200:
                d = r.json()
                self.cfg["accessToken"] = d.get("access_token", access)
                if d.get("refresh_token"):
                    self.cfg["refreshToken"] = d["refresh_token"]
                self.cfg["expires_at"] = int(time.time()) + int(d.get("expires_in", 28800))
                if self.on_token_refresh:
                    self.on_token_refresh(self.cfg)
                return str(self.cfg["accessToken"])
            return access

    async def discover_vehicles(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            token = await self._refresh_if_needed(client)
            if not token:
                raise ValueError("accessToken mangler")
            r = await client.get(
                f"{self.base_url}/api/1/vehicles",
                headers={"Authorization": f"Bearer {token}"},
            )
            if r.status_code == 401:
                token = await self._refresh_if_needed(client, force=True)
                r = await client.get(
                    f"{self.base_url}/api/1/vehicles",
                    headers={"Authorization": f"Bearer {token}"},
                )
            r.raise_for_status()
            rows = r.json().get("response") or []
            return [
                {
                    "vin": v.get("vin", ""),
                    "name": v.get("display_name") or v.get("vin", "Tesla"),
                    "state": v.get("state", "unknown"),
                }
                for v in rows
            ]

    async def wake_up(self) -> bool:
        vin = str(self.cfg.get("vin") or "")
        if not vin:
            return False
        try:
            async with httpx.AsyncClient(timeout=15.0, verify=self.verify_ssl) as client:
                token = await self._refresh_if_needed(client)
                r = await client.post(
                    f"{self.command_base_url}/api/1/vehicles/{vin}/wake_up",
                    headers={"Authorization": f"Bearer {token}"},
                )
                return r.status_code in (200, 202)
        except Exception as err:
            _LOGGER.debug("Tesla wake_up failed: %s", err)
            return False

    # Supported Fleet API vehicle commands (maps EV Ledger command name -> Tesla endpoint & payload builder)
    COMMAND_MAP: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {
        "set_charge_limit": ("set_charge_limit", lambda p: {"percent": max(50, min(100, int(p.get("percent", 80))))}),
        "set_charging_amps": ("set_charging_amps", lambda p: {"charging_amps": max(5, min(32, int(p.get("amps", p.get("charging_amps", 16)))))}),
        "door_lock": ("door_lock", lambda p: {}),
        "door_unlock": ("door_unlock", lambda p: {}),
        "climate_on": ("auto_conditioning_start", lambda p: {}),
        "climate_off": ("auto_conditioning_stop", lambda p: {}),
        "set_temps": ("set_temps", lambda p: {
            "driver_temp": round(float(p.get("temp", p.get("driver_temp", 21.0))), 1),
            "passenger_temp": round(float(p.get("passenger_temp", p.get("temp", 21.0))), 1),
        }),
        "defrost_on": ("set_preconditioning_max", lambda p: {"on": True, "manual_override": True}),
        "defrost_off": ("set_preconditioning_max", lambda p: {"on": False, "manual_override": True}),
        "sentry_on": ("set_sentry_mode", lambda p: {"on": True}),
        "sentry_off": ("set_sentry_mode", lambda p: {"on": False}),
        "flash_lights": ("flash_lights", lambda p: {}),
        "honk_horn": ("honk_horn", lambda p: {}),
        "open_charge_port": ("charge_port_door_open", lambda p: {}),
        "close_charge_port": ("charge_port_door_close", lambda p: {}),
        "open_frunk": ("actuate_trunk", lambda p: {"which_trunk": "front"}),
        "open_trunk": ("actuate_trunk", lambda p: {"which_trunk": "rear"}),
        "charge_start": ("charge_start", lambda p: {}),
        "charge_stop": ("charge_stop", lambda p: {}),
    }

    async def _send_signed_command(
        self, token: str, vin: str, endpoint: str, body: dict[str, Any], key_path: str
    ) -> dict[str, Any]:
        import aiohttp
        from tesla_fleet_api import TeslaFleetApi

        region = str(self.cfg.get("region") or "EU").lower()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as aio_sess:
            api = TeslaFleetApi(session=aio_sess, access_token=token, region=region)
            await api.get_private_key(key_path)
            veh = api.vehicles.createSigned(vin)
            fn = getattr(veh, endpoint, None)
            if not fn:
                return {"ok": False, "error": f"Signed endpoint '{endpoint}' ikke fundet"}
            data = await fn(**body)
            resp = data.get("response") if isinstance(data, dict) else {}
            reason = str(resp.get("reason", "") or "") if isinstance(resp, dict) else ""
            ok = bool(resp.get("result", True)) if isinstance(resp, dict) else True
            if not ok and reason.lower() in ("already_set", "already_locked", "already_unlocked", "already_on", "already_off"):
                ok = True
            if ok:
                self._last_poll = 0.0
            return {"ok": ok, "endpoint": endpoint, "signed": True, "reason": reason}

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        import asyncio as _asyncio
        import os as _os
        cmd = str(command or "").strip().lower()
        p = dict(params or {})
        if cmd == "wake_up":
            ok = await self.wake_up()
            return {"ok": ok, "command": "wake_up"}
        spec = self.COMMAND_MAP.get(cmd)
        if not spec:
            return {"ok": False, "error": f"Ukendt kommando: {cmd}"}
        vin = str(self.cfg.get("vin") or "")
        if not vin or not self.cfg.get("accessToken"):
            return {"ok": False, "error": "VIN eller Tesla Fleet accessToken mangler"}
        endpoint, build_body = spec
        body = build_body(p)
        # Prefer native Vehicle Command Protocol signing when private key is available (no external proxy needed!)
        key_path = str(self.cfg.get("private_key_path") or "").strip()
        if not key_path and _os.path.isfile("/data/tesla_fleet.key"):
            key_path = "/data/tesla_fleet.key"
        if key_path and _os.path.isfile(key_path) and not self.cfg.get("command_proxy_url"):
            try:
                from tesla_fleet_api.exceptions import TeslaFleetError
                catch_types: tuple[type[BaseException], ...] = (Exception, TeslaFleetError)
            except Exception:
                catch_types = (Exception,)
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    token = await self._refresh_if_needed(client)
                try:
                    res = await self._send_signed_command(token, vin, endpoint, body, key_path)
                    res["command"] = cmd
                    return res
                except catch_types as first_err:
                    err_s = f"{type(first_err).__name__} {first_err}".lower()
                    if "401" in err_s or "unauthorized" in err_s or "invalidtoken" in err_s:
                        async with httpx.AsyncClient(timeout=15.0) as client:
                            token = await self._refresh_if_needed(client, force=True)
                        res = await self._send_signed_command(token, vin, endpoint, body, key_path)
                        res["command"] = cmd
                        return res
                    if any(k in err_s for k in ("408", "asleep", "unavailable", "offline", "not 'online'")):
                        await self.wake_up()
                        await _asyncio.sleep(7.0)
                        try:
                            res = await self._send_signed_command(token, vin, endpoint, body, key_path)
                        except catch_types:
                            await self.wake_up()
                            await _asyncio.sleep(6.0)
                            res = await self._send_signed_command(token, vin, endpoint, body, key_path)
                        res["command"] = cmd
                        return res
                    _LOGGER.warning("Tesla Fleet signed command %s failed: %s", cmd, first_err)
                    return {"ok": False, "command": cmd, "signed": True, "error": str(first_err)[:240]}
            except catch_types as err:
                _LOGGER.warning("Tesla Fleet signed command %s error: %s", cmd, err)
                return {"ok": False, "command": cmd, "signed": True, "error": str(err)[:240]}
        url = f"{self.command_base_url}/api/1/vehicles/{vin}/command/{endpoint}"
        try:
            async with httpx.AsyncClient(timeout=20.0, verify=self.verify_ssl) as client:
                token = await self._refresh_if_needed(client)
                r = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
                if r.status_code == 401:
                    token = await self._refresh_if_needed(client, force=True)
                    r = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
                if r.status_code == 408:
                    # Car is asleep — wake up and retry once
                    await self.wake_up()
                    await _asyncio.sleep(4.5)
                    r = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
                if r.status_code in (200, 202):
                    data = r.json() if r.content else {}
                    resp = data.get("response") if isinstance(data, dict) else {}
                    ok = bool(resp.get("result", True)) if isinstance(resp, dict) else True
                    reason = resp.get("reason", "") if isinstance(resp, dict) else ""
                    if ok:
                        # Invalidate poll cache so next poll picks up new state quickly
                        self._last_poll = 0.0
                    return {"ok": ok, "command": cmd, "endpoint": endpoint, "reason": reason}
                return {"ok": False, "command": cmd, "status": r.status_code, "error": r.text[:240]}
        except Exception as err:
            _LOGGER.warning("Tesla Fleet command %s failed: %s", cmd, err)
            return {"ok": False, "command": cmd, "error": str(err)}

    async def poll(self) -> VehicleTelemetry:
        # Respect Tesla Fleet API quota & sleep: keep 5 min cache (and backoff on errors/429)
        if self._cached and (time.time() - self._last_poll) < self._ttl(300.0):
            return self._cached
        if time.time() < self._backoff_until:
            return VehicleTelemetry(online=False, error=self._last_error)
        vin = str(self.cfg.get("vin") or "")
        if not vin or not self.cfg.get("accessToken"):
            return VehicleTelemetry(online=False, error="VIN eller accessToken mangler")
        try:
            async with httpx.AsyncClient(timeout=15.0, verify=self.verify_ssl) as client:
                token = await self._refresh_if_needed(client)
                r = await client.get(
                    f"{self.base_url}/api/1/vehicles/{vin}/vehicle_data",
                    params={"endpoints": "charge_state;vehicle_state;climate_state;drive_state;location_data"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                if r.status_code == 401:
                    token = await self._refresh_if_needed(client, force=True)
                    r = await client.get(
                        f"{self.base_url}/api/1/vehicles/{vin}/vehicle_data",
                        params={"endpoints": "charge_state;vehicle_state;climate_state;drive_state;location_data"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                if r.status_code == 408:
                    # Car is asleep — do not force wake on background poll
                    res = _asleep_telemetry(self._cached)
                    self._cached = res
                    self._last_poll = time.time()
                    self._note_poll_success()
                    return res
                r.raise_for_status()
                resp = r.json().get("response") or {}
                cs = resp.get("charge_state") or {}
                vs = resp.get("vehicle_state") or {}
                cl = resp.get("climate_state") or {}
                ds = resp.get("drive_state") or {}
                miles = cs.get("battery_range")
                odo_mi = vs.get("odometer")
                state_s = str(cs.get("charging_state") or "")
                chg_rate_mi = cs.get("charge_rate")
                extra = {
                    "awake": True,
                    "charging_state": state_s.lower() if state_s else "disconnected",
                    "charger_power_kw": float(cs["charger_power"]) if cs.get("charger_power") is not None else 0.0,
                    "charge_rate_kmh": round(float(chg_rate_mi) * 1.60934, 1) if chg_rate_mi is not None else 0.0,
                    "minutes_to_full_charge": int(cs["minutes_to_full_charge"]) if cs.get("minutes_to_full_charge") is not None else None,
                    "inside_temp_c": round(float(cl["inside_temp"]), 1) if cl.get("inside_temp") is not None else None,
                    "outside_temp_c": round(float(cl["outside_temp"]), 1) if cl.get("outside_temp") is not None else None,
                    "climate_on": bool(cl.get("is_climate_on")) if cl.get("is_climate_on") is not None else None,
                    "odometer_km": round(float(odo_mi) * 1.60934, 1) if odo_mi is not None else None,
                    "tpms_fl": round(float(vs["tpms_pressure_fl"]), 2) if vs.get("tpms_pressure_fl") is not None else None,
                    "tpms_fr": round(float(vs["tpms_pressure_fr"]), 2) if vs.get("tpms_pressure_fr") is not None else None,
                    "tpms_rl": round(float(vs["tpms_pressure_rl"]), 2) if vs.get("tpms_pressure_rl") is not None else None,
                    "tpms_rr": round(float(vs["tpms_pressure_rr"]), 2) if vs.get("tpms_pressure_rr") is not None else None,
                    "locked": bool(vs.get("locked")) if vs.get("locked") is not None else None,
                    "sentry_mode": bool(vs.get("sentry_mode")) if vs.get("sentry_mode") is not None else None,
                    "shift_state": str(ds.get("shift_state") or "P"),
                    "speed_kmh": round(float(ds["speed"]) * 1.60934, 1) if ds.get("speed") is not None else 0.0,
                    "latitude": float(ds["latitude"]) if ds.get("latitude") is not None else (float(ds["native_latitude"]) if ds.get("native_latitude") is not None else None),
                    "longitude": float(ds["longitude"]) if ds.get("longitude") is not None else (float(ds["native_longitude"]) if ds.get("native_longitude") is not None else None),
                }
                tel = VehicleTelemetry(
                    soc=(
                        float(cs["usable_battery_level"])
                        if cs.get("usable_battery_level") is not None
                        else (float(cs["battery_level"]) if cs.get("battery_level") is not None else None)
                    ),
                    range_km=round(float(miles) * 1.60934, 1) if miles is not None else None,
                    plugged=state_s not in ("", "Disconnected"),
                    charging=state_s == "Charging",
                    charge_limit_soc=float(cs["charge_limit_soc"]) if cs.get("charge_limit_soc") is not None else None,
                    odometer_km=extra["odometer_km"],
                    awake=True,
                    online=True,
                    read_at=time.time(),
                    extra={k: v for k, v in extra.items() if v is not None},
                )
                self._cached = tel
                self._last_poll = time.time()
                self._note_poll_success()
                return tel
        except Exception as err:
            return self._note_poll_failure(err)


class MercedesMeDriver(VehicleDriver):
    """Mercedes-Benz Connected Vehicle API (EMEA/APAC/AMERICAS) with OAuth2 refresh."""

    TOKEN_URL = "https://id.mercedes-benz.com/as/token.oauth2"
    REGION_BASES = {
        "EMEA": "https://bff.emea-prod.mobilesdk.mercedes-benz.com",
        "APAC": "https://bff.amap-prod.mobilesdk.mercedes-benz.com",
        "AMERICAS": "https://bff.na-prod.mobilesdk.mercedes-benz.com",
    }

    def __init__(
        self,
        cfg: dict[str, Any],
        on_token_refresh: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.cfg = dict(cfg or {})
        self.on_token_refresh = on_token_refresh
        self._last_poll = 0.0
        self._cached: VehicleTelemetry | None = None

    @property
    def base_url(self) -> str:
        reg = str(self.cfg.get("region") or "EMEA").upper()
        return self.REGION_BASES.get(reg, self.REGION_BASES["EMEA"])

    async def _refresh_if_needed(self, client: httpx.AsyncClient, force: bool = False) -> str:
        async with self._get_refresh_lock():
            access = str(self.cfg.get("accessToken") or "")
            refresh = str(self.cfg.get("refreshToken") or "")
            expires_at = float(self.cfg.get("expires_at") or 0)
            if not force and access and (expires_at == 0 or time.time() < expires_at - 120):
                return access
            if not refresh:
                return access
            r = await client.post(
                self.TOKEN_URL,
                data={"grant_type": "refresh_token", "refresh_token": refresh},
            )
            if r.status_code == 200:
                d = r.json()
                self.cfg["accessToken"] = d.get("access_token", access)
                if d.get("refresh_token"):
                    self.cfg["refreshToken"] = d["refresh_token"]
                self.cfg["expires_at"] = int(time.time()) + int(d.get("expires_in", 3600))
                if self.on_token_refresh:
                    self.on_token_refresh(self.cfg)
                return str(self.cfg["accessToken"])
            return access

    async def poll(self) -> VehicleTelemetry:
        if self._cached and (time.time() - self._last_poll) < self._ttl(_poll_cache_ttl(self._cached)):
            return self._cached
        if time.time() < self._backoff_until:
            return VehicleTelemetry(online=False, error=self._last_error)
        vin = str(self.cfg.get("vin") or "")
        if not vin or not self.cfg.get("accessToken"):
            return VehicleTelemetry(online=False, error="VIN eller accessToken mangler")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                token = await self._refresh_if_needed(client)
                r = await client.get(
                    f"{self.base_url}/v1/vehicle/{vin}/containers/electricvehicle",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if r.status_code == 401:
                    token = await self._refresh_if_needed(client, force=True)
                    r = await client.get(
                        f"{self.base_url}/v1/vehicle/{vin}/containers/electricvehicle",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                r.raise_for_status()
                items = r.json()
                kv: dict[str, Any] = {}
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict):
                            kv.update(it)
                soc = kv.get("soc", {}).get("value")
                rng = kv.get("rangeelectric", {}).get("value")
                chg_status = str(kv.get("chargingstatus", {}).get("value", ""))
                tel = VehicleTelemetry(
                    soc=float(soc) if soc is not None else None,
                    range_km=float(rng) if rng is not None else None,
                    charging=chg_status in ("0", "CHARGING", "true"),
                    plugged=chg_status in ("0", "1", "2", "CHARGING", "CONNECTED"),
                    online=soc is not None,
                    read_at=time.time() if soc is not None else None,
                )
                self._cached = tel
                self._last_poll = time.time()
                self._note_poll_success()
                return tel
        except Exception as err:
            return self._note_poll_failure(err)


class GenericHttpVehicleDriver(VehicleDriver):
    """Generic REST/OAuth2 vehicle driver (supports custom JSON endpoints, Tronity, OVMS, etc.)."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg or {}
        self._last_poll = 0.0
        self._cached: VehicleTelemetry | None = None

    async def poll(self) -> VehicleTelemetry:
        if self._cached and (time.time() - self._last_poll) < self._ttl(180.0):
            return self._cached
        url = str(self.cfg.get("status_url") or self.cfg.get("uri") or "").strip()
        if not url:
            return VehicleTelemetry(online=False, error="status_url ikke konfigureret")
        headers: dict[str, str] = {}
        token = self.cfg.get("accessToken") or self.cfg.get("token") or self.cfg.get("apikey")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(url, headers=headers)
                r.raise_for_status()
                d = r.json()
            soc = d.get("soc") if d.get("soc") is not None else d.get("battery_level")
            rng = d.get("range_km") if d.get("range_km") is not None else d.get("range")
            tel = VehicleTelemetry(
                soc=float(soc) if soc is not None else None,
                range_km=float(rng) if rng is not None else None,
                plugged=bool(d.get("plugged")) if "plugged" in d else None,
                charging=bool(d.get("charging")) if "charging" in d else None,
                online=soc is not None,
                read_at=time.time() if soc is not None else None,
            )
            self._cached = tel
            self._last_poll = time.time()
            return tel
        except Exception as err:
            return VehicleTelemetry(online=False, error=str(err))


class TeslaOwnerReadOnlyDriver(VehicleDriver):
    """Read-only Tesla Owner API driver (same free method as HA Tesla Custom Integration).

    Uses /api/1/products (sleep-safe, still open without Fleet API) and
    /api/1/vehicles/{id}/vehicle_data when the car is online. Never sends
    control commands to the car (all charging control happens via the charger).
    """

    BASE_URL = "https://owner-api.teslamotors.com"
    TOKEN_URL = "https://auth.tesla.com/oauth2/v3/token"
    CLIENT_ID = "ownerapi"
    HEADERS = {
        "User-Agent": "TeslaApp/4.10.0",
        "x-tesla-user-agent": "TeslaApp/4.10.0",
    }

    def __init__(
        self,
        cfg: dict[str, Any],
        on_token_refresh: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.cfg = dict(cfg or {})
        self.on_token_refresh = on_token_refresh
        self._last_poll = 0.0
        self._cached: VehicleTelemetry | None = None
        # Optional hybrid mode: free Owner API for polling + Tesla Fleet credentials strictly for commands
        self._fleet_cmd_driver: TeslaFleetDriver | None = None
        if self.cfg.get("fleetAccessToken") or self.cfg.get("fleetRefreshToken"):
            fleet_cfg = {
                "vin": self.cfg.get("vin") or "",
                "region": self.cfg.get("region") or "EU",
                "clientId": self.cfg.get("fleetClientId") or self.cfg.get("clientId") or "",
                "accessToken": self.cfg.get("fleetAccessToken") or "",
                "refreshToken": self.cfg.get("fleetRefreshToken") or "",
                "expires_at": self.cfg.get("fleet_expires_at") or 0,
                "private_key_path": self.cfg.get("private_key_path") or "",
                "command_proxy_url": self.cfg.get("command_proxy_url") or self.cfg.get("proxyUrl") or "",
                "verify_ssl": self.cfg.get("verify_ssl", True),
            }
            def _on_fleet_refresh(new_f: dict[str, Any]) -> None:
                self.cfg["fleetAccessToken"] = new_f.get("accessToken", "")
                if new_f.get("refreshToken"):
                    self.cfg["fleetRefreshToken"] = new_f["refreshToken"]
                self.cfg["fleet_expires_at"] = new_f.get("expires_at", 0)
                if self.on_token_refresh:
                    self.on_token_refresh(self.cfg)
            self._fleet_cmd_driver = TeslaFleetDriver(fleet_cfg, on_token_refresh=_on_fleet_refresh)
            self.supports_commands = True

    async def wake_up(self) -> bool:
        if self._fleet_cmd_driver:
            return await self._fleet_cmd_driver.wake_up()
        return False

    async def send_command(self, command: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._fleet_cmd_driver:
            res = await self._fleet_cmd_driver.send_command(command, params)
            if res.get("ok"):
                self._last_poll = 0.0
            return res
        return {"ok": False, "error": "Bilen bruger skrivebeskyttet Tesla Owner API — tilføj Tesla Fleet for styring"}

    def _auth_headers(self, token: str) -> dict[str, str]:
        return {**self.HEADERS, "Authorization": f"Bearer {token}"}

    async def _refresh_if_needed(self, client: httpx.AsyncClient, force: bool = False) -> str:
        async with self._get_refresh_lock():
            access = str(self.cfg.get("accessToken") or self.cfg.get("access_token") or "")
            refresh = str(self.cfg.get("refreshToken") or self.cfg.get("refresh_token") or "")
            expires_at = float(self.cfg.get("expires_at") or self.cfg.get("expiration") or 0)
            if not force and access and (expires_at == 0 or time.time() < expires_at - 120):
                return access
            if not refresh:
                return access
            r = await client.post(
                self.TOKEN_URL,
                json={
                    "grant_type": "refresh_token",
                    "client_id": self.CLIENT_ID,
                    "refresh_token": refresh,
                    "scope": "openid email offline_access",
                },
                headers=self.HEADERS,
            )
            if r.status_code == 200:
                d = r.json()
                self.cfg["accessToken"] = d.get("access_token", access)
                if d.get("refresh_token"):
                    self.cfg["refreshToken"] = d["refresh_token"]
                self.cfg["expires_at"] = int(time.time()) + int(d.get("expires_in", 28800))
                if self.on_token_refresh:
                    self.on_token_refresh(self.cfg)
                return str(self.cfg["accessToken"])
            return access

    async def _fetch_products(self, client: httpx.AsyncClient, token: str) -> tuple[str, list[dict[str, Any]]]:
        r = await client.get(
            f"{self.BASE_URL}/api/1/products",
            headers=self._auth_headers(token),
        )
        if r.status_code == 401:
            token = await self._refresh_if_needed(client, force=True)
            r = await client.get(
                f"{self.BASE_URL}/api/1/products",
                headers=self._auth_headers(token),
            )
        r.raise_for_status()
        rows = r.json().get("response") or []
        vehicles = [v for v in rows if isinstance(v, dict) and (v.get("vin") or v.get("vehicle_id"))]
        return token, vehicles

    async def discover_vehicles(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            token = await self._refresh_if_needed(client)
            if not token:
                raise ValueError("accessToken eller refreshToken mangler")
            _, rows = await self._fetch_products(client, token)
            return [
                {
                    "id": str(v.get("id_s") or v.get("id") or ""),
                    "vin": v.get("vin", ""),
                    "name": v.get("display_name") or v.get("vin", "Tesla"),
                    "state": v.get("state", "unknown"),
                }
                for v in rows
            ]

    async def poll(self) -> VehicleTelemetry:
        if self._cached and (time.time() - self._last_poll) < self._ttl(_poll_cache_ttl(self._cached)):
            return self._cached
        if time.time() < self._backoff_until:
            return VehicleTelemetry(online=False, error=self._last_error)
        if not (self.cfg.get("accessToken") or self.cfg.get("refreshToken")):
            return VehicleTelemetry(online=False, error="Token mangler")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                token = await self._refresh_if_needed(client)
                vid = str(self.cfg.get("vehicle_id") or "")
                vin = str(self.cfg.get("vin") or "")
                name_hint = str(self.cfg.get("display_name") or "").lower()

                # Sleep-safe check via /api/1/products first (never wakes the car)
                token, rows = await self._fetch_products(client, token)
                match = None
                if vid:
                    match = next((v for v in rows if str(v.get("id_s") or v.get("id") or "") == vid), None)
                if not match and vin:
                    match = next((v for v in rows if v.get("vin") == vin), None)
                if not match and name_hint:
                    match = next((v for v in rows if str(v.get("display_name") or "").lower() == name_hint), None)
                if not match and rows:
                    match = rows[0]
                if not match:
                    return VehicleTelemetry(online=False, error="Ingen Tesla fundet på kontoen")

                new_vid = str(match.get("id_s") or match.get("id") or "")
                changed = False
                if new_vid and new_vid != vid:
                    self.cfg["vehicle_id"] = new_vid
                    vid = new_vid
                    changed = True
                if match.get("vin") and match["vin"] != vin:
                    self.cfg["vin"] = match["vin"]
                    changed = True
                if changed and self.on_token_refresh:
                    self.on_token_refresh(self.cfg)

                if str(match.get("state") or "").lower() != "online":
                    res = _asleep_telemetry(self._cached)
                    self._cached = res
                    self._last_poll = time.time()
                    self._note_poll_success()
                    return res

                r = await client.get(
                    f"{self.BASE_URL}/api/1/vehicles/{vid}/vehicle_data",
                    params={"endpoints": "charge_state;vehicle_state;climate_state;drive_state;location_data"},
                    headers=self._auth_headers(token),
                )
                if r.status_code == 408:
                    res = _asleep_telemetry(self._cached)
                    self._cached = res
                    self._last_poll = time.time()
                    self._note_poll_success()
                    return res
                if r.status_code == 401:
                    token = await self._refresh_if_needed(client, force=True)
                    r = await client.get(
                        f"{self.BASE_URL}/api/1/vehicles/{vid}/vehicle_data",
                        params={"endpoints": "charge_state;vehicle_state;climate_state;drive_state;location_data"},
                        headers=self._auth_headers(token),
                    )
                r.raise_for_status()
                resp = r.json().get("response") or {}
                cs = resp.get("charge_state") or {}
                vs = resp.get("vehicle_state") or {}
                cl = resp.get("climate_state") or {}
                ds = resp.get("drive_state") or {}
                miles = cs.get("battery_range")
                odo_mi = vs.get("odometer")
                state_s = str(cs.get("charging_state") or "")
                chg_rate_mi = cs.get("charge_rate")
                extra = {
                    "awake": True,
                    "charging_state": state_s.lower() if state_s else "disconnected",
                    "charger_power_kw": float(cs["charger_power"]) if cs.get("charger_power") is not None else 0.0,
                    "charge_rate_kmh": round(float(chg_rate_mi) * 1.60934, 1) if chg_rate_mi is not None else 0.0,
                    "minutes_to_full_charge": int(cs["minutes_to_full_charge"]) if cs.get("minutes_to_full_charge") is not None else None,
                    "inside_temp_c": round(float(cl["inside_temp"]), 1) if cl.get("inside_temp") is not None else None,
                    "outside_temp_c": round(float(cl["outside_temp"]), 1) if cl.get("outside_temp") is not None else None,
                    "climate_on": bool(cl.get("is_climate_on")) if cl.get("is_climate_on") is not None else None,
                    "odometer_km": round(float(odo_mi) * 1.60934, 1) if odo_mi is not None else None,
                    "tpms_fl": round(float(vs["tpms_pressure_fl"]), 2) if vs.get("tpms_pressure_fl") is not None else None,
                    "tpms_fr": round(float(vs["tpms_pressure_fr"]), 2) if vs.get("tpms_pressure_fr") is not None else None,
                    "tpms_rl": round(float(vs["tpms_pressure_rl"]), 2) if vs.get("tpms_pressure_rl") is not None else None,
                    "tpms_rr": round(float(vs["tpms_pressure_rr"]), 2) if vs.get("tpms_pressure_rr") is not None else None,
                    "locked": bool(vs.get("locked")) if vs.get("locked") is not None else None,
                    "sentry_mode": bool(vs.get("sentry_mode")) if vs.get("sentry_mode") is not None else None,
                    "shift_state": str(ds.get("shift_state") or "P"),
                    "speed_kmh": round(float(ds["speed"]) * 1.60934, 1) if ds.get("speed") is not None else 0.0,
                    "latitude": float(ds["latitude"]) if ds.get("latitude") is not None else (float(ds["native_latitude"]) if ds.get("native_latitude") is not None else None),
                    "longitude": float(ds["longitude"]) if ds.get("longitude") is not None else (float(ds["native_longitude"]) if ds.get("native_longitude") is not None else None),
                }
                tel = VehicleTelemetry(
                    soc=(
                        float(cs["usable_battery_level"])
                        if cs.get("usable_battery_level") is not None
                        else (float(cs["battery_level"]) if cs.get("battery_level") is not None else None)
                    ),
                    range_km=round(float(miles) * 1.60934, 1) if miles is not None else None,
                    plugged=state_s not in ("", "Disconnected"),
                    charging=state_s == "Charging",
                    charge_limit_soc=float(cs["charge_limit_soc"]) if cs.get("charge_limit_soc") is not None else None,
                    odometer_km=extra["odometer_km"],
                    awake=True,
                    online=True,
                    read_at=time.time(),
                    extra={k: v for k, v in extra.items() if v is not None},
                )
                self._cached = tel
                self._last_poll = time.time()
                self._note_poll_success()
                return tel
        except Exception as err:
            return self._note_poll_failure(err)


def build_vehicle_driver(
    vehicle_row: dict[str, Any],
    ha_url: str,
    ha_token: str,
    on_token_refresh: Callable[[dict[str, Any]], None] | None = None,
) -> VehicleDriver:
    drv = str(vehicle_row.get("api_driver") or "manual").lower()
    cfg = dict(vehicle_row.get("api_config") or {})
    if vehicle_row.get("vin") and not cfg.get("vin"):
        cfg["vin"] = vehicle_row["vin"]
    if drv == "tesla_owner":
        return TeslaOwnerReadOnlyDriver(cfg, on_token_refresh=on_token_refresh)
    if drv == "tesla_fleet":
        return TeslaFleetDriver(cfg, on_token_refresh=on_token_refresh)
    if drv == "mercedes_me":
        return MercedesMeDriver(cfg, on_token_refresh=on_token_refresh)
    if drv == "ha_bridge":
        return HaBridgeVehicleDriver(ha_url, ha_token, vehicle_row.get("ha_config") or cfg)
    if drv in ("generic_http", "generic_oauth"):
        return GenericHttpVehicleDriver(cfg)
    return ManualVehicleDriver()
