"""Smart Commute & Weekly Charging Advisor.

Geocodes home & daily destination via OpenStreetMap Nominatim, calculates real
driving distance via OSRM, projects battery SoC day-by-day over the next 7 days,
and compares upcoming electricity prices/forecasts to recommend whether to charge
tonight or wait for a cheaper window — and exactly how many days you can wait.
"""
from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

LOCAL_TZ = ZoneInfo("Europe/Copenhagen")
DAYS_DA = ["Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag"]
_WEATHER_CACHE: dict[tuple[float, float], tuple[float, dict[str, dict[str, Any]]]] = {}


def _wmo_to_da(code: int) -> tuple[str, str]:
    """Map Open-Meteo WMO weather code to (icon, Danish label)."""
    if code == 0:
        return "☀️", "Klart"
    if code in (1, 2):
        return "⛅", "Let skyet"
    if code == 3:
        return "☁️", "Overskyet"
    if code in (45, 48):
        return "🌫️", "Tåge"
    if code in (51, 53, 55, 56, 57):
        return "🌦️", "Finregn"
    if code in (61, 63, 65, 66, 67, 80, 81, 82):
        return "🌧️", "Regn"
    if code in (71, 73, 75, 77, 85, 86):
        return "❄️", "Sne"
    if code in (95, 96, 99):
        return "⛈️", "Torden"
    return "🌤️", "Skiftende"


async def fetch_weather_forecast(lat: float, lon: float) -> dict[str, dict[str, Any]]:
    """Fetch 7-day Danish weather forecast from free Open-Meteo API (30 min cache)."""
    key = (round(float(lat), 2), round(float(lon), 2))
    now_ts = time.time()
    cached = _WEATHER_CACHE.get(key)
    if cached and (now_ts - cached[0]) < 1800:
        return cached[1]
    out: dict[str, dict[str, Any]] = {}
    try:
        async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": "EVLedgerServer/0.16.0"}) as client:
            r = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": key[0],
                    "longitude": key[1],
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,wind_speed_10m_max",
                    "hourly": "temperature_2m",
                    "wind_speed_unit": "ms",
                    "timezone": "Europe/Copenhagen",
                    "forecast_days": 7,
                },
            )
            if r.status_code == 200:
                data = r.json()
                daily = data.get("daily") or {}
                hourly = data.get("hourly") or {}
                h_times = hourly.get("time") or []
                h_temps = hourly.get("temperature_2m") or []
                hour_map: dict[str, float] = {}
                for ht, temp in zip(h_times, h_temps):
                    if temp is not None:
                        hour_map[str(ht)] = float(temp)

                dates = daily.get("time") or []
                codes = daily.get("weather_code") or []
                tmaxs = daily.get("temperature_2m_max") or []
                tmins = daily.get("temperature_2m_min") or []
                precs = daily.get("precipitation_sum") or []
                winds = daily.get("wind_speed_10m_max") or []

                for i, dkey in enumerate(dates):
                    code = int(codes[i]) if i < len(codes) and codes[i] is not None else 2
                    icon, label = _wmo_to_da(code)
                    tmin = float(tmins[i]) if i < len(tmins) and tmins[i] is not None else 5.0
                    tmax = float(tmaxs[i]) if i < len(tmaxs) and tmaxs[i] is not None else 10.0
                    morn = hour_map.get(f"{dkey}T07:00", round((tmin * 0.7 + tmax * 0.3), 1))
                    aft = hour_map.get(f"{dkey}T15:00", round((tmin * 0.2 + tmax * 0.8), 1))
                    prec = float(precs[i]) if i < len(precs) and precs[i] is not None else 0.0
                    wind = float(winds[i]) if i < len(winds) and winds[i] is not None else 4.0
                    out[str(dkey)] = {
                        "code": code,
                        "icon": icon,
                        "label": label,
                        "temp_min": round(tmin, 1),
                        "temp_max": round(tmax, 1),
                        "temp_morning": round(morn, 1),
                        "temp_afternoon": round(aft, 1),
                        "precip_mm": round(prec, 1),
                        "wind_ms": round(wind, 1),
                        "is_snow": code in (71, 73, 75, 77, 85, 86),
                    }
    except Exception:
        pass
    if out:
        _WEATHER_CACHE[key] = (now_ts, out)
    elif cached:
        return cached[1]
    return out


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _expand_dk_queries(q: str) -> list[str]:
    """Expand common Danish place-name terms (e.g. 'Aarhus Sygehus' -> 'Aarhus Universitetshospital')."""
    base = (q or "").strip()
    variants = [base]
    low = base.lower()
    if "sygehus" in low:
        rest = base.lower().replace("sygehus", "").strip()
        if rest:
            variants.append(f"Regionshospitalet {rest}")
            variants.append(f"{rest} Hospital")
            variants.append(f"{rest} Sygehus")
    if "banegård" in low or "banegaard" in low:
        rest = low.replace("banegård", "").replace("banegaard", "").strip()
        if rest:
            variants.append(f"{rest} Station")
    if "lufthavn" in low:
        rest = low.replace("lufthavn", "").strip()
        if rest:
            variants.append(f"{rest} Airport")
    # Deduplicate preserving order
    seen: set[str] = set()
    out: list[str] = []
    for v in variants:
        k = v.lower()
        if k and k not in seen:
            seen.add(k)
            out.append(v)
    return out


