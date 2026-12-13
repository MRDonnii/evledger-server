"""Pluggable EV charger drivers: OCPP 1.6J, Zaptec Cloud, Go-e local, HA Bridge, and Simulator."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from ..core.control import ChargerState
from ..core.eventlog import event
from .ocpp_server import OcppCentralSystem

_LOGGER = logging.getLogger(__name__)


@dataclass
class ChargerTelemetry:
    state: ChargerState = ChargerState.UNKNOWN
    power_w: float = 0.0
    energy_kwh: float = 0.0
    current_a: float = 16.0
    phases: int = 3
    rfid_tag: str | None = None
    online: bool = True
    raw_mode: str = ""  # the charger's own state code/name (e.g. Zaptec 710 mode), for the event log
    setpoint_a: float | None = None  # current the charger is set to offer (Zaptec StateId 510); None = unknown
    warnings: int = 0  # the charger's own warning bits (Zaptec StateId 804, SmartWarnings); 0 = none
    # When the charger itself last reported its power/energy (epoch s, Zaptec observation Timestamp); None = unknown.
    # The cloud keeps returning old values for a charger that stopped reporting (8-9 Dec 2026): see engine freshness.
    data_at: float | None = None
    session_id: str | None = None  # the charger's charging session (Zaptec StateId 721): a new one = a new plug-in


def _zaptec_ts(raw: Any) -> float | None:
    """A Zaptec observation Timestamp ("2026-12-09T03:12:45.123", UTC, sometimes with a zone) as epoch seconds."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


# Runtime state of a driver that must survive reload_drivers() (a PATCH of any charger/car/setting) and is restored
# after a restart from the engine's kv: without _last_cmd a start after our final stop (506) on a charger the cloud
# still shows in mode 3 became a silent no-op.
CARRY_OVER = ("_last_cmd", "_mode", "_setpoint", "_online", "_fail_count", "_next_poll_at", "_token", "_token_exp")


class ChargerDriver:
    async def poll(self) -> ChargerTelemetry:
        raise NotImplementedError

    async def start(self) -> bool:
        raise NotImplementedError

    async def stop(self) -> bool:
        raise NotImplementedError

    async def set_current(self, amps: float) -> bool:
        return False

    async def set_phases(self, phases: int) -> bool:
        return False


class SimulatorChargerDriver(ChargerDriver):
    """Interactive in-memory charger for instant testing without touching real hardware."""

    def __init__(self, charger_cfg: dict[str, Any]) -> None:
        self.max_current = float(charger_cfg.get("max_current", 16.0))
        self.phases = int(charger_cfg.get("phases", 3))
        self.plugged = True
        self.charging = False
        self.current_a = self.max_current
        self.energy_kwh = 0.0
        self.rfid_tag: str | None = None

    async def poll(self) -> ChargerTelemetry:
        if not self.plugged:
            state = ChargerState.DISCONNECTED
            power_w = 0.0
        elif self.charging:
            state = ChargerState.CHARGING
            power_w = self.current_a * 230.0 * self.phases
            self.energy_kwh += power_w / 1000.0 * (10.0 / 3600.0)  # 10s tick
        else:
            state = ChargerState.PAUSED
            power_w = 0.0
        return ChargerTelemetry(
            state=state,
            power_w=round(power_w, 1),
            energy_kwh=round(self.energy_kwh, 3),
            current_a=self.current_a,
            phases=self.phases,
            rfid_tag=self.rfid_tag,
            online=True,
        )

    async def start(self) -> bool:
        if not self.plugged:
            return False
        self.charging = True
        return True

    async def stop(self) -> bool:
        self.charging = False
        return True

    async def set_current(self, amps: float) -> bool:
        self.current_a = max(6.0, min(self.max_current, float(amps)))
        return True

    async def set_phases(self, phases: int) -> bool:
        if phases in (1, 3):
            self.phases = phases
            return True
        return False


class OcppChargerDriver(ChargerDriver):
    STATUS_MAP = {
        "Available": ChargerState.DISCONNECTED,
        "Preparing": ChargerState.READY,
        "Charging": ChargerState.CHARGING,
        "SuspendedEV": ChargerState.PAUSED,
        "SuspendedEVSE": ChargerState.PAUSED,
        "Finishing": ChargerState.PAUSED,
    }

    def __init__(self, ocpp: OcppCentralSystem, cp_id: str, phases: int = 3) -> None:
        self.ocpp = ocpp
        self.cp_id = cp_id
        self.phases = phases

    async def poll(self) -> ChargerTelemetry:
        cp = self.ocpp.points.get(self.cp_id)
        if not cp:
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)
        return ChargerTelemetry(
            state=self.STATUS_MAP.get(cp.status, ChargerState.UNKNOWN),
            power_w=cp.power_w,
            energy_kwh=cp.energy_kwh,
            current_a=cp.current_limit_a,
            phases=self.phases,
            rfid_tag=cp.id_tag,
            online=True,
        )

    async def start(self) -> bool:
        return await self.ocpp.remote_start(self.cp_id)

    async def stop(self) -> bool:
        return await self.ocpp.remote_stop(self.cp_id)

    async def set_current(self, amps: float) -> bool:
        return await self.ocpp.set_current(self.cp_id, amps)


