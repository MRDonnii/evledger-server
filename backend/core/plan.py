"""Pure charge plan calculation. No Home Assistant imports, so it can be unit tested directly."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from itertools import groupby

SLOT = timedelta(minutes=15)
SLOT_MINUTES = 15
HOUR_MINUTES = 60
# Windows whose total price differs by less than this are treated as equal; the later one wins,
# so the car is charged as close to the deadline as the price allows.
TIE_EPSILON = 0.08

PRICE_LIST_KEYS = ("prices", "raw_today", "raw_tomorrow", "today_prices", "tomorrow_prices",
                   "forecast", "data")
START_KEYS = ("start", "start_time", "startsAt", "from", "hour", "time")
END_KEYS = ("end", "end_time", "endsAt", "to")
PRICE_KEYS = ("price", "value", "total", "price_inc_vat", "electricity_price")


@dataclass(frozen=True)
class PriceSlot:
    start: datetime
    end: datetime
    price: float
    # A forecast (e.g. Strømligning's prices for the days after tomorrow): used, but not known for certain.
    estimated: bool = False


@dataclass(frozen=True)
class PlanInput:
    soc: float | None
    target_soc: float
    capacity_kwh: float
    efficiency: float
    power_kw: float
    price_factor: float
    deadline: datetime | None
    slots: list[PriceSlot]


@dataclass(frozen=True)
class PlanResult:
    missing_battery_kwh: float | None
    missing_wall_kwh: float | None
    minutes_needed: float | None
    start: datetime | None
    end: datetime | None
    price: float | None


# The longest interval one price can cover (a daily price); a longer one is cut there.
LONGEST_PRICE = timedelta(days=1)


def finite(value) -> float | None:
    """A number from a state or an attribute: None for text, NaN and infinity (a broken sensor)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _to_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _first(item: dict, keys: tuple[str, ...]):
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def parse_price_attributes(attributes: dict, estimated: bool = False) -> list[PriceSlot]:
    """Read price intervals from a price entity's attributes (Strømligning, Nord Pool,
    Energi Data Service and similar) and split them into 15-minute slots. estimated: the list is a forecast."""
    raw: list[tuple[datetime, datetime | None, float]] = []
    for key in PRICE_LIST_KEYS:
        items = attributes.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            start = _to_datetime(_first(item, START_KEYS))
            price = finite(_first(item, PRICE_KEYS))
            if start is None or start.tzinfo is None or price is None:
                continue
            start_utc = start.astimezone(UTC)
            end = _to_datetime(_first(item, END_KEYS))
            end_utc = end.astimezone(UTC) if end and end.tzinfo else None
            raw.append((start_utc, end_utc, price, start.tzinfo))
    raw.sort(key=lambda entry: entry[0])
    # Deduplicate identical UTC start timestamps so step calculation never sees a zero-length interval.
    deduped = []
    seen_starts: set[datetime] = set()
    for entry in raw:
        if entry[0] not in seen_starts:
            seen_starts.add(entry[0])
            deduped.append(entry)
    raw = deduped
    slots: dict[datetime, PriceSlot] = {}
    for index, (start, end, price, orig_tz) in enumerate(raw):
        following = raw[index + 1][0] if index + 1 < len(raw) else None
        previous = raw[index - 1][0] if index else None
        if end is not None:
            # Strømligning's forecast is hourly, but every point says it ends after a quarter (00:00-00:15), so only
            # the first quarter of each hour had a price. An interval shorter than the step to the next start (at most
            # an hour) lasts until it (Claude AI, 2026-11-03).
            step = following - start if following else (start - previous if previous else None)
            if step is not None and end - start < step <= timedelta(hours=1):
                end = start + step
        if end is None:
            # No end given: the interval lasts until the next start, or as long as the previous one.
            if following and following - start <= timedelta(hours=1):
                end = following
            elif previous and start - previous <= timedelta(hours=1):
                end = start + (start - previous)
            else:
                end = start + timedelta(hours=1)
        end = min(end, start + LONGEST_PRICE)  # a broken end (the year 2100) must not make millions of quarters
        cursor = start
        while cursor + SLOT <= end:
            slot_start = cursor.astimezone(orig_tz) if orig_tz is not None else cursor
            slot_end = (cursor + SLOT).astimezone(orig_tz) if orig_tz is not None else cursor + SLOT
            slots.setdefault(cursor, PriceSlot(slot_start, slot_end, price, estimated))
            cursor += SLOT
    return [slots[key] for key in sorted(slots)]


def parse_clock(value, default: time = time(7, 0)) -> time:
    """A clock time from a setting: "05:40", "05:40:00" (Home Assistant's time entities send seconds) or "5:40".
    Only hours and minutes count; anything unreadable gives default (Claude AI, 2026-12-11: "06:15:00" fell back to
    07:00 without a word)."""
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0, tzinfo=None)
    try:
        parts = str(value).strip().split(":")
        hour, minute = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        return time(hour, minute)
    except (TypeError, ValueError, IndexError):
        return default


# ---------------------------------------------------------------------------------------------
# Charging power (Claude AI, 2026-12-11): no fixed 11 kW. The charger's full current x phases x 230 V, capped by the car's
# own AC limit; learned from the power measured at full current in four battery bands, and slower near full.
# ---------------------------------------------------------------------------------------------

VOLTAGE = 230.0
RATE_BANDS = ((0.0, 50.0), (50.0, 80.0), (80.0, 90.0), (90.0, 100.0))
# Without measurements: a conservative share of the nominal power per band (a car charges a little below the nominal
# power, and slower near full), so the plan rather starts a little early than finishes late.
DEFAULT_RATE_SHARE = (0.95, 0.95, 0.90, 0.80)
# Floor share of nominal power per band: below this a measurement at full charger current is cabin preheating,
# battery conditioning or a car-side limit rather than the car's real charging speed (e.g. 2 kW preheat in frost
# poisoning the 50-80 % band and making the planner reserve 13 hours instead of 3).
MIN_RATE_SHARE = (0.55, 0.55, 0.40, 0.25)
RATE_MIN_SAMPLES = 30   # measurements in a band (one per control round) before the learned power is used
RATE_ALPHA = 0.05       # weight of a new measurement in the learned power of its band


def nominal_power_kw(max_current_a: float | None, phases: int | None, car_max_kw: float | None = None,
                     car_phases: int | None = None) -> float:
    """The charger's full current x phases x 230 V, capped by the car's max AC power (and its phases)."""
    amps = finite(max_current_a) or 16.0
    used = max(1, int(phases or 3))
    if car_phases:
        used = min(used, max(1, int(car_phases)))
    power = max(amps, 6.0) * used * VOLTAGE / 1000.0
    car = finite(car_max_kw)
    if car is not None and car > 0:
        power = min(power, car)
    return round(power, 2)


def rate_band(soc: float) -> int:
    for index, (_low, high) in enumerate(RATE_BANDS):
        if soc < high:
            return index
    return len(RATE_BANDS) - 1


def learn_rate(store: dict | None, soc: float, kw: float, alpha: float = RATE_ALPHA) -> dict:
    """The learned power per band with one more measurement (kW from the charger at full current)."""
    store = dict(store or {})
    key = str(rate_band(soc))
    band = dict(store.get(key) or {})
    count = int(band.get("n") or 0)
    old = finite(band.get("kw"))
    band["kw"] = round(kw if old is None or count == 0 else old + (kw - old) * max(alpha, 1.0 / (count + 1)), 3)
    band["n"] = count + 1
    store[key] = band
    return store