async def search_places(query: str, limit: int = 6) -> list[dict[str, Any]]:
    """Smart Danish place & address autocomplete (Photon + Nominatim + Danish synonym expansion)."""
    q = (query or "").strip()
    if len(q) < 2:
        return []
    results: list[dict[str, Any]] = []
    seen_coords: set[tuple[float, float]] = set()
    pc_match = re.search(r"\b([1-9]\d{3})\b", q)
    req_postcode = pc_match.group(1) if pc_match else None

    def _add(name: str, subtitle: str, lat: float, lon: float) -> None:
        key = (round(lat, 3), round(lon, 3))
        if key in seen_coords:
            return
        seen_coords.add(key)
        label = f"{name}, {subtitle}" if (name and subtitle and name.lower() not in subtitle.lower()) else (name or subtitle)
        results.append({"name": name or subtitle, "subtitle": subtitle, "label": label, "lat": lat, "lon": lon})

    async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": "EVLedgerServer/0.25.0"}) as client:
        # 0. DAWA (official Danish Address API — exact house numbers, postal codes, fuzzy typo support!)
        try:
            dawa_params: dict[str, Any] = {"q": q, "fuzzy": "true", "per_side": limit}
            if req_postcode:
                dawa_params["postnr"] = req_postcode
            r = await client.get("https://api.dataforsyningen.dk/adresser/autocomplete", params=dawa_params)
            if r.status_code == 200:
                for item in (r.json() or []):
                    ad = item.get("adresse") or {}
                    x, y = ad.get("x"), ad.get("y")
                    if x is None or y is None:
                        continue
                    street = " ".join(
                        p for p in [str(ad.get("vejnavn") or ""), str(ad.get("husnr") or ""), str(ad.get("etage") or ""), str(ad.get("dør") or "")] if p
                    ).strip()
                    city = " ".join(p for p in [str(ad.get("postnr") or ""), str(ad.get("postnrnavn") or "")] if p).strip()
                    _add(street or str(item.get("tekst") or q), city, float(y), float(x))
        except Exception:
            pass

        for variant in _expand_dk_queries(q):
            if len(results) >= limit:
                break
            # 1. Photon (fast, great for Danish POIs & addresses, biased toward Denmark)
            try:
                r = await client.get(
                    "https://photon.komoot.io/api/",
                    params={"q": variant, "limit": limit, "lat": 56.2, "lon": 10.2},
                )
                if r.status_code == 200:
                    for feat in (r.json().get("features") or []):
                        p = feat.get("properties") or {}
                        cc = str(p.get("countrycode") or "").upper()
                        if cc and cc != "DK":
                            continue
                        if req_postcode and p.get("postcode") and str(p.get("postcode")) != req_postcode:
                            continue
                        coords = (feat.get("geometry") or {}).get("coordinates") or []
                        if len(coords) != 2:
                            continue
                        name = str(p.get("name") or "")
                        street = " ".join(x for x in [str(p.get("street") or ""), str(p.get("housenumber") or "")] if x).strip()
                        city = " ".join(x for x in [str(p.get("postcode") or ""), str(p.get("city") or p.get("town") or p.get("village") or "")] if x).strip()
                        subtitle = ", ".join(x for x in [street, city] if x)
                        _add(name or street, subtitle, float(coords[1]), float(coords[0]))
            except Exception:
                pass

            # 2. Nominatim fallback if Photon yielded few matches
            if len(results) < 2:
                try:
                    r = await client.get(
                        "https://nominatim.openstreetmap.org/search",
                        params={"q": variant, "countrycodes": "dk", "format": "json", "addressdetails": 1, "limit": limit},
                    )
                    if r.status_code == 200:
                        for row in (r.json() or []):
                            disp = str(row.get("display_name") or "")
                            if req_postcode and req_postcode not in disp:
                                continue
                            parts = [x.strip() for x in disp.split(",") if x.strip()]
                            name = parts[0] if parts else variant
                            subtitle = ", ".join(parts[1:4])
                            _add(name, subtitle, float(row["lat"]), float(row["lon"]))
                except Exception:
                    pass
    return results[:limit]


async def geocode_address(query: str) -> dict[str, Any]:
    hits = await search_places(query, limit=3)
    if not hits:
        raise ValueError(f"Kunne ikke finde stedet eller adressen: {query}")
    return {"label": hits[0]["label"], "lat": hits[0]["lat"], "lon": hits[0]["lon"]}


async def calculate_commute_route(
    home_address: str,
    dest_address: str,
    fallback_home_lat: float | None = None,
    fallback_home_lon: float | None = None,
) -> dict[str, Any]:
    if home_address.strip():
        home = await geocode_address(home_address)
    elif fallback_home_lat is not None and fallback_home_lon is not None:
        home = {"label": "Hjem (fra postnummer)", "lat": fallback_home_lat, "lon": fallback_home_lon}
    else:
        raise ValueError("Indtast hjemmeadresse eller postnummer under Elpriser først")

    dest = await geocode_address(dest_address)
    one_way_km = round(_haversine_km(home["lat"], home["lon"], dest["lat"], dest["lon"]) * 1.25, 1)
    duration_min: int | None = None
    route_coords: list[list[float]] = [[home["lat"], home["lon"]], [dest["lat"], dest["lon"]]]
    try:
        async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "EVLedgerServer/0.13.0"}) as client:
            url = (
                f"https://router.project-osrm.org/route/v1/driving/"
                f"{home['lon']},{home['lat']};{dest['lon']},{dest['lat']}?overview=full&geometries=geojson"
            )
            r = await client.get(url)
            if r.status_code == 200:
                routes = r.json().get("routes") or []
                if routes:
                    one_way_km = round(float(routes[0]["distance"]) / 1000.0, 1)
                    duration_min = int(round(float(routes[0]["duration"]) / 60.0))
                    geom = (routes[0].get("geometry") or {}).get("coordinates") or []
                    if geom:
                        # Convert [lon, lat] -> [lat, lon] for Leaflet
                        route_coords = [[round(float(pt[1]), 5), round(float(pt[0]), 5)] for pt in geom]
    except Exception:
        pass

    return {
        "home_label": home["label"],
        "dest_label": dest["label"],
        "home_lat": home["lat"],
        "home_lon": home["lon"],
        "dest_lat": dest["lat"],
        "dest_lon": dest["lon"],
        "one_way_km": one_way_km,
        "round_trip_km": round(one_way_km * 2.0, 1),
        "duration_min": duration_min,
        "route_coords": route_coords,
    }