class GoeChargerDriver(ChargerDriver):
    """Local HTTP v2 API driver for go-eCharger / Fronius Wattpilot (supports 1P<->3P & 6-32 A)."""

    def __init__(self, host: str, phases: int = 3) -> None:
        self.base = host.rstrip("/") if host.startswith("http") else f"http://{host}"
        self.phases = phases

    async def poll(self) -> ChargerTelemetry:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(f"{self.base}/api/status?filter=car,nrg,amp,frc,wh")
                r.raise_for_status()
                d = r.json()
            car = d.get("car", 0)
            state_map = {1: ChargerState.DISCONNECTED, 2: ChargerState.CHARGING, 3: ChargerState.READY, 4: ChargerState.PAUSED}
            nrg = d.get("nrg") or []
            power_w = float(nrg[11]) if len(nrg) > 11 else 0.0
            return ChargerTelemetry(
                state=state_map.get(car, ChargerState.UNKNOWN),
                power_w=power_w,
                energy_kwh=float(d.get("wh", 0)) / 1000.0,
                current_a=float(d.get("amp", 16)),
                phases=self.phases,
                online=True,
            )
        except Exception as err:
            _LOGGER.debug("go-e poll failed: %s", err)
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)

    async def start(self) -> bool:
        return await self._set("frc=2")

    async def stop(self) -> bool:
        return await self._set("frc=1")

    async def set_current(self, amps: float) -> bool:
        return await self._set(f"amp={int(max(6, min(32, round(amps))))}")

    async def _set(self, query: str) -> bool:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(f"{self.base}/api/set?{query}")
                r.raise_for_status()
                return True
        except Exception as err:
            _LOGGER.warning("go-e command %s failed: %s", query, err)
            return False


class HaBridgeChargerDriver(ChargerDriver):
    """Controls any charger already configured in Home Assistant (Zaptec, Easee, Wallbox, Monta, Switch)."""

    def __init__(self, ha_url: str, ha_token: str, cfg: dict[str, Any], phases: int = 3) -> None:
        self.ha_url = ha_url.rstrip("/")
        self.ha_token = ha_token
        self.cfg = cfg
        self.phases = phases

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.ha_token}", "Content-Type": "application/json"}

    async def _get_state(self, client: httpx.AsyncClient, entity_id: str | None) -> str | None:
        if not entity_id or not self.ha_url or not self.ha_token:
            return None
        r = await client.get(f"{self.ha_url}/api/states/{entity_id}", headers=self._headers())
        if r.status_code != 200:
            return None
        return r.json().get("state")

    async def poll(self) -> ChargerTelemetry:
        if not self.ha_url or not self.ha_token:
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                mode = await self._get_state(client, self.cfg.get("mode_entity"))
                sw = await self._get_state(client, self.cfg.get("switch_entity"))
                pwr = await self._get_state(client, self.cfg.get("power_entity"))
                nrg = await self._get_state(client, self.cfg.get("energy_entity"))
                cur = await self._get_state(client, self.cfg.get("current_entity"))
            zmap = {
                "disconnected": ChargerState.DISCONNECTED,
                "connected_requesting": ChargerState.READY,
                "connected_charging": ChargerState.CHARGING,
                "connected_finished": ChargerState.PAUSED,
            }
            if mode in zmap:
                st = zmap[mode]
            elif sw == "on":
                st = ChargerState.CHARGING
            elif sw == "off":
                st = ChargerState.PAUSED
            else:
                st = ChargerState.UNKNOWN
            power_w = float(pwr) if pwr and pwr not in ("unknown", "unavailable") else 0.0
            if 0 < power_w < 50:  # kW -> W heuristic when sensor reports kW
                power_w *= 1000.0
            energy_kwh = float(nrg) if nrg and nrg not in ("unknown", "unavailable") else 0.0
            current_a = float(cur) if cur and cur not in ("unknown", "unavailable") else 16.0
            return ChargerTelemetry(state=st, power_w=power_w, energy_kwh=energy_kwh, current_a=current_a, phases=self.phases, online=True)
        except Exception as err:
            _LOGGER.debug("HA bridge charger poll failed: %s", err)
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)

    async def start(self) -> bool:
        return await self._ha_service("switch", "turn_on", self.cfg.get("switch_entity"))

    async def stop(self) -> bool:
        return await self._ha_service("switch", "turn_off", self.cfg.get("switch_entity"))

    async def set_current(self, amps: float) -> bool:
        ent = self.cfg.get("current_entity")
        if not ent:
            return False
        return await self._ha_service("number", "set_value", ent, {"value": int(round(amps))})

    async def _ha_service(self, domain: str, service: str, entity_id: str | None, extra: dict | None = None) -> bool:
        if not entity_id or not self.ha_url or not self.ha_token:
            return False
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.post(
                    f"{self.ha_url}/api/services/{domain}/{service}",
                    headers=self._headers(),
                    json={"entity_id": entity_id, **(extra or {})},
                )
                r.raise_for_status()
                return True
        except Exception as err:
            _LOGGER.warning("HA bridge service %s.%s failed: %s", domain, service, err)
            return False


# Command ids from api.zaptec.com (/api/constants "Commands"; the public sendCommand supports 102, 200, 506, 507, 10001).
ZAPTEC_COMMANDS = {
    102: "RestartCharger",
    200: "UpgradeFirmware",
    501: "StartCharging",
    502: "StopCharging",
    506: "StopChargingFinal",
    507: "ResumeCharging",
    10001: "DeauthorizeAndStop",
}


