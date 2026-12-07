"""Solar charging: surplus, the start/stop hysteresis, the charging current and the solar part of a plan.
No Home Assistant imports, so it can be unit tested directly."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

VOLTAGE = 230.0
MIN_CURRENT = 6.0
DEFAULT_MAX_CURRENT = 16.0
DEFAULT_PHASES = 3
# Kept back from the surplus so the house does not buy power for every small swing (W).
DEFAULT_BUFFER_W = 200.0
# A home battery discharging more than this means there is no surplus: the house battery is never emptied into the car.
BATTERY_DISCHARGE_LIMIT_W = 300.0
# Start once the surplus has held the minimum this long; stop once it has been below it this long.
START_AFTER = timedelta(minutes=3)
STOP_AFTER = timedelta(minutes=5)
# At most one change of the charging current this often (charger and car are not worn by constant changes).
CURRENT_EVERY = timedelta(seconds=60)
# Planning with a forecast: what a solar kWh is worth without a feed-in price (kr/kWh), how much of the forecast is
# trusted (30 % off: forecasts miss), and what the house uses while the sun shines (kW, taken before the car).
DEFAULT_SOLAR_PRICE = 0.3
FORECAST_MARGIN = 0.3
HOUSE_LOAD_KW = 0.3

# Why the car is or is not charging on the sun (charge_status attributes and the reason text).
REASON_NO_GRID_SENSOR = "no_grid_sensor"
REASON_GRID_UNAVAILABLE = "grid_unavailable"
REASON_BATTERY_DISCHARGING = "battery_discharging"
REASON_WAITING = "waiting_for_sun"
REASON_STARTING = "starting_on_sun"
REASON_CHARGING = "charging_on_sun"
REASON_STOPPING = "stopping_little_sun"
REASON_GRID_BLOCK = "grid_block"
REASON_TARGET = "target_reached"
REASON_GREEN = "charger_green_mode"


def to_watts(value, unit: str | None) -> float | None:
    """A power state in watts (W, kW or MW); None for text, NaN and infinity."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    unit = (unit or "W").strip()
    if unit == "kW":
        return number * 1000
    if unit == "MW":
        return number * 1_000_000
    return number


@dataclass(frozen=True)
class Surplus:
    """watts: what the car may use now (0 or more); reason: why there is none (a REASON_ value), else None."""

    watts: float
    reason: str | None = None


def surplus(grid_w: float | None, charger_w: float, battery_w: float | None = None,
            buffer_w: float = DEFAULT_BUFFER_W) -> Surplus:
    """The power the car may take from the sun now.

    grid_w: the grid's power, + import and - export (the sign already turned when the sensor counts the other way).
    charger_w: what the charger draws now (it is part of the surplus: the car uses it already).
    battery_w: the home battery, + charging and - discharging, None without one. A charging battery's power counts as
    available (the car goes before the battery); a battery discharging more than BATTERY_DISCHARGE_LIMIT_W means no
    surplus, and a smaller discharge is taken off it."""
    if grid_w is None:
        return Surplus(0.0, REASON_GRID_UNAVAILABLE)
    if battery_w is not None and battery_w < -BATTERY_DISCHARGE_LIMIT_W:
        return Surplus(0.0, REASON_BATTERY_DISCHARGING)
    available = -grid_w + max(charger_w, 0.0) - buffer_w
    if battery_w is not None:
        available += battery_w
    return Surplus(max(available, 0.0))


def from_sun(grid_w: float | None, charger_w: float, battery_w: float | None = None) -> float:
    """The part of the charger's power that comes from the sun: what it draws less what the house buys and what the
    home battery gives."""
    if grid_w is None or charger_w <= 0:
        return 0.0
    bought = max(grid_w, 0.0) + (max(-battery_w, 0.0) if battery_w is not None else 0.0)
    return max(charger_w - bought, 0.0)


def min_watts(phases: int, min_current: float = MIN_CURRENT) -> float:
    return min_current * VOLTAGE * phases


def current_for(watts: float, phases: int, min_current: float = MIN_CURRENT,
                max_current: float = DEFAULT_MAX_CURRENT) -> int:
    """Whole amps for watts on phases, within the charger's minimum and maximum."""
    amps = math.floor(watts / (VOLTAGE * max(phases, 1)))
    return int(min(max(amps, math.ceil(min_current)), math.floor(max_current)))