def min_band_power_kw(nominal_kw: float, band_index: int) -> float:
    """Minimum plausible charging power (kW) at full current for the given band."""
    idx = max(0, min(int(band_index), len(MIN_RATE_SHARE) - 1))
    return max(0.5, float(nominal_kw) * MIN_RATE_SHARE[idx])


def band_powers(nominal_kw: float, learned: dict | None = None) -> list[float]:
    """The power to plan with in each band: the learned one (clamped to plausible bounds) when there are enough
    measurements, otherwise the conservative default share of the nominal power."""
    powers = []
    for index, share in enumerate(DEFAULT_RATE_SHARE):
        band = (learned or {}).get(str(index)) or {}
        kw = finite(band.get("kw"))
        floor_kw = min_band_power_kw(nominal_kw, index)
        if kw is not None and kw >= floor_kw and int(band.get("n") or 0) >= RATE_MIN_SAMPLES:
            powers.append(min(kw, nominal_kw))
        else:
            powers.append(nominal_kw * share)
    return powers


def plan_power_kw(soc: float | None, target: float, nominal_kw: float, learned: dict | None = None) -> float:
    """One power for the plan from soc to target: the energy divided by the time it takes band by band, so a charge
    into the slow top bands gets the extra time it needs."""
    powers = band_powers(nominal_kw, learned)
    if soc is None or target <= soc:
        return round(powers[rate_band(soc if soc is not None else 0.0)], 2)
    energy = hours = 0.0
    for (low, high), kw in zip(RATE_BANDS, powers, strict=True):
        part = max(0.0, min(target, high) - max(soc, low))
        if part > 0:
            energy += part
            hours += part / kw
    return round(energy / hours, 2) if hours > 0 else round(powers[0], 2)


def day_clock(vehicle, weekday: int) -> time:
    """The ready-by time on a weekday (0 = Monday): the day's own time in Smart mode, else the car's normal one."""
    own = (vehicle.get("smart_days") or {}).get(str(weekday))
    normal = parse_clock(vehicle.get("ready_by"))
    return parse_clock(own, normal) if own else normal


def next_deadline(now: datetime, ready_by: time, weekend: time | None = None, clock_for=None) -> datetime:
    """The next occurrence of the ready-by clock time, in now's time zone. With a weekend time, Saturdays and
    Sundays use that one instead (e.g. later than on workdays); clock_for(weekday) gives each day its own time."""
    now_utc = now.astimezone(UTC)
    for days in range(8):
        day = now.date() + timedelta(days=days)
        clock = weekend if weekend is not None and day.weekday() >= 5 else ready_by
        if clock_for is not None:
            clock = clock_for(day.weekday())
        for fold in (0, 1):
            candidate = datetime.combine(day, clock, tzinfo=now.tzinfo).replace(fold=fold)
            if candidate.astimezone(UTC) > now_utc:
                return candidate
    raise AssertionError("unreachable: a ready-by time comes within a week")


def calculate(data: PlanInput, now: datetime) -> PlanResult:
    if data.soc is None or data.capacity_kwh <= 0:
        return PlanResult(None, None, None, None, None, None)
    missing_pct = max(data.target_soc - data.soc, 0.0)
    missing_battery = data.capacity_kwh * missing_pct / 100
    missing_wall = missing_battery / data.efficiency if data.efficiency > 0 else 0.0
    minutes = missing_wall / data.power_kw * 60 if data.power_kw > 0 else 0.0
    result = dict(missing_battery_kwh=round(missing_battery, 2), missing_wall_kwh=round(missing_wall, 2),
                  minutes_needed=round(minutes))
    if missing_wall <= 0 or data.power_kw <= 0 or data.deadline is None:
        return PlanResult(**result, start=None, end=None, price=None)

    needed = max(math.ceil(minutes / 15 - 1e-9), 1)
    usable = [slot for slot in data.slots if slot.end > now and slot.end <= data.deadline]
    best_total: float | None = None
    best_index: int | None = None
    for index in range(len(usable) - needed + 1):
        chunk = usable[index:index + needed]
        if any(chunk[j].end != chunk[j + 1].start for j in range(needed - 1)):
            continue
        total = sum(slot.price for slot in chunk)
        if best_total is None or total < best_total - TIE_EPSILON:
            best_total, best_index = total, index
        elif abs(total - best_total) <= TIE_EPSILON:
            best_index = index
    if best_index is None:
        return PlanResult(**result, start=None, end=None, price=None)

    start = usable[best_index].start
    remaining = missing_wall
    cost = 0.0
    for slot in usable[best_index:]:
        if remaining <= 0:
            break
        kwh = min(data.power_kw * 0.25, remaining)
        cost += kwh * slot.price * data.price_factor
        remaining -= kwh
    return PlanResult(**result, start=start, end=start + timedelta(minutes=minutes),
                      price=round(cost, 2))


# ---------------------------------------------------------------------------------------------
# Charge schedules (0.2): quarter-hour slots picked per charge mode, also non-contiguous.
# ---------------------------------------------------------------------------------------------

MODE_SMART = "smart"
MODE_FIXED = "fixed"
MODE_NOW = "now"
MODE_PRICE_CAP = "price_cap"
MODE_OFF = "off"
MODE_MANUAL = "manual"
# Solar charging (only offered with a grid power sensor): only on the surplus, or the sun first and the rest in the
# cheapest slots before the ready-by time.
MODE_SOLAR = "solar"
MODE_SOLAR_CHEAPEST = "solar_cheapest"
SOLAR_MODES = (MODE_SOLAR, MODE_SOLAR_CHEAPEST)
MODES = (MODE_SMART, MODE_FIXED, MODE_NOW, MODE_PRICE_CAP, MODE_OFF, MODE_MANUAL, MODE_SOLAR, MODE_SOLAR_CHEAPEST)
# Plans that can be the default: used when a car is plugged in and returned to after another plan has run.
DEFAULT_MODES = (MODE_SMART, MODE_FIXED, MODE_PRICE_CAP, MODE_NOW, MODE_MANUAL, MODE_SOLAR, MODE_SOLAR_CHEAPEST)
# The price slots the plans are made of: quarters, or whole hours with the mean price of their quarters.
RESOLUTION_QUARTER = "quarter"
RESOLUTION_HOUR = "hour"
RESOLUTIONS = (RESOLUTION_QUARTER, RESOLUTION_HOUR)

