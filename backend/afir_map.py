"""Public charging stations with the operators' own prices, from their AFIR data (Claude AI, 2026-10-27; user: "Jeg mener
det er ewii og Norlys der er her. Er der ikke andre måder vi kan hente laderne og priser").

Since 14 April 2026 the EU's AFIR (Article 20) makes every operator of public chargers publish its stations and its ad hoc
price in DATEX II through the national access point; Denmark's is Vejdirektoratet's Dataudveksler. The feeds used:

- Spirii's public feed (no key): Spirii, PowerGo, Verdo, Aura, EDF, Looad, Shell Recharge, DEAS, nef Strøm …
- OK (its key is public in the access point's catalogue): OK's stations, without prices (OK's operator price applies).
- EV-EL and TotalEnergies (no key).
- Monta's AFIR endpoints with the user's own Monta Public API application: EWII, Norlys, go'energi, NRGi, Uno-X, Energi
  Fyn, Apcoa …
- Eco-Movement with a token from Eco-Movement: Clever, Circle K, Q8, Allego, Ionity, Lidl, Fastned …

Spirii's operator ids and how the feeds write prices (dates as midnight UTC, local times of day, VAT as a fraction at
Eco-Movement) follow github.com/zipel/ChargingPrices (MIT). A feed is fetched at most every FEED_MAX_AGE and only when a
map or a public charge needs it, parsed site by site in an executor (Spirii writes a price per quarter of an hour, some
70 MB per 1,000 sites), and kept compact in .storage. A site is {"id", "n" name, "o" operator, "a" latitude, "b"
longitude, "s" feed, "g" groups of charge points with the same power and tariff: {"kw", "t" plug types, "c" count,
"tf" tariff}}; a tariff is {"p" [[first date, last date, from minute, to minute, kr/kWh]], "f" kr/kWh at other times,
"s" start fee, "m" [[kr/minute, from minute]]}.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from datetime import UTC
from pathlib import Path
from zoneinfo import ZoneInfo

DK_TZ = ZoneInfo("Europe/Copenhagen")

class _DtCompat:
    @staticmethod
    def utcnow() -> datetime:
        return datetime.now(UTC)

    @staticmethod
    def now() -> datetime:
        return datetime.now(DK_TZ)

    @staticmethod
    def as_local(dt: datetime) -> datetime:
        return dt.astimezone(DK_TZ)

    @staticmethod
    def parse_datetime(raw: str) -> datetime | None:
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except Exception:
            return None

dt_util = _DtCompat()

_LOGGER = logging.getLogger(__name__)

FEED_MAX_AGE = timedelta(hours=6)
FEED_RETRY = timedelta(minutes=30)
FEED_PAUSE = 0.25  # seconds between two requests to the same feed
USER_AGENT = "EV Ledger (Home Assistant integration)"
EUR_TO_DKK = 7.46038  # Denmark's peg; Mercedes-Benz' chargers publish in euro

SPIRII_URL = "https://api.spirii.com/v2/afir/energy-infrastructure-tables"
# The operators with Danish sites in Spirii's feed (it gives at most 1,000 sites per request); 17 is a test operator
SPIRII_CPOS = (1, 4, 7, 8, 10, 16, 20, 25, 36, 37, 44, 47, 50, 56, 57, 59, 83, 84, 90, 99, 106, 140)
OPEN_XML_FEEDS = {
    "ok": "https://ocpi-emobility.okcloud.dk/datex/locations?token=2f917dd0-d3c9-4cbd-b698-343b3df62232",
    "ev-el": "https://api-ev-el.bluebell.dk/datex2/v3/EVEL/EnergyInfrastructureTablePublication",
    "totalenergies": "https://api-te.bluebell.dk/datex2/v3/TEE/EnergyInfrastructureTablePublication",
}
MONTA_API = "https://public-api.monta.com/api/v1"
MONTA_PER_PAGE = 1000
MONTA_MAX_PAGES = 60
ECO_URL = "https://nap-dk.eco-movement.com/datex2/v1/locations"
ECO_MAX_PAGES = 40
FEED_NAMES = {"spirii": "Spirii", "ok": "OK", "ev-el": "EV-EL", "totalenergies": "TotalEnergies", "monta": "Monta",
              "eco": "Eco-Movement"}
PLUGS = {"iec62196t2": "Type 2", "iec62196t2combo": "CCS", "chademo": "CHAdeMO", "iec62196t1": "Type 1",
         "iec62196t1combo": "CCS1", "teslaconnector": "Tesla", "teslar": "Tesla", "teslas": "Tesla",
         "domesticf": "Schuko", "iec60309x2three32": "CEE", "iec62196t3a": "Type 3", "nacs": "NACS"}
# A station from this power counts as DC; an average charging power above AC_MAX_KW was on a DC point
AC_MAX_KW = 22.5
MINUTES_PER_DAY = 1440


# ---------------------------------------------------------------- reading DATEX II (JSON)

def _enum(node: Any) -> str | None:
    """A DATEX enum: {"value": "pricePerKWh"} (Spirii) or the bare string."""
    if isinstance(node, dict):
        node = node.get("value")
    return node if isinstance(node, str) and node else None


def _multi(node: Any) -> str | None:
    """A multilingual text ({"values": [{"lang", "value"}]}), Danish first; or a bare string."""
    if isinstance(node, str):
        return node.strip() or None
    if isinstance(node, dict):
        values = node.get("values")
        if isinstance(values, list):
            texts = [(item.get("lang"), item.get("value")) for item in values if isinstance(item, dict)]
            for lang, value in sorted(texts, key=lambda item: item[0] != "da"):
                if isinstance(value, str) and value.strip():
                    return value.strip()
        if isinstance(node.get("value"), str):
            return node["value"].strip() or None
    return None


def _num(node: Any) -> float | None:
    if isinstance(node, dict):
        node = node.get("value")
    if isinstance(node, bool):
        return None
    try:
        value = float(node)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _find(node: Any, key: str, depth: int = 0) -> Any:
    """The first value under key anywhere in node (depth-first, bounded)."""
    if depth > 12:
        return None
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for value in node.values():
            if (found := _find(value, key, depth + 1)) is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            if (found := _find(value, key, depth + 1)) is not None:
                return found
    return None


def _coordinates(node: Any, depth: int = 0) -> tuple[float, float] | None:
    """The first object with a latitude and a longitude."""
    if depth > 12:
        return None
    if isinstance(node, dict):
        lat, lon = _num(node.get("latitude")), _num(node.get("longitude"))
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
        for value in node.values():
            if (found := _coordinates(value, depth + 1)) is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            if (found := _coordinates(value, depth + 1)) is not None:
                return found
    return None


def _minute_of_day(text: Any) -> int | None:
    """"21:45" -> 1305, "24:00" -> 1440."""
    if not isinstance(text, str) or not re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", text.strip()):
        return None
    hours, minutes = text.strip().split(":")[:2]
    return min(int(hours) * 60 + int(minutes), MINUTES_PER_DAY)


def _kroner(price: dict, currency: str | None) -> float | None:
    """The price including VAT, in kroner (DATEX writes VAT in percent, Eco-Movement mostly as a fraction)."""
    value = _num(price.get("value"))
    if value is None or value < 0:
        return None
    rate = _num(price.get("taxRate"))
    included = price.get("taxIncluded")
    if included is False and rate and rate > 0:
        value *= 1 + (rate if rate <= 1 else rate / 100)
    if currency and currency.upper() == "EUR":
        value *= EUR_TO_DKK
    elif currency and currency.upper() != "DKK":
        return None
    return round(value, 4)


def tariff_from_prices(prices: Any, currency: str | None) -> dict | None:
    """A DATEX energyPrice list as a compact tariff (None when it has no price per kWh or start fee)."""
    if not isinstance(prices, list):
        return None
    periods: list[list] = []
    fallback = start = None
    minute: list[list] = []
    for price in prices:
        if not isinstance(price, dict) or (value := _kroner(price, currency)) is None:
            continue
        kind = _enum(price.get("priceType"))
        if value == 0:
            # An empty price field, not free charging (Verdo's site-29445: 0 kr/kWh "ad hoc", last updated 2024-03-05)
            continue
        if kind == "pricePerKWh":
            period = price.get("overallPeriod")
            if not isinstance(period, dict):
                fallback = value if fallback is None else fallback
                continue
            first = str(period.get("overallStartTime") or "")[:10]
            last = str(period.get("overallEndTime") or "")[:10] or "9999-12-31"
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", first):
                fallback = value if fallback is None else fallback
                continue
            windows = []
            for valid in period.get("validPeriod") or []:
                for time in (valid.get("recurringTimePeriodOfDay") or []) if isinstance(valid, dict) else []:
                    start_min = _minute_of_day(time.get("startTimeOfPeriod")) if isinstance(time, dict) else None
                    end_min = _minute_of_day(time.get("endTimeOfPeriod")) if isinstance(time, dict) else None
                    if start_min is not None and end_min is not None and end_min > start_min:
                        windows.append((start_min, end_min))
            for start_min, end_min in windows or [(0, MINUTES_PER_DAY)]:
                periods.append([first, last, start_min, end_min, value])
        elif kind in ("flatRate", "basePrice"):
            start = value
        elif kind == "pricePerMinute":
            applicability = price.get("timeBasedApplicability") or {}
            from_minute = _num(applicability.get("fromMinute")) if isinstance(applicability, dict) else None
            minute.append([value, int(from_minute or 0)])
    if not periods and fallback is None and start is None:
        return None
    tariff: dict = {"p": _merge(periods)}
    if fallback is not None:
        tariff["f"] = fallback
    if start is not None:
        tariff["s"] = start
    if minute:
        tariff["m"] = minute
    return tariff


def _merge(periods: list[list]) -> list[list]:
    """Neighbouring windows of the same dates and price as one (Spirii's 192 quarters of an hour mostly become two)."""
    merged: list[list] = []
    for item in sorted(periods, key=lambda p: (p[0], p[1], p[2])):
        last = merged[-1] if merged else None
        if last and last[0] == item[0] and last[1] == item[1] and last[4] == item[4] and last[3] >= item[2]:
            last[3] = max(last[3], item[3])
        else:
            merged.append(list(item))
    return merged


def price_at(tariff: dict | None, when: datetime) -> float | None:
    """The tariff's price per kWh at a local time; an old tariff gives the last known price for that time of day."""
    if not tariff:
        return None
    day, minute = when.date().isoformat(), when.hour * 60 + when.minute
    best = stale = None
    for first, last, start, end, value in tariff.get("p") or []:
        if not start <= minute < end:
            continue
        if first <= day <= last:
            if best is None or first > best[0]:
                best = (first, value)
        elif first <= day and (stale is None or first > stale[0]):
            stale = (first, value)
    if best is not None:
        return best[1]
    if tariff.get("f") is not None:
        return tariff["f"]
    return stale[1] if stale is not None else None


def price_range(tariff: dict | None, when: datetime) -> tuple[float, float] | None:
    """The lowest and highest price per kWh of the tariff on that local day."""
    if not tariff:
        return None
    day = when.date().isoformat()
    values = [value for first, last, _start, _end, value in tariff.get("p") or [] if first <= day <= last]
    if tariff.get("f") is not None:
        values.append(tariff["f"])
    return (min(values), max(values)) if values else None


def _plug(node: Any) -> str | None:
    kind = _enum(node)
    return PLUGS.get(kind.lower(), kind) if kind else None


def _group(points: list[tuple[float | None, set[str], dict | None]]) -> list[dict]:
    """Charge points of the same power and tariff as one group with a count."""
    groups: dict[str, dict] = {}
    for kw, plugs, tariff in points:
        key = json.dumps([kw, tariff], sort_keys=True)
        group = groups.setdefault(key, {"kw": kw, "t": [], "c": 0, "tf": tariff})
        group["c"] += 1
        group["t"] = sorted(set(group["t"]) | plugs)
    return sorted(groups.values(), key=lambda g: -(g["kw"] or 0))


def site_from_json(site: dict, feed: str) -> dict | None:
    """One DATEX II (JSON) site as a compact site, or None without a position or charge points."""
    coords = _coordinates(site.get("locationReference")) or _coordinates(site.get("entrance"))
    if coords is None:
        return None
    operator = (_multi(_find(site.get("operator"), "name")) or _multi(_find(site.get("energyDistributor"), "name")))
    name = _multi(site.get("name")) or _multi(site.get("brand"))
    points = []
    for station in site.get("energyInfrastructureStation") or []:
        if not isinstance(station, dict):
            continue
        operator = operator or _multi(_find(station.get("energyDistributor"), "name"))
        for refill in station.get("refillPoint") or []:
            point = refill.get("aegiElectricChargingPoint", refill) if isinstance(refill, dict) else None
            if not isinstance(point, dict):
                continue
            watts, plugs = [], set()
            for connector in point.get("connector") or []:
                if isinstance(connector, dict):
                    if (power := _num(connector.get("maxPowerAtSocket"))) is not None and power > 0:
                        watts.append(power)
                    if plug := _plug(connector.get("connectorType")):
                        plugs.add(plug)
            tariff = None
            energies = list(point.get("electricEnergy") or [])
            energies += [product.get("aegiElectricEnergy") for product in point.get("energyProduct") or []
                         if isinstance(product, dict)]
            for energy in energies:
                for rate in (energy.get("energyRate") or []) if isinstance(energy, dict) else []:
                    if not isinstance(rate, dict) or _enum(rate.get("ratePolicy")) not in (None, "adHoc"):
                        continue
                    currencies = rate.get("applicableCurrency")
                    currency = (currencies[0] if isinstance(currencies, list) and currencies else currencies)
                    tariff = tariff_from_prices(rate.get("energyPrice"), currency if isinstance(currency, str) else None)
                    if tariff:
                        break
                if tariff:
                    break
            points.append((round(max(watts) / 1000, 1) if watts else None, plugs, tariff))
    if not points:
        return None
    if not name:
        address = _find(site.get("locationReference"), "address")
        street = _multi(_find(_find(address, "addressLine"), "text")) if address else None
        city = _multi(address.get("city")) if isinstance(address, dict) else None
        name = ", ".join(part for part in (street, city) if part) or operator
    site_id = site.get("idG") or site.get("id") or f"{coords[0]:.5f},{coords[1]:.5f}"
    return {"id": f"{feed}:{site_id}", "n": name, "o": operator, "a": round(coords[0], 6), "b": round(coords[1], 6),
            "s": feed, "g": _group(points)}


def sites_from_json(raw: bytes | str, feed: str) -> list[dict]:
    """Every site of a DATEX II (JSON) publication, read one site at a time (the whole tree of a large feed with its
    prices per quarter of an hour would take far more memory than the text)."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    decoder = json.JSONDecoder()
    sites: list[dict] = []
    for match in re.finditer(r'"energyInfrastructureSite"\s*:\s*\[', text):
        index = match.end()
        while True:
            while index < len(text) and text[index] in " \t\r\n,":
                index += 1
            if index >= len(text) or text[index] != "{":
                break
            try:
                site, index = decoder.raw_decode(text, index)
            except ValueError:
                break
            if isinstance(site, dict) and (compact := site_from_json(site, feed)) is not None:
                sites.append(compact)
    return sites


# ---------------------------------------------------------------- reading DATEX II (XML)

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(element: ET.Element, name: str) -> ET.Element | None:
    return next((child for child in element if _local(child.tag) == name), None)


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _descendant(element: ET.Element | None, name: str) -> ET.Element | None:
    if element is None:
        return None
    return next((item for item in element.iter() if _local(item.tag) == name), None)


def _xml_text(element: ET.Element | None) -> str | None:
    """A multilingual text (…<values><value>…) or a plain one."""
    if element is None:
        return None
    value = _descendant(element, "value")
    text = (value.text if value is not None else element.text) or ""
    return text.strip() or None


def _xml_tariff(holder: ET.Element) -> dict | None:
    """A station's or point's price: a RateTable's per-unit line (bluebell) or DATEX energyPrice elements."""
    for rates in _children(holder, "rates"):
        currency = _xml_text(_child(rates, "applicableCurrency"))
        for line in rates.iter():
            if _local(line.tag) != "rateLine":
                continue
            kind = _xml_text(_child(line, "rateLineType"))
            value = _num(_xml_text(_child(line, "value")))
            if value is None or currency not in (None, "DKK", "EUR"):
                continue
            value = round(value * (EUR_TO_DKK if currency == "EUR" else 1), 4)
            if kind == "perUnit":
                return {"p": [], "f": value}
    prices = []
    currency = None
    for element in holder.iter():
        name = _local(element.tag)
        if name == "applicableCurrency" and currency is None:
            currency = (element.text or "").strip() or None
        elif name == "energyPrice":
            price: dict = {"priceType": _xml_text(_child(element, "priceType")),
                           "value": _xml_text(_child(element, "value"))}
            included = _xml_text(_child(element, "taxIncluded"))
            if included is not None:
                price["taxIncluded"] = included.lower() == "true"
            price["taxRate"] = _xml_text(_child(element, "taxRate"))
            prices.append(price)
    return tariff_from_prices(prices, currency) if prices else None


def site_from_xml(site: ET.Element, feed: str) -> dict | None:
    lat = _num(_xml_text(_descendant(site, "latitude")))
    lon = _num(_xml_text(_descendant(site, "longitude")))
    if lat is None or lon is None:
        return None
    name = _xml_text(_child(site, "name"))
    operator_element = _child(site, "operator")
    operator = _xml_text(_child(operator_element, "name")) if operator_element is not None else None
    points = []
    for station in _children(site, "energyInfrastructureStation"):
        station_tariff = _xml_tariff(station)
        for refill in _children(station, "refillPoint"):
            watts, plugs = [], set()
            for connector in _children(refill, "connector"):
                if (power := _num(_xml_text(_child(connector, "maxPowerAtSocket")))) is not None and power > 0:
                    watts.append(power)
                if (kind := _xml_text(_child(connector, "connectorType"))) is not None:
                    plugs.add(PLUGS.get(kind.lower(), kind))
            points.append((round(max(watts) / 1000, 1) if watts else None, plugs, _xml_tariff(refill) or station_tariff))
    if not points:
        return None
    return {"id": f"{feed}:{site.get('id') or f'{lat:.5f},{lon:.5f}'}", "n": name or operator, "o": operator,
            "a": round(lat, 6), "b": round(lon, 6), "s": feed, "g": _group(points)}


def sites_from_xml(raw: bytes, feed: str) -> list[dict]:
    """Every site of a DATEX II (XML) publication, one site at a time."""
    sites: list[dict] = []
    try:
        for _event, element in ET.iterparse(io.BytesIO(raw), events=("end",)):
            if _local(element.tag) == "energyInfrastructureSite":
                if (compact := site_from_xml(element, feed)) is not None:
                    sites.append(compact)
                element.clear()
    except ET.ParseError as err:
        _LOGGER.debug("%s: XML not read: %s", feed, err)
    return sites


# ---------------------------------------------------------------- the feeds


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _pack(feed: dict) -> dict:
    tariffs: list[dict] = []
    keys: dict[int, int] = {}
    sites = []
    for site in feed.get("sites") or []:
        groups = []
        for group in site.get("g") or []:
            tariff = group.get("tf")
            packed = {key: value for key, value in group.items() if key != "tf"}
            if tariff:
                if id(tariff) not in keys:
                    keys[id(tariff)] = len(tariffs)
                    tariffs.append(tariff)
                packed["k"] = keys[id(tariff)]
            groups.append(packed)
        sites.append({**site, "g": groups})
    return {**feed, "sites": sites, "tariffs": tariffs}


def _intern(sites: list[dict]) -> list[dict]:
    """Share identical tariff dicts in memory so large AFIR feeds stay compact."""
    seen: dict[str, dict] = {}
    for site in sites:
        for group in site.get("g") or []:
            tf = group.get("tf")
            if isinstance(tf, dict):
                k = json.dumps(tf, sort_keys=True)
                group["tf"] = seen.setdefault(k, tf)
    return sites


def _unpack(feed: dict) -> dict:
    tariffs = feed.get("tariffs") or []
    sites = []
    for site in feed.get("sites") or []:
        if not isinstance(site, dict):
            continue
        groups = []
        for group in site.get("g") or []:
            unpacked = {key: value for key, value in group.items() if key != "k"}
            index = group.get("k")
            unpacked["tf"] = tariffs[index] if isinstance(index, int) and 0 <= index < len(tariffs) else group.get("tf")
            groups.append(unpacked)
        sites.append({**site, "g": groups})
    return {key: value for key, value in feed.items() if key != "tariffs"} | {"sites": _intern(sites)}


async def _pause() -> None:
    if FEED_PAUSE:
        await asyncio.sleep(FEED_PAUSE)


def _regroup(groups: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for group in groups:
        key = json.dumps([group.get("kw"), group.get("tf")], sort_keys=True)
        if key in merged:
            merged[key]["c"] += group.get("c", 1)
            merged[key]["t"] = sorted(set(merged[key]["t"]) | set(group.get("t") or []))
        else:
            merged[key] = dict(group)
    return sorted(merged.values(), key=lambda g: -(g.get("kw") or 0))


class AfirMapService:
    """Standalone Danish AFIR + Tesla Supercharger map service (runs in Docker without HA)."""

    def __init__(self, data_dir: str = "/data") -> None:
        self.data_dir = Path(data_dir)
        self.afir_file = self.data_dir / "afir_cache.json"
        self.sc_file = self.data_dir / "superchargers_cache.json"
        self.feeds: dict[str, dict] = {}
        self.superchargers: list[list[Any]] = []
        self._loaded = False
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._retry: dict[str, datetime] = {}

    def _load_sync(self) -> None:
        if self.afir_file.is_file():
            try:
                raw = json.loads(self.afir_file.read_text(encoding="utf-8"))
                inner = raw.get("data") if isinstance(raw.get("data"), dict) else raw
                if isinstance(inner.get("feeds"), dict):
                    self.feeds = {
                        name: _unpack(feed)
                        for name, feed in inner["feeds"].items()
                        if isinstance(feed, dict)
                    }
            except Exception as err:
                _LOGGER.warning("Could not load afir_cache.json: %s", err)
        if self.sc_file.is_file():
            try:
                raw = json.loads(self.sc_file.read_text(encoding="utf-8"))
                inner = raw.get("data") if isinstance(raw.get("data"), dict) else raw
                sites = inner.get("sites")
                if isinstance(sites, list):
                    self.superchargers = sites
            except Exception as err:
                _LOGGER.warning("Could not load superchargers_cache.json: %s", err)

    async def ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        await asyncio.to_thread(self._load_sync)

    def refreshing(self) -> bool:
        return self._task is not None and not self._task.done()

    def stale_feeds(self) -> list[str]:
        now = dt_util.utcnow()
        out = []
        for feed in ("spirii", *OPEN_XML_FEEDS):
            fetched = dt_util.parse_datetime((self.feeds.get(feed) or {}).get("at") or "")
            if (fetched is None or now - fetched > FEED_MAX_AGE) and now >= self._retry.get(feed, now):
                out.append(feed)
        return out

    def ensure_fresh(self) -> None:
        if self.refreshing() or not self.stale_feeds():
            return
        self._task = asyncio.create_task(self.refresh(), name="evledger_afir_refresh")

    async def refresh(self, force: bool = False) -> dict[str, Any]:
        async with self._lock:
            await self.ensure_loaded()
            targets = ["spirii", *OPEN_XML_FEEDS] if force else self.stale_feeds()
            if not targets:
                return self.status()
            async with aiohttp.ClientSession() as session:
                for feed in targets:
                    try:
                        sites = await self._fetch_feed(session, feed)
                    except Exception as err:
                        self._retry[feed] = dt_util.utcnow() + FEED_RETRY
                        old = self.feeds.get(feed) or {}
                        self.feeds[feed] = {**old, "error": str(err)[:180]}
                        _LOGGER.warning("AFIR feed %s failed: %s", feed, err)
                        continue
                    self.feeds[feed] = {"at": dt_util.utcnow().isoformat(), "sites": _intern(sites), "error": None}
                    _LOGGER.info("AFIR feed %s updated: %d sites", feed, len(sites))
            await asyncio.to_thread(self._save_sync)
            return self.status()

    def _save_sync(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {"feeds": {name: _pack(data) for name, data in self.feeds.items()}}
        tmp = self.afir_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.afir_file)

    async def _get(self, session: aiohttp.ClientSession, url: str, **kwargs) -> bytes:
        headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", **kwargs.pop("headers", {})}
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=180), **kwargs) as resp:
            resp.raise_for_status()
            return await resp.read()

    async def _fetch_feed(self, session: aiohttp.ClientSession, feed: str) -> list[dict]:
        if feed == "spirii":
            sites: list[dict] = []
            for cpo in SPIRII_CPOS:
                raw = await self._get(session, SPIRII_URL, params={"countryIsos": "DK", "cpoId": cpo}, headers={"Accept": "application/json"})
                sites += await asyncio.to_thread(sites_from_json, raw, feed)
                await _pause()
            if not sites:
                raise ValueError("Ingen sites i Spirii-feed")
            return sites
        if feed in OPEN_XML_FEEDS:
            raw = await self._get(session, OPEN_XML_FEEDS[feed])
            return await asyncio.to_thread(sites_from_xml, raw, feed)
        return []

    def status(self) -> dict[str, Any]:
        total_sites = sum(len((f or {}).get("sites") or []) for f in self.feeds.values())
        return {
            "sites": total_sites,
            "superchargers": len(self.superchargers),
            "loading": self.refreshing(),
            "feeds": {
                k: {"sites": len((v or {}).get("sites") or []), "at": (v or {}).get("at"), "error": (v or {}).get("error")}
                for k, v in self.feeds.items()
            },
        }

    async def stations_around(
        self,
        lat: float,
        lon: float,
        radius_km: float = 20.0,
        fast_only: bool = False,
        search: str = "",
        limit: int = 180,
    ) -> dict[str, Any]:
        await self.ensure_loaded()
        self.ensure_fresh()
        when = dt_util.now()
        max_m = max(0.5, min(150.0, float(radius_km))) * 1000.0
        dlat = max_m / 111000.0
        dlon = max_m / (111000.0 * max(0.2, math.cos(math.radians(lat))))
        q = (search or "").strip().lower()
        found: list[tuple[float, dict[str, Any]]] = []

        # 1. Tesla Superchargers
        for row in self.superchargers:
            if not isinstance(row, list) or len(row) < 3:
                continue
            slat, slon = float(row[0]), float(row[1])
            if abs(slat - lat) > dlat or abs(slon - lon) > dlon:
                continue
            m = _haversine_m(lat, lon, slat, slon)
            if m > max_m:
                continue
            name = f"Tesla Supercharger {row[2]}"
            if q and q not in name.lower() and q not in "tesla supercharger":
                continue
            kw = float(row[3]) if len(row) >= 4 and row[3] else 250.0
            found.append((m, {
                "id": f"sc:{slat:.4f},{slon:.4f}",
                "kind": "supercharger",
                "name": name,
                "operator": "Tesla",
                "latitude": slat,
                "longitude": slon,
                "max_kw": kw,
                "fast": True,
                "points": None,
                "connectors": [{"type": "CCS / Tesla", "kw": kw, "count": 1}],
                "price": None,
                "price_source": "operator",
                "feed": "Tesla Supercharger",
                "distance_km": round(m / 1000.0, 2),
            }))

        # 2. AFIR stations with live operator prices
        for feed_data in self.feeds.values():
            for site in (feed_data or {}).get("sites") or []:
                slat = site.get("a")
                slon = site.get("b")
                if slat is None or slon is None:
                    continue
                if abs(slat - lat) > dlat or abs(slon - lon) > dlon:
                    continue
                m = _haversine_m(lat, lon, slat, slon)
                if m > max_m:
                    continue
                st = site_station(site, m)
                is_fast = bool(st.get("max_kw") and float(st["max_kw"]) > AC_MAX_KW)
                if fast_only and not is_fast:
                    continue
                if q and q not in str(st.get("name") or "").lower() and q not in str(st.get("operator") or "").lower():
                    continue
                pr = site_prices(site, when)
                best_price = pr["dc"] if (is_fast and pr["dc"] is not None) else (pr["ac"] if pr["ac"] is not None else pr["dc"])
                st.update({
                    "fast": is_fast,
                    "price": round(float(best_price), 2) if best_price is not None else None,
                    "price_normal": round(float(pr["ac"]), 2) if pr["ac"] is not None else None,
                    "price_fast": round(float(pr["dc"]), 2) if pr["dc"] is not None else None,
                    "price_source": "station" if best_price is not None else "default",
                    "start_fee": pr["start_fee"],
                    "minute_fees": pr["minute_fees"],
                    "day_range": pr["day_range"],
                    "distance_km": round(m / 1000.0, 2),
                })
                found.append((m, st))

        found.sort(key=lambda x: x[0])
        return {
            "stations": [st for _, st in found[:limit]],
            "total_in_radius": len(found),
            "currency": "DKK",
            "afir": self.status(),
        }


