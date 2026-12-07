"""Solar, home battery, and grid/phase meter drivers.

Supports:
- Simulator
- Shelly Pro 3EM / 3EM (local HTTP)
- HomeWizard Wi-Fi P1 Meter (local HTTP)
- Fronius Solar API v1 (local HTTP)
- Huawei SUN2000 / EMMA / Luna2000 (Modbus TCP + battery grid-charge lock)
- SunSpec / Generic Inverter (Modbus TCP: Fronius, SMA, SolarEdge, Sungrow, GoodWe, Growatt, Deye, Kostal)
- Home Assistant Bridge
"""
from __future__ import annotations

import logging
import struct
from dataclasses import dataclass
from typing import Any

import httpx

try:
    from pymodbus.client import AsyncModbusTcpClient
except ImportError:
    AsyncModbusTcpClient = None  # type: ignore

_LOGGER = logging.getLogger(__name__)


@dataclass
class SiteTelemetry:
    grid_w: float | None = None          # + import, - export
    pv_w: float = 0.0
    house_w: float = 0.0
    battery_w: float | None = None       # + charging, - discharging
    battery_soc: float | None = None
    phase_a: tuple[float, float, float] | None = None  # L1, L2, L3 amps for main fuse load balancing
    online: bool = True


class SolarMeterDriver:
    async def poll(self, charger_power_w: float = 0.0) -> SiteTelemetry:
        raise NotImplementedError

    async def set_battery_grid_lock(self, locked: bool) -> bool:
        """Prevent home battery from discharging into EV during grid charging."""
        return False


class SimulatorSolarDriver(SolarMeterDriver):
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.pv_w = float(cfg.get("pv_w", 6200.0))
        self.house_w = float(cfg.get("house_w", 1100.0))
        self.battery_w = float(cfg.get("battery_w", 0.0))
        self.battery_soc = float(cfg.get("battery_soc", 78.0))

    async def poll(self, charger_power_w: float = 0.0) -> SiteTelemetry:
        # grid_w = house + charger + battery_charging - pv (+ import, - export)
        grid_w = self.house_w + charger_power_w + self.battery_w - self.pv_w
        per_phase_a = max(0.0, (self.house_w + charger_power_w) / (3.0 * 230.0))
        return SiteTelemetry(
            grid_w=round(grid_w, 1),
            pv_w=round(self.pv_w, 1),
            house_w=round(self.house_w, 1),
            battery_w=round(self.battery_w, 1),
            battery_soc=round(self.battery_soc, 1),
            phase_a=(round(per_phase_a, 1), round(per_phase_a, 1), round(per_phase_a, 1)),
            online=True,
        )


class Shelly3EMDriver(SolarMeterDriver):
    """Local HTTP driver for Shelly Pro 3EM / 3EM (grid power + L1/L2/L3 amps, supports Gen2 Digest Auth)."""

    def __init__(self, host: str, username: str = "admin", password: str = "") -> None:
        self.base = host.rstrip("/") if host.startswith("http") else f"http://{host}"
        self.username = username or "admin"
        self.password = password or ""

    async def poll(self, charger_power_w: float = 0.0) -> SiteTelemetry:
        try:
            auth = httpx.DigestAuth(self.username, self.password) if self.password else None
            async with httpx.AsyncClient(timeout=5.0, auth=auth) as client:
                r = await client.get(f"{self.base}/rpc/EM.GetStatus?id=0")
                r.raise_for_status()
                d = r.json()
            grid_w = float(d.get("total_act_power", 0.0))
            l1 = abs(float(d.get("a_current", 0.0)))
            l2 = abs(float(d.get("b_current", 0.0)))
            l3 = abs(float(d.get("c_current", 0.0)))
            house_w = max(0.0, grid_w - charger_power_w)
            return SiteTelemetry(grid_w=round(grid_w, 1), house_w=round(house_w, 1), phase_a=(round(l1, 1), round(l2, 1), round(l3, 1)), online=True)
        except Exception as err:
            _LOGGER.debug("Shelly 3EM poll failed: %s", err)
            return SiteTelemetry(online=False)


