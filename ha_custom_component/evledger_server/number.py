"""Number entities for EV Ledger – Smart Charge (target SoC, min SoC, price cap, NMC top-up, charger max A)."""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfElectricCurrent, UnitOfTime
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
    entities: list[NumberEntity] = []
    v2 = is_v2(data)
    for vid, v in (data.get("vehicles") or {}).items():
        name = v["name"]
        entities.extend([
            EvLedgerVehicleNumber(coordinator, vid, name, "target_soc", "Target SOC", "target_soc", PERCENTAGE, 30.0, 100.0, 5.0, "mdi:battery-charging-80"),
            EvLedgerVehicleNumber(coordinator, vid, name, "price_cap", "Price cap", "price_cap", "DKK/kWh", 0.0, 10.0, 0.1, "mdi:cash-lock"),
        ])
        if v2:
            # The 2.x server ignores these, so they would only look like they work.
            remove_entities(hass, "number", [f"{vid}_{key}" for key in ("minimum_soc", "top_up_from_level", "top_up_window")])
        else:
            entities.append(EvLedgerVehicleNumber(coordinator, vid, name, "minimum_soc", "Minimum SOC", "min_soc", PERCENTAGE, 10.0, 80.0, 5.0, "mdi:battery-20"))
        if not v2 and str(v.get("chemistry", "")).lower() != "lfp":
            entities.extend([
                EvLedgerVehicleNumber(coordinator, vid, name, "top_up_from_level", "Top-up from level", "top_up_soc", PERCENTAGE, 50.0, 95.0, 5.0, "mdi:battery-arrow-up"),
                EvLedgerVehicleNumber(coordinator, vid, name, "top_up_window", "Top-up window", "top_up_window_h", UnitOfTime.HOURS, 1.0, 8.0, 0.5, "mdi:clock-outline"),
            ])
        if v.get("supports_commands"):
            entities.append(EvLedgerCarChargeLimitNumber(coordinator, vid, name))
    for cid, ch in (data.get("chargers") or {}).items():
        entities.append(EvLedgerChargerMaxCurrentNumber(coordinator, cid, ch["name"]))
    async_add_entities(entities)


class EvLedgerVehicleNumber(CoordinatorEntity[EvLedgerServerCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator, vid: str, vname: str, key: str, name: str, field: str, unit: str, vmin: float, vmax: float, step: float, icon: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._field = field
        self._attr_name = name
        self._attr_unique_id = f"{vid}_{key}"
        self._attr_native_unit_of_measurement = unit
        self._attr_native_min_value = vmin
        self._attr_native_max_value = vmax
        self._attr_native_step = step
        self._attr_icon = icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def native_value(self) -> float | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        val = v.get(self._field) if v else None
        return float(val) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_patch_vehicle(self._vid, {self._field: value})


class EvLedgerChargerMaxCurrentNumber(CoordinatorEntity[EvLedgerServerCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Charging current"
    _attr_icon = "mdi:current-ac"
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_native_min_value = 6.0
    _attr_native_max_value = 32.0
    _attr_native_step = 1.0
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator, cid: str, cname: str) -> None:
        super().__init__(coordinator)
        self._cid = cid
        self._attr_unique_id = f"chg_{cid}_max_current"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"charger_{cid}")},
            name=cname,
            manufacturer="EV Ledger – Smart Charge",
            model="EV Charger",
        )

    @property
    def native_value(self) -> float | None:
        ch = ((self.coordinator.data or {}).get("chargers") or {}).get(self._cid)
        return float(ch["max_current"]) if ch and ch.get("max_current") is not None else None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_patch_charger(self._cid, {"max_current": value})


class EvLedgerCarChargeLimitNumber(CoordinatorEntity[EvLedgerServerCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Car charge limit"
    _attr_icon = "mdi:battery-charging-high"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 50.0
    _attr_native_max_value = 100.0
    _attr_native_step = 5.0
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator: EvLedgerServerCoordinator, vid: str, vname: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._attr_unique_id = f"{vid}_car_charge_limit"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger – Smart Charge",
            model="Smart EV Charging",
        )

    @property
    def native_value(self) -> float | None:
        v = ((self.coordinator.data or {}).get("vehicles") or {}).get(self._vid)
        tel = (v or {}).get("telemetry") or {}
        val = tel.get("charge_limit_soc")
        return float(val) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_vehicle_command(self._vid, "set_charge_limit", {"percent": int(round(value))})