# How many days back an unknown price may be borrowed from (same clock time).
ESTIMATE_DAYS_BACK = 7
# A plan split into several blocks must be at least this much cheaper than the best single block;
# every extra block is another start/stop of the charger and another wake-up of the car (0.5 %, user 2026-10-15:
# "Lad til målet skal også dele ladning op" – a split saving 1.4 % was left out at 2 %).
SPLIT_MIN_SAVING = 0.03
# A slot that would open a new charging period to make up for the time the car takes to wake up must give at least this
# much charging (minutes of the energy still missing); a few minutes are added to a period instead.
MIN_NEW_PERIOD_MINUTES = 15
# Charging windows whose cost differs by less than this share of the cheapest (and at least WINDOW_TIE_MIN in
# money) are equally cheap: prices a fraction of a cent apart must not move or stop a planned charge.
WINDOW_TIE = 0.005
WINDOW_TIE_MIN = 0.02
# A charge that is running is only stopped (to go on later) when that saves at least this share of its cost and at least
# RUNNING_TIE_MIN in money. A stop costs a wake-up at the next start, and the user does not want a running charge
# stopped for øre (17 Oct 2026: planned to stop at 04:45 to finish at 05:45 for 1.6 øre).
RUNNING_TIE = 0.02
RUNNING_TIE_MIN = 0.25
# "Prefer green power": windows that cost at most this much more (share, or money) count as equally cheap, and the one
# with the least CO2 per kWh wins.
GREEN_TIE = 0.03
GREEN_TIE_MIN = 0.10
# "Finish early" (Claude AI, 2026-12-11, user): among windows that cost at most this much more than the cheapest
# (money), the one that finishes first wins: the car is ready sooner, and a late surprise has more time to be caught.
EARLY_TIE_KR = 0.05


@dataclass(frozen=True)
class TimelineSlot:
    start: datetime
    end: datetime
    price: float
    estimated: bool
    # The grid's CO2 per kWh in the slot (g/kWh), when known ("prefer green power").
    co2: float | None = None


@dataclass(frozen=True)
class Constraint:
    """The battery must hold target_soc when the deadline is reached."""

    deadline: datetime
    target_soc: float
    # A must (a temporary trip): reached whatever the price, also with a price limit on the cheapest plan.
    firm: bool = False


@dataclass(frozen=True)
class ScheduleInput:
    mode: str
    soc: float | None
    target_soc: float
    capacity_kwh: float
    efficiency: float
    power_kw: float
    price_factor: float
    timeline: list[TimelineSlot]
    constraints: tuple[Constraint, ...] = ()
    window: tuple[datetime, datetime] | None = None
    price_cap: float | None = None
    min_soc: float | None = None
    # Price cap: may slots above the cap be used when the slots below it cannot reach the target in time?
    cap_override: bool = True
    # The start of the plan already running or announced: kept while it is still among the cheapest windows, so a
    # charge is neither stopped nor moved for a difference of a fraction of a cent.
    keep_start: datetime | None = None
    # Among (nearly) equally cheap windows, take the one with the least CO2 per kWh.
    green: bool = False
    # A price limit on the cheapest plan: above floor_soc only slots at or below max_price are used; up to floor_soc
    # the cheapest slots are used whatever the price. None: no limit.
    max_price: float | None = None
    floor_soc: float | None = None
    # The time the car takes from a start to drawing power (hours, measured): lost at the start of every period that is
    # not already charging, so the plan adds time to reach the target (14 Oct 2026: ten minutes).
    wake_h: float = 0.0
    # The charger is charging this car now: the period running now loses no time to waking.
    charging: bool = False
    # Done this long before each ready-by time when the slots before it can hold the target (hours): an outage of
    # Home Assistant, a car that wakes late or a slow last percent do not make the car late; otherwise up to the time.
    margin_h: float = 0.0
    # Sparing a nickel (NMC) battery (Claude AI, 2026-11-05): with the cheapest plan, the energy above top_up_soc is
    # only charged in the top_up_window_h before each ready-by time less top_up_margin_h, so the battery sits high for
    # as short a time as possible. None: off (the planner leaves it off for an LFP battery).
    top_up_soc: float | None = None
    top_up_margin_h: float = 0.5
    top_up_window_h: float = 3.0
    # Among (nearly) equally cheap windows (EARLY_TIE_KR) the one that finishes first wins, not the latest.
    prefer_early: bool = False


@dataclass(frozen=True)
class TopUpWindow:
    """Where the cheapest plan charges the part above from_soc for one ready-by time (deadline): between start and
    end, end being the ready-by time less the top-up margin. start is earlier than the set window when that is too
    short for the energy."""

    deadline: datetime
    from_soc: float
    start: datetime
    end: datetime


@dataclass(frozen=True)
class PlannedSlot:
    start: datetime
    end: datetime
    kwh: float
    price: float
    estimated: bool


@dataclass(frozen=True)
class ChargeBlock:
    start: datetime
    end: datetime
    kwh: float
    cost: float
    estimated: bool


@dataclass(frozen=True)
class Schedule:
    slots: tuple[PlannedSlot, ...] = ()
    blocks: tuple[ChargeBlock, ...] = ()
    charge_now: bool = False
    energy_kwh: float = 0.0
    cost: float | None = None
    estimated: bool = False
    target_soc: float | None = None
    shortfall_kwh: float = 0.0
    # Price cap: the energy planned above the cap to reach the target in time, the highest price paid
    # for it, what it costs more than at the cap, and the battery level the slots below the cap reach.
    over_cap_kwh: float = 0.0
    over_cap_max_price: float | None = None
    over_cap_extra: float = 0.0
    cap_soc: float | None = None
    # The grid's CO2 per kWh for the planned energy (g/kWh), when known.
    co2: float | None = None
    # Price limit on the cheapest plan: the energy left out because every slot in time costs more than the limit,
    # and the battery level the plan reaches.
    limit_kwh: float = 0.0
    limit_soc: float | None = None
    # Sparing an NMC battery: the late window of every ready-by time whose target is above the top-up level.
    top_up: tuple[TopUpWindow, ...] = ()

    def next_block(self, now: datetime) -> ChargeBlock | None:
        return next((block for block in self.blocks if block.end > now), None)


def floor_quarter(value: datetime) -> datetime:
    utc = value.astimezone(UTC)
    return utc.replace(minute=utc.minute - utc.minute % 15, second=0, microsecond=0)


def floor_slot(value: datetime, minutes: int = SLOT_MINUTES) -> datetime:
    """The start of the price slot that holds value: the quarter, or the whole hour on the local clock."""
    if minutes < 60:
        return floor_quarter(value)
    return value.replace(minute=0, second=0, microsecond=0).astimezone(UTC)


def build_timeline(now: datetime, known: list[PriceSlot], horizon: datetime,
                   minutes: int = SLOT_MINUTES, borrow: bool = True) -> list[TimelineSlot]:
    """Slots of a quarter (or a whole hour, with the mean of its quarters) from the current one until horizon.
    A quarter without a published price borrows the price at the same clock time on an earlier day, or the
    mean of the known prices. borrow=False leaves such slots out (a gap) instead."""
    by_start = {slot.start.astimezone(UTC): slot.price for slot in known}
    forecast = {slot.start.astimezone(UTC) for slot in known if slot.estimated}
    mean = sum(by_start.values()) / len(by_start) if by_start else 0.0
    end = max(horizon, max((slot.end for slot in known), default=horizon))
    step = timedelta(minutes=minutes)
    timeline: list[TimelineSlot] = []
    cursor = floor_slot(now, minutes)
    # The slots stay in UTC: on the night the clocks go back an hour comes twice, and local times in one zone compare
    # and sort by the clock alone (02:15 the second time equals 02:15 the first): 25 Oct 2026 made a block of no
    # length.
    while cursor < end:
        prices: list[float] = []
        estimated = False
        quarter = cursor
        while quarter < cursor + step:
            if quarter in by_start:
                prices.append(by_start[quarter])
                estimated = estimated or quarter in forecast
            elif not borrow:
                prices = []
                break
            else:
                prices.append(next((by_start[earlier] for days in range(1, ESTIMATE_DAYS_BACK + 1)
                                    if (earlier := quarter - timedelta(days=days)) in by_start), mean))
                estimated = True
            quarter += SLOT
        if prices:
            timeline.append(TimelineSlot(cursor, cursor + step, sum(prices) / len(prices), estimated))
        cursor += step
    return timeline


