"""GPS Device Tracker entities for EV Ledger Server vehicles."""
from __future__ import annotations

from homeassistant.components.device_tracker import SourceType
from homeassistant.components.device_tracker.config_entry import TrackerEntity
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
    async_add_entities([
        EvLedgerVehicleTracker(coordinator, vid, v["name"])
        for vid, v in vehicles.items()
    ])


class EvLedgerVehicleTracker(CoordinatorEntity[EvLedgerServerCoordinator], TrackerEntity):
    _attr_has_entity_name = True
    _attr_name = "Location"
    _attr_icon = "mdi:car-electric"

    def __init__(self, coordinator: EvLedgerServerCoordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_evl_location"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger Server",
            model="Smart EV Charging",
        )

    @property
    def source_type(self) -> SourceType:
        return SourceType.GPS

    @property
    def latitude(self) -> float | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        tel = (v or {}).get("telemetry") or {}
        lat = tel.get("latitude")
        return float(lat) if lat is not None else None

    @property
    def longitude(self) -> float | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        tel = (v or {}).get("telemetry") or {}
        lon = tel.get("longitude")
        return float(lon) if lon is not None else None

    @property
    def battery_level(self) -> int | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        soc = (v or {}).get("soc")
        return int(round(float(soc))) if soc is not None else None
