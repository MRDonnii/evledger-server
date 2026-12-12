"""Time entities for EV Ledger – Smart Charge (Ready by HH:MM)."""
from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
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
    async_add_entities([EvLedgerReadyByTime(coordinator, vid, v["name"]) for vid, v in vehicles.items()])


class EvLedgerReadyByTime(CoordinatorEntity[EvLedgerServerCoordinator], TimeEntity):
    _attr_has_entity_name = True
    _attr_name = "Ready by"
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, coordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_ready_by"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def native_value(self) -> time | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        raw = str(v.get("ready_by") or "07:00") if v else "07:00"
        try:
            hh, mm = map(int, raw.split(":")[:2])
            return time(hh, mm)
        except Exception:
            return time(7, 0)

    async def async_set_value(self, value: time) -> None:
        await self.coordinator.async_patch_vehicle(self._vid, {"ready_by": f"{value.hour:02d}:{value.minute:02d}"})