def _split(timeline: list[TimelineSlot], cuts) -> list[TimelineSlot]:
    """Hour slots split where a fixed window starts or ends or a deadline falls, so the part inside can be used."""
    points = sorted({cut.astimezone(UTC) for cut in cuts if cut is not None})  # UTC, like the slots
    result: list[TimelineSlot] = []
    for slot in timeline:
        start = slot.start
        for cut in points:
            if start < cut < slot.end:
                result.append(TimelineSlot(start, cut, slot.price, slot.estimated, slot.co2))
                start = cut
        result.append(slot if start == slot.start else TimelineSlot(start, slot.end, slot.price, slot.estimated,
                                                                     slot.co2))
    return result


def fixed_window(now: datetime, start: time, end: time) -> tuple[datetime, datetime]:
    """The fixed charging window that contains now, otherwise the next one. end <= start wraps midnight."""
    today = now.date()
    now_utc = now.astimezone(UTC)
    candidates = []
    for offset in (-1, 0, 1):
        day = today + timedelta(days=offset)
        begin = datetime.combine(day, start, tzinfo=now.tzinfo)
        finish_day = day + timedelta(days=1) if end <= start else day
        finish = datetime.combine(finish_day, end, tzinfo=now.tzinfo)
        candidates.append((begin, finish))
    return next(window for window in candidates if window[1].astimezone(UTC) > now_utc)


def _slot_kwh(slot: TimelineSlot, now: datetime, power_kw: float) -> float:
    minutes = (slot.end - max(slot.start, now)).total_seconds() / 60
    return max(minutes, 0.0) * power_kw / 60


