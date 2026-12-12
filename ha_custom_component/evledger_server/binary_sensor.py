"""Binary sensor entities for EV Ledger – Smart Charge (charge_now, plugged_in, charging)."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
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
    entities: list[BinarySensorEntity] = []
    for vid, v in vehicles.items():
        name = v["name"]
        entities.extend([
            EvLedgerVehicleBinarySensor(coordinator, vid, name, "charge_now", "Charge now", BinarySensorDeviceClass.BATTERY_CHARGING, "charge_now"),
            EvLedgerVehicleBinarySensor(coordinator, vid, name, "plugged_in", "Plugged in", BinarySensorDeviceClass.PLUG, "plugged"),
            EvLedgerVehicleBinarySensor(coordinator, vid, name, "charging", "Charging", BinarySensorDeviceClass.BATTERY_CHARGING, "charging"),
            EvLedgerVehicleBinarySensor(coordinator, vid, name, "evl_online", "EVL Online", BinarySensorDeviceClass.CONNECTIVITY, "awake"),
        ])
    async_add_entities(entities)


class EvLedgerVehicleBinarySensor(CoordinatorEntity[EvLedgerServerCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, vid: str, vname: str, key: str, name: str, dev_class, field: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._field = field
        self._attr_name = name
        self._attr_unique_id = f"{vid}_{key}"
        self._attr_device_class = dev_class
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data or {}
        v = (data.get("vehicles") or {}).get(self._vid)
        if not v:
            return None
        if self._field == "plugged":
            # Also infer plugged from linked charger state
            for ch in (data.get("chargers") or {}).values():
                if ch.get("active_vehicle_id") == self._vid:
                    return ch.get("state") not in ("disconnected", "unknown", None)
        if self._field == "charging":
            for ch in (data.get("chargers") or {}).values():
                if ch.get("active_vehicle_id") == self._vid:
                    return ch.get("state") == "charging"
        if self._field == "awake":
            return bool((v.get("telemetry") or {}).get("awake", False))
        return bool(v.get(self._field))