def _learn_consumption_model(
    recent_trips: list[dict[str, Any]] | None,
    cap_kwh: float,
    fallback_base_wh: float,
    one_way_km: float,
    now_local: datetime,
) -> dict[str, Any]:
    """Continuously learn personal Wh/km vs. temperature curve from real trips.

    Weights recent trips higher (60-day exponential decay) and gives 2x weight to trips
    whose distance matches the user's daily commute route (+/- 35%).
    """
    samples: list[tuple[float, float, float]] = []  # (cold_deg, wh_km, weight)
    route_matches = 0
    for t in recent_trips or []:
        km = float(t.get("distance_km") or 0.0)
        s0, s1 = t.get("start_soc"), t.get("end_soc")
        if km < 3.0 or s0 is None or s1 is None or float(s0) <= float(s1):
            continue
        kwh = ((float(s0) - float(s1)) / 100.0) * cap_kwh
        wh_km = (kwh / km) * 1000.0
        if not (70.0 <= wh_km <= 420.0):
            continue
        temp = t.get("outside_temp_c")
        if temp is None:
            continue
        cold_deg = max(0.0, 18.0 - float(temp))
        # Time decay: recent trips weigh more (adapts automatically to new tyres / season)
        w = 1.0
        ts = str(t.get("started_at") or "")
        if len(ts) >= 10:
            try:
                age_days = max(0.0, (now_local.date() - datetime.fromisoformat(ts[:10]).date()).days)
                w *= math.exp(-age_days / 60.0)
            except Exception:
                pass
        # Route similarity boost: trips matching daily commute distance weigh 2x
        if one_way_km > 2.0 and abs(km - one_way_km) <= max(3.0, one_way_km * 0.35):
            w *= 2.0
            route_matches += 1
        samples.append((cold_deg, wh_km, w))

    n = len(samples)
    if n < 5:
        return {
            "active": False,
            "trips_used": n,
            "route_matches": route_matches,
            "confidence_pct": round(min(100.0, (n / 20.0) * 100.0)),
            "wh_at_18c": round(fallback_base_wh),
            "wh_at_0c": round(fallback_base_wh * 1.22),
            "wh_per_deg": round(fallback_base_wh * 0.012, 2),
        }

    # Weighted linear regression: wh_km = a + b * cold_deg
    w_sum = sum(w for _, _, w in samples)
    x_mean = sum(x * w for x, _, w in samples) / w_sum
    y_mean = sum(y * w for _, y, w in samples) / w_sum
    cov = sum(w * (x - x_mean) * (y - y_mean) for x, y, w in samples)
    var = sum(w * (x - x_mean) ** 2 for x, _, w in samples)

    default_slope = fallback_base_wh * 0.012  # ~2.1 Wh/km per °C
    if var > 25.0:
        raw_slope = cov / var
        learned_slope = max(0.5, min(6.5, raw_slope))
    else:
        learned_slope = default_slope
    learned_base = max(100.0, min(280.0, y_mean - learned_slope * x_mean))

    # Blend smoothly with physical prior based on sample count (max 92% learned at 25+ trips)
    conf = min(0.92, n / 25.0)
    blended_base = learned_base * conf + fallback_base_wh * (1.0 - conf)
    blended_slope = learned_slope * conf + default_slope * (1.0 - conf)

    return {
        "active": True,
        "trips_used": n,
        "route_matches": route_matches,
        "confidence_pct": round(min(100.0, (n / 25.0) * 100.0)),
        "wh_at_18c": round(blended_base),
        "wh_at_0c": round(blended_base + 18.0 * blended_slope),
        "wh_per_deg": round(blended_slope, 2),
    }


