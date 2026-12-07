"""Smart EV car image catalog resolver with automatic neutral body-style fallbacks."""
from __future__ import annotations

import re

# Ordered keyword rules -> /static/cars/<file>
MODEL_IMAGE_RULES: list[tuple[tuple[str, ...], str]] = [
    (("model_3", "model 3", "m3_", "tesla_m3", "tesla", "energitte", "gokarten"), "/static/cars/tesla_model_3.webp"),
    (("model_y", "model y", "my_", "tesla_my"), "/static/cars/tesla_model_3.webp"),
    (("model_s", "model s", "ms_", "tesla_ms"), "/static/cars/tesla_model_3.webp"),
    (("model_x", "model x", "mx_", "tesla_mx"), "/static/cars/tesla_model_3.webp"),
    (("id_buzz", "id.buzz", "id buzz", "buzz"), "/static/cars/vw_id_buzz.svg"),
    (("id3", "id.3", "id_3", "id 3", "born"), "/static/cars/vw_id3.svg"),
    (("id4", "id.4", "id_4", "id 4", "id5", "id.5", "id_5", "id7", "q4", "tavascan"), "/static/cars/vw_id4.svg"),
    (("enyaq", "elroq", "skoda", "škoda"), "/static/cars/skoda_enyaq.svg"),
    (("ioniq5", "ioniq 5", "ioniq_5"), "/static/cars/hyundai_ioniq5.svg"),
    (("ioniq6", "ioniq 6", "ioniq_6"), "/static/cars/hyundai_ioniq6.svg"),
    (("ev6", "ev 6", "ev_6"), "/static/cars/kia_ev6.svg"),
    (("ev9", "ev 9", "ev_9", "ev3", "ev5"), "/static/cars/kia_ev9.svg"),
    (("polestar",), "/static/cars/polestar_2.svg"),
    (("ex30", "ex40", "ex90", "xc40", "c40", "volvo"), "/static/cars/volvo_ex30.svg"),
    (("bmw_i4", "i4", "i5", "i7"), "/static/cars/bmw_i4.svg"),
    (("bmw_ix", "ix1", "ix2", "ix3", "ix_", "bmw"), "/static/cars/bmw_ix.svg"),
    (("eqe", "eqs", "eqa", "eqb", "eqc", "mercedes"), "/static/cars/mercedes_eq.svg"),
    (("byd", "seal", "atto", "dolphin", "han", "tang"), "/static/cars/byd_seal.svg"),
    (("mg4", "mg_4", "mg 4", "mg5", "zs_ev"), "/static/cars/mg4.svg"),
    (("taycan", "macan", "porsche"), "/static/cars/porsche_taycan.svg"),
    (("renault_5", "renault 5", "r5", "zoe", "megane", "scenic"), "/static/cars/renault_5.svg"),
]

BODY_STYLE_FALLBACKS: dict[str, str] = {
    "sedan": "/static/cars/generic_sedan.svg",
    "suv": "/static/cars/generic_suv.svg",
    "hatch": "/static/cars/generic_hatch.svg",
    "van": "/static/cars/generic_van.svg",
}


def resolve_default_car_image(model_key: str = "", name: str = "", body_style: str = "sedan") -> str:
    """Return the best matching built-in studio SVG for a vehicle, or a neutral body-style fallback."""
    hay = re.sub(r"\s+", " ", f"{model_key or ''} {name or ''}").lower().strip()
    for keywords, path in MODEL_IMAGE_RULES:
        if any(k in hay for k in keywords):
            return path
    style = str(body_style or "sedan").lower().strip()
    return BODY_STYLE_FALLBACKS.get(style, BODY_STYLE_FALLBACKS["sedan"])


def resolve_car_image(
    model_key: str = "",
    name: str = "",
    body_style: str = "sedan",
    custom_image_url: str = "",
) -> str:
    """Prefer the user's custom uploaded photo if set; otherwise return the catalog match or neutral fallback."""
    custom = str(custom_image_url or "").strip()
    if custom:
        return custom
    return resolve_default_car_image(model_key, name, body_style)
