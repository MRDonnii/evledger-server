"""Lock entities for EV Ledger – Smart Charge (Tesla Fleet door lock/unlock)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import EvLedgerServerCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: EvLedgerServerCoordinator = hass.data[DOMAIN][entry.entry_id]
    vehicles = (coordinator.data or {}).get("vehicles") or {}
    entities = [
        EvLedgerVehicleLock(coordinator, vid, v["name"])
        for vid, v in vehicles.items()
        if v.get("supports_commands")
    ]
    async_add_entities(entities)


class EvLedgerVehicleLock(CoordinatorEntity[EvLedgerServerCoordinator], LockEntity):
    _attr_has_entity_name = True
    _attr_name = "Doors"
    _attr_icon = "mdi:car-door-lock"

    def __init__(self, coordinator: EvLedgerServerCoordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_doors_lock"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def is_locked(self) -> bool | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        tel = (v or {}).get("telemetry") or {}
        val = tel.get("locked")
        return bool(val) if val is not None else None

    async def async_lock(self, **kwargs: Any) -> None:
        await self.coordinator.async_vehicle_command(self._vid, "door_lock")

    async def async_unlock(self, **kwargs: Any) -> None:
        await self.coordinator.async_vehicle_command(self._vid, "door_unlock")