def build_schedule(data: ScheduleInput, now: datetime) -> Schedule:
    """Pick the slots to charge in. Every mode except off and now also has to meet the constraints
    (ready-by time, temporary trip); missing energy is then bought in the cheapest slots in time."""
    if data.mode == MODE_OFF:
        return Schedule()
    charge_now = data.mode == MODE_NOW
    if data.soc is None or data.capacity_kwh <= 0 or data.power_kw <= 0 or data.efficiency <= 0:
        return Schedule(charge_now=charge_now)

    def wall(target: float | None) -> float:
        if target is None:
            return 0.0
        return max(target - data.soc, 0.0) * data.capacity_kwh / 100 / data.efficiency

    cuts = [*(data.window or ()), *(constraint.deadline for constraint in data.constraints)]
    usable = [slot for slot in _split(data.timeline, cuts) if slot.end > now]
    kwh = {slot.start: _slot_kwh(slot, now, data.power_kw) for slot in usable}
    chosen: dict[datetime, TimelineSlot] = {}

    def wake(slots) -> dict:
        return _wake_losses(slots, kwh, data.power_kw, data.wake_h, now, data.charging)

    def top_up(pool, target: float, before: datetime | None = None, earliest: bool = False) -> None:
        """More slots until the chosen ones deliver target despite the car waking at every period's start."""
        if data.wake_h <= 0:
            return
        added = _top_up(chosen, pool, target, kwh, wake, data.price_factor, before, earliest, data.power_kw)
        for start, slot in added.items():
            if start not in chosen:
                chosen[start] = slot
                starts.add(slot.start)
                ends.add(slot.end)

    def delivered(before: datetime | None = None) -> float:
        current = [slot for slot in chosen.values() if before is None or slot.end <= before]
        return _delivered(current, kwh, wake(current))

    def energy(before: datetime | None = None) -> float:
        return sum(kwh[start] for start, slot in chosen.items() if before is None or slot.end <= before)

    def take(candidates, need: float, key, before: datetime | None = None) -> None:
        have = energy(before)
        pool = [slot for slot in candidates if slot.start not in chosen and kwh[slot.start] > 0]
        for _, group in groupby(sorted(pool, key=key), key=lambda slot: key(slot)[0]):
            group = list(group)
            while group and have < need - 1e-9:
                # Among equal prices, extend an already chosen block before opening a new one, so the
                # charger is started and stopped as few times as possible.
                slot = next((item for item in group if item.start in ends or item.end in starts), group[0])
                group.remove(slot)
                chosen[slot.start] = slot
                have += kwh[slot.start]
                starts.add(slot.start)
                ends.add(slot.end)
            if have >= need - 1e-9:
                return

    starts: set[datetime] = set()
    ends: set[datetime] = set()

    def chronological(slot: TimelineSlot):
        return (slot.start,)

    def cheapest(slot: TimelineSlot):
        # Equal prices: the later slot wins, so the battery sits full for as short a time as possible; with
        # prefer_early the earlier one, so the car is ready sooner.
        return (round(slot.price, 6), slot.start.timestamp() if data.prefer_early else -slot.start.timestamp())

    def _split_loses(split: dict, window, pool, need: float) -> bool:
        """Is the plan in several periods not clearly cheaper than the best single one? Both are compared with the
        energy that the car's waking at every period start costs added to them (a split pays it more often)."""
        if data.wake_h <= 0:
            one_cost = _allocation_cost(window, need, kwh, data.price_factor)
            return (_allocation_cost(split.values(), need, kwh, data.price_factor)
                    > one_cost - abs(one_cost) * SPLIT_MIN_SAVING)
        many = _top_up(split, pool, need, kwh, wake, data.price_factor, power_kw=data.power_kw)
        one = _top_up({slot.start: slot for slot in window}, pool, need, kwh, wake, data.price_factor,
                      power_kw=data.power_kw)
        many_cost = _cost_waking(many.values(), need, kwh, data.price_factor, wake(list(many.values())))
        one_cost = _cost_waking(one.values(), need, kwh, data.price_factor, wake(list(one.values())))
        return many_cost > one_cost - abs(one_cost) * SPLIT_MIN_SAVING

    need = 0.0
    shortfall = 0.0
    capped = data.mode == MODE_PRICE_CAP and data.price_cap is not None

    def under_cap(slot: TimelineSlot) -> bool:
        # An estimated price (tomorrow's prices not out yet) is judged by its value: counting every estimate as over the
        # cap planned whole nights "over the cap" at prices below it. The plan is made again when the real prices come.
        return slot.price * data.price_factor <= data.price_cap + 1e-9

    limited = data.mode == MODE_SMART and data.max_price is not None
    limit_short = 0.0

    def under_limit(slot: TimelineSlot) -> bool:
        # An estimated price (not published yet) is not known to be below the limit.
        return not slot.estimated and slot.price * data.price_factor <= data.max_price + 1e-9

    if data.mode == MODE_NOW:
        need = wall(data.target_soc)
        take(usable, need, chronological)
        top_up(usable, need, earliest=True)
    elif data.mode == MODE_FIXED and data.window:
        # The cheapest quarters inside the window, done by its end (one block unless splitting saves enough).
        begin, finish = data.window
        need = wall(data.target_soc)
        inside = [slot for slot in usable if slot.end > begin and slot.start < finish]
        take(inside, need, cheapest)
        window = _cheapest_window(inside, need, kwh, data.price_factor, data.keep_start, data.green,
                                  data.prefer_early)
        if chosen and window and data.green and _greener(window, list(chosen.values()), need, kwh, data.price_factor):
            chosen.clear()
            chosen.update({slot.start: slot for slot in window})
        if chosen and window and not _contiguous(chosen.values()):
            if _split_loses(chosen, window, inside, need):
                chosen.clear()
                chosen.update({slot.start: slot for slot in window})
        kept = _keep_running(list(chosen.values()), inside, need, kwh, data.price_factor, data.keep_start,
                             data.charging)
        if kept:
            chosen.clear()
            chosen.update({slot.start: slot for slot in kept})
        top_up(inside, need)
        # A window too short for the target: as much as fits, and how much is missing.
        shortfall = need - (delivered() if data.wake_h > 0 else energy())
    elif data.mode == MODE_PRICE_CAP:
        if data.min_soc is not None and data.soc < data.min_soc:
            take(usable, wall(data.min_soc), chronological)
        if data.price_cap is not None:
            need = wall(data.target_soc)
            take([slot for slot in usable if under_cap(slot)], need, chronological)
            top_up([slot for slot in usable if under_cap(slot)], need, earliest=True)
        need = max(need, wall(data.min_soc))
    # Slots taken for the minimum level are charged whatever the price; they never count as over the cap.
    for_minimum = set(chosen) if capped and data.min_soc is not None and data.soc < data.min_soc else set()

    # A later deadline that asks for no more than an earlier one is already met by it — except a firm trip
    # constraint must not be dropped because of an earlier non-firm constraint that may be price-limited.
    constraints: list[Constraint] = []
    for constraint in sorted(data.constraints, key=lambda item: item.deadline):
        if constraint.firm:
            earlier_firm = [item.target_soc for item in constraints if item.firm]
            if not earlier_firm or constraint.target_soc > max(earlier_firm):
                constraints.append(constraint)
        elif not constraints or constraint.target_soc > max(item.target_soc for item in constraints):
            constraints.append(constraint)

    def finish_by(constraint: Constraint, target_kwh: float) -> datetime:
        """The ready-by time less the margin, when the slots before that can hold the target (one wake-up included)."""
        soft = constraint.deadline - timedelta(hours=data.margin_h)
        if data.margin_h <= 0 or soft <= now:
            return constraint.deadline
        room = sum(kwh[slot.start] for slot in usable if slot.end <= soft)
        return soft if room >= target_kwh + data.wake_h * data.power_kw - 1e-9 else constraint.deadline

    # Sparing an NMC battery (Claude AI, 2026-11-05): per ready-by time (its index in constraints) the late window for
    # the part above the top-up level, how much energy may be in the battery before that window starts, and the slots
    # taken in it. Only the cheapest plan; "charge now", the fixed window and the price cap charge as before.
    sparing = data.mode == MODE_SMART and data.top_up_soc is not None
    top_windows: dict[int, TopUpWindow] = {}
    top_allowed: dict[int, float] = {}
    late: set[datetime] = set()

    def late_end(constraint: Constraint, end: datetime) -> datetime | None:
        """Where the part above the top-up level must be in: the ready-by time less the top-up margin (or the end
        planned for, when that is earlier). None: the rule does not apply (target not above the level, too late)."""
        if not sparing or constraint.target_soc <= data.top_up_soc + 1e-9:
            return None
        stop = min(end, constraint.deadline - timedelta(hours=max(data.top_up_margin_h, 0.0)))
        return stop if stop > now else None

    def charged_by(deadline: datetime) -> float:
        return delivered(deadline) if data.wake_h > 0 else energy(deadline)

    def place(pool, target_kwh: float, deadline: datetime, index: int) -> None:
        """The cheapest slots of pool until target_kwh is in by deadline. With a late window for this ready-by time,
        up to the top-up level anywhere before the window's end and the rest only inside the window; a window too short
        for that energy starts earlier, just as much as needed. The target is reached as without the rule when even
        that cannot hold it."""
        window = top_windows.get(index)
        if window is None:
            take(pool, target_kwh, cheapest, deadline)
            top_up(pool, target_kwh, deadline)
            return
        early = [slot for slot in pool if slot.end <= window.end]
        bulk = min(target_kwh, wall(window.from_soc))
        take(early, bulk, cheapest, deadline)
        top_up(early, bulk, deadline)
        by_start = {slot.start: slot for slot in early}
        earlier = sorted((start for start in by_start if start < window.start), reverse=True)
        begin = window.start
        while True:
            inside = [slot for slot in early if slot.start >= begin]
            taken = set(chosen)
            take(inside, target_kwh, cheapest, deadline)
            top_up(inside, target_kwh, deadline)
            late.update(set(chosen) - taken)
            missing = target_kwh - charged_by(deadline)
            if missing <= 1e-9 or not earlier:
                break
            # Earlier by the free slots that hold the energy still missing (one at a time for a wake-up's loss).
            free = 0.0
            while earlier:
                begin = earlier.pop(0)
                free += kwh[begin] if begin not in chosen else 0.0
                if free >= missing - 1e-9:
                    break
        if begin < window.start:
            top_windows[index] = replace(window, start=begin)
        if charged_by(deadline) < target_kwh - 1e-9:
            take(pool, target_kwh, cheapest, deadline)
            top_up(pool, target_kwh, deadline)

    finishes: list[datetime] = []
    top = data.target_soc if data.mode != MODE_PRICE_CAP or data.price_cap is not None else data.min_soc
    if data.mode != MODE_NOW:
        for index, constraint in enumerate(constraints):
            target_kwh = wall(constraint.target_soc)
            end = finish_by(constraint, target_kwh)
            finishes.append(end)
            if target_kwh > 1e-9 and (stop := late_end(constraint, end)) is not None:
                top_windows[index] = TopUpWindow(constraint.deadline, data.top_up_soc,
                                                 stop - timedelta(hours=max(data.top_up_window_h, 0.0)), stop)
                # An earlier ready-by time with a higher target than the level may already have filled the battery.
                top_allowed[index] = max([wall(data.top_up_soc), *(wall(item.target_soc)
                                                                   for item in constraints[:index])])
            constraint = Constraint(end, constraint.target_soc, constraint.firm)
            before = [slot for slot in usable if slot.end <= constraint.deadline]
            if capped and not data.cap_override:
                before = [slot for slot in before if under_cap(slot)]
            if limited and not constraint.firm:
                # Up to the floor in the cheapest slots whatever the price; above it only below the limit.
                floor = min(constraint.target_soc, data.floor_soc) if data.floor_soc is not None else None
                floor_kwh = wall(floor)
                place(before, floor_kwh, constraint.deadline, index)
                place([slot for slot in before if under_limit(slot)], target_kwh, constraint.deadline, index)
                reached = delivered(constraint.deadline) if data.wake_h > 0 else energy(constraint.deadline)
                shortfall = max(shortfall, floor_kwh - reached)  # only the floor is a must
                # A slot above the limit is only there for the floor: no more than the floor is bought then (a whole
                # quarter would otherwise charge a little past it at the high price).
                dear = any(not under_limit(slot) for slot in chosen.values() if slot.end <= constraint.deadline)
                planned_kwh = min(target_kwh, floor_kwh if dear else reached)
                limit_short = max(limit_short, target_kwh - planned_kwh)
                need = max(need, planned_kwh)
            else:
                place(before, target_kwh, constraint.deadline, index)
                got = delivered(constraint.deadline) if data.wake_h > 0 else energy(constraint.deadline)
                shortfall = max(shortfall, target_kwh - got)
                need = max(need, target_kwh)
            top = max(top or 0.0, constraint.target_soc)

    # With a price limit, a single window may only use slots below it (not tried while the floor needs dearer ones).
    limit_pool = (lambda slots: [slot for slot in slots if under_limit(slot)]) if limited else (lambda slots: slots)
    # The ready-by times that still need energy. One the battery already meets (the usual time's minimum level while the
    # week plan wants the target on Saturday at 08:00) changes nothing: on 17 Oct 2026 it switched off the single
    # window, the split check and the guard for the running charge, which was then planned to stop for 1.6 øre.
    binding = [index for index, constraint in enumerate(constraints) if wall(constraint.target_soc) > 1e-9]

    def due(index: int) -> datetime:
        return finishes[index] if finishes else constraints[index].deadline

    slack = max(kwh.values(), default=0.0)  # a whole slot may run a little past the level

    def spares(selection: dict) -> bool:
        """Does a selection keep every late window: charged in time order, no more than allowed before the window
        starts and nothing between its end and the ready-by time?"""
        if not top_windows:
            return True
        loss = wake(list(selection.values()))
        remaining = need
        amounts: list[tuple[TimelineSlot, float]] = []
        for slot in sorted(selection.values(), key=lambda item: item.start):
            if remaining <= 1e-9:
                break
            amount = min(kwh[slot.start] - loss.get(slot.start, 0.0), remaining)
            remaining -= amount
            amounts.append((slot, amount))
        for index, window in top_windows.items():
            if sum(amount for slot, amount in amounts if slot.start < window.start) > top_allowed[index] + slack:
                return False
            if any(amount > 1e-9 and slot.end > window.end and slot.start < window.deadline
                   for slot, amount in amounts):
                return False
        return True

    if (data.mode in (MODE_SMART, MODE_MANUAL) and len(binding) == 1 and chosen
            and (not limited or all(under_limit(slot) for slot in chosen.values()))):
        deadline = due(binding[0])
        whole = need
        spared = top_windows.get(binding[0])
        held: dict[datetime, TimelineSlot] = {}
        backup = dict(chosen)
        if spared is not None:
            # Sparing the battery: one block (or the charge running) only for the part up to the level, before the
            # window's end; the slots taken in the late window stay as they are.
            deadline = spared.end
            held = {start: chosen.pop(start) for start in list(chosen) if start in late}
            need = min(need, wall(spared.from_soc))
        if chosen and need > 1e-9:
            pool = limit_pool([slot for slot in usable if slot.end <= deadline and slot.start not in held])
            window = _cheapest_window(pool, need, kwh, data.price_factor, data.keep_start, data.green,
                                      data.prefer_early)
            if window and data.green and _greener(window, list(chosen.values()), need, kwh, data.price_factor):
                chosen = {slot.start: slot for slot in window}
            if window and not _contiguous(chosen.values()):
                if _split_loses(chosen, window, pool, need):
                    chosen.clear()
                    chosen.update({slot.start: slot for slot in window})
            kept = _keep_running(list(chosen.values()), pool, need, kwh, data.price_factor, data.keep_start,
                                 data.charging)
            if kept:
                chosen.clear()
                chosen.update({slot.start: slot for slot in kept})
            top_up(pool, need, deadline)
        need = whole
        if spared is not None:
            chosen.update(held)
            top_up(limit_pool([slot for slot in usable if slot.end <= deadline]), need, deadline)
            if not spares(chosen) or charged_by(deadline) < min(need, wall(constraints[binding[0]].target_soc)) - 1e-6:
                chosen.clear()
                chosen.update(backup)
    elif (data.mode in (MODE_SMART, MODE_MANUAL) and len(binding) > 1 and chosen and data.keep_start is not None
          and not limited):
        # Several ready-by times that each need energy (below the minimum level for the usual time, the target later):
        # the charge running now (or the start announced) still goes on when that meets every one of them and is not
        # clearly dearer.
        last = max(due(index) for index in binding)
        pool = [slot for slot in usable if slot.end <= last]
        kept = _keep_running(list(chosen.values()), pool, need, kwh, data.price_factor, data.keep_start,
                             data.charging)
        if kept:
            before = dict(chosen)
            chosen.clear()
            chosen.update({slot.start: slot for slot in kept})
            top_up(pool, need, last)
            got = delivered if data.wake_h > 0 else energy
            if (any(got(due(index)) < wall(constraints[index].target_soc) - 1e-6 for index in binding)
                    or not spares(chosen)):
                chosen.clear()
                chosen.update(before)

    # Charging happens in time order and stops when the energy is in the battery.
    remaining = need
    planned: list[PlannedSlot] = []
    over_kwh = over_extra = 0.0
    over_max: float | None = None
    co2_grams = co2_kwh = 0.0
    loss = wake(list(chosen.values()))
    for slot in sorted(chosen.values(), key=lambda item: item.start):
        if remaining <= 1e-9:
            break
        lost = loss.get(slot.start, 0.0)
        amount = min(kwh[slot.start] - lost, remaining)
        remaining -= amount
        if slot.co2 is not None:
            co2_grams += amount * slot.co2
            co2_kwh += amount
        if capped and slot.start not in for_minimum and not under_cap(slot):
            price = slot.price * data.price_factor
            over_kwh += amount
            over_extra += amount * max(price - data.price_cap, 0.0)
            over_max = price if over_max is None else max(over_max, price)
        begin = max(slot.start, now)
        # The charger is on from the slot's start; the car draws power once it is awake.
        finish = begin + timedelta(hours=(lost + amount) / data.power_kw)
        planned.append(PlannedSlot(begin, min(finish, slot.end), amount, slot.price, slot.estimated))

    blocks: list[ChargeBlock] = []
    for slot in planned:
        cost = slot.kwh * slot.price * data.price_factor
        if blocks and blocks[-1].end >= slot.start:
            last = blocks[-1]
            blocks[-1] = ChargeBlock(last.start, slot.end, last.kwh + slot.kwh, last.cost + cost,
                                     last.estimated or slot.estimated)
        else:
            blocks.append(ChargeBlock(slot.start, slot.end, slot.kwh, cost, slot.estimated))

    if not charge_now:
        charge_now = any(slot.start <= now < slot.end for slot in planned)
    total = sum(slot.kwh for slot in planned)
    return Schedule(
        slots=tuple(planned),
        blocks=tuple(blocks),
        charge_now=charge_now,
        energy_kwh=round(total, 2),
        cost=round(sum(block.cost for block in blocks), 2) if planned else None,
        estimated=any(slot.estimated for slot in planned),
        target_soc=top,
        shortfall_kwh=round(max(shortfall, 0.0), 2),
        over_cap_kwh=round(over_kwh, 2),
        over_cap_max_price=round(over_max, 4) if over_max is not None else None,
        over_cap_extra=round(over_extra, 2),
        cap_soc=(min(data.soc + (total - over_kwh) * data.efficiency / data.capacity_kwh * 100, 100.0)
                 if capped else None),
        co2=round(co2_grams / co2_kwh) if co2_kwh > 1e-9 and co2_kwh >= total * 0.5 else None,
        limit_kwh=round(max(limit_short, 0.0), 2),
        limit_soc=(min(data.soc + total * data.efficiency / data.capacity_kwh * 100, 100.0) if limited else None),
        top_up=tuple(top_windows[index] for index in sorted(top_windows)),
    )


