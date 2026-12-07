"""Config flow for EV Ledger Server."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_API_KEY, CONF_URL, DEFAULT_URL, DOMAIN


def _read_addon_defaults(config_dir: str) -> tuple[str, str]:
    """Read pre-provisioned URL & API key written by the EV Ledger HA Add-on if present."""
    try:
        p = Path(config_dir) / ".evledger_addon.json"
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            url = str(data.get("url") or "").strip()
            key = str(data.get("api_key") or "").strip()
            if url and key:
                return url, key
    except Exception:
        pass
    return DEFAULT_URL, ""


class EvLedgerServerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            url = user_input[CONF_URL].strip().rstrip("/")
            api_key = user_input[CONF_API_KEY].strip()
            session = async_get_clientsession(self.hass)
            try:
                async with session.get(
                    f"{url}/api/state",
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 401:
                        errors["base"] = "invalid_auth"
                    elif resp.status >= 400:
                        errors["base"] = "cannot_connect"
            except Exception:
                errors["base"] = "cannot_connect"

            if not errors:
                await self.async_set_unique_id(url.lower())
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"EV Ledger Server ({url.replace('http://', '').replace('https://', '')})",
                    data={CONF_URL: url, CONF_API_KEY: api_key},
                )

        def_url, def_key = await self.hass.async_add_executor_job(
            _read_addon_defaults, self.hass.config.config_dir
        )
        schema = vol.Schema({
            vol.Required(CONF_URL, default=def_url): str,
            vol.Required(CONF_API_KEY, default=def_key): str,
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)
