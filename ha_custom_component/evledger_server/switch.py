"""Switch entities for EV Ledger – Smart Charge (NMC top-up & Charger enable)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .compat import is_v2, remove_entities
from .const import DOMAIN
from .coordinator import EvLedgerServerCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: EvLedgerServerCoordinator = hass.data[DOMAIN][entry.entry_id]
    data = coordinator.data or {}
    entities: list[SwitchEntity] = []
    for vid, v in (data.get("vehicles") or {}).items():
        entities.append(EvLedgerWeekPlanSwitch(coordinator, vid, v["name"]))
        if is_v2(data):
            remove_entities(hass, "switch", [f"{vid}_nmc_top_up"])  # the 2.x server ignores it
        elif str(v.get("chemistry", "")).lower() != "lfp":
            entities.append(EvLedgerNmcTopUpSwitch(coordinator, vid, v["name"]))
        if v.get("supports_commands"):
            entities.append(EvLedgerVehicleCommandSwitch(coordinator, vid, v["name"], "sentry_mode", "Sentry Mode", "sentry_mode", "sentry_on", "sentry_off", "mdi:shield-car"))
            entities.append(EvLedgerVehicleCommandSwitch(coordinator, vid, v["name"], "defrost", "Max defrost", "defrost_on", "defrost_on", "defrost_off", "mdi:car-defrost-front"))
    for cid, ch in (data.get("chargers") or {}).items():
        entities.append(EvLedgerChargerEnabledSwitch(coordinator, cid, ch["name"]))
    async_add_entities(entities)


class EvLedgerWeekPlanSwitch(CoordinatorEntity[EvLedgerServerCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "Week plan"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_week_plan"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def is_on(self) -> bool | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        return bool(v.get("week_plan_enabled")) if v else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_patch_vehicle(self._vid, {"week_plan_enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_patch_vehicle(self._vid, {"week_plan_enabled": False})


class EvLedgerVehicleCommandSwitch(CoordinatorEntity[EvLedgerServerCoordinator], SwitchEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EvLedgerServerCoordinator,
        vid: str,
        vname: str,
        key: str,
        name: str,
        tel_field: str,
        cmd_on: str,
        cmd_off: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._tel_field = tel_field
        self._cmd_on = cmd_on
        self._cmd_off = cmd_off
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{vid}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def is_on(self) -> bool | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        tel = (v or {}).get("telemetry") or {}
        val = tel.get(self._tel_field)
        return bool(val) if val is not None else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_vehicle_command(self._vid, self._cmd_on)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_vehicle_command(self._vid, self._cmd_off)


class EvLedgerNmcTopUpSwitch(CoordinatorEntity[EvLedgerServerCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "Charge the last part just before departure (NMC)"
    _attr_icon = "mdi:battery-heart-variant"

    def __init__(self, coordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_nmc_top_up"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def is_on(self) -> bool | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        return bool(v.get("nmc_top_up")) if v else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_patch_vehicle(self._vid, {"nmc_top_up": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_patch_vehicle(self._vid, {"nmc_top_up": False})


class EvLedgerChargerEnabledSwitch(CoordinatorEntity[EvLedgerServerCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _attr_name = "Charger enabled"
    _attr_icon = "mdi:ev-station"

    def __init__(self, coordinator, cid: str, cname: str) -> None:
        super().__init__(coordinator)
        self._cid = cid
        self._attr_unique_id = f"chg_{cid}_enabled"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"charger_{cid}")},
            name=cname,
            manufacturer="EV Ledger – Smart Charge",
            model="EV Charger",
        )

    @property
    def is_on(self) -> bool | None:
        ch = ((self.coordinator.data or {}).get("chargers") or {}).get(self._cid)
        return bool(ch.get("enabled")) if ch else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_patch_charger(self._cid, {"enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_patch_charger(self._cid, {"enabled": False})