class ZaptecChargerDriver(ChargerDriver):
    """Native Zaptec Cloud API driver (free, no sponsor token required).

    Supports OAuth2 password login, auto-discovery of chargers, live telemetry,
    start/stop, current control, and 1P<->3P phase switching.
    """

    BASE_URL = "https://api.zaptec.com"

    def __init__(self, cfg: dict[str, Any], phases: int = 3) -> None:
        self.cfg = cfg or {}
        self.charger_id = str(self.cfg.get("id") or self.cfg.get("charger_id") or "")
        self.user = str(self.cfg.get("user") or self.cfg.get("username") or "")
        self.password = str(self.cfg.get("password") or "")
        self.phases = phases
        self._token = ""
        self._token_exp = 0.0
        self._mode = ""  # Last ChargerOperationMode (StateId 710)
        self.last_error = ""
        # Safety (9 Dec 2026): never act on stale cloud data, back off while the cloud cannot be reached.
        self._online = True  # Zaptec StateId -2 (IsOnline) of the last good poll
        self._fail_count = 0
        self._next_poll_at = 0.0
        self._setpoint: float | None = None  # StateId 510 (charger max current) or our last accepted setting

    async def _ensure_token(self, client: httpx.AsyncClient) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        r = await client.post(
            f"{self.BASE_URL}/oauth/token",
            data={
                "grant_type": "password",
                "username": self.user,
                "password": self.password,
            },
        )
        r.raise_for_status()
        d = r.json()
        self._token = str(d.get("access_token") or "")
        self._token_exp = time.time() + float(d.get("expires_in", 3600))
        return self._token

    @classmethod
    async def discover(cls, user: str, password: str) -> list[dict[str, Any]]:
        drv = cls({"user": user, "password": password})
        async with httpx.AsyncClient(timeout=15.0) as client:
            tok = await drv._ensure_token(client)
            r = await client.get(
                f"{cls.BASE_URL}/api/chargers",
                headers={"Authorization": f"Bearer {tok}"},
            )
            r.raise_for_status()
            rows = r.json().get("Data") or []
            return [
                {
                    "id": c.get("Id", ""),
                    "name": c.get("Name") or c.get("DeviceId") or "Zaptec",
                    "serial": c.get("DeviceId", ""),
                    "online": bool(c.get("IsOnline")),
                }
                for c in rows
            ]

    POLL_BACKOFF_MAX_S = 120.0

    def _refuse_offline(self, command: str) -> bool:
        """True (and logged) when a command must not be sent: the charger is not reachable through the cloud.
        Zaptec keeps settings for an offline charger and pushes them on reconnect, so nothing is queued then."""
        if self._online and self._fail_count == 0:
            return False
        event("command", f"Zaptec {command} ikke sendt: laderen er offline/ukendt", level=logging.WARNING,
              target="charger", charger_id=self.charger_id, command=command, ok=False, skipped="offline",
              error=self.last_error)
        return True

    async def poll(self) -> ChargerTelemetry:
        if not self.charger_id or not self.user or not self.password:
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)
        if self._fail_count and time.time() < self._next_poll_at:
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False, raw_mode="backoff")
        # Gentle on Zaptec's cloud (the same account is often used by Home Assistant's Zaptec integration too):
        # a full state read every 30 s while a car is connected, every 2 min while nothing is, and 10 s after a
        # command of ours so its effect is seen quickly. In between the last reading is reused.
        cached = getattr(self, "_cached_tel", None)
        if cached is not None and time.time() < getattr(self, "_next_regular_poll", 0.0):
            return cached
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.get(
                    f"{self.BASE_URL}/api/chargers/{self.charger_id}/state",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                if r.status_code == 401:
                    self._token = ""  # revoked or expired early: log in again on the next poll
                if r.status_code == 429:
                    try:
                        wait_s = float(r.headers.get("Retry-After") or 120)
                    except (TypeError, ValueError):
                        wait_s = 120.0
                    self._fail_count += 1
                    self._next_poll_at = time.time() + max(60.0, min(wait_s, 900.0))
                    self.last_error = f"Zaptec beder os vente (429) i {int(max(60.0, min(wait_s, 900.0)))} s"
                    event("charger_state", "Zaptec: for mange forespørgsler (429) – venter", level=logging.WARNING,
                          charger_id=self.charger_id, retry_after_s=wait_s)
                    self._cached_tel = None
                    return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False, raw_mode="ratelimit")
                r.raise_for_status()
                rows = [item for item in r.json() if "StateId" in item]
                obs = {int(item["StateId"]): item.get("ValueAsString") for item in rows}
                stamps = {int(item["StateId"]): _zaptec_ts(item.get("Timestamp")) for item in rows}
            mode = str(obs.get(710) or "")
            self._fail_count = 0
            self._next_poll_at = 0.0
            self._last_obs, self._last_obs_at = obs, time.time()  # the Zaptec page shows these (no extra request)
            try:
                self._setpoint = float(obs[510]) if obs.get(510) not in (None, "") else self._setpoint
            except (TypeError, ValueError):
                pass
            # StateId -2 = IsOnline. While the charger is offline the cloud keeps returning its last values
            # (8-9 Dec 2026: "charging, 10.8 kW" for 2.5 h after the charger lost its connection on the 4G backup line).
            online_flag = str(obs.get(-2, "1")).strip().lower()
            self._online = online_flag not in ("0", "false")
            if not self._online:
                self._cached_tel = None
                self._next_regular_poll = time.time() + 120.0
                self.last_error = "Laderen er offline i Zaptec-skyen; data er gamle"
                return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False, raw_mode=f"{mode}/offline",
                                        setpoint_a=self._setpoint)
            self.last_error = ""
            self._mode = mode
            mode_map = {
                "1": ChargerState.DISCONNECTED,
                "2": ChargerState.READY,
                "3": ChargerState.CHARGING,
                "5": ChargerState.PAUSED,
            }
            st = mode_map.get(mode, ChargerState.UNKNOWN)
            power_w = float(obs.get(513) or 0.0)
            energy_kwh = float(obs.get(553) or 0.0)
            c1 = float(obs.get(507) or 0.0)
            c2 = float(obs.get(508) or 0.0)
            c3 = float(obs.get(509) or 0.0)
            max_phase_a = max(c1, c2, c3)
            # Zaptec Cloud can keep mode=3 (Connected_Charging) with 0 W / <0.5 A after StopChargingFinal (502)
            # or while waiting for the car. Treat zero-power mode=3 as PAUSED so the controller reliably restarts.
            if st == ChargerState.CHARGING and power_w < 50.0 and max_phase_a < 0.5:
                st = ChargerState.PAUSED
            cur_a = max_phase_a if max_phase_a >= 0.5 else (0.0 if st != ChargerState.CHARGING else float(obs.get(510) or 16.0))
            rfid = None  # StateId 809 is signal strength (e.g. "-50.000"), not an RFID tag
            self._next_regular_poll = time.time() + (120.0 if st == ChargerState.DISCONNECTED else 30.0)
            self._cached_tel = ChargerTelemetry(
                state=st,
                power_w=round(power_w, 1),
                energy_kwh=round(energy_kwh, 3),
                current_a=round(cur_a, 1),
                phases=self.phases,
                rfid_tag=str(rfid) if rfid else None,
                online=True,
                raw_mode=mode,
                setpoint_a=self._setpoint,
                warnings=_int(obs.get(804)),
                # the newest of the charger's own power/energy/mode reports (not IsOnline, which the cloud sets)
                data_at=max((t for k, t in stamps.items() if k in (513, 553, 507, 508, 509, 710) and t), default=None),
                session_id=(str(obs.get(721) or "").strip() or None),
            )
            return self._cached_tel
        except Exception as err:
            self._cached_tel = None
            self.last_error = f"{err.__class__.__name__}: {err}"[:300]
            self._fail_count += 1
            delay = min(self.POLL_BACKOFF_MAX_S, 10.0 * (2 ** min(self._fail_count - 1, 4)))
            self._next_poll_at = time.time() + delay
            _LOGGER.debug("Zaptec poll failed (%d, next try in %.0f s): %s", self._fail_count, delay, err)
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False, raw_mode="error")

    async def start(self) -> bool:
        """One gentle command that fits the charger's mode – never a stop/deauthorise as part of a start.

        mode 2 (Connected_Requesting): authorise the session.  mode 5 (Connected_Finished after our 506): 507
        ResumeCharging.  mode 3 (Connected_Charging): already authorised and offering current; the car decides, so
        nothing is sent.  The old escalation 507 -> 501 -> 10001 (DeauthorizeAndStop) + authorise, repeated every
        20 s by the watchdog, ended and re-created the session every ~4.5 min on 9 Dec 2026 and kept EnerGitte in a
        charging fault until it was unplugged (22 empty sessions 04:43-06:15).
        """
        if self._refuse_offline("start"):
            return False
        if self._mode == "2":
            return await self._authorize_charge()
        if self._mode == "5":
            return await self._send_command(507)
        if self._mode == "3" and getattr(self, "_last_cmd", None) == 506:
            # The cloud can keep showing mode 3 (0 W) after our final stop; then the charger needs the resume.
            return await self._send_command(507)
        if self._mode == "3":
            event("command", "Zaptec start: allerede autoriseret og tilbyder strøm – intet sendt", target="charger",
                  charger_id=self.charger_id, command="start", ok=True, skipped="already_charging_mode", mode_before="3")
            return True
        event("command", f"Zaptec start ikke sendt i tilstand {self._mode or 'ukendt'}", level=logging.WARNING,
              target="charger", charger_id=self.charger_id, command="start", ok=False, skipped="mode", mode_before=self._mode)
        return False

    async def stop(self) -> bool:
        """506 StopChargingFinal only. 502 (StopCharging) is not final – the charger resumed by itself two seconds
        later, so each repeated stop became a stop/start pulse to the car (7 Dec 2026 16:18-16:27, ten pulses,
        then the car went into a charging fault). 10001 ends the session and needs a new authorisation."""
        if self._refuse_offline("stop"):
            return False
        return await self._send_command(506)

    async def _authorize_charge(self) -> bool:
        if not self.charger_id:
            return False
        self._last_cmd = "authorize"
        self._poll_soon()
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.post(
                    f"{self.BASE_URL}/api/chargers/{self.charger_id}/authorizecharge",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                ok = r.status_code in (200, 202, 204)
                if r.status_code == 401:
                    self._token = ""
                event("command", "Zaptec authorizecharge", target="charger", charger_id=self.charger_id, command="authorizecharge",
                      mode_before=self._mode, http_status=r.status_code, ok=ok, response=("" if ok else r.text[:200]))
                if not ok:
                    _LOGGER.warning("Zaptec authorizecharge failed (%s): %s", r.status_code, r.text[:200])
                return ok
        except Exception as err:
            event("command", "Zaptec authorizecharge fejlede", level=logging.WARNING, target="charger", charger_id=self.charger_id,
                  command="authorizecharge", mode_before=self._mode, ok=False, error=f"{err.__class__.__name__}: {err}")
            _LOGGER.warning("Zaptec authorizecharge error: %s", err)
            return False

    def _poll_soon(self) -> None:
        self._next_regular_poll = min(getattr(self, "_next_regular_poll", 0.0), time.time() + 10.0)

    async def _send_command(self, cmd_id: int) -> bool:
        if not self.charger_id:
            return False
        self._last_cmd = cmd_id
        self._poll_soon()
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.post(
                    f"{self.BASE_URL}/api/chargers/{self.charger_id}/sendCommand/{cmd_id}",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                ok = r.status_code in (200, 202, 204)
                if r.status_code == 401:
                    self._token = ""
                event("command", f"Zaptec {ZAPTEC_COMMANDS.get(cmd_id, cmd_id)}", target="charger", charger_id=self.charger_id,
                      command=cmd_id, command_name=ZAPTEC_COMMANDS.get(cmd_id, str(cmd_id)), mode_before=self._mode,
                      http_status=r.status_code, ok=ok, response=("" if ok else r.text[:200]))
                return ok
        except Exception as err:
            event("command", f"Zaptec {ZAPTEC_COMMANDS.get(cmd_id, cmd_id)} fejlede", level=logging.WARNING, target="charger",
                  charger_id=self.charger_id, command=cmd_id, command_name=ZAPTEC_COMMANDS.get(cmd_id, str(cmd_id)),
                  mode_before=self._mode, ok=False, error=f"{err.__class__.__name__}: {err}")
            _LOGGER.warning("Zaptec command %s failed: %s", cmd_id, err)
            return False

    async def set_current(self, amps: float) -> bool:
        if not self.charger_id:
            return False
        amps = round(float(amps), 1)
        if self._setpoint is not None and abs(self._setpoint - amps) < 0.5:
            return True  # already set: maxChargeCurrent is a stored charger setting, never re-written needlessly
        if self._refuse_offline("set_current"):
            return False
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.post(
                    f"{self.BASE_URL}/api/chargers/{self.charger_id}/update",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"maxChargeCurrent": round(float(amps), 1)},
                )
                ok = r.status_code in (200, 202, 204)
                if r.status_code == 401:
                    self._token = ""
                if ok:
                    self._setpoint = amps
                    self._poll_soon()
                event("command", "Zaptec maxChargeCurrent", target="charger", charger_id=self.charger_id, command="set_current",
                      amps=round(float(amps), 1), mode_before=self._mode, http_status=r.status_code, ok=ok,
                      response=("" if ok else r.text[:200]))
                return ok
        except Exception as err:
            event("command", "Zaptec maxChargeCurrent fejlede", level=logging.WARNING, target="charger", charger_id=self.charger_id,
                  command="set_current", amps=round(float(amps), 1), ok=False, error=f"{err.__class__.__name__}: {err}")
            _LOGGER.warning("Zaptec set_current failed: %s", err)
            return False

    async def set_phases(self, phases: int) -> bool:
        if phases not in (1, 3) or not self.charger_id:
            return False
        if phases == self.phases:
            return True  # never re-send a phase change (a switch with the car connected can fault some cars)
        if self._refuse_offline("set_phases"):
            return False
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                # Zaptec Go/Pro phase switching via maxChargePhases
                r = await client.post(
                    f"{self.BASE_URL}/api/chargers/{self.charger_id}/update",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"maxChargePhases": phases},
                )
                event("command", "Zaptec maxChargePhases", target="charger", charger_id=self.charger_id, command="set_phases",
                      phases=phases, http_status=r.status_code, ok=r.status_code in (200, 202, 204))
                if r.status_code in (200, 202, 204):
                    self.phases = phases
                    return True
                return False
        except Exception as err:
            _LOGGER.warning("Zaptec set_phases failed: %s", err)
            return False


    # ------------------------------------------------------------------ the Zaptec page (user commands + read-only info)
    # Commands only through ChargingEngine._charger_cmd (the governor). Never retried here.
    async def restart(self) -> bool:
        """102 RestartCharger: the charger reboots (1-2 min offline); a running charge is interrupted."""
        if self._refuse_offline("restart"):
            return False
        self._cached_tel = None
        return await self._send_command(102)

    async def resume(self) -> bool:
        """507 ResumeCharging (after a 506 stop)."""
        if self._refuse_offline("resume"):
            return False
        return await self._send_command(507)

    async def authorize(self) -> bool:
        if self._refuse_offline("authorize"):
            return False
        return await self._authorize_charge()

    async def deauthorize(self) -> bool:
        """10001 DeauthorizeAndStop: ends the session; a new authorisation is needed to charge again."""
        if self._refuse_offline("deauthorize"):
            return False
        return await self._send_command(10001)

    async def upgrade_firmware(self) -> bool:
        """200 UpgradeFirmware: the charger installs the newest firmware and reboots."""
        if self._refuse_offline("firmware_update"):
            return False
        self._details_at = 0.0
        self._firmware_at = 0.0
        return await self._send_command(200)

    async def set_cable_lock(self, lock: bool) -> bool:
        """Permanent cable lock (setting 151) through the charger's local settings, as Zaptec's own app does."""
        if not self.charger_id or self._refuse_offline("cable_lock"):
            return False
        self._poll_soon()
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.post(
                    f"{self.BASE_URL}/api/chargers/{self.charger_id}/localSettings",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"Cable": {"PermanentLock": bool(lock)}},
                )
                ok = r.status_code in (200, 202, 204)
                if r.status_code == 401:
                    self._token = ""
                event("command", "Zaptec kabellås", target="charger", charger_id=self.charger_id, command="cable_lock",
                      lock=bool(lock), mode_before=self._mode, http_status=r.status_code, ok=ok,
                      response=("" if ok else r.text[:200]))
                return ok
        except Exception as err:
            event("command", "Zaptec kabellås fejlede", level=logging.WARNING, target="charger", charger_id=self.charger_id,
                  command="cable_lock", lock=bool(lock), ok=False, error=f"{err.__class__.__name__}: {err}")
            return False

    DETAILS_TTL_S = 600.0
    FIRMWARE_TTL_S = 3600.0

    async def info(self) -> dict[str, Any]:
        """Read-only facts for the Zaptec page: the last state reading (from the normal poll, no extra request),
        the charger's details (at most every 10 min) and its firmware status (at most every hour)."""
        now = time.time()
        if self.charger_id and self.user and self.password:
            try:
                async with httpx.AsyncClient(timeout=12.0) as client:
                    if now - getattr(self, "_details_at", 0.0) > self.DETAILS_TTL_S:
                        tok = await self._ensure_token(client)
                        r = await client.get(f"{self.BASE_URL}/api/chargers/{self.charger_id}",
                                             headers={"Authorization": f"Bearer {tok}"})
                        if r.status_code == 200:
                            self._details, self._details_at = r.json() or {}, now
                    inst = _pick(getattr(self, "_details", {}) or {}, "installationId")
                    if inst and now - getattr(self, "_firmware_at", 0.0) > self.FIRMWARE_TTL_S:
                        tok = await self._ensure_token(client)
                        r = await client.get(f"{self.BASE_URL}/api/chargerFirmware/installation/{inst}",
                                             headers={"Authorization": f"Bearer {tok}"})
                        if r.status_code == 200:
                            rows = r.json() or []
                            self._firmware = next((x for x in rows if str(_pick(x, "chargerId")) == self.charger_id),
                                                  rows[0] if len(rows) == 1 else {})
                            self._firmware_at = now
            except Exception as err:
                _LOGGER.debug("Zaptec info failed: %s", err)
        return zaptec_info_from(getattr(self, "_last_obs", {}) or {}, getattr(self, "_details", {}) or {},
                                getattr(self, "_firmware", {}) or {}, online=self._online and self._fail_count == 0,
                                obs_at=getattr(self, "_last_obs_at", None), error=self.last_error)