class HaBridgeSolarDriver(SolarMeterDriver):
    """Reads grid, PV, home battery, and optional phase-current sensors from Home Assistant."""

    def __init__(self, ha_url: str, ha_token: str, cfg: dict[str, Any]) -> None:
        self.ha_url = ha_url.rstrip("/")
        self.ha_token = ha_token
        self.cfg = cfg

    async def _num(self, client: httpx.AsyncClient, entity_id: str | None, to_watts: bool = True) -> float | None:
        if not entity_id or not self.ha_url or not self.ha_token:
            return None
        r = await client.get(
            f"{self.ha_url}/api/states/{entity_id}",
            headers={"Authorization": f"Bearer {self.ha_token}"},
        )
        if r.status_code != 200:
            return None
        data = r.json()
        raw = data.get("state")
        if raw in (None, "unknown", "unavailable", ""):
            return None
        val = float(raw)
        unit = str(data.get("attributes", {}).get("unit_of_measurement", "")).lower()
        if to_watts and unit == "kw":
            val *= 1000.0
        return val

    async def poll(self, charger_power_w: float = 0.0) -> SiteTelemetry:
        if not self.ha_url or not self.ha_token:
            return SiteTelemetry(online=False)
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                grid_w = await self._num(client, self.cfg.get("grid_entity"))
                if grid_w is not None and self.cfg.get("grid_invert"):
                    grid_w = -grid_w
                pv_w = (await self._num(client, self.cfg.get("pv_entity"))) or 0.0
                batt_w = await self._num(client, self.cfg.get("battery_power_entity"))
                if batt_w is not None and self.cfg.get("battery_invert"):
                    batt_w = -batt_w
                batt_soc = await self._num(client, self.cfg.get("battery_soc_entity"), to_watts=False)
                l1 = await self._num(client, self.cfg.get("l1_entity"), to_watts=False)
                l2 = await self._num(client, self.cfg.get("l2_entity"), to_watts=False)
                l3 = await self._num(client, self.cfg.get("l3_entity"), to_watts=False)
            phases = (l1, l2, l3) if (l1 is not None and l2 is not None and l3 is not None) else None
            house_w = max(0.0, (grid_w or 0.0) + pv_w - charger_power_w - (batt_w or 0.0))
            return SiteTelemetry(
                grid_w=grid_w,
                pv_w=pv_w,
                house_w=round(house_w, 1),
                battery_w=batt_w,
                battery_soc=batt_soc,
                phase_a=phases,
                online=grid_w is not None,
            )
        except Exception as err:
            _LOGGER.debug("HA bridge solar poll failed: %s", err)
            return SiteTelemetry(online=False)


class FroniusHttpDriver(SolarMeterDriver):
    """Local Fronius Solar API v1 (GEN24, Symo, Primo, Smart Meter)."""

    def __init__(self, host: str) -> None:
        self.base = host.rstrip("/") if host.startswith("http") else f"http://{host}"

    async def poll(self, charger_power_w: float = 0.0) -> SiteTelemetry:
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                r = await client.get(f"{self.base}/solar_api/v1/GetPowerFlowRealtimeData.fcgi")
                r.raise_for_status()
                site = (r.json().get("Body", {}).get("Data", {}).get("Site") or {})
                invs = (r.json().get("Body", {}).get("Data", {}).get("Inverters") or {})
            grid_w = float(site.get("P_Grid") or 0.0)
            pv_w = max(0.0, float(site.get("P_PV") or 0.0))
            # Fronius P_Akku: + discharging, - charging -> invert to our convention (+ charging, - discharging)
            batt_raw = site.get("P_Akku")
            batt_w = -float(batt_raw) if batt_raw is not None else None
            soc = None
            for inv in invs.values():
                if isinstance(inv, dict) and inv.get("SOC") is not None:
                    soc = float(inv["SOC"])
                    break
            house_w = max(0.0, grid_w + pv_w - charger_power_w - (batt_w or 0.0))
            return SiteTelemetry(grid_w=round(grid_w, 1), pv_w=round(pv_w, 1), house_w=round(house_w, 1), battery_w=batt_w, battery_soc=soc, online=True)
        except Exception as err:
            _LOGGER.debug("Fronius HTTP poll failed: %s", err)
            return SiteTelemetry(online=False)


