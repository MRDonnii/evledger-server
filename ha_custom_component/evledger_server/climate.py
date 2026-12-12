"""Climate entities for EV Ledger – Smart Charge (Tesla Fleet cabin climate)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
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
        EvLedgerVehicleClimate(coordinator, vid, v["name"])
        for vid, v in vehicles.items()
        if v.get("supports_commands")
    ]
    async_add_entities(entities)


class EvLedgerVehicleClimate(CoordinatorEntity[EvLedgerServerCoordinator], ClimateEntity):
    _attr_has_entity_name = True
    _attr_name = "Climate"
    _attr_icon = "mdi:car-seat-heater"
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT_COOL]
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
    _attr_min_temp = 15.0
    _attr_max_temp = 28.0
    _attr_target_temperature_step = 0.5

    def __init__(self, coordinator: EvLedgerServerCoordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_climate"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    def _tel(self) -> dict[str, Any]:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        return (v or {}).get("telemetry") or {}

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode.HEAT_COOL if self._tel().get("climate_on") else HVACMode.OFF

    @property
    def current_temperature(self) -> float | None:
        val = self._tel().get("inside_temp_c")
        return float(val) if val is not None else None

    @property
    def target_temperature(self) -> float | None:
        val = self._tel().get("climate_target_c")
        return float(val) if val is not None else 21.0

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        cmd = "climate_on" if hvac_mode != HVACMode.OFF else "climate_off"
        await self.coordinator.async_vehicle_command(self._vid, cmd)

    async def async_turn_on(self) -> None:
        await self.coordinator.async_vehicle_command(self._vid, "climate_on")

    async def async_turn_off(self) -> None:
        await self.coordinator.async_vehicle_command(self._vid, "climate_off")

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is not None:
            await self.coordinator.async_vehicle_command(self._vid, "set_temps", {"temp": float(temp)})