def _int(value: Any) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _pick(d: dict[str, Any], key: str) -> Any:
    """Zaptec answers in camelCase or PascalCase depending on the endpoint."""
    if not isinstance(d, dict):
        return None
    if key in d:
        return d[key]
    return d.get(key[:1].upper() + key[1:])


ZAPTEC_MODES = {"0": "Ukendt", "1": "Ingen bil", "2": "Bil tilsluttet – venter på lov til at lade",
                "3": "Lader (eller klar til at lade)", "5": "Bil tilsluttet – ladningen er stoppet eller færdig"}
# SmartWarnings (api.zaptec.com/api/constants), in plain Danish
ZAPTEC_WARNINGS = {
    1: "Høj luftfugtighed", 2: "Høj temperatur", 4: "For høj temperatur", 8: "Elmåleren svarer ikke",
    16: "Mange genstarter af ladningen", 32: "For høj ladestrøm", 64: "Fejl i signalet til bilen",
    128: "Relæ hænger", 256: "Svagt signal til bilen", 512: "Intern forbindelse svarer ikke", 1024: "Laderen er genstartet",
    2048: "Laderen er slået fra", 4096: "Jordfejl (AC)", 8192: "Jordfejl (DC)", 16384: "Jordfejl (spids)",
    65536: "Jordfejlstest (AC) fejlede", 131072: "Jordfejlstest (DC) fejlede", 262144: "Jordfejlsafbryder fejl",
    524288: "Jordfejlstest tog for lang tid", 1048576: "Forkert intern version", 2097152: "Relæ skiftede uventet",
    4194304: "Ladningen blev nulstillet internt", 8388608: "Kablet melder ikke tilbage", 16777216: "Elmåler-alarm",
    33554432: "Ingen forbindelse til elmåleren", 67108864: "Ingen spænding på fase 1", 134217728: "Ingen spænding på fase 2/3",
    268435456: "Intern vagt slog til", 536870912: "Elmåleren er ikke kalibreret", 1073741824: "MID-måler fejl",
    2147483648: "Styrecomputeren melder fejl", 4294967296: "Opstartsfejl i laderen", 8589934592: "Intern kreds startede ikke",
    17179869184: "Ulovlig fase",
}
# Charger-internal faults a restart can clear: communication and watchdog faults inside the charger. Never safety
# faults (earth fault, welded relay, temperature, voltage) and never signal faults towards the car (car side).
ZAPTEC_RESTARTABLE_WARNINGS = 8 | 512 | 4194304 | 33554432 | 268435456 | 2147483648 | 8589934592
ZAPTEC_CAR_SIDE_WARNINGS = 64 | 256 | 8388608 | 16