class HomeWizardP1Driver(SolarMeterDriver):
    """Local HomeWizard Wi-Fi P1 Meter (grid power + L1/L2/L3 phase amps)."""

    def __init__(self, host: str) -> None:
        self.base = host.rstrip("/") if host.startswith("http") else f"http://{host}"

    async def poll(self, charger_power_w: float = 0.0) -> SiteTelemetry:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(f"{self.base}/api/v1/data")
                r.raise_for_status()
                d = r.json()
            grid_w = float(d.get("active_power_w", 0.0))
            l1 = abs(float(d.get("active_current_l1_a") or 0.0))
            l2 = abs(float(d.get("active_current_l2_a") or 0.0))
            l3 = abs(float(d.get("active_current_l3_a") or 0.0))
            phases = (l1, l2, l3) if (l1 or l2 or l3) else None
            return SiteTelemetry(grid_w=grid_w, phase_a=phases, online=True)
        except Exception as err:
            _LOGGER.debug("HomeWizard P1 poll failed: %s", err)
            return SiteTelemetry(online=False)


def _regs_to_i32(regs: list[int]) -> int:
    raw = struct.pack(">HH", regs[0] & 0xFFFF, regs[1] & 0xFFFF)
    return struct.unpack(">i", raw)[0]


def _regs_to_i16(reg: int) -> int:
    return reg - 65536 if reg >= 32768 else reg


