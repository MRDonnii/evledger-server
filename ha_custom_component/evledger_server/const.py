"""Constants for the EV Ledger Server Home Assistant integration."""
from __future__ import annotations

DOMAIN = "evledger_server"
CONF_URL = "url"
CONF_API_KEY = "api_key"
DEFAULT_URL = "http://10.0.0.10:8780"

PLATFORMS = ["sensor", "binary_sensor", "select", "number", "time", "switch", "button", "lock", "climate", "update", "device_tracker"]
CHARGE_MODES = ["smart", "solar_cheapest", "solar", "price_cap", "now", "off", "manual"]