afir_map = AfirMapService("/data")

# ---------------------------------------------------------------- a site's price

def site_station(site: dict, meters: float | None = None) -> dict:
    """A site as a station for the map and the candidates (the ledger's station shape)."""
    powers = [group["kw"] for group in site.get("g") or [] if group.get("kw")]
    plugs: dict[tuple, int] = {}
    for group in site.get("g") or []:
        for plug in group.get("t") or ["Stik"]:
            plugs[(plug, group.get("kw"))] = plugs.get((plug, group.get("kw")), 0) + group.get("c", 1)
    station = {"name": site.get("n") or site.get("o"), "operator": site.get("o"), "latitude": site["a"],
               "longitude": site["b"], "max_kw": max(powers) if powers else None,
               "points": sum(group.get("c", 1) for group in site.get("g") or []) or None,
               "connectors": [{"type": plug, "kw": kw, "count": count} for (plug, kw), count in plugs.items()],
               "kind": "afir", "id": f"afir:{site['id']}", "feed": FEED_NAMES.get(site.get("s"), site.get("s"))}
    if meters is not None:
        station["distance_m"] = round(meters)
    return station


def site_prices(site: dict, when: datetime) -> dict:
    """A site's price per kWh now on AC and on DC (the cheapest point of each), its start fee and minute fees."""
    ac = dc = None
    start = None
    minute: list[list] = []
    span: tuple[float, float] | None = None
    for group in site.get("g") or []:
        tariff = group.get("tf")
        price = price_at(tariff, when)
        if price is None:
            continue
        if (group.get("kw") or 0) > AC_MAX_KW:
            dc = price if dc is None else min(dc, price)
        else:
            ac = price if ac is None else min(ac, price)
        if tariff.get("s") is not None:
            start = tariff["s"] if start is None else min(start, tariff["s"])
        for fee in tariff.get("m") or []:
            if fee not in minute:
                minute.append(fee)
        if (day := price_range(tariff, when)) is not None:
            span = day if span is None else (min(span[0], day[0]), max(span[1], day[1]))
    return {"ac": ac, "dc": dc, "start_fee": start, "minute_fees": minute,
            "day_range": list(span) if span and span[0] != span[1] else None}


def charge_price(site: dict, started: datetime, avg_kw: float | None, minutes: float | None) -> tuple[float | None, float]:
    """The price per kWh of a charge at the site (DC when the car charged faster than AC can, else AC; the price at the
    start), and its fixed costs (start fee, and minute fees from the first minute)."""
    prices = site_prices(site, started)
    dc_used = avg_kw is not None and avg_kw > AC_MAX_KW
    per_kwh = (prices["dc"] if dc_used else prices["ac"]) if avg_kw is not None else None
    if per_kwh is None:
        per_kwh = prices["dc"] if prices["dc"] is not None else prices["ac"]
    extra = prices["start_fee"] or 0.0
    for per_minute, from_minute in prices["minute_fees"]:
        if from_minute == 0 and minutes:
            extra += per_minute * minutes
    return per_kwh, round(extra, 2)