@dataclass(frozen=True)
class LaterWindow:
    """A cheaper period after the ready-by time for the energy that would cost more than the price limit."""

    kind: str  # "day" (starts 06–18) or "night"
    start: datetime
    end: datetime
    price: float  # mean price per kWh, with the price factor
    estimated: bool


def cheaper_later(timeline: list[TimelineSlot], after: datetime, need_kwh: float, power_kw: float, factor: float,
                  max_price: float | None = None, until: datetime | None = None, zone=None) -> list[LaterWindow]:
    """The cheapest unbroken run of slots after `after` (starting before `until`) that holds need_kwh, one starting in
    the day (06–18 local time) and one in the night, each only when its mean price (with the price factor) is at or
    below max_price."""
    if need_kwh <= 0 or power_kw <= 0:
        return []
    slots = [slot for slot in timeline if slot.start >= after]
    best: dict[str, LaterWindow] = {}
    for index, first in enumerate(slots):
        if until is not None and first.start >= until:
            break
        have = cost = 0.0
        estimated = False
        end = first.start
        for slot in slots[index:]:
            if slot.start != end:
                break  # a gap in the prices
            hours = (slot.end - slot.start).total_seconds() / 3600
            take = min(hours * power_kw, need_kwh - have)
            have += take
            cost += take * slot.price * factor
            estimated = estimated or slot.estimated
            end = slot.start + timedelta(hours=take / power_kw)
            if have >= need_kwh - 1e-9:
                break
        if have < need_kwh - 1e-9:
            continue
        price = cost / have
        if max_price is not None and price > max_price + 1e-9:
            continue
        hour = first.start.astimezone(zone or after.tzinfo).hour  # the local clock (the timeline is in UTC)
        kind = "day" if 6 <= hour < 18 else "night"
        if kind not in best or price < best[kind].price - 1e-9:
            best[kind] = LaterWindow(kind, first.start, end, round(price, 4), estimated)
    return [best[kind] for kind in ("day", "night") if kind in best]