def warning_names(bits: int) -> list[str]:
    return [name for bit, name in ZAPTEC_WARNINGS.items() if bits & bit]


def zaptec_info_from(obs: dict[int, Any], details: dict[str, Any], firmware: dict[str, Any], *, online: bool,
                     obs_at: float | None = None, error: str = "") -> dict[str, Any]:
    """The Zaptec page's read-only facts from a state reading (StateId -> value), the charger's details and its
    firmware entry. Pure, so it can be tested and fed with demo data."""
    def f(sid: int) -> float | None:
        return _float(obs.get(sid))

    mode = str(obs.get(710) or "")
    warn = _int(obs.get(804))
    auth_req = _pick(details, "isAuthorizationRequired")
    if auth_req is None and obs.get(120) not in (None, ""):
        auth_req = str(obs.get(120)).strip().lower() in ("1", "true")
    lock = obs.get(151)
    total = _pick(details, "signedMeterValueKwh")  # the charger's total meter (kWh), from its details
    return {
        "online": bool(online),
        "read_at": obs_at,
        "error": error,
        "name": _pick(details, "name") or "",
        "serial": _pick(details, "serialNo") or _pick(details, "deviceId") or "",
        "device_type": _pick(details, "deviceType"),
        "installation": _pick(details, "installationName") or "",
        "mode": mode,
        "mode_text": ZAPTEC_MODES.get(mode, "Ukendt"),
        "final_stop": str(obs.get(718) or "").strip() in ("1", "true", "True"),
        "voltage": [f(501), f(502), f(503)],
        "current": [f(507), f(508), f(509)],
        "power_w": f(513),
        "temperature_c": f(201) if f(201) is not None else f(205),
        "humidity": f(270),
        "max_current_a": f(510),
        "min_current_a": f(511),
        "offered_a": f(708),
        "detected_max_a": f(528),
        "phases": _int(obs.get(512)) or None,
        "cable_lock": None if lock in (None, "") else str(lock).strip().lower() in ("1", "true"),
        "auth_required": auth_req,
        "auth_type": _pick(details, "authenticationType"),
        "session_kwh": f(553),
        "total_kwh": _float(total),
        "firmware": (_pick(firmware, "currentVersion") or obs.get(911) or obs.get(908) or ""),
        "firmware_available": _pick(firmware, "availableVersion") or "",
        "firmware_up_to_date": _pick(firmware, "isUpToDate"),
        "warnings": warn,
        "warning_texts": warning_names(warn),
    }


