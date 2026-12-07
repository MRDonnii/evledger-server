"""Built-in local OCPP 1.6J WebSocket Central System (port 8887).

Supports 50+ EV chargers (Zaptec, Easee, Wallbox, Alfen, ABB, Garo, Charge Amps, Autel, etc.)
with 100 % local control, RFID tag identification, live MeterValues, and SetChargingProfile (6-32 A).
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import websockets
from websockets.asyncio.server import ServerConnection, serve

_LOGGER = logging.getLogger(__name__)


@dataclass
class OcppChargePoint:
    cp_id: str
    ws: ServerConnection
    status: str = "Available"
    vendor: str = ""
    model: str = ""
    power_w: float = 0.0
    energy_kwh: float = 0.0
    current_limit_a: float = 16.0
    transaction_id: int | None = None
    id_tag: str | None = None
    last_seen: datetime = field(default_factory=lambda: datetime.now(UTC))
    _pending: dict[str, asyncio.Future] = field(default_factory=dict)

    async def call(self, action: str, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        msg_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        try:
            await self.ws.send(json.dumps([2, msg_id, action, payload]))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(msg_id, None)


class OcppCentralSystem:
    def __init__(self, host: str = "0.0.0.0", port: int = 8887) -> None:
        self.host = host
        self.port = port
        self.upstream_url: str = ""
        self.points: dict[str, OcppChargePoint] = {}
        self._server = None
        self._tx_counter = int(datetime.now(UTC).timestamp()) % 100000

    async def start(self) -> None:
        try:
            self._server = await serve(
                self._handle_connection,
                self.host,
                self.port,
                subprotocols=["ocpp1.6"],
                ping_interval=30,
                ping_timeout=30,
            )
            _LOGGER.info("OCPP 1.6J server listening on ws://%s:%s/ocpp/<charger_id>", self.host, self.port)
        except OSError as err:
            _LOGGER.warning("OCPP server could not bind to port %s: %s", self.port, err)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _mirror_upstream(self, upstream_ws: Any, raw: str, action: str) -> None:
        if upstream_ws is None:
            return
        if action not in ("BootNotification", "StatusNotification", "MeterValues", "StartTransaction", "StopTransaction", "Heartbeat", "Authorize"):
            return
        try:
            await upstream_ws.send(raw)
        except Exception as err:
            _LOGGER.debug("OCPP upstream mirror send failed (%s): %s", action, err)

    async def _handle_connection(self, ws: ServerConnection) -> None:
        path = getattr(getattr(ws, "request", None), "path", "") or "/ocpp/default"
        cp_id = path.rstrip("/").split("/")[-1] or "default"
        cp = OcppChargePoint(cp_id=cp_id, ws=ws)
        self.points[cp_id] = cp
        upstream_ws = None
        upstream_drain = None
        if self.upstream_url:
            target = f"{self.upstream_url.rstrip('/')}/{cp_id}"
            try:
                upstream_ws = await websockets.connect(target, subprotocols=["ocpp1.6"], open_timeout=8)
                async def _drain():
                    try:
                        async for _ in upstream_ws:
                            pass
                    except Exception:
                        pass
                upstream_drain = asyncio.create_task(_drain())
                _LOGGER.info("OCPP proxy mirroring %s -> %s", cp_id, target)
            except Exception as err:
                _LOGGER.warning("OCPP upstream proxy connect failed (%s): %s", target, err)
                upstream_ws = None
        _LOGGER.info("OCPP charger connected: %s", cp_id)
        try:
            async for raw in ws:
                cp.last_seen = datetime.now(UTC)
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, list) or len(msg) < 3:
                    continue
                msg_type, msg_id = msg[0], str(msg[1])
                if msg_type == 2 and len(msg) >= 4:
                    action, payload = str(msg[2]), msg[3] if isinstance(msg[3], dict) else {}
                    reply = self._handle_call(cp, action, payload)
                    await ws.send(json.dumps([3, msg_id, reply]))
                    if upstream_ws is not None:
                        asyncio.create_task(self._mirror_upstream(upstream_ws, raw, action))
                elif msg_type == 3:
                    fut = cp._pending.get(msg_id)
                    if fut and not fut.done():
                        fut.set_result(msg[2] if len(msg) > 2 else {})
                elif msg_type == 4:
                    fut = cp._pending.get(msg_id)
                    if fut and not fut.done():
                        fut.set_exception(RuntimeError(f"OCPP CallError: {msg[2:]}"))
        except websockets.ConnectionClosed:
            pass
        finally:
            if upstream_drain:
                upstream_drain.cancel()
            if upstream_ws:
                try:
                    await upstream_ws.close()
                except Exception:
                    pass
            if self.points.get(cp_id) is cp:
                self.points.pop(cp_id, None)
            _LOGGER.info("OCPP charger disconnected: %s", cp_id)

    def _handle_call(self, cp: OcppChargePoint, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        if action == "BootNotification":
            cp.vendor = str(payload.get("chargePointVendor", ""))
            cp.model = str(payload.get("chargePointModel", ""))
            return {"status": "Accepted", "currentTime": now, "interval": 60}
        if action == "Heartbeat":
            return {"currentTime": now}
        if action == "StatusNotification":
            cp.status = str(payload.get("status", "Available"))
            return {}
        if action == "Authorize":
            cp.id_tag = str(payload.get("idTag") or "")
            return {"idTagInfo": {"status": "Accepted"}}
        if action == "StartTransaction":
            self._tx_counter += 1
            cp.transaction_id = self._tx_counter
            cp.id_tag = str(payload.get("idTag") or cp.id_tag or "")
            cp.status = "Charging"
            return {"transactionId": cp.transaction_id, "idTagInfo": {"status": "Accepted"}}
        if action == "StopTransaction":
            cp.transaction_id = None
            cp.power_w = 0.0
            cp.status = "Available"
            return {"idTagInfo": {"status": "Accepted"}}
        if action == "MeterValues":
            for mv in payload.get("meterValue", []):
                for sv in mv.get("sampledValue", []):
                    meas = sv.get("measurand", "Energy.Active.Import.Register")
                    unit = sv.get("unit", "")
                    try:
                        val = float(sv.get("value", 0))
                    except (TypeError, ValueError):
                        continue
                    if "Power.Active.Import" in meas:
                        cp.power_w = val * 1000.0 if unit.lower() == "kw" else val
                    elif "Energy.Active.Import" in meas:
                        cp.energy_kwh = val / 1000.0 if unit.lower() == "wh" else val
            return {}
        return {}

    async def remote_start(self, cp_id: str, id_tag: str = "EVLEDGER") -> bool:
        cp = self.points.get(cp_id)
        if not cp:
            return False
        try:
            res = await cp.call("RemoteStartTransaction", {"connectorId": 1, "idTag": id_tag})
            return res.get("status") == "Accepted"
        except Exception as err:
            _LOGGER.warning("OCPP RemoteStart failed for %s: %s", cp_id, err)
            return False

    async def remote_stop(self, cp_id: str) -> bool:
        cp = self.points.get(cp_id)
        if not cp or cp.transaction_id is None:
            return False
        try:
            res = await cp.call("RemoteStopTransaction", {"transactionId": cp.transaction_id})
            return res.get("status") == "Accepted"
        except Exception as err:
            _LOGGER.warning("OCPP RemoteStop failed for %s: %s", cp_id, err)
            return False

    async def set_current(self, cp_id: str, amps: float) -> bool:
        cp = self.points.get(cp_id)
        if not cp:
            return False
        amps = max(6.0, min(32.0, float(amps)))
        profile = {
            "connectorId": 1,
            "csChargingProfiles": {
                "chargingProfileId": 1,
                "stackLevel": 1,
                "chargingProfilePurpose": "TxDefaultProfile",
                "chargingProfileKind": "Absolute",
                "chargingSchedule": {
                    "chargingRateUnit": "A",
                    "chargingSchedulePeriod": [{"startPeriod": 0, "limit": round(amps, 1)}],
                },
            },
        }
        try:
            res = await cp.call("SetChargingProfile", profile)
            if res.get("status") == "Accepted":
                cp.current_limit_a = amps
                return True
        except Exception as err:
            _LOGGER.warning("OCPP SetChargingProfile failed for %s: %s", cp_id, err)
        return False

    def list_connected(self) -> list[dict[str, Any]]:
        return [
            {
                "cp_id": cp.cp_id,
                "vendor": cp.vendor,
                "model": cp.model,
                "status": cp.status,
                "power_w": round(cp.power_w, 1),
                "energy_kwh": round(cp.energy_kwh, 3),
                "current_limit_a": cp.current_limit_a,
                "id_tag": cp.id_tag,
                "last_seen": cp.last_seen.isoformat(),
            }
            for cp in self.points.values()
        ]