class ModbusHuaweiDriver(SolarMeterDriver):
    """Direct Modbus TCP driver for Huawei SUN2000 / EMMA / Luna2000 battery.

    Registers (Huawei SUN2000 V3 Modbus spec):
      - 32080 (i32, W): Inverter Active Power (PV+Battery AC output)
      - 37113 (i32, W): Power Meter Active Power (+ export, - import -> inverted to EV Ledger convention)
      - 37001 (i32, W): Luna2000 Battery Charge/Discharge Power (+ charging, - discharging)
      - 37004 (u16, 0.1%): Luna2000 Battery SoC
      - 47086 (u16): Working Mode / Grid-Charge Lock (0 = Maximise self consumption, 5 = TOU / lock discharge)
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.host = str(cfg.get("host") or cfg.get("uri") or "").split(":")[0]
        self.port = int(cfg.get("port") or 502)
        self.unit_id = int(cfg.get("unit_id") or cfg.get("id") or 1)
        self._locked: bool | None = None

    async def poll(self, charger_power_w: float = 0.0) -> SiteTelemetry:
        if not AsyncModbusTcpClient or not self.host:
            return SiteTelemetry(online=False)
        client = AsyncModbusTcpClient(self.host, port=self.port, timeout=5)
        try:
            ok = await client.connect()
            if not ok:
                return SiteTelemetry(online=False)
            pv_r = await client.read_holding_registers(32080, count=2, slave=self.unit_id)
            grid_r = await client.read_holding_registers(37113, count=2, slave=self.unit_id)
            batt_r = await client.read_holding_registers(37001, count=2, slave=self.unit_id)
            soc_r = await client.read_holding_registers(37004, count=1, slave=self.unit_id)
            pv_w = float(_regs_to_i32(pv_r.registers)) if not pv_r.isError() else 0.0
            # Huawei meter: positive = export, negative = import -> invert to (+ import, - export)
            grid_w = float(-_regs_to_i32(grid_r.registers)) if not grid_r.isError() else None
            batt_w = float(_regs_to_i32(batt_r.registers)) if not batt_r.isError() else None
            batt_soc = round(float(soc_r.registers[0]) / 10.0, 1) if not soc_r.isError() else None
            # Pure PV = inverter AC output + battery charging
            pure_pv = max(0.0, pv_w + (batt_w or 0.0))
            house_w = max(0.0, (grid_w or 0.0) + pure_pv - charger_power_w - (batt_w or 0.0))
            return SiteTelemetry(
                grid_w=grid_w,
                pv_w=round(pure_pv, 1),
                house_w=round(house_w, 1),
                battery_w=batt_w,
                battery_soc=batt_soc,
                online=grid_w is not None,
            )
        except Exception as err:
            _LOGGER.debug("Huawei Modbus poll failed: %s", err)
            return SiteTelemetry(online=False)
        finally:
            client.close()

    async def set_battery_grid_lock(self, locked: bool) -> bool:
        if not AsyncModbusTcpClient or not self.host or self._locked == locked:
            return False
        client = AsyncModbusTcpClient(self.host, port=self.port, timeout=5)
        try:
            if not await client.connect():
                return False
            # Register 47077: Max discharging power (W). Setting 0 locks battery discharge; 5000 restores.
            val = 0 if locked else 5000
            hi = (val >> 16) & 0xFFFF
            lo = val & 0xFFFF
            r = await client.write_registers(47077, [hi, lo], slave=self.unit_id)
            if not r.isError():
                self._locked = locked
                return True
            return False
        except Exception as err:
            _LOGGER.debug("Huawei battery grid lock failed: %s", err)
            return False
        finally:
            client.close()


class ModbusSunSpecDriver(SolarMeterDriver):
    """Generic SunSpec Modbus TCP driver (Fronius, SMA, SolarEdge, Sungrow, GoodWe, Growatt, Deye, Kostal)."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.host = str(cfg.get("host") or cfg.get("uri") or "").split(":")[0]
        self.port = int(cfg.get("port") or 502)
        self.unit_id = int(cfg.get("unit_id") or cfg.get("id") or 1)
        self.pv_reg = int(cfg.get("pv_register") or 40083)     # SunSpec Model 101/103 W
        self.pv_sf_reg = int(cfg.get("pv_sf_register") or 40084)
        self.grid_reg = int(cfg.get("grid_register") or 40206) # SunSpec Meter Model 203 W

    async def poll(self, charger_power_w: float = 0.0) -> SiteTelemetry:
        if not AsyncModbusTcpClient or not self.host:
            return SiteTelemetry(online=False)
        client = AsyncModbusTcpClient(self.host, port=self.port, timeout=5)
        try:
            if not await client.connect():
                return SiteTelemetry(online=False)
            pv_r = await client.read_holding_registers(self.pv_reg, count=2, slave=self.unit_id)
            pv_w = 0.0
            if not pv_r.isError() and len(pv_r.registers) >= 2:
                val = _regs_to_i16(pv_r.registers[0])
                sf = _regs_to_i16(pv_r.registers[1])
                if -5 <= sf <= 5:
                    pv_w = max(0.0, float(val) * (10 ** sf))
            grid_r = await client.read_holding_registers(self.grid_reg, count=2, slave=self.unit_id)
            grid_w = None
            if not grid_r.isError() and len(grid_r.registers) >= 2:
                val = _regs_to_i16(grid_r.registers[0])
                sf = _regs_to_i16(grid_r.registers[1])
                if -5 <= sf <= 5:
                    grid_w = float(val) * (10 ** sf)
            house_w = max(0.0, (grid_w or 0.0) + pv_w - charger_power_w)
            return SiteTelemetry(grid_w=grid_w, pv_w=round(pv_w, 1), house_w=round(house_w, 1), online=True)
        except Exception as err:
            _LOGGER.debug("SunSpec Modbus poll failed: %s", err)
            return SiteTelemetry(online=False)
        finally:
            client.close()