class EaseeChargerDriver(ChargerDriver):
    """Native Easee Cloud API driver (login, auto-discovery, dynamic current, 1P<->3P)."""

    BASE_URL = "https://api.easee.com/api"

    def __init__(self, cfg: dict[str, Any], phases: int = 3) -> None:
        self.cfg = cfg or {}
        self.charger_id = str(self.cfg.get("charger") or self.cfg.get("id") or "")
        self.user = str(self.cfg.get("user") or self.cfg.get("username") or "")
        self.password = str(self.cfg.get("password") or "")
        self.phases = phases
        self._token = ""
        self._token_exp = 0.0
        self._mode = ""  # Last ChargerOperationMode (StateId 710)
        self._mode5_start_tries = 0

    async def _ensure_token(self, client: httpx.AsyncClient) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        r = await client.post(
            f"{self.BASE_URL}/accounts/login",
            json={"userName": self.user, "password": self.password},
        )
        r.raise_for_status()
        d = r.json()
        self._token = str(d.get("accessToken") or "")
        self._token_exp = time.time() + float(d.get("expiresIn", 3600))
        return self._token

    @classmethod
    async def discover(cls, user: str, password: str) -> list[dict[str, Any]]:
        drv = cls({"user": user, "password": password})
        async with httpx.AsyncClient(timeout=15.0) as client:
            tok = await drv._ensure_token(client)
            r = await client.get(
                f"{cls.BASE_URL}/chargers",
                headers={"Authorization": f"Bearer {tok}"},
            )
            r.raise_for_status()
            rows = r.json() or []
            return [
                {
                    "id": c.get("id", ""),
                    "name": c.get("name") or c.get("id", "Easee"),
                    "serial": c.get("id", ""),
                    "online": True,
                }
                for c in rows
            ]

    async def poll(self) -> ChargerTelemetry:
        if not self.charger_id or not self.user or not self.password:
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.get(
                    f"{self.BASE_URL}/chargers/{self.charger_id}/state",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                r.raise_for_status()
                d = r.json()
            op = int(d.get("chargerOpMode") or 0)
            op_map = {
                1: ChargerState.DISCONNECTED,
                2: ChargerState.PAUSED,
                3: ChargerState.CHARGING,
                4: ChargerState.PAUSED,
                6: ChargerState.READY,
            }
            power_w = float(d.get("totalPower") or 0.0) * 1000.0
            energy_kwh = float(d.get("sessionEnergy") or 0.0)
            cur_a = float(d.get("dynamicChargerCurrent") or 16.0)
            return ChargerTelemetry(
                state=op_map.get(op, ChargerState.UNKNOWN),
                power_w=round(power_w, 1),
                energy_kwh=round(energy_kwh, 3),
                current_a=round(cur_a, 1),
                phases=self.phases,
                online=bool(d.get("isOnline", True)),
            )
        except Exception as err:
            _LOGGER.debug("Easee poll failed: %s", err)
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)

    async def start(self) -> bool:
        return await self._cmd("resume_charging")

    async def stop(self) -> bool:
        return await self._cmd("pause_charging")

    async def _cmd(self, action: str) -> bool:
        if not self.charger_id:
            return False
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.post(
                    f"{self.BASE_URL}/chargers/{self.charger_id}/commands/{action}",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                return r.status_code in (200, 202, 204)
        except Exception as err:
            _LOGGER.warning("Easee %s failed: %s", action, err)
            return False

    async def set_current(self, amps: float) -> bool:
        if not self.charger_id:
            return False
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.post(
                    f"{self.BASE_URL}/chargers/{self.charger_id}/settings",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"dynamicChargerCurrent": int(round(amps))},
                )
                return r.status_code in (200, 202, 204)
        except Exception as err:
            _LOGGER.warning("Easee set_current failed: %s", err)
            return False

    async def set_phases(self, phases: int) -> bool:
        if phases not in (1, 3) or not self.charger_id:
            return False
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                # Easee phaseMode: 1 = locked 1P, 3 = locked 3P
                r = await client.post(
                    f"{self.BASE_URL}/chargers/{self.charger_id}/settings",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"phaseMode": 1 if phases == 1 else 3},
                )
                if r.status_code in (200, 202, 204):
                    self.phases = phases
                    return True
                return False
        except Exception as err:
            _LOGGER.warning("Easee set_phases failed: %s", err)
            return False


