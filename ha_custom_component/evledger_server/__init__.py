"""EV Ledger – Smart Charge Home Assistant integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv

from .const import CONF_API_KEY, CONF_URL, DOMAIN, PLATFORMS
from .coordinator import EvLedgerServerCoordinator

_LOGGER = logging.getLogger(__name__)

PUSH_SCHEMA = vol.Schema({
    vol.Required("vehicle_id"): cv.string,
    vol.Optional("soc"): vol.Coerce(float),
    vol.Optional("plugged"): cv.boolean,
    vol.Optional("charging"): cv.boolean,
})

SUGGEST_SCHEMA = vol.Schema({
    vol.Required("query"): cv.string,
})

ROUTE_SCHEMA = vol.Schema({
    vol.Required("home_address"): cv.string,
    vol.Required("dest_address"): cv.string,
})

SAVE_COMMUTE_SCHEMA = vol.Schema({
    vol.Required("vehicle_id"): cv.string,
    vol.Required("commute_config"): dict,
})

SAVE_TYRES_SCHEMA = vol.Schema({
    vol.Required("action"): cv.string,
}, extra=vol.ALLOW_EXTRA)

PRICE_CHART_SCHEMA = vol.Schema({
    vol.Optional("vehicle_id"): cv.string,
})

VEHICLE_CMD_SCHEMA = vol.Schema({
    vol.Required("vehicle_id"): cv.string,
    vol.Required("command"): cv.string,
    vol.Optional("params"): dict,
})

SAVE_PLAN_SCHEMA = vol.Schema({
    vol.Required("vehicle_id"): cv.string,
    vol.Required("plan"): dict,
})

SET_DRY_RUN_SCHEMA = vol.Schema({
    vol.Required("enabled"): cv.boolean,
})


def _first_coordinator(hass: HomeAssistant) -> EvLedgerServerCoordinator | None:
    coords = list(hass.data.get(DOMAIN, {}).values())
    return coords[0] if coords else None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = EvLedgerServerCoordinator(hass, entry.data[CONF_URL], entry.data[CONF_API_KEY])
    await coordinator.async_config_entry_first_refresh()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def _cheap_fill_action(event: Event) -> None:
        # EV Ledger's push "Fyld op når det er billigt" has the buttons EVL_CHEAP_FILL_YES|<car>|<night> / ..._NO
        parts = str(event.data.get("action") or "").split("|")
        if len(parts) != 3 or parts[0] not in ("EVL_CHEAP_FILL_YES", "EVL_CHEAP_FILL_NO"):
            return
        try:
            await coordinator.async_answer_cheap_fill(parts[1], parts[2], parts[0] == "EVL_CHEAP_FILL_YES")
        except Exception as exc:  # noqa: BLE001 - another server's car, or the server is away
            _LOGGER.debug("EV Ledger cheap fill answer not delivered: %s", exc)

    entry.async_on_unload(hass.bus.async_listen("mobile_app_notification_action", _cheap_fill_action))

    if not hass.services.has_service(DOMAIN, "push_vehicle_state"):
        async def _handle_push(call: ServiceCall) -> None:
            payload = {"vehicles": [{k: v for k, v in call.data.items()}]}
            for coord in hass.data.get(DOMAIN, {}).values():
                await coord.async_push_bridge(payload)

        hass.services.async_register(DOMAIN, "push_vehicle_state", _handle_push, schema=PUSH_SCHEMA)

    if not hass.services.has_service(DOMAIN, "commute_suggest"):
        async def _handle_suggest(call: ServiceCall) -> ServiceResponse:
            coord = _first_coordinator(hass)
            if not coord:
                return {"results": []}
            items = await coord.async_commute_suggest(call.data["query"])
            return {"results": items}

        hass.services.async_register(
            DOMAIN,
            "commute_suggest",
            _handle_suggest,
            schema=SUGGEST_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, "commute_route"):
        async def _handle_route(call: ServiceCall) -> ServiceResponse:
            coord = _first_coordinator(hass)
            if not coord:
                return {"route": {}}
            route = await coord.async_commute_route(call.data["home_address"], call.data["dest_address"])
            return {"route": route}

        hass.services.async_register(
            DOMAIN,
            "commute_route",
            _handle_route,
            schema=ROUTE_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, "save_commute"):
        async def _handle_save_commute(call: ServiceCall) -> None:
            coord = _first_coordinator(hass)
            if coord:
                await coord.async_save_commute(call.data["vehicle_id"], dict(call.data["commute_config"]))

        hass.services.async_register(DOMAIN, "save_commute", _handle_save_commute, schema=SAVE_COMMUTE_SCHEMA)

    if not hass.services.has_service(DOMAIN, "save_tyres"):
        async def _handle_save_tyres(call: ServiceCall) -> None:
            coord = _first_coordinator(hass)
            if coord:
                await coord.async_save_tyres(dict(call.data))

        hass.services.async_register(DOMAIN, "save_tyres", _handle_save_tyres, schema=SAVE_TYRES_SCHEMA)

    if not hass.services.has_service(DOMAIN, "get_price_chart"):
        async def _handle_price_chart(call: ServiceCall) -> ServiceResponse:
            coord = _first_coordinator(hass)
            if not coord:
                return {"slots": []}
            return await coord.async_get_price_chart(call.data.get("vehicle_id"))

        hass.services.async_register(
            DOMAIN,
            "get_price_chart",
            _handle_price_chart,
            schema=PRICE_CHART_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, "vehicle_command"):
        async def _handle_vehicle_command(call: ServiceCall) -> ServiceResponse:
            coord = _first_coordinator(hass)
            if not coord:
                return {"ok": False, "error": "No coordinator"}
            return await coord.async_vehicle_command(
                call.data["vehicle_id"],
                call.data["command"],
                call.data.get("params") or {},
            )

        hass.services.async_register(
            DOMAIN,
            "vehicle_command",
            _handle_vehicle_command,
            schema=VEHICLE_CMD_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, "save_vehicle_plan"):
        async def _handle_save_plan(call: ServiceCall) -> None:
            coord = _first_coordinator(hass)
            if coord:
                await coord.async_save_vehicle_plan(call.data["vehicle_id"], dict(call.data["plan"]))

        hass.services.async_register(DOMAIN, "save_vehicle_plan", _handle_save_plan, schema=SAVE_PLAN_SCHEMA)

    if not hass.services.has_service(DOMAIN, "set_dry_run"):
        async def _handle_set_dry_run(call: ServiceCall) -> None:
            coord = _first_coordinator(hass)
            if coord:
                await coord.async_set_dry_run(bool(call.data["enabled"]))

        hass.services.async_register(DOMAIN, "set_dry_run", _handle_set_dry_run, schema=SET_DRY_RUN_SCHEMA)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unloaded
