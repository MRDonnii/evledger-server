"""Charge mode select entities for EV Ledger – Smart Charge."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .compat import is_v2, known_mode
from .const import CHARGE_MODES, DOMAIN
from .coordinator import EvLedgerServerCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: EvLedgerServerCoordinator = hass.data[DOMAIN][entry.entry_id]
    vehicles = (coordinator.data or {}).get("vehicles") or {}
    async_add_entities([EvLedgerModeSelect(coordinator, vid, v["name"]) for vid, v in vehicles.items()])


class EvLedgerModeSelect(CoordinatorEntity[EvLedgerServerCoordinator], SelectEntity):
    _attr_has_entity_name = True
    _attr_name = "Charge mode"
    _attr_icon = "mdi:ev-station"
    _attr_translation_key = "charge_mode"  # Danish option names (translations)

    @property
    def options(self) -> list[str]:
        data = self.coordinator.data or {}
        site = data.get("site") or {}
        has_solar = bool(site.get("has_solar"))
        if has_solar and not is_v2(data):  # the 2.x server turns the solar choices into Smart
            return CHARGE_MODES
        return [m for m in CHARGE_MODES if m not in ("solar", "solar_cheapest")]

    def __init__(self, coordinator: EvLedgerServerCoordinator, vehicle_id: str, vehicle_name: str) -> None:
        super().__init__(coordinator)
        self._vid = vehicle_id
        self._attr_unique_id = f"{vehicle_id}_charge_mode"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vehicle_id)},
            name=vehicle_name,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def current_option(self) -> str | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        return known_mode(v.get("charge_mode"), self.options) if v else None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_patch_vehicle(self._vid, {"charge_mode": option})
