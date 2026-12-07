"""Rich sensor entities for EV Ledger Server (site, prices, chargers, vehicles, and ledger stats)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfLength, UnitOfPower, UnitOfPressure, UnitOfSpeed, UnitOfTemperature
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
    data = coordinator.data or {}
    site = data.get("site") or {}
    has_solar = bool(site.get("has_solar"))
    has_battery = bool(site.get("has_battery"))

    entities: list[SensorEntity] = [
        # Core site, price & grid sensors (always relevant)
        EvLedgerSiteSensor(coordinator, entry.entry_id, "price_now", "Electricity price", "DKK/kWh", None, None, "top", "price_now"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "co2_now", "Grid CO2", "g/kWh", None, SensorStateClass.MEASUREMENT, "top", "co2_now"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "grid_power", "Grid power", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "site", "grid_w"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "house_power", "House power", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "site", "house_w"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "charger_total_power", "EV total charging power", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "site", "charger_total_w"),
        # Total EV ledger stats
        EvLedgerSiteSensor(coordinator, entry.entry_id, "ev_energy_today", "EV charging energy today", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "stats", "energy_today_kwh"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "ev_energy_month", "EV charging energy this month", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "stats", "energy_month_kwh"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "ev_energy_year", "EV charging energy this year", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "stats", "energy_year_kwh"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "ev_energy_total", "EV charging energy total", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "stats", "energy_total_kwh"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "ev_cost_today", "EV charging cost today", "DKK", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL, "stats", "cost_today"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "ev_cost_month", "EV charging cost this month", "DKK", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL, "stats", "cost_month"),
        EvLedgerSiteSensor(coordinator, entry.entry_id, "ev_cost_year", "EV charging cost this year", "DKK", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL, "stats", "cost_year"),
    ]
    # Only publish solar sensors when solar is actually configured
    if has_solar:
        entities.extend([
            EvLedgerSiteSensor(coordinator, entry.entry_id, "solar_power", "Solar power", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "site", "pv_w"),
            EvLedgerSiteSensor(coordinator, entry.entry_id, "solar_surplus", "Solar surplus", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "site", "surplus_w"),
            EvLedgerSiteSensor(coordinator, entry.entry_id, "sun_to_car", "Sun to car power", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "site", "sun_to_car_w"),
        ])
    # Only publish home battery sensors when a home battery is actually configured
    if has_battery:
        entities.extend([
            EvLedgerSiteSensor(coordinator, entry.entry_id, "home_battery_soc", "Home battery SoC", PERCENTAGE, SensorDeviceClass.BATTERY, SensorStateClass.MEASUREMENT, "site", "battery_soc"),
            EvLedgerSiteSensor(coordinator, entry.entry_id, "home_battery_power", "Home battery power", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "site", "battery_w"),
        ])

    for cid, ch in (data.get("chargers") or {}).items():
        cname = ch["name"]
        entities.extend([
            EvLedgerChargerSensor(coordinator, cid, cname, "power", "Charge power", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "power_w"),
            EvLedgerChargerSensor(coordinator, cid, cname, "session_energy", "Session energy", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "energy_kwh"),
            EvLedgerChargerSensor(coordinator, cid, cname, "state", "Charger state", None, None, None, "state"),
            EvLedgerChargerSensor(coordinator, cid, cname, "status", "Charging status", None, None, None, "status"),
            EvLedgerChargerSensor(coordinator, cid, cname, "remaining_kwh", "Remaining energy to target", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, None, "remaining_battery_kwh"),
            EvLedgerChargerSensor(coordinator, cid, cname, "estimated_finish", "Estimated finish", None, None, None, "estimated_finish_at"),
            EvLedgerChargerSensor(coordinator, cid, cname, "efficiency_pct", "Charging efficiency", PERCENTAGE, None, SensorStateClass.MEASUREMENT, "efficiency_pct"),
        ])

    for vid, v in (data.get("vehicles") or {}).items():
        name = v["name"]
        entities.extend([
            EvLedgerVehicleSensor(coordinator, vid, name, "soc", "Battery level", PERCENTAGE, SensorDeviceClass.BATTERY, SensorStateClass.MEASUREMENT, "vehicle", "soc"),
            EvLedgerVehicleSensor(coordinator, vid, name, "range_km", "Range", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE, SensorStateClass.MEASUREMENT, "vehicle", "range_km"),
            EvLedgerVehicleSensor(coordinator, vid, name, "charge_status", "Charge status", None, None, None, "vehicle", "charge_status"),
            EvLedgerVehicleSensor(coordinator, vid, name, "plan_target_soc", "Plan target SOC", PERCENTAGE, None, None, "vehicle", "effective_target_soc"),
            EvLedgerVehicleSensor(coordinator, vid, name, "planned_charge_energy", "Planned charge energy", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, None, "vehicle", "planned_kwh"),
            EvLedgerVehicleSensor(coordinator, vid, name, "planned_charge_cost", "Planned charge cost", "DKK", SensorDeviceClass.MONETARY, None, "vehicle", "planned_cost"),
            EvLedgerVehicleSensor(coordinator, vid, name, "next_charge_start", "Next charge start", None, None, None, "vehicle", "next_start"),
            EvLedgerVehicleSensor(coordinator, vid, name, "next_charge_end", "Next charge end", None, None, None, "vehicle", "next_end"),
            EvLedgerVehicleSensor(coordinator, vid, name, "home_charging_power", "Home charging power", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "vpower", "power_w"),
            EvLedgerVehicleSensor(coordinator, vid, name, "energy_today", "Home charging energy today", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "vstats", "energy_today_kwh"),
            EvLedgerVehicleSensor(coordinator, vid, name, "energy_month", "Home charging energy this month", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "vstats", "energy_month_kwh"),
            EvLedgerVehicleSensor(coordinator, vid, name, "energy_total", "Home charging energy", UnitOfEnergy.KILO_WATT_HOUR, SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "vstats", "energy_total_kwh"),
            EvLedgerVehicleSensor(coordinator, vid, name, "cost_today", "Home charging cost today", "DKK", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL, "vstats", "cost_today"),
            EvLedgerVehicleSensor(coordinator, vid, name, "cost_year", "Charging cost this year", "DKK", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL, "vstats", "cost_year"),
            EvLedgerVehicleSensor(coordinator, vid, name, "total_charging_cost", "Total charging cost", "DKK", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL, "vstats", "cost_total"),
            EvLedgerVehicleSensor(coordinator, vid, name, "charges", "Charges", None, None, SensorStateClass.TOTAL_INCREASING, "history", "sessions_count"),
            EvLedgerVehicleSensor(coordinator, vid, name, "trips", "Trips", None, None, SensorStateClass.TOTAL_INCREASING, "history", "trips_count"),
            EvLedgerVehicleSensor(coordinator, vid, name, "total_distance", "Total distance", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE, SensorStateClass.TOTAL_INCREASING, "history", "total_km"),
            EvLedgerVehicleSensor(coordinator, vid, name, "cost_per_km", "Cost per km", "DKK/km", None, None, "history", "cost_per_km"),
            EvLedgerVehicleSensor(coordinator, vid, name, "distance_today", "Distance today", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE, SensorStateClass.TOTAL_INCREASING, "history", "distance_today_km"),
            EvLedgerVehicleSensor(coordinator, vid, name, "charges_needing_price", "Charges needing price", None, None, None, "history", "charges_needing_price"),
            EvLedgerVehicleSensor(coordinator, vid, name, "last_trip", "Last trip", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE, None, "history", "last_trip"),
            EvLedgerVehicleSensor(coordinator, vid, name, "last_charge", "Last charge", "DKK", SensorDeviceClass.MONETARY, None, "history", "last_charge"),
            EvLedgerVehicleSensor(coordinator, vid, name, "monthly_performance", "Monthly performance", PERCENTAGE, None, SensorStateClass.MEASUREMENT, "history", "monthly_performance"),
            EvLedgerVehicleSensor(coordinator, vid, name, "battery_efficiency_score", "Battery efficiency score", PERCENTAGE, None, SensorStateClass.MEASUREMENT, "history", "battery_efficiency_score"),
            EvLedgerVehicleSensor(coordinator, vid, name, "tyres", "Tyres", None, None, None, "history", "tyres_summary"),
            EvLedgerVehicleSensor(coordinator, vid, name, "commute_advisor", "Commute advisor", None, None, None, "vehicle", "commute_advisor"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_last_update", "EVL Last update", None, None, None, "vehicle", "last_api_sync"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_odometer", "EVL Odometer", UnitOfLength.KILOMETERS, SensorDeviceClass.DISTANCE, SensorStateClass.TOTAL_INCREASING, "telemetry", "odometer_km"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_inside_temp", "EVL Inside temperature", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, "telemetry", "inside_temp_c"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_outside_temp", "EVL Outside temperature", UnitOfTemperature.CELSIUS, SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, "telemetry", "outside_temp_c"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_tpms_fl", "EVL TPMS front left", UnitOfPressure.BAR, SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, "telemetry", "tpms_fl"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_tpms_fr", "EVL TPMS front right", UnitOfPressure.BAR, SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, "telemetry", "tpms_fr"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_tpms_rl", "EVL TPMS rear left", UnitOfPressure.BAR, SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, "telemetry", "tpms_rl"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_tpms_rr", "EVL TPMS rear right", UnitOfPressure.BAR, SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, "telemetry", "tpms_rr"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_shift_state", "EVL Shift state", None, None, None, "telemetry", "shift_state"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_charge_rate", "EVL Charge rate", UnitOfSpeed.KILOMETERS_PER_HOUR, SensorDeviceClass.SPEED, SensorStateClass.MEASUREMENT, "telemetry", "charge_rate_kmh"),
            EvLedgerVehicleSensor(coordinator, vid, name, "evl_charger_power", "EVL Charger power", UnitOfPower.KILO_WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, "telemetry", "charger_power_kw"),
        ])
    async_add_entities(entities)


class EvLedgerSiteSensor(CoordinatorEntity[EvLedgerServerCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry_id: str, key: str, name: str, unit: str | None, dev_class, state_class, bucket: str, field: str) -> None:
        super().__init__(coordinator)
        self._bucket = bucket
        self._field = field
        self._attr_name = name
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dev_class
        self._attr_state_class = state_class
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"site_{entry_id}")},
            name="EV Ledger Server",
            manufacturer="EV Ledger Server",
            model="Docker Hub",
        )

    @property
    def native_value(self) -> Any:
        data = self.coordinator.data or {}
        if self._bucket == "top":
            return data.get(self._field)
        if self._bucket == "stats":
            return ((data.get("stats") or {}).get("totals") or {}).get(self._field)
        return (data.get("site") or {}).get(self._field)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self.coordinator.data or {}
        if self._field == "price_now":
            return {"price_source": data.get("price_source"), "currency": data.get("currency", "DKK")}
        if self._field == "battery_soc":
            return {"battery_grid_locked": (data.get("site") or {}).get("battery_grid_locked", False)}
        return None


class EvLedgerChargerSensor(CoordinatorEntity[EvLedgerServerCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, cid: str, cname: str, key: str, name: str, unit: str | None, dev_class, state_class, field: str) -> None:
        super().__init__(coordinator)
        self._cid = cid
        self._field = field
        self._attr_name = name
        self._attr_unique_id = f"chg_{cid}_{key}"
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dev_class
        self._attr_state_class = state_class
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"charger_{cid}")},
            name=cname,
            manufacturer="EV Ledger Server",
            model="EV Charger",
        )

    @property
    def native_value(self) -> Any:
        ch = ((self.coordinator.data or {}).get("chargers") or {}).get(self._cid)
        return ch.get(self._field) if ch else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        ch = ((self.coordinator.data or {}).get("chargers") or {}).get(self._cid)
        if not ch or self._field != "status":
            return None
        return {
            "explain": ch.get("status_explain"),
            "current_a": ch.get("current_a"),
            "active_phases": ch.get("active_phases"),
            "fuse_limit_a": ch.get("fuse_limit_a"),
            "fuse_throttled": ch.get("fuse_throttled"),
            "active_vehicle": ch.get("active_vehicle_name"),
        }


class EvLedgerVehicleSensor(CoordinatorEntity[EvLedgerServerCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, vid: str, vname: str, key: str, name: str, unit: str | None, dev_class, state_class, bucket: str, field: str) -> None:
        super().__init__(coordinator)
        self._vid = vid
        self._bucket = bucket
        self._field = field
        self._attr_name = name
        self._attr_unique_id = f"{vid}_{key}"
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dev_class
        self._attr_state_class = state_class
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, vid)},
            name=vname,
            manufacturer="EV Ledger Server",
            model="Smart EV Charging",
        )

    @property
    def native_value(self) -> Any:
        data = self.coordinator.data or {}
        if self._bucket == "vstats":
            return (((data.get("stats") or {}).get("by_vehicle") or {}).get(self._vid) or {}).get(self._field, 0.0)
        if self._bucket == "vpower":
            for ch in (data.get("chargers") or {}).values():
                if ch.get("active_vehicle_id") == self._vid:
                    return ch.get("power_w", 0.0)
            return 0.0
        if self._bucket == "history":
            h = data.get("history") or {}
            if self._field == "cost_per_km":
                km = float(h.get("total_km") or 0.0)
                cost = float(h.get("total_cost") or 0.0)
                return round(cost / km, 2) if km > 10 else None
            if self._field == "last_trip":
                lt = h.get("last_trip") or {}
                return lt.get("distance_km")
            if self._field == "last_charge":
                lc = h.get("last_charge") or {}
                return lc.get("price")
            if self._field == "tyres_summary":
                ts = h.get("tyres_summary") or {}
                return ts.get("active_name") or "Ikke sat"
            return h.get(self._field)
        v = (data.get("vehicles") or {}).get(self._vid)
        if not v:
            return None
        if self._bucket == "telemetry":
            t = v.get("telemetry") or {}
            if self._field == "odometer_km" and t.get("odometer_km") is None:
                return (data.get("history") or {}).get("odometer_km")
            return t.get(self._field)
        if self._field == "commute_advisor":
            adv = v.get("commute_advice")
            return adv.get("action", "wait") if isinstance(adv, dict) and adv.get("enabled") else "disabled"
        return v.get(self._field)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self.coordinator.data or {}
        if self._bucket == "vstats" and self._field == "cost_year":
            cc = (data.get("history") or {}).get("cost_chart")
            return cc if isinstance(cc, dict) else None
        if self._bucket == "history":
            h = data.get("history") or {}
            if self._field == "last_trip":
                return h.get("last_trip") if isinstance(h.get("last_trip"), dict) else None
            if self._field == "last_charge":
                return h.get("last_charge") if isinstance(h.get("last_charge"), dict) else None
            if self._field == "monthly_performance":
                return {"months": h.get("months") or []}
            if self._field == "tyres_summary":
                return h.get("tyres_summary") if isinstance(h.get("tyres_summary"), dict) else None
            return None
        v = (data.get("vehicles") or {}).get(self._vid)
        if not v:
            return None
        if self._field == "commute_advisor":
            adv = v.get("commute_advice") if isinstance(v.get("commute_advice"), dict) else {}
            cm = v.get("commute_config") if isinstance(v.get("commute_config"), dict) else {}
            return {
                "vehicle_id": self._vid,
                "vehicle_name": v.get("name"),
                "soc": v.get("soc"),
                "enabled": bool(cm.get("enabled")),
                "home_address": cm.get("home_address") or "",
                "dest_address": cm.get("dest_address") or "",
                "commute_days": cm.get("days") if cm.get("days") is not None else [0, 1, 2, 3, 4],
                "base_wh_per_km": cm.get("wh_per_km") or 175,
                "comfort_soc": cm.get("comfort_soc") or 35,
                "preheat_enabled": cm.get("preheat_enabled", True),
                "plan_strategy": v.get("plan_strategy") or "daily",
                "min_soc": v.get("min_soc") if v.get("min_soc") is not None else 20,
                "cheap_price_limit": v.get("cheap_price_limit"),
                "one_time_deadline": v.get("one_time_deadline") or "",
                "one_time_target_soc": v.get("one_time_target_soc"),
                "one_time_active": bool(v.get("one_time_active")),
                "deferred_reason": v.get("deferred_reason") or "",
                "active_schedule_label": v.get("active_schedule_label") or "",
                "ready_by": v.get("ready_by") or "07:00",
                "target_soc": v.get("target_soc") if v.get("target_soc") is not None else 80,
                "session_target_soc": v.get("session_target_soc"),
                "skip_expensive_advice": v.get("skip_expensive_advice"),
                "bonus_soc": v.get("bonus_soc"),
                "priority": v.get("priority") or 1,
                "taper_extra_min": v.get("taper_extra_min") or 0,
                "dry_run": bool(data.get("dry_run")),
                "refund_rate_kr": float(data.get("refund_rate_kr") or 0.89),
                "month_kwh": float(((data.get("stats") or {}).get("energy_month_kwh")) or 0.0),
                "week_plan_enabled": bool(v.get("week_plan_enabled")),
                "week_plan": v.get("week_plan") if isinstance(v.get("week_plan"), dict) else {},
                **adv,
            }
        if self._field != "charge_status":
            return None
        return {
            "charge_mode": v.get("charge_mode"),
            "target_soc": v.get("target_soc"),
            "effective_target_soc": v.get("effective_target_soc"),
            "ready_by": v.get("ready_by"),
            "chemistry": v.get("chemistry"),
            "lfp_calibration_due": v.get("lfp_calibration_due"),
            "planned_kwh": v.get("planned_kwh"),
            "planned_cost": v.get("planned_cost"),
            "next_start": v.get("next_start"),
            "next_end": v.get("next_end"),
            "blocks": v.get("blocks"),
        }
