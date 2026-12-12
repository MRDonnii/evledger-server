"""Button entities for EV Ledger – Smart Charge (Sync vehicle now)."""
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
    entities: list[ButtonEntity] = []
    for vid, v in vehicles.items():
        name = v["name"]
        entities.append(EvLedgerSyncVehicleButton(coordinator, vid, name))
        entities.append(EvLedgerCharge100OnceButton(coordinator, vid, name))
        if v.get("supports_commands"):
            entities.extend([
                EvLedgerVehicleCommandButton(coordinator, vid, name, "wake_up", "Wake up", "wake_up", "mdi:sleep-off"),
                EvLedgerVehicleCommandButton(coordinator, vid, name, "flash_lights", "Flash lights", "flash_lights", "mdi:car-light-high"),
                EvLedgerVehicleCommandButton(coordinator, vid, name, "honk_horn", "Honk horn", "honk_horn", "mdi:bullhorn-outline"),
                EvLedgerVehicleCommandButton(coordinator, vid, name, "open_charge_port", "Open charge port", "open_charge_port", "mdi:ev-plug-tesla"),
                EvLedgerVehicleCommandButton(coordinator, vid, name, "open_frunk", "Open frunk", "open_frunk", "mdi:car-lifted-pickup"),
                EvLedgerVehicleCommandButton(coordinator, vid, name, "open_trunk", "Open trunk", "open_trunk", "mdi:car-back"),
            ])
    async_add_entities(entities)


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
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    async def async_press(self) -> None:
        await self.coordinator.async_sync_vehicle(self._vid)


class EvLedgerCharge100OnceButton(CoordinatorEntity[EvLedgerServerCoordinator], ButtonEntity):
    _attr_has_entity_name = True
    _attr_name = "Lad til 100 % denne gang"
    _attr_icon = "mdi:battery-charging-100"

    def __init__(self, coordinator: EvLedgerServerCoordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_charge_to_100_once"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    async def async_press(self) -> None:
        await self.coordinator.async_patch_vehicle(
            self._vid, {"session_target_soc": 100.0, "plan_strategy": "daily"}
        )


class EvLedgerVehicleCommandButton(CoordinatorEntity[EvLedgerServerCoordinator], ButtonEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: EvLedgerServerCoordinator, vid: str, vname: str, key: str, name: str, command: str, icon: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._command = command
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{vid}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    async def async_press(self) -> None:
        await self.coordinator.async_vehicle_command(self._vid, self._command)
