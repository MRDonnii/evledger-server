"""Catalog loader and search engine for EV models, chargers, meters/solar, and vehicle APIs.

Device templates are derived from evcc (MIT license) and paired with EV Ledger's
curated European EV model catalog (120+ models) and native drivers.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

CATALOG_DIR = Path(__file__).resolve().parent


@lru_cache(maxsize=1)
def load_ev_models() -> list[dict[str, Any]]:
    return json.loads((CATALOG_DIR / "ev_models.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def load_chargers() -> list[dict[str, Any]]:
    return json.loads((CATALOG_DIR / "chargers.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def load_meters() -> list[dict[str, Any]]:
    return json.loads((CATALOG_DIR / "meters.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def load_vehicle_apis() -> list[dict[str, Any]]:
    return json.loads((CATALOG_DIR / "vehicle_apis.json").read_text(encoding="utf-8"))


def catalog_summary() -> dict[str, Any]:
    ev_models = load_ev_models()
    chargers = load_chargers()
    meters = load_meters()
    v_apis = load_vehicle_apis()
    return {
        "ev_models_count": len(ev_models),
        "ev_brands_count": len({m["brand"] for m in ev_models}),
        "charger_templates_count": len(chargers),
        "charger_products_count": sum(len(c.get("products", [])) for c in chargers),
        "meter_templates_count": len(meters),
        "meter_products_count": sum(len(m.get("products", [])) for m in meters),
        "vehicle_api_templates_count": len(v_apis),
    }


def search_ev_models(q: str = "", brand: str = "", chemistry: str = "") -> list[dict[str, Any]]:
    qn = q.strip().lower()
    bn = brand.strip().lower()
    cn = chemistry.strip().upper()
    out = []
    for m in load_ev_models():
        if bn and m["brand"].lower() != bn:
            continue
        if cn and m["chemistry"].upper() != cn:
            continue
        if qn:
            hay = f"{m['brand']} {m['model']} {m['chemistry']} {m['id']}".lower()
            if qn not in hay:
                continue
        out.append(m)
    return out


def _search_templates(items: list[dict[str, Any]], q: str = "", usage: str = "", native_only: bool = False) -> list[dict[str, Any]]:
    qn = q.strip().lower()
    un = usage.strip().lower()
    out = []
    for it in items:
        if native_only and it.get("support_tier") != "native":
            continue
        if un and un not in [u.lower() for u in it.get("usages", [])]:
            continue
        if qn:
            prods = " ".join(f"{p.get('brand', '')} {p.get('model', '')}" for p in it.get("products", []))
            hay = f"{it['template']} {' '.join(it.get('brands', []))} {prods} {it.get('driver', '')}".lower()
            if qn not in hay:
                continue
        out.append(it)
    # Sort native first, then alphabetical
    tier_rank = {"native": 0, "modbus": 1, "template": 2}
    out.sort(key=lambda x: (tier_rank.get(x.get("support_tier", "template"), 9), (x.get("brands") or [x["template"]])[0].lower()))
    return out


def search_chargers(q: str = "", native_only: bool = False) -> list[dict[str, Any]]:
    return _search_templates(load_chargers(), q=q, native_only=native_only)


def search_meters(q: str = "", usage: str = "", native_only: bool = False) -> list[dict[str, Any]]:
    return _search_templates(load_meters(), q=q, usage=usage, native_only=native_only)


def search_vehicle_apis(q: str = "", native_only: bool = False) -> list[dict[str, Any]]:
    return _search_templates(load_vehicle_apis(), q=q, native_only=native_only)


def get_template(kind: str, template_id: str) -> dict[str, Any] | None:
    loader = {
        "charger": load_chargers,
        "meter": load_meters,
        "vehicle_api": load_vehicle_apis,
    }.get(kind)
    if not loader:
        return None
    for it in loader():
        if it["template"] == template_id:
            return it
    return None
