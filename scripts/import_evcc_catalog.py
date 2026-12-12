#!/usr/bin/env python3
"""Import evcc MIT-licensed device templates into EV Ledger – Smart Charge JSON catalogs.

Reads /tmp/evcc-ref/evcc/templates/definition/{charger,meter,vehicle}/*.yaml
and produces normalized JSON files in backend/catalog/:
  - chargers.json     (all evcc chargers + native driver mapping)
  - meters.json       (all evcc solar/battery/grid meters + native driver mapping)
  - vehicle_apis.json (all evcc vehicle API / OAuth2 login schemas)
  - ev_models.json    (115+ concrete European EV models with kWh, WLTP, AC, chemistry, api_template)
"""
from __future__ import annotations

import glob
import json
import os
from pathlib import Path
from typing import Any

import yaml

EVCC_BASE = Path("/tmp/evcc-ref/evcc/templates/definition")
OUT_DIR = Path("/home/donnii/Codex/evledger-server/backend/catalog")
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _pick_text(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        return str(val.get("en") or val.get("de") or next(iter(val.values()), "")).strip()
    return ""


def _infer_charger_driver(tpl: str, raw: dict[str, Any]) -> tuple[str, str]:
    """Map evcc charger template to EV Ledger native driver + support tier."""
    render = str(raw.get("render") or "").lower()
    if tpl == "zaptec" or "zaptec" in tpl:
        return "zaptec", "native"
    if tpl == "easee" or "easee" in tpl:
        return "easee", "native"
    if tpl in ("go-e", "go-e-v3", "wattpilot") or "go-e" in tpl or "wattpilot" in tpl:
        return "goe", "native"
    if tpl == "ocpp" or "type: ocpp" in render or "ocpp" in tpl:
        return "ocpp", "native"
    if "wallbox" in tpl and "pulsar" in str(raw.get("products") or "").lower():
        return "wallbox", "native"
    if "modbus" in render or any((p.get("name") == "modbus" or p.get("preset") == "modbus") for p in (raw.get("params") or []) if isinstance(p, dict)):
        return "modbus_charger", "modbus"
    if "http" in render or "uri" in str(raw.get("params") or ""):
        return "http_generic", "template"
    return "ocpp", "template"


def _infer_meter_driver(tpl: str, raw: dict[str, Any]) -> tuple[str, str]:
    render = str(raw.get("render") or "").lower()
    if "shelly" in tpl:
        return "shelly_3em", "native"
    if "homewizard" in tpl:
        return "homewizard_p1", "native"
    if "fronius" in tpl:
        return "fronius_http", "native"
    if "huawei" in tpl:
        return "modbus_huawei", "native"
    if "sungrow" in tpl or "sma" in tpl or "solaredge" in tpl or "goodwe" in tpl or "growatt" in tpl or "deye" in tpl or "kostal" in tpl or "sunspec" in tpl:
        return "modbus_sunspec", "native"
    if "mqtt" in tpl or "type: mqtt" in render:
        return "mqtt_meter", "native"
    if "modbus" in render or any((p.get("preset") == "modbus" or p.get("name") == "modbus") for p in (raw.get("params") or []) if isinstance(p, dict)):
        return "modbus_sunspec", "modbus"
    return "ha_bridge", "template"


def _infer_vehicle_driver(tpl: str) -> tuple[str, str]:
    if tpl in ("tesla", "teslamate", "tessie", "tesla-ble"):
        return "tesla_fleet", "native"
    if tpl == "mercedes":
        return "mercedes_me", "native"
    if tpl in ("vw", "id", "skoda", "audi", "etron", "cupra", "seat", "porsche"):
        return "vw_group", "native"
    if tpl in ("hyundai", "kia", "bluelink", "uvo"):
        return "hyundai_kia", "native"
    if tpl in ("bmw", "mini"):
        return "bmw_mini", "native"
    if tpl in ("volvo", "volvo-connected", "polestar"):
        return "volvo_polestar", "native"
    if tpl in ("ovms", "homeassistant", "mqtt", "template"):
        return "ha_bridge", "native"
    return "generic_oauth", "template"


def _normalize_params(raw_params: list[Any], kind: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in raw_params or []:
        if not isinstance(p, dict):
            continue
        preset = p.get("preset")
        if preset == "vehicle-base":
            for extra in (
                {"name": "vin", "label": "Stelnummer (VIN)", "type": "string", "required": False, "secret": False},
            ):
                if extra["name"] not in seen:
                    seen.add(extra["name"])
                    out.append(extra)
            continue
        if preset == "vehicle-identify":
            continue
        if preset == "modbus":
            for extra in (
                {"name": "host", "label": "IP / Hostname", "type": "string", "required": True, "secret": False, "example": "10.0.0.50"},
                {"name": "port", "label": "Modbus TCP port", "type": "number", "required": False, "default": p.get("port", 502), "secret": False},
                {"name": "unit_id", "label": "Modbus Unit/Slave ID", "type": "number", "required": False, "default": p.get("id", 1), "secret": False},
            ):
                if extra["name"] not in seen:
                    seen.add(extra["name"])
                    out.append(extra)
            continue
        name = p.get("name")
        if not name or name in seen or name in ("cache", "icon", "title", "capacity", "phases", "mode", "minCurrent", "maxCurrent", "identifiers", "priority"):
            continue
        seen.add(name)
        low = name.lower()
        is_secret = bool(p.get("mask")) or any(
            k in low for k in ("pass", "secret", "token", "key", "pin", "auth", "cookie")
        )
        ptype = p.get("type") or ("bool" if isinstance(p.get("default"), bool) else "string")
        item: dict[str, Any] = {
            "name": name,
            "label": _pick_text(p.get("description")) or name,
            "type": str(ptype).lower(),
            "required": bool(p.get("required")),
            "secret": is_secret,
        }
        if p.get("default") is not None:
            item["default"] = p.get("default")
        if p.get("example") is not None:
            item["example"] = str(p.get("example"))
        if p.get("choice"):
            item["choices"] = list(p.get("choice"))
        help_txt = _pick_text(p.get("help"))
        if help_txt:
            item["help"] = help_txt[:240]
        out.append(item)
    return out


def _extract_kind(kind: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for path in sorted(glob.glob(str(EVCC_BASE / kind / "*.yaml"))):
        try:
            raw = yaml.safe_load(open(path, encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        tpl = str(raw.get("template") or Path(path).stem)
        products = []
        brands: list[str] = []
        for prod in raw.get("products") or []:
            if not isinstance(prod, dict):
                continue
            b = str(prod.get("brand") or "").strip()
            desc = _pick_text(prod.get("description"))
            if b and b not in brands:
                brands.append(b)
            if b or desc:
                products.append({"brand": b, "model": desc})
        if not products:
            products.append({"brand": tpl.title(), "model": ""})
            brands.append(tpl.title())

        if kind == "charger":
            driver, tier = _infer_charger_driver(tpl, raw)
        elif kind == "meter":
            driver, tier = _infer_meter_driver(tpl, raw)
        else:
            driver, tier = _infer_vehicle_driver(tpl)

        caps = list(raw.get("capabilities") or [])
        usages: list[str] = []
        for pm in raw.get("params") or []:
            if isinstance(pm, dict) and pm.get("name") == "usage" and pm.get("choice"):
                usages = list(pm["choice"])

        req_desc = ""
        req = raw.get("requirements")
        if isinstance(req, dict):
            req_desc = _pick_text(req.get("description"))[:400]

        params = _normalize_params(raw.get("params") or [], kind)
        has_oauth = any(p["name"].lower() in ("accesstoken", "refreshtoken", "clientid") for p in params)
        has_login = any(p["name"].lower() in ("user", "username", "email", "password") for p in params)
        has_modbus = any(p["name"] == "unit_id" for p in params)

        items.append({
            "template": tpl,
            "brands": brands,
            "products": products,
            "driver": driver,
            "support_tier": tier,
            "capabilities": caps,
            "usages": usages,
            "auth_type": "oauth2" if has_oauth else ("login" if has_login else ("modbus" if has_modbus else "local")),
            "params": params,
            "notes": req_desc,
            "source": "evcc-mit",
        })
    return items


# Curated European / Danish EV model catalog (115+ models) linked to evcc vehicle_api templates
EV_MODELS: list[dict[str, Any]] = [
    # --- Tesla ---
    {"id": "tesla_m3_rwd_lfp_60", "brand": "Tesla", "model": "Model 3 RWD (Highland / LFP)", "year": "2022-2026", "battery_kwh": 60.0, "wltp_km": 513, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "tesla", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "tesla_m3_rwd_lfp_55", "brand": "Tesla", "model": "Model 3 SR+ (LFP 55 kWh)", "year": "2021", "battery_kwh": 55.0, "wltp_km": 448, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "tesla", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "tesla_m3_lr_rwd_75", "brand": "Tesla", "model": "Model 3 Long Range RWD", "year": "2024-2026", "battery_kwh": 75.0, "wltp_km": 702, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "tesla", "recommended_daily_pct": 80},
    {"id": "tesla_m3_lr_awd_75", "brand": "Tesla", "model": "Model 3 Long Range AWD", "year": "2021-2026", "battery_kwh": 75.0, "wltp_km": 629, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "tesla", "recommended_daily_pct": 80},
    {"id": "tesla_m3_perf_79", "brand": "Tesla", "model": "Model 3 Performance AWD", "year": "2022-2026", "battery_kwh": 79.0, "wltp_km": 528, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "tesla", "recommended_daily_pct": 80},
    {"id": "tesla_my_rwd_lfp_60", "brand": "Tesla", "model": "Model Y RWD (LFP / Juniper)", "year": "2022-2026", "battery_kwh": 60.0, "wltp_km": 500, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "tesla", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "tesla_my_lr_rwd_75", "brand": "Tesla", "model": "Model Y Long Range RWD", "year": "2024-2026", "battery_kwh": 75.0, "wltp_km": 600, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "tesla", "recommended_daily_pct": 80},
    {"id": "tesla_my_lr_awd_75", "brand": "Tesla", "model": "Model Y Long Range AWD", "year": "2021-2026", "battery_kwh": 75.0, "wltp_km": 568, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "tesla", "recommended_daily_pct": 80},
    {"id": "tesla_my_perf_75", "brand": "Tesla", "model": "Model Y Performance AWD", "year": "2022-2026", "battery_kwh": 75.0, "wltp_km": 514, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "tesla", "recommended_daily_pct": 80},
    {"id": "tesla_ms_lr_95", "brand": "Tesla", "model": "Model S Dual Motor / Plaid", "year": "2022-2026", "battery_kwh": 95.0, "wltp_km": 634, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NCA", "api_template": "tesla", "recommended_daily_pct": 80},
    {"id": "tesla_mx_lr_95", "brand": "Tesla", "model": "Model X Dual Motor / Plaid", "year": "2022-2026", "battery_kwh": 95.0, "wltp_km": 576, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NCA", "api_template": "tesla", "recommended_daily_pct": 80},

    # --- Mercedes-Benz EQ ---
    {"id": "mb_eqa_250_66", "brand": "Mercedes-Benz", "model": "EQA 250", "year": "2021-2025", "battery_kwh": 66.5, "wltp_km": 495, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_eqa_250plus_70", "brand": "Mercedes-Benz", "model": "EQA 250+", "year": "2022-2026", "battery_kwh": 70.5, "wltp_km": 560, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_eqa_300_350_66", "brand": "Mercedes-Benz", "model": "EQA 300 / 350 4MATIC", "year": "2021-2026", "battery_kwh": 66.5, "wltp_km": 459, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_eqb_250plus_70", "brand": "Mercedes-Benz", "model": "EQB 250+", "year": "2022-2026", "battery_kwh": 70.5, "wltp_km": 534, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_eqb_300_350_66", "brand": "Mercedes-Benz", "model": "EQB 300 / 350 4MATIC", "year": "2022-2026", "battery_kwh": 66.5, "wltp_km": 448, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_eqc_400_80", "brand": "Mercedes-Benz", "model": "EQC 400 4MATIC", "year": "2019-2023", "battery_kwh": 80.0, "wltp_km": 421, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_eqe_350_90", "brand": "Mercedes-Benz", "model": "EQE 350+ / 350 4MATIC", "year": "2022-2026", "battery_kwh": 90.6, "wltp_km": 660, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_eqe_suv_90", "brand": "Mercedes-Benz", "model": "EQE SUV 350+ / 500 4MATIC", "year": "2023-2026", "battery_kwh": 90.6, "wltp_km": 590, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_eqs_450_108", "brand": "Mercedes-Benz", "model": "EQS 450+ / 580 4MATIC", "year": "2021-2026", "battery_kwh": 108.4, "wltp_km": 780, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},
    {"id": "mb_cla_eq_85", "brand": "Mercedes-Benz", "model": "CLA Electric (MMA)", "year": "2025-2026", "battery_kwh": 85.0, "wltp_km": 750, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mercedes", "recommended_daily_pct": 80},

    # --- Volkswagen ---
    {"id": "vw_id3_pure_52", "brand": "Volkswagen", "model": "ID.3 Pure (52 kWh)", "year": "2024-2026", "battery_kwh": 52.0, "wltp_km": 388, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_id3_pro_58", "brand": "Volkswagen", "model": "ID.3 Pro (58 kWh)", "year": "2020-2026", "battery_kwh": 58.0, "wltp_km": 434, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_id3_pros_77", "brand": "Volkswagen", "model": "ID.3 Pro S / GTX (77-79 kWh)", "year": "2021-2026", "battery_kwh": 77.0, "wltp_km": 559, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_id4_pure_52", "brand": "Volkswagen", "model": "ID.4 Pure (52 kWh)", "year": "2021-2026", "battery_kwh": 52.0, "wltp_km": 364, "ac_kw": 7.2, "ac_phases": 2, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_id4_pro_77", "brand": "Volkswagen", "model": "ID.4 Pro / GTX (77 kWh)", "year": "2021-2026", "battery_kwh": 77.0, "wltp_km": 550, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_id5_pro_77", "brand": "Volkswagen", "model": "ID.5 Pro / GTX (77 kWh)", "year": "2022-2026", "battery_kwh": 77.0, "wltp_km": 556, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_id7_pro_77", "brand": "Volkswagen", "model": "ID.7 Pro / Tourer (77 kWh)", "year": "2023-2026", "battery_kwh": 77.0, "wltp_km": 618, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_id7_pros_86", "brand": "Volkswagen", "model": "ID.7 Pro S / GTX (86 kWh)", "year": "2024-2026", "battery_kwh": 86.0, "wltp_km": 709, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_idbuzz_77", "brand": "Volkswagen", "model": "ID. Buzz Pro (77-79 kWh)", "year": "2022-2026", "battery_kwh": 77.0, "wltp_km": 461, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},
    {"id": "vw_idbuzz_lwb_86", "brand": "Volkswagen", "model": "ID. Buzz LWB / GTX (86 kWh)", "year": "2024-2026", "battery_kwh": 86.0, "wltp_km": 487, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "vw", "recommended_daily_pct": 80},

    # --- Skoda ---
    {"id": "skoda_enyaq_60", "brand": "Škoda", "model": "Enyaq iV 60 (58 kWh)", "year": "2021-2025", "battery_kwh": 58.0, "wltp_km": 400, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "skoda", "recommended_daily_pct": 80},
    {"id": "skoda_enyaq_85", "brand": "Škoda", "model": "Enyaq 80 / 85 / 85x / RS (77 kWh)", "year": "2021-2026", "battery_kwh": 77.0, "wltp_km": 565, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "skoda", "recommended_daily_pct": 80},
    {"id": "skoda_elroq_50", "brand": "Škoda", "model": "Elroq 50 (52 kWh)", "year": "2025-2026", "battery_kwh": 52.0, "wltp_km": 375, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "skoda", "recommended_daily_pct": 80},
    {"id": "skoda_elroq_60", "brand": "Škoda", "model": "Elroq 60 (59 kWh)", "year": "2025-2026", "battery_kwh": 59.0, "wltp_km": 428, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "skoda", "recommended_daily_pct": 80},
    {"id": "skoda_elroq_85", "brand": "Škoda", "model": "Elroq 85 / 85x (77 kWh)", "year": "2025-2026", "battery_kwh": 77.0, "wltp_km": 581, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "skoda", "recommended_daily_pct": 80},

    # --- Audi & Cupra & Porsche ---
    {"id": "audi_q4_45_77", "brand": "Audi", "model": "Q4 e-tron 40 / 45 / 55 (77 kWh)", "year": "2021-2026", "battery_kwh": 77.0, "wltp_km": 540, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "audi", "recommended_daily_pct": 80},
    {"id": "audi_q6_etron_95", "brand": "Audi", "model": "Q6 e-tron / SQ6 (94.9 kWh)", "year": "2024-2026", "battery_kwh": 94.9, "wltp_km": 625, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "audi", "recommended_daily_pct": 80},
    {"id": "audi_a6_etron_95", "brand": "Audi", "model": "A6 e-tron Performance (94.9 kWh)", "year": "2025-2026", "battery_kwh": 94.9, "wltp_km": 756, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "audi", "recommended_daily_pct": 80},
    {"id": "audi_q8_etron_106", "brand": "Audi", "model": "Q8 e-tron 55 (106 kWh)", "year": "2023-2025", "battery_kwh": 106.0, "wltp_km": 582, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "audi", "recommended_daily_pct": 80},
    {"id": "cupra_born_58", "brand": "Cupra", "model": "Born 58 / 59 kWh", "year": "2021-2026", "battery_kwh": 58.0, "wltp_km": 427, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "cupra", "recommended_daily_pct": 80},
    {"id": "cupra_born_77", "brand": "Cupra", "model": "Born e-Boost / VZ (77-79 kWh)", "year": "2022-2026", "battery_kwh": 77.0, "wltp_km": 550, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "cupra", "recommended_daily_pct": 80},
    {"id": "cupra_tavascan_77", "brand": "Cupra", "model": "Tavascan Endurance / VZ (77 kWh)", "year": "2024-2026", "battery_kwh": 77.0, "wltp_km": 568, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "cupra", "recommended_daily_pct": 80},
    {"id": "porsche_taycan_97", "brand": "Porsche", "model": "Taycan Performance Plus (97 kWh)", "year": "2024-2026", "battery_kwh": 97.0, "wltp_km": 678, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "porsche", "recommended_daily_pct": 80},
    {"id": "porsche_macan_ev_95", "brand": "Porsche", "model": "Macan Electric 4 / Turbo (95 kWh)", "year": "2024-2026", "battery_kwh": 95.0, "wltp_km": 613, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "porsche", "recommended_daily_pct": 80},

    # --- Hyundai & Kia ---
    {"id": "hyundai_ioniq5_58", "brand": "Hyundai", "model": "IONIQ 5 Standard Range (58-63 kWh)", "year": "2021-2026", "battery_kwh": 63.0, "wltp_km": 440, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "hyundai", "recommended_daily_pct": 80},
    {"id": "hyundai_ioniq5_77", "brand": "Hyundai", "model": "IONIQ 5 Long Range (77.4 kWh)", "year": "2022-2024", "battery_kwh": 77.4, "wltp_km": 507, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "hyundai", "recommended_daily_pct": 80},
    {"id": "hyundai_ioniq5_84", "brand": "Hyundai", "model": "IONIQ 5 Long Range / N (84 kWh)", "year": "2024-2026", "battery_kwh": 84.0, "wltp_km": 570, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "hyundai", "recommended_daily_pct": 80},
    {"id": "hyundai_ioniq6_77", "brand": "Hyundai", "model": "IONIQ 6 Long Range (77.4 kWh)", "year": "2023-2026", "battery_kwh": 77.4, "wltp_km": 614, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "hyundai", "recommended_daily_pct": 80},
    {"id": "hyundai_kona_65", "brand": "Hyundai", "model": "Kona Electric Long Range (65.4 kWh)", "year": "2023-2026", "battery_kwh": 65.4, "wltp_km": 514, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "hyundai", "recommended_daily_pct": 80},
    {"id": "hyundai_inster_49", "brand": "Hyundai", "model": "Inster Long Range (49 kWh)", "year": "2025-2026", "battery_kwh": 49.0, "wltp_km": 370, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "hyundai", "recommended_daily_pct": 80},
    {"id": "kia_ev3_58", "brand": "Kia", "model": "EV3 Standard Range (58.3 kWh)", "year": "2024-2026", "battery_kwh": 58.3, "wltp_km": 436, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "kia", "recommended_daily_pct": 80},
    {"id": "kia_ev3_81", "brand": "Kia", "model": "EV3 Long Range (81.4 kWh)", "year": "2024-2026", "battery_kwh": 81.4, "wltp_km": 605, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "kia", "recommended_daily_pct": 80},
    {"id": "kia_ev6_77", "brand": "Kia", "model": "EV6 Long Range (77.4 kWh)", "year": "2021-2024", "battery_kwh": 77.4, "wltp_km": 528, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "kia", "recommended_daily_pct": 80},
    {"id": "kia_ev6_84", "brand": "Kia", "model": "EV6 Facelift Long Range (84 kWh)", "year": "2024-2026", "battery_kwh": 84.0, "wltp_km": 582, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "kia", "recommended_daily_pct": 80},
    {"id": "kia_ev9_99", "brand": "Kia", "model": "EV9 Long Range / AWD (99.8 kWh)", "year": "2023-2026", "battery_kwh": 99.8, "wltp_km": 563, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "kia", "recommended_daily_pct": 80},
    {"id": "kia_niro_ev_65", "brand": "Kia", "model": "Niro EV / e-Niro (64.8 kWh)", "year": "2020-2026", "battery_kwh": 64.8, "wltp_km": 460, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "kia", "recommended_daily_pct": 80},

    # --- Volvo & Polestar ---
    {"id": "volvo_ex30_sr_lfp_51", "brand": "Volvo", "model": "EX30 Single Motor (LFP 51 kWh)", "year": "2024-2026", "battery_kwh": 49.0, "wltp_km": 344, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "volvo-connected", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "volvo_ex30_er_69", "brand": "Volvo", "model": "EX30 Extended Range / Twin (69 kWh)", "year": "2024-2026", "battery_kwh": 64.0, "wltp_km": 476, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "volvo-connected", "recommended_daily_pct": 80},
    {"id": "volvo_ex40_er_82", "brand": "Volvo", "model": "EX40 / XC40 / C40 Extended Range (82 kWh)", "year": "2023-2026", "battery_kwh": 78.0, "wltp_km": 573, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "volvo-connected", "recommended_daily_pct": 80},
    {"id": "volvo_ex90_107", "brand": "Volvo", "model": "EX90 Twin Motor (107 kWh)", "year": "2024-2026", "battery_kwh": 107.0, "wltp_km": 614, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "volvo-connected", "recommended_daily_pct": 80},
    {"id": "polestar_2_sr_69", "brand": "Polestar", "model": "Polestar 2 Standard Range (69 kWh)", "year": "2022-2026", "battery_kwh": 67.0, "wltp_km": 546, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "polestar", "recommended_daily_pct": 80},
    {"id": "polestar_2_lr_82", "brand": "Polestar", "model": "Polestar 2 Long Range (82 kWh)", "year": "2023-2026", "battery_kwh": 79.0, "wltp_km": 655, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "polestar", "recommended_daily_pct": 80},
    {"id": "polestar_3_107", "brand": "Polestar", "model": "Polestar 3 Long Range (107 kWh)", "year": "2024-2026", "battery_kwh": 107.0, "wltp_km": 631, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "polestar", "recommended_daily_pct": 80},
    {"id": "polestar_4_94", "brand": "Polestar", "model": "Polestar 4 Long Range (94 kWh)", "year": "2024-2026", "battery_kwh": 94.0, "wltp_km": 620, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "polestar", "recommended_daily_pct": 80},

    # --- BMW & Mini ---
    {"id": "bmw_ix1_65", "brand": "BMW", "model": "iX1 eDrive20 / xDrive30 (64.7 kWh)", "year": "2022-2026", "battery_kwh": 64.7, "wltp_km": 474, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "bmw", "recommended_daily_pct": 80},
    {"id": "bmw_ix2_65", "brand": "BMW", "model": "iX2 eDrive20 / xDrive30 (64.7 kWh)", "year": "2024-2026", "battery_kwh": 64.7, "wltp_km": 478, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "bmw", "recommended_daily_pct": 80},
    {"id": "bmw_ix3_74", "brand": "BMW", "model": "iX3 (74 kWh)", "year": "2021-2025", "battery_kwh": 74.0, "wltp_km": 461, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "bmw", "recommended_daily_pct": 80},
    {"id": "bmw_i4_edrive40_81", "brand": "BMW", "model": "i4 eDrive40 / M50 (81.1 kWh)", "year": "2022-2026", "battery_kwh": 81.1, "wltp_km": 590, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "bmw", "recommended_daily_pct": 80},
    {"id": "bmw_i5_edrive40_81", "brand": "BMW", "model": "i5 eDrive40 / Touring (81.2 kWh)", "year": "2023-2026", "battery_kwh": 81.2, "wltp_km": 582, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "bmw", "recommended_daily_pct": 80},
    {"id": "bmw_ix_50_105", "brand": "BMW", "model": "iX xDrive50 / M60 (105.2 kWh)", "year": "2021-2026", "battery_kwh": 105.2, "wltp_km": 630, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "bmw", "recommended_daily_pct": 80},
    {"id": "mini_cooper_se_49", "brand": "MINI", "model": "Cooper SE Electric (49.2 kWh)", "year": "2024-2026", "battery_kwh": 49.2, "wltp_km": 402, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mini", "recommended_daily_pct": 80},
    {"id": "mini_countryman_se_65", "brand": "MINI", "model": "Countryman E / SE ALL4 (64.7 kWh)", "year": "2024-2026", "battery_kwh": 64.7, "wltp_km": 462, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mini", "recommended_daily_pct": 80},

    # --- BYD (LFP Blade) ---
    {"id": "byd_dolphin_60", "brand": "BYD", "model": "Dolphin Comfort / Design (LFP 60.4 kWh)", "year": "2023-2026", "battery_kwh": 60.4, "wltp_km": 427, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "template", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "byd_atto3_60", "brand": "BYD", "model": "Atto 3 (LFP 60.5 kWh)", "year": "2022-2026", "battery_kwh": 60.5, "wltp_km": 420, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "template", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "byd_seal_82", "brand": "BYD", "model": "Seal Design / Excellence (LFP 82.5 kWh)", "year": "2023-2026", "battery_kwh": 82.5, "wltp_km": 570, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "template", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "byd_seal_u_87", "brand": "BYD", "model": "Seal U Design (LFP 87 kWh)", "year": "2024-2026", "battery_kwh": 87.0, "wltp_km": 500, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "template", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "byd_sealion7_91", "brand": "BYD", "model": "Sealion 7 Excellence (LFP 91.3 kWh)", "year": "2024-2026", "battery_kwh": 91.3, "wltp_km": 502, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "template", "recommended_daily_pct": 100, "lfp_calibration_days": 7},

    # --- MG ---
    {"id": "mg4_sr_lfp_51", "brand": "MG", "model": "MG4 Standard (LFP 51 kWh)", "year": "2022-2026", "battery_kwh": 50.8, "wltp_km": 350, "ac_kw": 6.6, "ac_phases": 1, "chemistry": "LFP", "api_template": "mg", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "mg4_lr_64", "brand": "MG", "model": "MG4 Luxury / XPower (64 kWh)", "year": "2022-2026", "battery_kwh": 61.7, "wltp_km": 450, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mg", "recommended_daily_pct": 80},
    {"id": "mg4_er_77", "brand": "MG", "model": "MG4 Extended Range (77 kWh)", "year": "2023-2026", "battery_kwh": 74.4, "wltp_km": 520, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mg", "recommended_daily_pct": 80},
    {"id": "mg_zs_ev_72", "brand": "MG", "model": "ZS EV Long Range (72.6 kWh)", "year": "2022-2025", "battery_kwh": 68.3, "wltp_km": 440, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mg", "recommended_daily_pct": 80},
    {"id": "mg_marvel_r_70", "brand": "MG", "model": "Marvel R (70 kWh)", "year": "2021-2025", "battery_kwh": 65.0, "wltp_km": 402, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "mg", "recommended_daily_pct": 80},

    # --- Renault & Dacia ---
    {"id": "renault_5_52", "brand": "Renault", "model": "Renault 5 E-Tech (52 kWh)", "year": "2024-2026", "battery_kwh": 52.0, "wltp_km": 410, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "renault", "recommended_daily_pct": 80},
    {"id": "renault_megane_60", "brand": "Renault", "model": "Mégane E-Tech EV60 (60 kWh)", "year": "2022-2026", "battery_kwh": 60.0, "wltp_km": 450, "ac_kw": 22.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "renault", "recommended_daily_pct": 80},
    {"id": "renault_scenic_87", "brand": "Renault", "model": "Scenic E-Tech Long Range (87 kWh)", "year": "2024-2026", "battery_kwh": 87.0, "wltp_km": 625, "ac_kw": 22.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "renault", "recommended_daily_pct": 80},
    {"id": "renault_zoe_52", "brand": "Renault", "model": "Zoe R110 / R135 (52 kWh)", "year": "2019-2024", "battery_kwh": 52.0, "wltp_km": 395, "ac_kw": 22.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "renault", "recommended_daily_pct": 80},
    {"id": "dacia_spring_27", "brand": "Dacia", "model": "Spring Electric (26.8 kWh)", "year": "2021-2026", "battery_kwh": 25.0, "wltp_km": 225, "ac_kw": 6.6, "ac_phases": 1, "chemistry": "NMC", "api_template": "dacia", "recommended_daily_pct": 80},

    # --- Stellantis (Peugeot, Citroën, Opel, Jeep, Fiat) ---
    {"id": "peugeot_e208_51", "brand": "Peugeot", "model": "e-208 / e-2008 (51 kWh)", "year": "2023-2026", "battery_kwh": 48.1, "wltp_km": 410, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "peugeot", "recommended_daily_pct": 80},
    {"id": "peugeot_e3008_73", "brand": "Peugeot", "model": "e-3008 / e-5008 (73 kWh)", "year": "2024-2026", "battery_kwh": 73.0, "wltp_km": 527, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "peugeot", "recommended_daily_pct": 80},
    {"id": "peugeot_e3008_lr_97", "brand": "Peugeot", "model": "e-3008 Long Range (96.9 kWh)", "year": "2024-2026", "battery_kwh": 96.9, "wltp_km": 700, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "peugeot", "recommended_daily_pct": 80},
    {"id": "citroen_ec3_lfp_44", "brand": "Citroën", "model": "ë-C3 (LFP 44 kWh)", "year": "2024-2026", "battery_kwh": 44.0, "wltp_km": 326, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "citroen", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "citroen_ec4_51", "brand": "Citroën", "model": "ë-C4 / ë-C4 X (51 kWh)", "year": "2023-2026", "battery_kwh": 48.1, "wltp_km": 420, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "citroen", "recommended_daily_pct": 80},
    {"id": "opel_corsa_e_51", "brand": "Opel", "model": "Corsa / Mokka Electric (51 kWh)", "year": "2023-2026", "battery_kwh": 48.1, "wltp_km": 405, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "opel", "recommended_daily_pct": 80},
    {"id": "opel_grandland_73", "brand": "Opel", "model": "Grandland Electric (73 kWh)", "year": "2025-2026", "battery_kwh": 73.0, "wltp_km": 523, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "opel", "recommended_daily_pct": 80},
    {"id": "jeep_avenger_51", "brand": "Jeep", "model": "Avenger Electric (51 kWh)", "year": "2023-2026", "battery_kwh": 50.8, "wltp_km": 400, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "jeep", "recommended_daily_pct": 80},
    {"id": "fiat_500e_42", "brand": "Fiat", "model": "500e (42 kWh)", "year": "2020-2026", "battery_kwh": 37.3, "wltp_km": 320, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "fiat", "recommended_daily_pct": 80},

    # --- Ford ---
    {"id": "ford_explorer_77", "brand": "Ford", "model": "Explorer EV Extended Range (77 kWh)", "year": "2024-2026", "battery_kwh": 77.0, "wltp_km": 602, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "ford", "recommended_daily_pct": 80},
    {"id": "ford_capri_77", "brand": "Ford", "model": "Capri EV Extended Range (77 kWh)", "year": "2024-2026", "battery_kwh": 77.0, "wltp_km": 627, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "ford", "recommended_daily_pct": 80},
    {"id": "ford_mache_sr_lfp_72", "brand": "Ford", "model": "Mustang Mach-E Standard Range (LFP 72 kWh)", "year": "2023-2026", "battery_kwh": 72.0, "wltp_km": 470, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "ford", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "ford_mache_er_91", "brand": "Ford", "model": "Mustang Mach-E Extended Range (91 kWh)", "year": "2021-2026", "battery_kwh": 91.0, "wltp_km": 600, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "ford", "recommended_daily_pct": 80},

    # --- XPENG, NIO, Zeekr, Smart ---
    {"id": "xpeng_g6_sr_lfp_66", "brand": "XPENG", "model": "G6 RWD Standard Range (LFP 66 kWh)", "year": "2024-2026", "battery_kwh": 66.0, "wltp_km": 435, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "template", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "xpeng_g6_lr_87", "brand": "XPENG", "model": "G6 Long Range / Performance (87.5 kWh)", "year": "2024-2026", "battery_kwh": 87.5, "wltp_km": 570, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "template", "recommended_daily_pct": 80},
    {"id": "xpeng_g9_sr_lfp_78", "brand": "XPENG", "model": "G9 Standard Range (LFP 78.2 kWh)", "year": "2023-2026", "battery_kwh": 75.8, "wltp_km": 460, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "template", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "xpeng_g9_lr_98", "brand": "XPENG", "model": "G9 Long Range / Performance (98 kWh)", "year": "2023-2026", "battery_kwh": 93.1, "wltp_km": 570, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "template", "recommended_daily_pct": 80},
    {"id": "nio_et5_75", "brand": "NIO", "model": "ET5 / ET5 Touring (75 kWh)", "year": "2023-2026", "battery_kwh": 73.5, "wltp_km": 456, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "nio", "recommended_daily_pct": 80},
    {"id": "nio_el6_100", "brand": "NIO", "model": "EL6 / ET5 / EL7 Long Range (100 kWh)", "year": "2023-2026", "battery_kwh": 90.0, "wltp_km": 590, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "nio", "recommended_daily_pct": 80},
    {"id": "zeekr_x_69", "brand": "Zeekr", "model": "Zeekr X Long Range / Privilege (69 kWh)", "year": "2024-2026", "battery_kwh": 64.0, "wltp_km": 445, "ac_kw": 22.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "template", "recommended_daily_pct": 80},
    {"id": "zeekr_001_100", "brand": "Zeekr", "model": "Zeekr 001 Long Range (100 kWh)", "year": "2024-2026", "battery_kwh": 94.0, "wltp_km": 620, "ac_kw": 22.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "template", "recommended_daily_pct": 80},
    {"id": "smart_1_66", "brand": "Smart", "model": "Smart #1 / #3 Pro+ / Brabus (66 kWh)", "year": "2023-2026", "battery_kwh": 62.0, "wltp_km": 440, "ac_kw": 22.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "smart-hello", "recommended_daily_pct": 80},

    # --- Nissan, Toyota, Subaru, Honda, Mazda ---
    {"id": "nissan_ariya_63", "brand": "Nissan", "model": "Ariya 63 kWh", "year": "2022-2026", "battery_kwh": 63.0, "wltp_km": 404, "ac_kw": 7.4, "ac_phases": 1, "chemistry": "NMC", "api_template": "nissan", "recommended_daily_pct": 80},
    {"id": "nissan_ariya_87", "brand": "Nissan", "model": "Ariya 87 kWh / e-4ORCE", "year": "2022-2026", "battery_kwh": 87.0, "wltp_km": 536, "ac_kw": 22.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "nissan", "recommended_daily_pct": 80},
    {"id": "nissan_leaf_40", "brand": "Nissan", "model": "Leaf 40 kWh", "year": "2018-2024", "battery_kwh": 39.0, "wltp_km": 270, "ac_kw": 6.6, "ac_phases": 1, "chemistry": "NMC", "api_template": "nissan", "recommended_daily_pct": 80},
    {"id": "toyota_bz4x_71", "brand": "Toyota", "model": "bZ4X FWD / AWD (71.4 kWh)", "year": "2022-2026", "battery_kwh": 64.0, "wltp_km": 516, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "toyota", "recommended_daily_pct": 80},
    {"id": "subaru_solterra_71", "brand": "Subaru", "model": "Solterra AWD (71.4 kWh)", "year": "2022-2026", "battery_kwh": 64.0, "wltp_km": 465, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "toyota", "recommended_daily_pct": 80},
    {"id": "honda_eny1_69", "brand": "Honda", "model": "e:Ny1 (68.8 kWh)", "year": "2023-2026", "battery_kwh": 61.9, "wltp_km": 412, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "template", "recommended_daily_pct": 80},
    {"id": "mazda_mx30_35", "brand": "Mazda", "model": "MX-30 (35.5 kWh)", "year": "2020-2025", "battery_kwh": 30.0, "wltp_km": 200, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "template", "recommended_daily_pct": 80},

    # --- Generic / Guest ---
    {"id": "generic_ev_lfp_60", "brand": "Anden elbil", "model": "Generisk LFP (60 kWh, 11 kW)", "year": "Alle", "battery_kwh": 60.0, "wltp_km": 450, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "LFP", "api_template": "template", "recommended_daily_pct": 100, "lfp_calibration_days": 7},
    {"id": "generic_ev_nmc_75", "brand": "Anden elbil", "model": "Generisk NMC (75 kWh, 11 kW)", "year": "Alle", "battery_kwh": 75.0, "wltp_km": 520, "ac_kw": 11.0, "ac_phases": 3, "chemistry": "NMC", "api_template": "template", "recommended_daily_pct": 80},
    {"id": "generic_phev_15", "brand": "Plug-in Hybrid", "model": "Generisk PHEV (15 kWh, 3.7 kW)", "year": "Alle", "battery_kwh": 15.0, "wltp_km": 75, "ac_kw": 3.7, "ac_phases": 1, "chemistry": "NMC", "api_template": "template", "recommended_daily_pct": 100},
]


def main() -> None:
    chargers = _extract_kind("charger")
    meters = _extract_kind("meter")
    vehicle_apis = _extract_kind("vehicle")

    (OUT_DIR / "chargers.json").write_text(json.dumps(chargers, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT_DIR / "meters.json").write_text(json.dumps(meters, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT_DIR / "vehicle_apis.json").write_text(json.dumps(vehicle_apis, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT_DIR / "ev_models.json").write_text(json.dumps(EV_MODELS, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"Exported: {len(chargers)} charger templates ({sum(len(c['products']) for c in chargers)} products)")
    print(f"Exported: {len(meters)} meter/solar templates ({sum(len(m['products']) for m in meters)} products)")
    print(f"Exported: {len(vehicle_apis)} vehicle API templates ({sum(len(v['products']) for v in vehicle_apis)} products)")
    print(f"Exported: {len(EV_MODELS)} concrete EV models")


if __name__ == "__main__":
    main()