@dataclass
class SolarRegulator:
    """On/off with hysteresis and the charging current with a rate limit. update() is called with the surplus every
    tick; on says whether the car should charge on the sun."""

    start_after: timedelta = START_AFTER
    stop_after: timedelta = STOP_AFTER
    change_every: timedelta = CURRENT_EVERY

    on: bool = False
    above_since: datetime | None = None
    below_since: datetime | None = None
    amps: int | None = None  # the current set last (None: not set by us)
    amps_at: datetime | None = None

    def reset(self) -> None:
        self.on = False
        self.above_since = self.below_since = None

    def update(self, watts: float, now: datetime, phases: int, min_current: float = MIN_CURRENT) -> bool:
        if watts >= min_watts(phases, min_current) - 1e-9:
            self.below_since = None
            self.above_since = self.above_since or now
            if not self.on and now - self.above_since >= self.start_after:
                self.on = True
        else:
            self.above_since = None
            self.below_since = self.below_since or now
            if self.on and now - self.below_since >= self.stop_after:
                self.on = False
        return self.on

    def current_change(self, watts: float, now: datetime, phases: int, min_current: float = MIN_CURRENT,
                       max_current: float = DEFAULT_MAX_CURRENT) -> int | None:
        """The new current to set now, or None (not charging on the sun, unchanged, or changed less than a minute
        ago)."""
        if not self.on:
            return None
        wanted = current_for(watts, phases, min_current, max_current)
        if wanted == self.amps:
            return None
        # Deadband on 1 A step-up to prevent oscillating every minute around an amp boundary;
        # step-downs happen immediately when surplus drops.
        if self.amps is not None and wanted == self.amps + 1:
            if watts < wanted * VOLTAGE * max(phases, 1) + 100.0:
                return None
        if self.amps_at is not None and now - self.amps_at < self.change_every:
            return None
        self.amps, self.amps_at = wanted, now
        return wanted

    def rollback_amps(self, previous_amps: int | None, previous_at: datetime | None) -> None:
        """Restore previous regulator state when a charger current command fails, so it will be retried."""
        self.amps, self.amps_at = previous_amps, previous_at

    def restore_change(self, now: datetime, max_current: float) -> int | None:
        """Back to the maximum after solar charging (a grid period or another plan must charge at full power)."""
        if self.amps is None:
            return None
        if self.amps_at is not None and now - self.amps_at < self.change_every:
            return None
        self.amps, self.amps_at = None, now
        return int(math.floor(max_current))

    def seconds_left(self, now: datetime) -> float | None:
        """Seconds until the next start or stop is due (for the reason text), None when none is coming."""
        if not self.on and self.above_since is not None:
            return max((self.above_since + self.start_after - now).total_seconds(), 0.0)
        if self.on and self.below_since is not None:
            return max((self.below_since + self.stop_after - now).total_seconds(), 0.0)
        return None


def green_option(solar: bool, solar_option: str, normal_option: str) -> str:
    """The charger's own solar mode: the option the select should have."""
    return solar_option if solar else normal_option


# ---------------------------------------------------------------------------------------------
# Forecast
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SolarPeriod:
    start: datetime
    end: datetime
    kwh: float  # the panels' production forecast in the period