class WallboxChargerDriver(ChargerDriver):
    """Native Wallbox Cloud API driver (Pulsar Plus, Copper SB, Commander 2)."""

    BASE_URL = "https://api.wall-box.com"

    def __init__(self, cfg: dict[str, Any], phases: int = 3) -> None:
        self.cfg = cfg or {}
        self.charger_id = str(self.cfg.get("charger") or self.cfg.get("id") or "")
        self.user = str(self.cfg.get("user") or self.cfg.get("username") or "")
        self.password = str(self.cfg.get("password") or "")
        self.phases = phases
        self._token = ""
        self._token_exp = 0.0
        self._mode = ""  # Last ChargerOperationMode (StateId 710)
        self._mode5_start_tries = 0

    async def _ensure_token(self, client: httpx.AsyncClient) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        r = await client.get(
            f"{self.BASE_URL}/auth/token/user",
            auth=(self.user, self.password),
            headers={"Partner": "wallbox"},
        )
        r.raise_for_status()
        self._token = str(r.json().get("jwt") or "")
        self._token_exp = time.time() + 3600
        return self._token

    async def poll(self) -> ChargerTelemetry:
        if not self.charger_id or not self.user or not self.password:
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.get(
                    f"{self.BASE_URL}/chargers/status/{self.charger_id}",
                    headers={"Authorization": f"Bearer {tok}"},
                )
                r.raise_for_status()
                d = r.json()
            sid = int(d.get("status_id") or 0)
            if sid in (193, 194, 195):
                st = ChargerState.CHARGING
            elif sid in (161, 162, 163):
                st = ChargerState.DISCONNECTED
            elif sid in (180, 181, 182, 183, 184, 185, 186, 187, 188, 189):
                st = ChargerState.PAUSED
            else:
                st = ChargerState.READY
            power_w = float(d.get("charging_power") or 0.0) * 1000.0
            energy_kwh = float(d.get("added_energy") or 0.0)
            cur_a = float(d.get("max_charging_current") or 16.0)
            return ChargerTelemetry(state=st, power_w=round(power_w, 1), energy_kwh=round(energy_kwh, 3), current_a=cur_a, phases=self.phases, online=True)
        except Exception as err:
            _LOGGER.debug("Wallbox poll failed: %s", err)
            return ChargerTelemetry(state=ChargerState.UNKNOWN, online=False)

    async def start(self) -> bool:
        return await self._action(1)

    async def stop(self) -> bool:
        return await self._action(2)

    async def _action(self, action_code: int) -> bool:
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.post(
                    f"{self.BASE_URL}/v3/chargers/{self.charger_id}/remote-action",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"action": action_code},
                )
                return r.status_code in (200, 202, 204)
        except Exception:
            return False

    async def set_current(self, amps: float) -> bool:
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                tok = await self._ensure_token(client)
                r = await client.put(
                    f"{self.BASE_URL}/v2/charger/{self.charger_id}",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"maxChargingCurrent": int(round(amps))},
                )
                return r.status_code in (200, 202, 204)
        except Exception:
            return False


async def discover_chargers(driver: str, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    user = str(cfg.get("user") or cfg.get("username") or "")
    password = str(cfg.get("password") or "")
    if driver == "zaptec":
        return await ZaptecChargerDriver.discover(user, password)
    if driver == "easee":
        return await EaseeChargerDriver.discover(user, password)
    return []