def _wake_losses(slots, kwh: dict, power_kw: float, wake_h: float, now: datetime, charging: bool) -> dict:
    """The energy each slot cannot deliver because the car is still waking up: the first wake_h of every period (a run
    of touching slots) goes to that, except in a period that is charging now."""
    loss: dict = {}
    if wake_h <= 0 or power_kw <= 0:
        return loss
    left = 0.0
    previous_end = None
    for slot in sorted(slots, key=lambda item: item.start):
        if previous_end is None or slot.start != previous_end:
            left = 0.0 if charging and slot.start <= now < slot.end else wake_h * power_kw
        lost = min(left, kwh.get(slot.start, 0.0))
        if lost > 0:
            loss[slot.start] = lost
        left -= lost
        previous_end = slot.end
    return loss


def _delivered(slots, kwh: dict, loss: dict) -> float:
    return sum(kwh.get(slot.start, 0.0) - loss.get(slot.start, 0.0) for slot in slots)


def _top_up(selected: dict, pool, target: float, kwh: dict, wake, factor: float, before: datetime | None = None,
            earliest: bool = False, power_kw: float = 0.0) -> dict:
    """Slots added to `selected` until the ones ending by `before` deliver `target` although every period starts with
    the car waking up: each time the cheapest slot (or the earliest one) that adds energy. A slot that opens a new
    period must give at least MIN_NEW_PERIOD_MINUTES of the energy still missing – a few minutes are taken by making a
    period longer, not with another start and wake-up – unless nothing else can reach the target."""
    selected = dict(selected)
    candidates = [slot for slot in pool if (before is None or slot.end <= before) and kwh.get(slot.start, 0.0) > 0]
    least = power_kw * MIN_NEW_PERIOD_MINUTES / 60
    for _ in range(len(candidates) + 1):
        current = [slot for slot in selected.values() if before is None or slot.end <= before]
        have = _delivered(current, kwh, wake(current))
        missing = target - have
        if missing <= 1e-9:
            break
        edges = {slot.start for slot in current} | {slot.end for slot in current}
        best = fallback = None
        for slot in candidates:
            if slot.start in selected:
                continue
            trial = [*current, slot]
            gain = _delivered(trial, kwh, wake(trial)) - have
            if gain <= 1e-9:
                continue
            key = (slot.start.timestamp(),) if earliest else (round(slot.price * factor, 6), -slot.start.timestamp())
            touches = slot.start in edges or slot.end in edges
            if touches or min(gain, missing) >= least - 1e-9 or not current:
                if best is None or key < best[0]:
                    best = (key, slot)
            elif fallback is None or key < fallback[0]:
                fallback = (key, slot)
        choice = best or fallback
        if choice is None:
            break
        selected[choice[1].start] = choice[1]
    return selected


def _cost_waking(slots, need: float, kwh: dict, factor: float, loss: dict) -> float:
    """Cost of `need` delivered in these slots in time order, the waking time included; infinite if they cannot."""
    remaining, cost = need, 0.0
    for slot in sorted(slots, key=lambda item: item.start):
        if remaining <= 1e-9:
            break
        amount = min(kwh[slot.start] - loss.get(slot.start, 0.0), remaining)
        cost += amount * slot.price * factor
        remaining -= amount
    return cost if remaining <= 1e-6 else math.inf


def _contiguous(slots) -> bool:
    ordered = sorted(slots, key=lambda slot: slot.start)
    return all(a.end == b.start for a, b in zip(ordered, ordered[1:], strict=False))


def _allocation_cost(slots, need: float, kwh: dict, factor: float) -> float:
    """Cost of charging need kWh in these slots, in time order."""
    remaining, cost = need, 0.0
    for slot in sorted(slots, key=lambda item: item.start):
        if remaining <= 1e-9:
            break
        amount = min(kwh[slot.start], remaining)
        cost += amount * slot.price * factor
        remaining -= amount
    return cost