def _when(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else None
    return None


def periods_from_detailed(attributes: dict) -> list[SolarPeriod]:
    """Solcast's detailedForecast (half hours) or detailedHourly: period_start and pv_estimate (kW)."""
    for key, length in (("detailedForecast", timedelta(minutes=30)), ("detailedHourly", timedelta(hours=1))):
        items = attributes.get(key)
        if not isinstance(items, list):
            continue
        result = []
        for item in items:
            if not isinstance(item, dict):
                continue
            start = _when(item.get("period_start"))
            power = to_watts(item.get("pv_estimate"), "W")  # kW as a plain number
            if start is None or power is None:
                continue
            result.append(SolarPeriod(start, start + length, max(power, 0.0) * length.total_seconds() / 3600))
        if result:
            return sorted(result, key=lambda period: period.start)
    return []


def periods_from_total(kwh: float, sunrise: datetime, sunset: datetime, now: datetime | None = None,
                       remaining: bool = False) -> list[SolarPeriod]:
    """A day's total (Forecast.Solar) spread over the hours from sunrise to sunset as a sine (most at noon).
    remaining: kwh is what is left of the day from now on (spread over the rest of the day)."""
    if kwh <= 0 or sunset <= sunrise:
        return []
    length = (sunset - sunrise).total_seconds()

    def weight(begin: datetime, end: datetime) -> float:
        a = (begin - sunrise).total_seconds() / length * math.pi
        b = (end - sunrise).total_seconds() / length * math.pi
        return (math.cos(a) - math.cos(b)) / 2  # the share of the day's sine between begin and end

    begin = sunrise
    if remaining and now is not None:
        begin = min(max(now, sunrise), sunset)
    total = weight(begin, sunset)
    if total <= 1e-9:
        return []
    result = []
    cursor = begin
    while cursor < sunset:
        step = (cursor.astimezone(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).astimezone(
            cursor.tzinfo)
        end = min(step, sunset)
        share = weight(cursor, end) / (total if remaining else 1.0)
        result.append(SolarPeriod(cursor, end, kwh * share))
        cursor = end
    return result


@dataclass(frozen=True)
class SolarSlot:
    """Energy the car can take from the sun in a period (after the margin, the house and the charger's minimum)."""

    start: datetime
    end: datetime
    kwh: float
    price: float


def usable_slots(periods: list[SolarPeriod], now: datetime, until: datetime | None, max_kw: float, min_kw: float,
                 price: float, margin: float = FORECAST_MARGIN, house_kw: float = HOUSE_LOAD_KW) -> list[SolarSlot]:
    """The forecast periods from now until the ready-by time, as charging energy: the forecast less the margin and
    the house, nothing where that is below the charger's minimum power, at most the charger's power."""
    result = []
    for period in periods:
        start, end = max(period.start, now), period.end if until is None else min(period.end, until)
        hours = (period.end - period.start).total_seconds() / 3600
        if end <= start or hours <= 0:
            continue
        power = period.kwh / hours * (1 - margin) - house_kw
        if power < min_kw - 1e-9:
            continue
        power = min(power, max_kw)
        result.append(SolarSlot(start, end, power * (end - start).total_seconds() / 3600, price))
    return sorted(result, key=lambda slot: slot.start)


@dataclass(frozen=True)
class SolarPlan:
    """The solar part of the cheapest plan: the slots used (in time order), and the constraints left for the grid."""

    slots: tuple[SolarSlot, ...] = ()
    kwh: float = 0.0
    constraints: tuple = ()


def plan_solar(slots: list[SolarSlot], constraints, soc: float | None, capacity_kwh: float, efficiency: float,
               grid_price=lambda _when: None) -> SolarPlan:
    """Use the sun first, in time order, up to the highest target; every ready-by time then asks the grid only for
    what the sun has not delivered before it. A slot is skipped where the grid is cheaper than the solar price.
    grid_price(moment) gives the grid's price at a moment (None: unknown, the sun is used)."""
    if soc is None or capacity_kwh <= 0 or efficiency <= 0 or not constraints:
        return SolarPlan(constraints=tuple(constraints))
    last = max(constraint.deadline for constraint in constraints)
    need = max(max(constraint.target_soc for constraint in constraints) - soc, 0.0) * capacity_kwh / 100 / efficiency
    used: list[SolarSlot] = []
    have = 0.0
    for slot in slots:
        if have >= need - 1e-9 or slot.start >= last:
            break
        price = grid_price(slot.start)
        if price is not None and price < slot.price:
            continue
        end = min(slot.end, last)
        kwh = slot.kwh * (end - slot.start).total_seconds() / max((slot.end - slot.start).total_seconds(), 1)
        kwh = min(kwh, need - have)
        if kwh <= 1e-9:
            continue
        share = kwh / slot.kwh if slot.kwh > 0 else 0
        used.append(replace(slot, end=slot.start + (slot.end - slot.start) * share, kwh=kwh))
        have += kwh
    left = []
    for constraint in constraints:
        before = sum(slot.kwh for slot in used if slot.end <= constraint.deadline)
        gained = before * efficiency / capacity_kwh * 100
        floor = min(soc, constraint.target_soc)
        left.append(replace(constraint, target_soc=max(constraint.target_soc - gained, floor)))
    return SolarPlan(tuple(used), round(have, 2), tuple(left))


def reason_text(reason: str | None, surplus_w: float = 0.0, need_w: float = 0.0, to_car_w: float = 0.0,
                seconds: float | None = None) -> str | None:
    """The reason in plain Danish for the card, e.g. "Venter på sol – 0,8 kW overskud, skal bruge 1,4 kW"."""
    def kw(watts: float) -> str:
        return f"{watts / 1000:.1f}".replace(".", ",") + " kW"

    minutes = f" om {max(math.ceil(seconds / 60), 1)} min" if seconds is not None else ""
    texts = {
        REASON_NO_GRID_SENSOR: "Kan ikke lade på sol – vælg nettets effektmåler under Solceller i opsætningen",
        REASON_GRID_UNAVAILABLE: "Venter på sol – nettets måling svarer ikke",
        REASON_BATTERY_DISCHARGING: "Venter på sol – husbatteriet bruges, det tømmes ikke i bilen",
        REASON_WAITING: f"Venter på sol – {kw(surplus_w)} overskud, skal bruge {kw(need_w)}",
        REASON_STARTING: f"Starter på sol{minutes} – {kw(surplus_w)} overskud",
        REASON_CHARGING: f"Lader på sol – bilen får {kw(to_car_w)} fra solen",
        REASON_STOPPING: f"For lidt sol – stopper{minutes}, {kw(surplus_w)} overskud, skal bruge {kw(need_w)}",
        REASON_GRID_BLOCK: "Lader fra nettet i en billig periode",
        REASON_TARGET: "Målet er nået",
        REASON_GREEN: "Laderen styrer selv solstrømmen",
    }
    return texts.get(reason) if reason else None
