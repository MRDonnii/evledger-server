"""Constants for the EV Ledger – Smart Charge Home Assistant integration."""
from __future__ import annotations

DOMAIN = "evledger_server"
CONF_URL = "url"
CONF_API_KEY = "api_key"
DEFAULT_URL = "http://192.168.1.50:8780"

PLATFORMS = ["sensor", "binary_sensor", "select", "number", "time", "switch", "button", "lock", "climate", "update", "device_tracker"]
CHARGE_MODES = ["smart", "solar_cheapest", "solar", "price_cap", "now", "off", "manual"]