def _keep_running(chosen: list[TimelineSlot], slots: list[TimelineSlot], need: float, kwh: dict, factor: float,
                  keep_start: datetime | None, running: bool = False) -> list[TimelineSlot] | None:
    """The charge running now (or the start already announced) as one run from keep_start, when the new choice is not
    clearly cheaper than going on with it (WINDOW_TIE; RUNNING_TIE for a charge that runs). On 10 Oct a running charge
    stopped at 01:15 to finish at 05:15 for 0.2 øre; a charge must not stop or move for that."""
    if keep_start is None or not chosen:
        return None
    run: list[TimelineSlot] = []
    have = 0.0
    for slot in slots:
        if not run and not (slot.start <= keep_start < slot.end):
            continue
        if run and run[-1].end != slot.start:
            return None
        run.append(slot)
        have += kwh.get(slot.start, 0.0)
        if have >= need - 1e-9:
            break
    if not run or have < need - 1e-9:
        return None
    new_cost = _allocation_cost(chosen, need, kwh, factor)
    kept_cost = _allocation_cost(run, need, kwh, factor)
    tie = max(new_cost * RUNNING_TIE, RUNNING_TIE_MIN) if running else max(new_cost * WINDOW_TIE, WINDOW_TIE_MIN)
    if kept_cost <= new_cost + tie + 1e-9:
        return run
    return None


def _co2(slots, need: float, kwh: dict) -> float | None:
    """CO2 per kWh of charging need kWh in these slots in time order; None unless every slot used has it."""
    remaining, grams, energy = need, 0.0, 0.0
    for slot in sorted(slots, key=lambda item: item.start):
        if remaining <= 1e-9:
            break
        if slot.co2 is None:
            return None
        amount = min(kwh[slot.start], remaining)
        grams += amount * slot.co2
        energy += amount
        remaining -= amount
    return grams / energy if energy > 1e-9 else None


def _greener(window, chosen, need: float, kwh: dict, factor: float) -> bool:
    """The window is cleaner than the chosen slots and costs at most GREEN_TIE more."""
    if not chosen or {slot.start for slot in window} == {slot.start for slot in chosen}:
        return False
    window_co2, chosen_co2 = _co2(window, need, kwh), _co2(chosen, need, kwh)
    if window_co2 is None or (chosen_co2 is not None and window_co2 >= chosen_co2):
        return False
    cost = _allocation_cost(chosen, need, kwh, factor)
    return _allocation_cost(window, need, kwh, factor) <= cost + max(cost * GREEN_TIE, GREEN_TIE_MIN) + 1e-9


def _cheapest_window(slots: list[TimelineSlot], need: float, kwh: dict, factor: float,
                     keep_start: datetime | None = None, green: bool = False,
                     prefer_early: bool = False) -> list[TimelineSlot] | None:
    """The cheapest run of consecutive slots that holds need kWh. Runs within WINDOW_TIE of the cheapest count as
    equally cheap: the one starting at keep_start (the charge running or announced) is kept, otherwise the latest
    wins (the battery sits full for the shortest time). So the plan does not jump for a fraction of a cent."""
    runs: list[tuple[float, list[TimelineSlot]]] = []
    for index in range(len(slots)):
        have, run = 0.0, []
        for slot in slots[index:]:
            if run and run[-1].end != slot.start:
                break
            run.append(slot)
            have += kwh[slot.start]
            if have >= need - 1e-9:
                runs.append((_allocation_cost(run, need, kwh, factor), list(run)))
                break
    if not runs:
        return None
    cheapest = min(cost for cost, _ in runs)
    near = [run for cost, run in runs if cost <= cheapest + max(cheapest * WINDOW_TIE, WINDOW_TIE_MIN) + 1e-9]
    if keep_start is not None:
        kept = next((run for run in near if run[0].start <= keep_start < run[0].end), None)
        if kept is not None:
            return kept
    if green:
        # Nearly as cheap and cleaner: the window with the least CO2 per kWh among those within GREEN_TIE.
        close = [(co2, run) for cost, run in runs
                 if cost <= cheapest + max(cheapest * GREEN_TIE, GREEN_TIE_MIN) + 1e-9
                 and (co2 := _co2(run, need, kwh)) is not None]
        if close:
            return min(close, key=lambda item: item[0])[1]
    if prefer_early:
        # The first window that costs at most EARLY_TIE_KR more than the cheapest: finished sooner for a few øre.
        return next(run for cost, run in runs if cost <= cheapest + EARLY_TIE_KR + 1e-9)
    return near[-1]


# ---------------------------------------------------------------------------------------------
# Plan stability and honest status (Claude AI, 2026-12-11).
# ---------------------------------------------------------------------------------------------

PLAN_KEEP_MIN_KR = 0.50   # a new plan replaces the one already made only when it saves more than this ...
PLAN_KEEP_MIN_PCT = 2.0   # ... and more than this share of its cost (settings plan_keep_min_kr / plan_keep_min_pct)


@dataclass(frozen=True)
class WindowUse:
    """What one charging window delivers when the energy is charged in time order."""

    kwh: float
    cost: float
    end: datetime  # when its share of the energy is in (the window's own end when it is used to the end)


def allocate_windows(windows: list[tuple[datetime, datetime]], timeline: list[TimelineSlot], need_kwh: float,
                     power_kw: float, wake_h: float, now: datetime, deadline: datetime,
                     factor: float = 1.0) -> tuple[float, float, list[WindowUse]]:
    """Charge need_kwh in these windows in time order at power_kw, before the deadline only. A window that has not
    started yet loses wake_h at its start (the car wakes). Returns the energy delivered, its cost at the timeline's
    prices and the use of every window."""
    remaining = max(need_kwh, 0.0)
    delivered = cost = 0.0
    uses: list[WindowUse] = []
    slots = sorted(timeline, key=lambda slot: slot.start)
    for start, end in windows:
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        begin = max(start, now)
        if start > now:
            begin += timedelta(hours=max(wake_h, 0.0))
        stop = min(end, deadline)
        got = spent = 0.0
        finish = start
        cursor = begin
        while remaining > 1e-9 and cursor < stop and power_kw > 0:
            slot = next((item for item in slots if item.start <= cursor < item.end), None)
            seg_end = min(stop, slot.end) if slot is not None else min(stop, cursor + SLOT)
            if slot is None:
                after = next((item.start for item in slots if item.start > cursor), None)
                seg_end = min(seg_end, after) if after is not None else seg_end
            hours = (seg_end - cursor).total_seconds() / 3600
            amount = min(hours * power_kw, remaining)
            price = slot.price if slot is not None else 0.0
            got += amount
            spent += amount * price * factor
            remaining -= amount
            cursor += timedelta(hours=amount / power_kw)
            finish = cursor
            if amount < hours * power_kw - 1e-9:
                break
        uses.append(WindowUse(round(got, 3), round(spent, 3), finish if got > 0 else start))
        delivered += got
        cost += spent
    return delivered, cost, uses


def new_plan_wins(old_cost: float, new_cost: float, old_end: datetime | None, new_end: datetime | None,
                  min_kr: float = PLAN_KEEP_MIN_KR, min_pct: float = PLAN_KEEP_MIN_PCT) -> bool:
    """Does a new plan replace the one already made? Only when it saves more than min_kr AND more than min_pct of the
    old plan's cost (a threshold of 0 is not used), or when it finishes earlier for at most EARLY_TIE_KR more."""
    saving = old_cost - new_cost
    clearly = saving > max(min_kr, 0.0) + 1e-9 and saving > abs(old_cost) * max(min_pct, 0.0) / 100 + 1e-9
    if clearly:
        return True
    if old_end is not None and new_end is not None and new_end < old_end - timedelta(minutes=1):
        return new_cost <= old_cost + EARLY_TIE_KR + 1e-9
    return False