def _weather_day_consumption(
    base_wh_km: float,
    round_trip_km: float,
    chemistry: str,
    weather: dict[str, Any] | None,
    preheat_enabled: bool = True,
    learned: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Calculate weather-adjusted Wh/km, driving kWh, and cabin/battery preheating kWh."""
    eff_base = float(learned["wh_at_18c"]) if (learned and learned.get("active")) else base_wh_km
    eff_slope = float(learned["wh_per_deg"]) if (learned and learned.get("active")) else (base_wh_km * 0.012)

    if not weather:
        drive_kwh = (round_trip_km * eff_base) / 1000.0
        return {
            "wh_per_km": round(eff_base),
            "drive_kwh": round(drive_kwh, 2),
            "preheat_kwh": 0.0,
            "total_kwh": round(drive_kwh, 2),
            "factor": 1.0,
        }

    t_morn = float(weather.get("temp_morning", 10.0))
    t_aft = float(weather.get("temp_afternoon", 12.0))
    t_avg = (t_morn + t_aft) / 2.0
    wind = float(weather.get("wind_ms", 4.0))
    prec = float(weather.get("precip_mm", 0.0))
    is_snow = bool(weather.get("is_snow", False))

    # Learned temperature curve (with extra steepness below freezing)
    adj_wh_km = eff_base
    if t_avg < 18.0:
        if t_avg >= 0.0:
            adj_wh_km += (18.0 - t_avg) * eff_slope
        else:
            adj_wh_km += 18.0 * eff_slope + abs(t_avg) * (eff_slope * 1.65)
    # LFP extra cold-weather penalty below 5 °C (reduced regen + pack warming)
    if chemistry.lower() == "lfp" and t_avg < 5.0:
        adj_wh_km *= 1.04
    # Wind & wet/snow rolling resistance
    env_mult = 1.0
    if wind > 7.0:
        env_mult += min(0.15, (wind - 7.0) * 0.012)
    if is_snow:
        env_mult += 0.10
    elif prec >= 2.0:
        env_mult += 0.05
    adj_wh_km *= env_mult

    factor = adj_wh_km / max(1.0, eff_base)
    drive_kwh = (round_trip_km * adj_wh_km) / 1000.0

    # Cabin & battery preheating estimate when cold (morning + return trip from work)
    preheat_kwh = 0.0
    if preheat_enabled:
        if t_morn < -2.0:
            preheat_kwh += 2.5 if chemistry.lower() == "lfp" else 2.0
        elif t_morn < 2.0:
            preheat_kwh += 1.7
        elif t_morn < 7.0:
            preheat_kwh += 1.0
        if t_aft < 5.0:
            preheat_kwh += 0.8

    total_kwh = drive_kwh + preheat_kwh
    return {
        "wh_per_km": round(adj_wh_km),
        "drive_kwh": round(drive_kwh, 2),
        "preheat_kwh": round(preheat_kwh, 2),
        "total_kwh": round(total_kwh, 2),
        "factor": round(factor, 2),
    }


def _normalize_profiles(comm: dict[str, Any]) -> list[dict[str, Any]]:
    raw = comm.get("profiles")
    if isinstance(raw, list) and raw:
        out = []
        for idx, p in enumerate(raw[:6]):
            if not isinstance(p, dict):
                continue
            km = float(p.get("round_trip_km") or 0.0)
            out.append({
                "id": str(p.get("id") or f"p{idx + 1}"),
                "name": str(p.get("name") or f"Plan {idx + 1}").strip()[:32],
                "dest_address": str(p.get("dest_address") or ""),
                "dest_label": str(p.get("dest_label") or p.get("dest_address") or ""),
                "dest_lat": p.get("dest_lat"),
                "dest_lon": p.get("dest_lon"),
                "route_coords": p.get("route_coords") or [],
                "duration_min": p.get("duration_min"),
                "round_trip_km": km,
                "days": [int(x) for x in (p.get("days") if p.get("days") is not None else [0, 1, 2, 3, 4])],
                "weeks": str(p.get("weeks") or "all") if str(p.get("weeks") or "all") in ("all", "odd", "even") else "all",
            })
        if out:
            return out
    km0 = float(comm.get("round_trip_km") or 0.0)
    return [{
        "id": "default",
        "name": str(comm.get("dest_label") or "Standard pendling")[:32],
        "dest_address": str(comm.get("dest_address") or ""),
        "dest_label": str(comm.get("dest_label") or comm.get("dest_address") or ""),
        "dest_lat": comm.get("dest_lat"),
        "dest_lon": comm.get("dest_lon"),
        "route_coords": comm.get("route_coords") or [],
        "duration_min": comm.get("duration_min"),
        "round_trip_km": km0,
        "days": [int(x) for x in (comm.get("days") if comm.get("days") is not None else [0, 1, 2, 3, 4])],
        "weeks": "all",
    }]


def _pick_profile_for_date(
    profiles: list[dict[str, Any]],
    day_date: Any,
    rotation_mode: str,
    active_profile_id: str,
) -> dict[str, Any]:
    if not profiles:
        return {"id": "default", "name": "Standard", "round_trip_km": 0.0, "days": [0, 1, 2, 3, 4], "weeks": "all"}
    if rotation_mode == "manual" and active_profile_id:
        found = next((p for p in profiles if p["id"] == active_profile_id), None)
        if found:
            return found
    if rotation_mode == "auto_week":
        iso_week = int(day_date.isocalendar()[1])
        parity = "even" if (iso_week % 2 == 0) else "odd"
        match = next((p for p in profiles if p.get("weeks") == parity), None)
        if match:
            return match
        any_all = next((p for p in profiles if p.get("weeks") == "all"), None)
        if any_all:
            return any_all
    return profiles[0]


def compute_commute_advice(
    vehicle: dict[str, Any],
    price_slots: list[Any],
    now_local: datetime,
    recent_trips: list[dict[str, Any]] | None = None,
    weather_by_date: dict[str, dict[str, Any]] | None = None,
    projected_start_soc: float | None = None,
    planned_info: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Project 7-day battery SoC from commute config (with multi-profile rotation), weather & find cheapest charge day."""
    comm = vehicle.get("commute_config") or {}
    if not isinstance(comm, dict) or not comm.get("enabled"):
        return None
    profiles = _normalize_profiles(comm)
    rotation_mode = str(comm.get("rotation_mode") or "auto_week")
    if rotation_mode not in ("auto_week", "manual"):
        rotation_mode = "auto_week"
    active_profile_id = str(comm.get("active_profile_id") or profiles[0]["id"])
    today_profile = _pick_profile_for_date(profiles, now_local.date(), rotation_mode, active_profile_id)
    round_trip_km = float(today_profile.get("round_trip_km") or comm.get("round_trip_km") or 0.0)
    if round_trip_km <= 0.5 and not any(float(p.get("round_trip_km") or 0.0) > 0.5 for p in profiles):
        return None

    wh_per_km = float(comm.get("wh_per_km") or 175.0)  # realistic mixed/Danish base consumption
    preheat_enabled = bool(comm.get("preheat_enabled", True))
    chemistry = str(vehicle.get("chemistry") or "nmc").lower()
    cap_kwh = max(10.0, float(vehicle.get("capacity_kwh") or 60.0))
    soc_now = float(vehicle.get("soc") if vehicle.get("soc") is not None else 50.0)
    min_soc = float(vehicle.get("min_soc") or 20.0)
    comfort_soc = max(min_soc + 10.0, float(comm.get("comfort_soc") or 35.0))
    target_soc = float(vehicle.get("target_soc") or 80.0)
    weather_map = weather_by_date or {}

    # Group upcoming price slots by local date -> cheapest 3-hour (12-slot) window per day
    by_day: dict[str, list[Any]] = {}
    for s in price_slots or []:
        dt_l = s.start.astimezone(LOCAL_TZ)
        if dt_l < now_local - timedelta(minutes=15):
            continue
        by_day.setdefault(dt_l.strftime("%Y-%m-%d"), []).append(s)

    day_best_price: dict[str, dict[str, Any]] = {}
    for dkey, slots in by_day.items():
        # Find the cheapest contiguous 3-hour window of that day (12 quarter-hour slots or 3 hourly slots).
        # Taking scattered cheapest slots + min(start) could anchor the 3h "Billigst" highlight hours too early
        # whenever a single earlier quarter-hour sneaks into the top 12.
        by_time = sorted(slots, key=lambda x: x.start)
        step_min = 15
        if len(by_time) >= 2:
            diff_min = int(round((by_time[1].start - by_time[0].start).total_seconds() / 60.0))
            if diff_min in (15, 30, 60):
                step_min = diff_min
        win_len = min(max(1, 180 // step_min), len(by_time))
        best_win = by_time[:win_len]
        best_avg = sum(x.price for x in best_win) / win_len
        for idx in range(1, len(by_time) - win_len + 1):
            win = by_time[idx : idx + win_len]
            avg = sum(x.price for x in win) / win_len
            if avg < best_avg - 1e-9:
                best_avg = avg
                best_win = win
        best_start = best_win[0].start.astimezone(LOCAL_TZ)
        day_best_price[dkey] = {
            "avg_best_price": round(best_avg, 2),
            "best_hour": best_start.strftime("%H:%M"),
            "estimated": any(x.estimated for x in best_win),
        }

    # Self-learning consumption model from real historical trips + temperatures
    learned = _learn_consumption_model(recent_trips, cap_kwh, wh_per_km, round_trip_km / 2.0, now_local)

    # Day-by-day 7-day weather-adjusted battery projection
    planned_applied = projected_start_soc is not None and float(projected_start_soc) > soc_now + 0.5
    sim_soc = min(100.0, float(projected_start_soc)) if planned_applied else soc_now
    days_out: list[dict[str, Any]] = []
    can_wait_days = 0
    comfort_wait_days = 0
    must_charge_by_idx: int | None = None
    comfort_charge_by_idx: int | None = None
    commute_kwh_samples: list[float] = []
    commute_wh_samples: list[float] = []

    for offset in range(7):
        d = (now_local + timedelta(days=offset)).date()
        wd = d.weekday()
        dkey = d.strftime("%Y-%m-%d")
        iso_wk = int(d.isocalendar()[1])
        day_prof = _pick_profile_for_date(profiles, d, rotation_mode, active_profile_id)
        day_km = float(day_prof.get("round_trip_km") or 0.0)
        day_commute_days = set(int(x) for x in (day_prof.get("days") or [0, 1, 2, 3, 4]))
        is_commute = (wd in day_commute_days) and day_km > 0.5
        # If it's today and already past 17:00, assume today's commute already happened
        used_today = is_commute and not (offset == 0 and now_local.hour >= 17)
        wday = weather_map.get(dkey)
        cons = _weather_day_consumption(
            wh_per_km, day_km, chemistry, wday, preheat_enabled=preheat_enabled, learned=learned
        )
        day_kwh = cons["total_kwh"] if used_today else 0.0
        day_preheat = cons["preheat_kwh"] if used_today else 0.0
        day_soc_drop = (day_kwh / cap_kwh) * 100.0
        if used_today:
            commute_kwh_samples.append(day_kwh)
            commute_wh_samples.append(cons["wh_per_km"])
        soc_after = max(0.0, sim_soc - day_soc_drop)
        if comfort_charge_by_idx is None:
            if soc_after < comfort_soc:
                comfort_charge_by_idx = offset
            else:
                comfort_wait_days = offset + 1
        if must_charge_by_idx is None:
            if soc_after < min_soc:
                must_charge_by_idx = offset
            else:
                can_wait_days = offset + 1
        pinfo = day_best_price.get(dkey)
        day_need_kwh = max(0.0, ((target_soc - soc_after) / 100.0) * cap_kwh / 0.90) if soc_after < target_soc else 0.0
        day_est_cost = round(day_need_kwh * pinfo["avg_best_price"], 1) if (pinfo and day_need_kwh > 0.5) else None
        days_out.append({
            "date": dkey,
            "day_name": "I dag" if offset == 0 else ("I morgen" if offset == 1 else DAYS_DA[wd]),
            "weekday": DAYS_DA[wd],
            "iso_week": iso_wk,
            "profile_id": day_prof["id"],
            "profile_name": day_prof["name"],
            "is_commute": used_today,
            "km": day_km if used_today else 0.0,
            "kwh_day": round(day_kwh, 1),
            "preheat_kwh": round(day_preheat, 1),
            "wh_per_km": cons["wh_per_km"],
            "weather_factor": cons["factor"],
            "weather": wday,
            "soc_end": round(soc_after, 0),
            "below_comfort": soc_after < comfort_soc,
            "below_reserve": soc_after < min_soc,
            "best_price": pinfo["avg_best_price"] if pinfo else None,
            "best_hour": pinfo["best_hour"] if pinfo else None,
            "price_estimated": pinfo["estimated"] if pinfo else False,
            "charge_kwh": round(day_need_kwh, 1),
            "est_charge_cost_dkk": day_est_cost,
        })
        sim_soc = soc_after

    kwh_per_commute = (sum(commute_kwh_samples) / len(commute_kwh_samples)) if commute_kwh_samples else ((round_trip_km * wh_per_km) / 1000.0)
    soc_per_commute = (kwh_per_commute / cap_kwh) * 100.0
    avg_weather_wh_km = round(sum(commute_wh_samples) / len(commute_wh_samples)) if commute_wh_samples else round(wh_per_km)

    # Tier 1 (Absolut billigst): best day within full safe window (down to min_soc)
    window_limit = must_charge_by_idx if must_charge_by_idx is not None else 6
    priced_candidates = [
        (i, d) for i, d in enumerate(days_out[: max(1, window_limit + 1)]) if d["best_price"] is not None
    ]

    best_day_idx = 0
    best_day = days_out[0]
    if priced_candidates:
        best_day_idx, best_day = min(priced_candidates, key=lambda x: x[1]["best_price"])

    # Tier 2 (Tryg ladning / billigere med god buffer): best day while battery stays >= comfort_soc
    comfort_limit = comfort_charge_by_idx if comfort_charge_by_idx is not None else window_limit
    safe_candidates = [
        (i, d) for i, d in enumerate(days_out[: max(1, comfort_limit + 1)]) if d["best_price"] is not None
    ]
    safe_day_idx = 0
    safe_day = days_out[0]
    if safe_candidates:
        safe_day_idx, safe_day = min(safe_candidates, key=lambda x: x[1]["best_price"])
    # If safe_day and best_day are identical, try offering the 2nd cheapest earlier/alternative day as well
    if safe_day_idx == best_day_idx and len(priced_candidates) > 1:
        alt_sorted = sorted(priced_candidates, key=lambda x: x[1]["best_price"])
        earlier_good = [x for x in alt_sorted[1:] if x[0] < best_day_idx]
        if earlier_good:
            safe_day_idx, safe_day = earlier_good[0]

    today_price = days_out[0]["best_price"]
    needed_kwh = max(10.0, ((target_soc - min(soc_now, target_soc - 10)) / 100.0) * cap_kwh / 0.90)
    savings_dkk = 0.0
    if today_price is not None and best_day["best_price"] is not None and best_day_idx > 0:
        savings_dkk = round(max(0.0, (today_price - best_day["best_price"]) * needed_kwh), 1)
    extra_savings_dkk = 0.0
    if safe_day["best_price"] is not None and best_day["best_price"] is not None and safe_day_idx != best_day_idx:
        extra_savings_dkk = round(max(0.0, (safe_day["best_price"] - best_day["best_price"]) * needed_kwh), 1)

    safe_option = {
        "day_name": safe_day["day_name"],
        "date": safe_day["date"],
        "hour": safe_day["best_hour"],
        "price": safe_day["best_price"],
        "soc_after": safe_day["soc_end"],
        "charge_kwh": safe_day["charge_kwh"],
        "est_cost_dkk": safe_day["est_charge_cost_dkk"],
        "target_soc": round(target_soc),
        "comfort_soc": round(comfort_soc),
        "same_as_cheapest": safe_day_idx == best_day_idx,
        "extra_cost_vs_cheapest_dkk": extra_savings_dkk,
    }
    cheapest_option = {
        "day_name": best_day["day_name"],
        "date": best_day["date"],
        "hour": best_day["best_hour"],
        "price": best_day["best_price"],
        "soc_after": best_day["soc_end"],
        "charge_kwh": best_day["charge_kwh"],
        "est_cost_dkk": best_day["est_charge_cost_dkk"],
        "target_soc": round(target_soc),
        "min_soc": round(min_soc),
        "savings_vs_today_dkk": savings_dkk,
    }

    # Smart bridge-charging ("lad kun det nødvendige i nat for at nå frem til en meget billigere dag")
    bridge_option = None
    future_priced = [(i, d) for i, d in enumerate(days_out) if i > 0 and d["best_price"] is not None]
    if today_price is not None and future_priced:
        fut_idx, fut_day = min(future_priced, key=lambda x: x[1]["best_price"])
        price_diff = today_price - fut_day["best_price"]
        if price_diff >= 0.35 and must_charge_by_idx is not None and must_charge_by_idx < fut_idx:
            # Energy needed from today up to (and including) the day before the cheap night
            need_kwh_until_cheap = sum(d["kwh_day"] for d in days_out[:fut_idx])
            need_soc_until_cheap = (need_kwh_until_cheap / cap_kwh) * 100.0
            raw_bridge_soc = need_soc_until_cheap + min_soc + 5.0
            bridge_target_soc = min(target_soc - 10.0, max(soc_now + 5.0, math.ceil(raw_bridge_soc / 5.0) * 5.0))
            if bridge_target_soc < target_soc - 5.0 and bridge_target_soc > soc_now + 2.0:
                bridge_kwh = round(((bridge_target_soc - soc_now) / 100.0) * cap_kwh / 0.90, 1)
                shifted_kwh = round(((target_soc - bridge_target_soc) / 100.0) * cap_kwh / 0.90, 1)
                bridge_savings = round(max(0.0, shifted_kwh * price_diff), 1)
                if bridge_savings >= 5.0:
                    bridge_option = {
                        "active": True,
                        "bridge_target_soc": round(bridge_target_soc),
                        "bridge_kwh": bridge_kwh,
                        "shifted_kwh": shifted_kwh,
                        "wait_for_day": fut_day["day_name"],
                        "wait_for_date": fut_day["date"],
                        "wait_for_hour": fut_day["best_hour"],
                        "wait_for_price": fut_day["best_price"],
                        "today_price": today_price,
                        "savings_dkk": bridge_savings,
                        "text": (
                            f"🌉 Bro-ladning: I nat er dyr ({today_price:.2f} kr/kWh). "
                            f"Lad KUN til {round(bridge_target_soc)} % ({bridge_kwh:.0f} kWh) for at nå frem til "
                            f"{fut_day['day_name'].lower()} kl. {fut_day['best_hour']} ({fut_day['best_price']:.2f} kr/kWh) "
                            f"— og fyld resten der. Sparer ca. {bridge_savings:.0f} kr."
                        ),
                    }

    # Battery chemistry-aware 90-100% stretch advice (LFP vs. NMC/NCA)
    chemistry = str(vehicle.get("chemistry") or "nmc").lower()
    nmc_top_up = bool(vehicle.get("nmc_top_up"))
    extra_pct = max(0.0, 100.0 - target_soc)
    extra_kwh_wall = (extra_pct / 100.0) * cap_kwh / 0.90
    extra_days = round((extra_pct / max(soc_per_commute, 1.0)), 1) if soc_per_commute > 0 else 0.0
    after_prices = [d["best_price"] for i, d in enumerate(days_out) if i > best_day_idx and d["best_price"] is not None]
    avg_after_price = (sum(after_prices) / len(after_prices)) if after_prices else (today_price or 0.0)
    best_p = best_day["best_price"] if best_day["best_price"] is not None else avg_after_price
    stretch_diff = max(0.0, avg_after_price - best_p)
    stretch_savings = round(extra_kwh_wall * stretch_diff, 1)
    next_day_commute = bool(days_out[min(best_day_idx + 1, len(days_out) - 1)]["is_commute"])

    if chemistry == "lfp":
        stretch_advice = {
            "chemistry": "lfp",
            "recommended": extra_pct >= 5.0 and (stretch_savings >= 3.0 or extra_days >= 1.0),
            "suggested_soc": 100,
            "extra_days": extra_days,
            "extra_savings_dkk": stretch_savings,
            "text": (
                "🔋 LFP-batteri: 100 % er sundt og anbefalet."
                + (f" Fylder du til 100 % {best_day['day_name'].lower()}, får du {extra_days:.1f} ekstra pendlerdage"
                   + (f" og sparer ca. {stretch_savings:.0f} kr over dyrere dage." if stretch_savings >= 2 else ".")
                   if extra_days >= 0.5 else "")
            ),
        }
    else:
        # NMC/NCA: only recommend stretching above 80% when savings justify it AND car drives next day (not sitting at 100%)
        worth_90 = stretch_diff >= 0.70 and stretch_savings >= 12.0 and next_day_commute
        worth_100 = stretch_diff >= 1.15 and stretch_savings >= 20.0 and next_day_commute and nmc_top_up
        sug = 100 if worth_100 else (90 if worth_90 else round(min(target_soc, 80.0)))
        if worth_100:
            stxt = (
                f"🔋 NMC-batteri: Usædvanligt billig strøm ({best_p:.2f} kr → {avg_after_price:.2f} kr)! "
                f"Med Top-off lige før afgang kan 100 % give +{extra_days:.1f} ekstra dage (~{stretch_savings:.0f} kr sparet) uden at bilen står stille fuldt opladet."
            )
        elif worth_90:
            stxt = (
                f"🔋 NMC-batteri: Stor prisforskel ({best_p:.2f} kr → {avg_after_price:.2f} kr) — "
                f"et midlertidigt stræk til 90 % giver +{(extra_days * 0.5):.1f} ekstra dage (~{(stretch_savings * 0.5):.0f} kr sparet) og skåner stadig batteriet."
            )
        else:
            stxt = (
                f"🛡️ NMC-batteri: 100 % giver kun ca. {stretch_savings:.0f} kr ekstra besparelse (+{extra_days:.1f} dage) — "
                f"bliv på {round(min(target_soc, 80))} % for at skåne batteriets levetid (gem 100 % til langtur)."
            )
        stretch_advice = {
            "chemistry": chemistry,
            "recommended": worth_90 or worth_100,
            "suggested_soc": sug,
            "extra_days": extra_days,
            "extra_savings_dkk": stretch_savings,
            "text": stxt,
        }

    if must_charge_by_idx == 0:
        action = "charge_now"
        headline = f"⚡ Lad i dag! Batteriet ({round(soc_now)} %) falder under {round(min_soc)} % efter næste pendlertur."
    elif best_day_idx == 0:
        action = "charge_tonight"
        p_txt = f" ({best_day['best_price']:.2f} kr/kWh kl. {best_day['best_hour']})" if best_day["best_price"] is not None else ""
        headline = f"⚡ Godt tidspunkt at lade i dag/i nat{p_txt} — det er den billigste pris i dit vindue (du kan dog vente op til {can_wait_days} dage)."
    else:
        action = "wait"
        sav_txt = f" og sparer ca. {savings_dkk:.0f} kr" if savings_dkk >= 2 else ""
        headline = (
            f"💡 Vent med at lade! Du kan vente op til {can_wait_days} dage. "
            f"Billigste tidspunkt er {best_day['day_name'].lower()} kl. {best_day['best_hour']} "
            f"({best_day['best_price']:.2f} kr/kWh{sav_txt})."
        )

    # Analyze actual daily driving & consumption from real historical trips
    daily_actual: dict[str, dict[str, Any]] = {}
    for t in recent_trips or []:
        ts = str(t.get("started_at") or "")
        dkey = ts[:10]
        if len(dkey) != 10:
            continue
        km = float(t.get("distance_km") or 0.0)
        if km <= 0.1:
            continue
        rec = daily_actual.setdefault(dkey, {"date": dkey, "km": 0.0, "kwh": 0.0, "trips": 0, "temps": []})
        rec["km"] += km
        rec["trips"] += 1
        s0, s1 = t.get("start_soc"), t.get("end_soc")
        if s0 is not None and s1 is not None and float(s0) > float(s1):
            rec["kwh"] += ((float(s0) - float(s1)) / 100.0) * cap_kwh
        if t.get("outside_temp_c") is not None:
            rec["temps"].append(float(t["outside_temp_c"]))

    recent_days_actual = []
    tot_act_km = 0.0
    tot_act_kwh = 0.0
    for dkey in sorted(daily_actual.keys(), reverse=True)[:7]:
        rec = daily_actual[dkey]
        km = round(rec["km"], 1)
        kwh = round(rec["kwh"], 2)
        if km >= 5 and kwh > 0.2:
            tot_act_km += km
            tot_act_kwh += kwh
        wh_km_day = round((kwh / km) * 1000.0) if (km >= 3 and kwh > 0.1) else None
        avg_t = round(sum(rec["temps"]) / len(rec["temps"]), 1) if rec["temps"] else None
        recent_days_actual.append({
            "date": dkey,
            "km": km,
            "kwh": kwh,
            "trips": rec["trips"],
            "wh_per_km": wh_km_day,
            "avg_temp_c": avg_t,
        })
    actual_avg_wh_km = round((tot_act_kwh / tot_act_km) * 1000.0) if tot_act_km >= 10 else None

    return {
        "enabled": True,
        "home_label": comm.get("home_label") or comm.get("home_address") or "Hjem",
        "dest_label": today_profile.get("dest_label") or comm.get("dest_label") or comm.get("dest_address") or "",
        "home_lat": comm.get("home_lat"),
        "home_lon": comm.get("home_lon"),
        "dest_lat": today_profile.get("dest_lat") if today_profile.get("dest_lat") is not None else comm.get("dest_lat"),
        "dest_lon": today_profile.get("dest_lon") if today_profile.get("dest_lon") is not None else comm.get("dest_lon"),
        "route_coords": today_profile.get("route_coords") or comm.get("route_coords") or [],
        "duration_min": today_profile.get("duration_min") or comm.get("duration_min"),
        "round_trip_km": round_trip_km,
        "profiles": [
            {"id": p["id"], "name": p["name"], "round_trip_km": p["round_trip_km"], "weeks": p["weeks"], "days": p["days"], "dest_label": p["dest_label"]}
            for p in profiles
        ],
        "rotation_mode": rotation_mode,
        "active_profile_id": today_profile["id"],
        "active_profile_name": today_profile["name"],
        "current_iso_week": int(now_local.date().isocalendar()[1]),
        "base_wh_per_km": round(wh_per_km),
        "expected_wh_per_km": avg_weather_wh_km,
        "weather_active": bool(weather_map),
        "preheat_enabled": preheat_enabled,
        "learning": learned,
        "actual_avg_wh_per_km": actual_avg_wh_km,
        "kwh_per_day": round(kwh_per_commute, 1),
        "soc_per_day": round(soc_per_commute, 1),
        "can_wait_days": can_wait_days,
        "comfort_soc": round(comfort_soc),
        "comfort_wait_days": comfort_wait_days,
        "must_charge_day": days_out[must_charge_by_idx]["day_name"] if must_charge_by_idx is not None else "Om >7 dage",
        "best_day_name": best_day["day_name"],
        "best_hour": best_day["best_hour"],
        "best_price": best_day["best_price"],
        "savings_dkk": savings_dkk,
        "safe_option": safe_option,
        "cheapest_option": cheapest_option,
        "bridge_option": bridge_option,
        "stretch_advice": stretch_advice,
        "action": action,
        "headline": headline,
        "planned_charge_applied": planned_applied,
        "planned_from_soc": round(soc_now),
        "planned_to_soc": round(min(100.0, float(projected_start_soc)) if planned_applied else soc_now),
        "planned_kwh": round(float((planned_info or {}).get("planned_kwh") or 0.0), 1),
        "planned_cost": round(float((planned_info or {}).get("planned_cost") or 0.0), 1),
        "days": days_out,
        "recent_actual_days": recent_days_actual,
    }
