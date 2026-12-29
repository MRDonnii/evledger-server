"""Coordinator communicating with the standalone EV Ledger – Smart Charge Docker instance."""
from __future__ import annotations

import asyncio
import logging
import time as time_mod
from collections.abc import Awaitable, Callable
from datetime import timedelta
from functools import wraps
from typing import Any

import aiohttp
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def _raise_server_error(resp: aiohttp.ClientResponse) -> None:
    """Show the server's own Danish explanation instead of a general HTTP error."""
    if resp.status < 400:
        return
    message: Any = None
    try:
        body = await resp.json(content_type=None)
        message = body.get("detail") or body.get("error")
        if isinstance(message, dict):
            message = message.get("message")
    except Exception:  # noqa: BLE001 - no readable body
        pass
    if not isinstance(message, str) or not message.strip():
        message = f"EV Ledger kunne ikke udføre det (fejl {resp.status}). Prøv igen om lidt."
    raise HomeAssistantError(message.strip())


def _friendly(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """A lost connection becomes a plain Danish message instead of "Unknown error"."""

    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await func(*args, **kwargs)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError("EV Ledger svarer ikke lige nu. Prøv igen om lidt.") from err

    return wrapper


class EvLedgerServerCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, url: str, api_key: str) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=15),
        )
        self.base_url = url.rstrip("/")
        self.api_key = api_key
        self._session = async_get_clientsession(hass)
        self._update_cache: dict[str, Any] = {}
        self._update_checked_at: float = 0.0
        self._follow_up: CALLBACK_TYPE | None = None

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            async with self._session.get(
                f"{self.base_url}/api/state",
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 401:
                    raise ConfigEntryAuthFailed("Invalid API key for EV Ledger – Smart Charge")
                resp.raise_for_status()
                state = await resp.json()

            # Also fetch aggregated ledger & trip history summary (best effort)
            try:
                async with self._session.get(
                    f"{self.base_url}/api/history/summary",
                    headers=self._headers(),
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as hresp:
                    if hresp.status == 200:
                        state["history"] = await hresp.json()
            except Exception:
                pass
            # Check GitHub updates via EV Ledger – Smart Charge at most once every 30 min
            now_ts = time_mod.monotonic()
            if not self._update_cache or (now_ts - self._update_checked_at) > 1800:
                try:
                    async with self._session.get(
                        f"{self.base_url}/api/system/update/check",
                        headers=self._headers(),
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as uresp:
                        if uresp.status == 200:
                            self._update_cache = await uresp.json()
                            self._update_checked_at = now_ts
                except Exception:
                    pass
            state["update_info"] = self._update_cache
            return state
        except (UpdateFailed, ConfigEntryAuthFailed):
            raise
        except Exception as err:
            raise UpdateFailed(f"Error communicating with EV Ledger – Smart Charge: {err}") from err

    async def _async_after_command(self, vehicle_id: str | None = None, mode: str | None = None) -> None:
        """Show the result of a press right away instead of at the next poll.

        The server answers before it has made its new plan, so an immediate read still holds the
        old choice. Wait until it shows the chosen mode, and look once more when the charger has reacted.
        """
        if self._follow_up:
            self._follow_up()
            self._follow_up = None
        vehicle = ((self.data or {}).get("vehicles") or {}).get(vehicle_id) if vehicle_id else None
        if mode and isinstance(vehicle, dict):
            vehicle["charge_mode"] = mode  # the server has accepted it
            self.async_update_listeners()
        for _ in range(4):
            await asyncio.sleep(1)
            state = await self._async_read_state()
            if state is None:
                return  # the ordinary poll reports a lost connection
            now = ((state.get("vehicles") or {}).get(vehicle_id) or {}).get("charge_mode") if vehicle_id else None
            if not mode or now == mode or mode in ("solar", "solar_cheapest", "pause"):
                break
        self.async_set_updated_data(state)

        async def _look_again(_now: Any) -> None:
            self._follow_up = None
            await self.async_refresh()

        self._follow_up = async_call_later(self.hass, 6, _look_again)

    async def _async_read_state(self) -> dict[str, Any] | None:
        try:
            return await self._async_update_data()
        except (UpdateFailed, ConfigEntryAuthFailed):
            return None

    async def async_shutdown(self) -> None:
        if self._follow_up:
            self._follow_up()
            self._follow_up = None
        await super().async_shutdown()

    @_friendly
    async def async_patch_vehicle(self, vehicle_id: str, patch: dict[str, Any]) -> None:
        async with self._session.patch(
            f"{self.base_url}/api/vehicles/{vehicle_id}",
            headers=self._headers(),
            json=patch,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            await _raise_server_error(resp)
        await self._async_after_command(vehicle_id, patch.get("charge_mode"))

    @_friendly
    async def async_patch_charger(self, charger_id: str, patch: dict[str, Any]) -> None:
        async with self._session.patch(
            f"{self.base_url}/api/chargers/{charger_id}",
            headers=self._headers(),
            json=patch,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            await _raise_server_error(resp)
        await self._async_after_command()

    @_friendly
    async def async_answer_cheap_fill(self, vehicle_id: str, night: str, yes: bool) -> None:
        """The answer to "Fyld op når det er billigt" (the push's "Ja, lad op" / "Nej tak")."""
        async with self._session.post(
            f"{self.base_url}/api/vehicles/{vehicle_id}/cheap-fill",
            headers=self._headers(),
            json={"night": night, "answer": "yes" if yes else "no"},
            timeout=aiohttp.ClientTimeout(total=25),
        ) as resp:
            await _raise_server_error(resp)
        await self._async_after_command()

    @_friendly
    async def async_sync_vehicle(self, vehicle_id: str) -> None:
        async with self._session.post(
            f"{self.base_url}/api/vehicles/{vehicle_id}/sync",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            await _raise_server_error(resp)
        await self._async_after_command()

    @_friendly
    async def async_vehicle_command(
        self, vehicle_id: str, command: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        async with self._session.post(
            f"{self.base_url}/api/vehicles/{vehicle_id}/command",
            headers=self._headers(),
            json={"command": command, "params": params or {}},
            timeout=aiohttp.ClientTimeout(total=25),
        ) as resp:
            await _raise_server_error(resp)
            data = await resp.json()
        await self._async_after_command()
        return data if isinstance(data, dict) else {"ok": True}

    @_friendly
    async def async_apply_server_update(self) -> dict[str, Any]:
        async with self._session.post(
            f"{self.base_url}/api/system/update/apply",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            await _raise_server_error(resp)
            data = await resp.json()
        self._update_checked_at = 0.0
        return data if isinstance(data, dict) else {"ok": True}

    @_friendly
    async def async_commute_suggest(self, query: str) -> list[dict[str, Any]]:
        async with self._session.get(
            f"{self.base_url}/api/commute/suggest",
            params={"q": query},
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            await _raise_server_error(resp)
            data = await resp.json()
            return data if isinstance(data, list) else []

    @_friendly
    async def async_commute_route(self, home_address: str, dest_address: str) -> dict[str, Any]:
        async with self._session.post(
            f"{self.base_url}/api/commute/route",
            headers=self._headers(),
            json={"home_address": home_address, "dest_address": dest_address},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            await _raise_server_error(resp)
            return await resp.json()

    async def async_save_commute(self, vehicle_id: str, commute_config: dict[str, Any]) -> None:
        await self.async_patch_vehicle(vehicle_id, {"commute_config": commute_config})

    async def async_save_vehicle_plan(self, vehicle_id: str, plan: dict[str, Any]) -> None:
        await self.async_patch_vehicle(vehicle_id, dict(plan))

    @_friendly
    async def async_set_dry_run(self, enabled: bool) -> None:
        async with self._session.put(
            f"{self.base_url}/api/settings",
            headers=self._headers(),
            json={"dry_run": "1" if enabled else "0"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            await _raise_server_error(resp)
        await self._async_after_command()

    @_friendly
    async def async_save_tyres(self, payload: dict[str, Any]) -> None:
        async with self._session.post(
            f"{self.base_url}/api/tyres",
            headers=self._headers(),
            json=payload,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            await _raise_server_error(resp)
        await self._async_after_command()

    async def async_get_price_chart(self, vehicle_id: str | None = None) -> dict[str, Any]:
        async with self._session.get(
            f"{self.base_url}/api/prices",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            await _raise_server_error(resp)
            pdata = await resp.json()
        vehicles = (self.data or {}).get("vehicles") or {}
        v = vehicles.get(vehicle_id) if vehicle_id else (next(iter(vehicles.values()), {}) if vehicles else {})
        return {
            "source": pdata.get("source") or (self.data or {}).get("price_source") or "",
            "currency": pdata.get("currency") or "DKK",
            "slots": pdata.get("slots") or [],
            "soc": v.get("soc"),
            "target_soc": v.get("effective_target_soc") or v.get("target_soc") or 80,
            "blocks": v.get("blocks") or [],
            "charge_mode": v.get("charge_mode") or "smart",
            "ready_by": v.get("ready_by") or "07:00",
        }

    async def async_push_bridge(self, payload: dict[str, Any]) -> None:
        async with self._session.post(
            f"{self.base_url}/api/ha-bridge/push",
            headers=self._headers(),
            json=payload,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            await _raise_server_error(resp)
        await self.async_request_refresh()
