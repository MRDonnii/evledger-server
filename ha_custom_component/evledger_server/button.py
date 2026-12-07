"""Button entities for EV Ledger Server (Sync vehicle now)."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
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
    async_add_entities([EvLedgerSyncVehicleButton(coordinator, vid, v["name"]) for vid, v in vehicles.items()])


class EvLedgerSyncVehicleButton(CoordinatorEntity[EvLedgerServerCoordinator], ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Sync vehicle"
    _attr_icon = "mdi:car-connected"

    def __init__(self, coordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_sync_vehicle"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger Server",
            model="Smart EV Charging",
        )

    async def async_press(self) -> None:
        await self.coordinator.async_sync_vehicle(self._vid)
