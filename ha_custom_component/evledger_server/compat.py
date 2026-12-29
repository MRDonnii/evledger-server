"""Small helpers so the integration works with both the old and the new (2.x) EV Ledger server."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN

# Status values Home Assistant does not know, and the known value that comes closest.
_STATUS_ALIASES = {
    "pause": "paused",
    "stop": "paused",
    "off": "paused",
    "stopping": "paused",
    "stopped": "paused",
    "stop_failed": "charging_now",
    "disabled": "manual",
    "charging": "charging_now",
    "guest_charging": "charging_now",
    "away_charging": "charging_now",
    "scheduled": "scheduled_charging",
    "complete": "target_reached",
    "finished": "target_reached",
    "disconnected": "not_plugged",
    "price_too_high": "waiting_cheap",
    "waiting_trip": "waiting_cheap",
}


def is_v2(data: dict[str, Any] | None) -> bool:
    """True for the 2.x server, which ignores minimum SoC and the NMC top-up settings."""
    return str((data or {}).get("version") or "").startswith("2.")


def known_mode(mode: Any, options: list[str]) -> str | None:
    """The charge mode as one of the select's options ("pause" is Home Assistant's "off" = Stop)."""
    if not mode:
        return None
    if mode == "pause":
        return "off"
    return mode if mode in options else "smart"


def known_status(status: Any, options: list[str]) -> str | None:
    """The charge status as one of the sensor's options."""
    if not isinstance(status, str) or status in ("", "unknown"):
        return None
    if status in options:
        return status
    return _STATUS_ALIASES.get(status, "idle")


def status_text(item: dict[str, Any]) -> str | None:
    """The server's finished Danish status sentence, when it sends one."""
    text = item.get("status_text")
    if not text and isinstance(item.get("status"), dict):
        text = item["status"].get("text")
    return text or None


def vehicle_history(data: dict[str, Any] | None, vid: str) -> dict[str, Any]:
    """This car's own totals. An older server only sends one common set, which is then used as before."""
    history = (data or {}).get("history") or {}
    per_vehicle = history.get("vehicles")
    if isinstance(per_vehicle, dict):
        return per_vehicle.get(vid) or {}
    return history


def remove_entities(hass: HomeAssistant, platform: str, unique_ids: Iterable[str]) -> None:
    """Remove entities this server no longer uses from the entity registry."""
    registry = er.async_get(hass)
    for unique_id in unique_ids:
        if entity_id := registry.async_get_entity_id(platform, DOMAIN, unique_id):
            registry.async_remove(entity_id)
