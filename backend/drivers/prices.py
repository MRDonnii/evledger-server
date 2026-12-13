"""Live Danish electricity prices & CO2 from Strømligning (pystromligning, MIT) and Energi Data Service."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

try:
    from pystromligning import Aggregation, Stromligning
except ImportError:
    Aggregation = None  # type: ignore
    Stromligning = None  # type: ignore

from ..core.plan import SLOT, PriceSlot

_LOGGER = logging.getLogger(__name__)

EDS_SPOT_URL = "https://api.energidataservice.dk/dataset/Elspotprices"
EDS_DAYAHEAD_URL = "https://api.energidataservice.dk/dataset/DayAheadPrices"
EDS_CO2_URL = "https://api.energidataservice.dk/dataset/CO2EmisProg"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
ZIPPOPOTAM_URL = "https://api.zippopotam.us/dk"


async def lookup_dk_postal(postal_code: str) -> dict[str, Any]:
    code = "".join(ch for ch in str(postal_code or "") if ch.isdigit())[:4]
    if len(code) != 4:
        raise ValueError("Indtast et gyldigt 4-cifret dansk postnummer")
    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "EVLedgerServer/0.4.0"}) as client:
        # 1. Zippopotam (fast, returns Danish city name + lat/lon)
        try:
            r = await client.get(f"{ZIPPOPOTAM_URL}/{code}")
            if r.status_code == 200:
                places = r.json().get("places") or []
                if places:
                    p0 = places[0]
                    return {
                        "postal": code,
                        "city": str(p0.get("place name") or code),
                        "lat": float(p0["latitude"]),
                        "lon": float(p0["longitude"]),
                    }
        except Exception:
            pass
        # 2. OpenStreetMap Nominatim fallback
        r = await client.get(
            NOMINATIM_URL,
            params={"postalcode": code, "country": "Denmark", "format": "json", "limit": 1},
        )
        if r.status_code == 200:
            rows = r.json() or []
            if rows:
                d = rows[0]
                city = str(d.get("display_name") or code).split(",")[0].strip()
                return {"postal": code, "city": city, "lat": float(d["lat"]), "lon": float(d["lon"])}
    raise ValueError(f"Postnummer {code} ikke fundet")


async def discover_stromligning(
    postal_code: str = "",
    lat: float | None = None,
    lon: float | None = None,
    api_key: str = "",
) -> dict[str, Any]:
    """Find Danish grid operator (netselskab) and full catalog of electricity providers via Strømligning."""
    if Stromligning is None:
        raise RuntimeError("pystromligning er ikke installeret")
    city = ""
    if postal_code and (lat is None or lon is None):
        loc = await lookup_dk_postal(postal_code)
        lat, lon, city = loc["lat"], loc["lon"], loc["city"]
    if lat is None or lon is None:
        raise ValueError("Postnummer eller koordinater mangler")

    def _run() -> dict[str, Any]:
        client = Stromligning(api_key=api_key.strip() or None) if api_key.strip() else Stromligning()
        client.set_location(float(lat), float(lon))
        sup = client.supplier or {}
        price_area = str(sup.get("priceArea") or "DK1")
        now_iso = datetime.now(UTC).isoformat()

        companies: list[dict[str, Any]] = []
        raw_companies = []
        try:
            raw_companies = client._get_response(f"/companies?region={price_area}&includeProduction=false") or []
        except Exception:
            raw_companies = []

        if raw_companies:
            for comp in raw_companies:
                if not isinstance(comp, dict):
                    continue
                comp_name = str(comp.get("name") or "").strip()
                comp_link = str(comp.get("link") or "").strip()
                for prod in comp.get("products") or []:
                    if not isinstance(prod, dict) or not prod.get("id"):
                        continue
                    if prod.get("productType") == "production":
                        continue
                    active_prices = []
                    for p in prod.get("prices") or []:
                        if not isinstance(p, dict) or not p.get("enabled", True):
                            continue
                        to_d = p.get("toDate")
                        from_d = p.get("fromDate")
                        if to_d and str(to_d) < now_iso:
                            continue
                        if from_d and str(from_d) > now_iso:
                            continue
                        active_prices.append({
                            "name": str(p.get("name") or ""),
                            "amount": p.get("amount"),
                            "variable": bool(p.get("variable", False)),
                        })
                    fees = [
                        {
                            "name": str(f.get("name") or ""),
                            "amount": f.get("amount"),
                            "type": str(f.get("feeType") or ""),
                            "frequency": str(f.get("frequency") or ""),
                        }
                        for f in (prod.get("fees") or [])
                        if isinstance(f, dict) and f.get("amount") is not None
                    ]
                    companies.append({
                        "id": str(prod.get("id", "")),
                        "name": f"{comp_name} - {prod.get('name', '')}".strip(" -"),
                        "company_name": comp_name,
                        "product_name": str(prod.get("name") or ""),
                        "product_type": str(prod.get("productType") or ""),
                        "surcharge": prod.get("consumptionSurcharge"),
                        "subscription_monthly": prod.get("subscriptionMonthly"),
                        "fees_monthly": prod.get("feesMonthly"),
                        "fixed_price": prod.get("fixedPrice"),
                        "resolution": str(prod.get("resolution") or ""),
                        "payment_conditions": str(prod.get("paymentConditions") or ""),
                        "payment_frequency": str(prod.get("paymentFrequency") or ""),
                        "binding_period": prod.get("bindingPeriod"),
                        "link": str(prod.get("link") or comp_link),
                        "prices": active_prices,
                        "fees": fees,
                    })
        else:
            comps = client.available_companies or []
            companies = [
                {
                    "id": str(c.get("id", "")),
                    "name": str(c.get("name", "")),
                    "product_type": str(c.get("productType", "")),
                }
                for c in comps
                if isinstance(c, dict) and c.get("id")
            ]

        companies.sort(key=lambda x: x["name"].lower())
        return {
            "postal": postal_code,
            "city": city,
            "lat": float(lat),
            "lon": float(lon),
            "supplier": {
                "id": str(sup.get("id", "")),
                "name": str(sup.get("companyName") or sup.get("name") or "Ukendt netselskab"),
                "price_area": price_area,
            },
            "companies": companies,
        }

    return await asyncio.to_thread(_run)


class PriceProvider:
    """Fetches DK1/DK2 spot prices (+ VAT & tariff) and CO2 prognosis directly from Energi Data Service."""

    def __init__(self) -> None:
        self.slots: list[PriceSlot] = []
        self.co2: dict[datetime, float] = {}
        self.last_fetch: datetime | None = None
        self.last_source: str = "none"
        self.last_error: str | None = None
        self._ha_slots: list[PriceSlot] = []

    def set_ha_prices(self, raw_slots: list[dict[str, Any]]) -> None:
        parsed: list[PriceSlot] = []
        for item in raw_slots:
            try:
                start = datetime.fromisoformat(str(item["start"]).replace("Z", "+00:00")).astimezone(UTC)
                end = datetime.fromisoformat(str(item["end"]).replace("Z", "+00:00")).astimezone(UTC)
                price = float(item["price"])
                parsed.append(PriceSlot(start, end, price, bool(item.get("estimated", False))))
            except (KeyError, ValueError, TypeError):
                continue
        if parsed:
            self._ha_slots = sorted(parsed, key=lambda s: s.start)
            self.slots = self._ha_slots
            self.last_source = "ha_bridge"
            self.last_fetch = datetime.now(UTC)

    async def refresh_if_due(self, settings: dict[str, str], force: bool = False) -> list[PriceSlot]:
        now = datetime.now(UTC)
        if settings.get("price_source") == "ha_bridge" and self._ha_slots and not force:
            return self._ha_slots
        if not force and self.last_fetch and (now - self.last_fetch) < timedelta(minutes=30) and self.slots:
            return self.slots
        last_try = getattr(self, "_last_attempt", None)
        if not force and last_try and (now - last_try) < timedelta(minutes=2):
            return self.slots
        self._last_attempt = now

        area = settings.get("price_area", "DK1")
        vat_raw = settings.get("vat_rate")
        vat = float(vat_raw) if vat_raw not in (None, "") else 0.25
        tariff_raw = settings.get("tariff_dkk")
        tariff = float(tariff_raw) if tariff_raw not in (None, "") else 0.90

        # 1. Try Strømligning (full Danish spot + grid tariff + levy + supplier margin + VAT)
        if (
            settings.get("price_source") == "stromligning"
            and Stromligning is not None
            and settings.get("stromligning_lat")
            and settings.get("stromligning_lon")
            and settings.get("stromligning_company_id")
        ):
            try:
                sl_slots = await self._fetch_stromligning(settings)
                if sl_slots:
                    self.slots = sl_slots
                    comp_name = settings.get("stromligning_company_name") or settings.get("stromligning_company_id")
                    sup_name = settings.get("stromligning_supplier") or area
                    self.last_source = f"Strømligning ({sup_name} · {comp_name})"
                    self.last_error = None
                    self.last_fetch = now
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        await self._fetch_co2(client, area)
                    return self.slots
            except Exception as err:
                self.last_error = f"Strømligning fejl (falder tilbage til EDS): {err}"
                _LOGGER.warning("Strømligning fetch failed, falling back to EDS: %s", err)

        start_utc = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        end_utc = (now + timedelta(hours=40)).strftime("%Y-%m-%dT%H:%M")
        filt = f'{{"PriceArea":["{area}"]}}'

        async with httpx.AsyncClient(timeout=15.0) as client:
            records = await self._fetch_prices(client, start_utc, end_utc, filt)
            if records:
                self.slots = self._build_slots(records, vat, tariff)
                self.last_source = f"energidataservice:{area}"
                self.last_error = None
                self.last_fetch = now
            await self._fetch_co2(client, area)

        return self.slots

    async def _fetch_stromligning(self, settings: dict[str, str]) -> list[PriceSlot]:
        lat = float(settings["stromligning_lat"])
        lon = float(settings["stromligning_lon"])
        company_id = settings["stromligning_company_id"]
        forecasts = settings.get("stromligning_forecasts", "1") == "1"
        api_key = (settings.get("stromligning_api_key") or "").strip()

        def _run() -> list[dict[str, Any]]:
            client = Stromligning(api_key=api_key) if api_key else Stromligning()
            client.set_location(lat, lon)
            client.set_company(company_id)
            if Aggregation is not None and hasattr(client, "set_aggregation"):
                client.set_aggregation(Aggregation.MIN15)
            if hasattr(client, "set_forecast"):
                client.set_forecast(forecasts)
            client.update()
            return list(client.prices or [])

        raw_prices = await asyncio.to_thread(_run)
        parsed_raw: list[tuple[datetime, float, bool]] = []
        for item in raw_prices:
            if not isinstance(item, dict):
                continue
            ts_raw = item.get("date")
            price_obj = item.get("price") or {}
            total = price_obj.get("total") if isinstance(price_obj, dict) else item.get("total")
            if ts_raw is None or total is None:
                continue
            try:
                dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")).astimezone(UTC)
                val = round(float(total), 4)
                est = bool(item.get("forecast", False))
                parsed_raw.append((dt, val, est))
            except (ValueError, TypeError):
                continue

        parsed_raw.sort(key=lambda x: x[0])
        by_start: dict[datetime, PriceSlot] = {}
        for idx, (dt, val, est) in enumerate(parsed_raw):
            nxt = parsed_raw[idx + 1][0] if idx + 1 < len(parsed_raw) else dt + SLOT
            diff = nxt - dt
            step = diff if timedelta(minutes=15) <= diff <= timedelta(hours=1) else SLOT
            cursor = dt
            end = dt + step
            while cursor + SLOT <= end:
                by_start[cursor] = PriceSlot(cursor, cursor + SLOT, val, est)
                cursor += SLOT
        return sorted(by_start.values(), key=lambda x: x.start)

    async def _fetch_prices(
        self, client: httpx.AsyncClient, start_utc: str, end_utc: str, filt: str
    ) -> list[dict[str, Any]]:
        for url in (EDS_DAYAHEAD_URL, EDS_SPOT_URL):
            try:
                sort_col = "HourUTC ASC" if url == EDS_SPOT_URL else "TimeUTC ASC"
                r = await client.get(
                    url, params={"start": start_utc, "end": end_utc, "filter": filt, "sort": sort_col}
                )
                r.raise_for_status()
                records = r.json().get("records") or []
                if records:
                    return records
            except Exception as err:
                self.last_error = str(err)
                _LOGGER.debug("Price fetch from %s failed: %s", url, err)
        return []

    def _build_slots(self, records: list[dict[str, Any]], vat: float, tariff: float) -> list[PriceSlot]:
        parsed: list[tuple[datetime, float]] = []
        for rec in records:
            ts_raw = rec.get("TimeUTC") or rec.get("HourUTC")
            dkk_mwh = rec.get("DayAheadPriceDKK")
            if dkk_mwh is None:
                dkk_mwh = rec.get("SpotPriceDKK")
            if ts_raw is None or dkk_mwh is None:
                continue
            try:
                ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                ts = ts.astimezone(UTC)
                spot_kwh = float(dkk_mwh) / 1000.0
                total_kwh = round((spot_kwh * (1.0 + vat)) + tariff, 4)
                parsed.append((ts, total_kwh))
            except (ValueError, TypeError):
                continue

        parsed.sort(key=lambda x: x[0])
        tail_step = SLOT if (len(parsed) >= 2 and parsed[-1][0] - parsed[-2][0] == SLOT) else timedelta(hours=1)
        slots: dict[datetime, PriceSlot] = {}
        for idx, (start, price) in enumerate(parsed):
            nxt = parsed[idx + 1][0] if idx + 1 < len(parsed) else start + tail_step
            step = nxt - start if timedelta(0) < (nxt - start) <= timedelta(hours=1) else tail_step
            cursor = start
            end = start + step
            while cursor + SLOT <= end:
                slots[cursor] = PriceSlot(cursor, cursor + SLOT, price, False)
                cursor += SLOT
        return [slots[k] for k in sorted(slots)]

    async def _fetch_co2(self, client: httpx.AsyncClient, area: str) -> None:
        try:
            start_iso = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
            r = await client.get(
                EDS_CO2_URL,
                params={"start": start_iso, "filter": f'{{"PriceArea":["{area}"]}}', "limit": 400, "sort": "Minutes5UTC ASC"},
            )
            r.raise_for_status()
            buckets: dict[datetime, list[float]] = {}
            for rec in r.json().get("records") or []:
                ts_raw = rec.get("Minutes5UTC")
                val = rec.get("CO2Emission")
                if not ts_raw or val is None:
                    continue
                ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                q = ts.replace(minute=(ts.minute // 15) * 15, second=0, microsecond=0)
                buckets.setdefault(q, []).append(float(val))
            self.co2 = {k: round(sum(v) / len(v), 1) for k, v in buckets.items()}
        except Exception as err:
            _LOGGER.debug("CO2 fetch failed: %s", err)

    def current_price(self, now: datetime | None = None) -> float | None:
        now = (now or datetime.now(UTC)).astimezone(UTC)
        for slot in self.slots:
            if slot.start <= now < slot.end:
                return slot.price
        # No price covers now (old prices, a failed fetch): unknown. The oldest price must never pass for "pris nu" – a
        # cheap night price at peak time started the cheap-price charging and priced the ledger (Claude AI, 2026-12-11).
        return None

    def current_co2(self, now: datetime | None = None) -> float | None:
        now = (now or datetime.now(UTC)).astimezone(UTC)
        q = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
        if q in self.co2:
            return self.co2[q]
        if not self.co2:
            return None
        nearest = min(self.co2.keys(), key=lambda k: abs((k - q).total_seconds()))
        return self.co2[nearest] if abs((nearest - q).total_seconds()) <= 7200 else None
