"""Native Home Assistant Update entities for EV Ledger – Smart Charge (Docker) and HA Integration."""
from __future__ import annotations

import asyncio
import shutil
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import aiohttp
from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import EvLedgerServerCoordinator

GITHUB_REPO = "MRDonnii/evledger-server"
TARBALL_URL = f"https://github.com/{GITHUB_REPO}/archive/refs/heads/main.tar.gz"
INTEGRATION_DIR = Path(__file__).resolve().parent
LOCAL_COMMIT_FILE = INTEGRATION_DIR / ".installed_commit"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: EvLedgerServerCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        EvLedgerServerUpdateEntity(coordinator),
        EvLedgerHaIntegrationUpdateEntity(coordinator),
    ])


def _format_release_notes(info: dict[str, Any]) -> str:
    commits = info.get("commits") or []
    if not commits:
        return "Ingen ændringslog tilgængelig."
    lines = ["### Seneste ændringer på GitHub (`MRDonnii/evledger-server`)"]
    for c in commits[:6]:
        sha = c.get("sha", "")
        msg = c.get("message", "")
        lines.append(f"- `{sha}` {msg}")
    return "\n".join(lines)


class EvLedgerServerUpdateEntity(CoordinatorEntity[EvLedgerServerCoordinator], UpdateEntity):
    """Update entity for the EV Ledger – Smart Charge Docker container."""

    _attr_has_entity_name = True
    _attr_name = "Server (Docker)"
    _attr_title = "EV Ledger – Smart Charge (server)"
    _attr_icon = "mdi:docker"
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.RELEASE_NOTES
    _attr_release_url = f"https://github.com/{GITHUB_REPO}/commits/main"

    def __init__(self, coordinator: EvLedgerServerCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = "evledger_server_docker_update"
        # The id stays what dashboards already use, whatever the product is called (an existing id is never changed).
        self.entity_id = "update.ev_ledger_server_ev_ledger_server_docker"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "evledger_server_host")},
            name="EV Ledger – Smart Charge",
            manufacturer="EV Ledger – Smart Charge",
            model="Docker Server",
        )

    def _info(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("update_info") or {}

    @property
    def installed_version(self) -> str | None:
        info = self._info()
        ver = info.get("current_version") or "0.25.0"
        sha = info.get("installed_commit") or ""
        return f"{ver} ({sha})" if sha and sha != "ukendt" else ver

    @property
    def latest_version(self) -> str | None:
        info = self._info()
        ver = info.get("current_version") or "0.25.0"
        sha = info.get("latest_commit") or ""
        if not sha:
            return self.installed_version
        return f"{ver} ({sha})"

    @property
    def release_summary(self) -> str | None:
        commits = self._info().get("commits") or []
        return str(commits[0].get("message") or "")[:240] if commits else None

    async def async_release_notes(self) -> str | None:
        return _format_release_notes(self._info())

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        await self.coordinator.async_apply_server_update()
        await asyncio.sleep(5)
        await self.coordinator.async_request_refresh()


class EvLedgerHaIntegrationUpdateEntity(CoordinatorEntity[EvLedgerServerCoordinator], UpdateEntity):
    """Update entity for the EV Ledger Home Assistant custom integration."""

    _attr_has_entity_name = True
    _attr_name = "HA integration"
    _attr_title = "EV Ledger – Smart Charge (Home Assistant integration)"
    _attr_icon = "mdi:home-assistant"
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.RELEASE_NOTES
    _attr_release_url = f"https://github.com/{GITHUB_REPO}/commits/main"

    def __init__(self, coordinator: EvLedgerServerCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = "evledger_ha_integration_update"
        self.entity_id = "update.ev_ledger_server_ev_ledger_ha_integration"
        self._sha_cache = ""
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "evledger_server_host")},
            name="EV Ledger – Smart Charge",
            manufacturer="EV Ledger – Smart Charge",
            model="Docker Server",
        )

    def _info(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get("update_info") or {}

    @staticmethod
    def _read_local_sha() -> str:
        try:
            if LOCAL_COMMIT_FILE.is_file():
                return LOCAL_COMMIT_FILE.read_text(encoding="utf-8").strip()[:7]
        except Exception:
            pass
        return ""

    def _local_sha(self) -> str:
        # Cached: the file is read in the executor, never in the event loop.
        return self._sha_cache

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._sha_cache = await self.hass.async_add_executor_job(self._read_local_sha)
        self.async_write_ha_state()

    @property
    def installed_version(self) -> str | None:
        info = self._info()
        ver = info.get("current_version") or "0.25.0"
        sha = self._local_sha()
        return f"{ver} ({sha})" if sha else ver

    @property
    def latest_version(self) -> str | None:
        info = self._info()
        ver = info.get("current_version") or "0.25.0"
        sha = info.get("latest_commit") or ""
        if not sha:
            return self.installed_version
        return f"{ver} ({sha})"

    @property
    def release_summary(self) -> str | None:
        commits = self._info().get("commits") or []
        return str(commits[0].get("message") or "")[:240] if commits else None

    async def async_release_notes(self) -> str | None:
        return _format_release_notes(self._info())

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        session = async_get_clientsession(self.hass)
        latest_sha = str(self._info().get("latest_commit") or "")[:7]
        async with session.get(TARBALL_URL, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            resp.raise_for_status()
            tar_bytes = await resp.read()

        def _extract_and_copy() -> None:
            with tempfile.TemporaryDirectory(prefix="evl-ha-upd-") as tmp:
                tmp_path = Path(tmp)
                tgz = tmp_path / "main.tar.gz"
                tgz.write_bytes(tar_bytes)
                with tarfile.open(tgz, "r:gz") as tf:
                    tf.extractall(tmp_path, filter="data")
                dirs = [p for p in tmp_path.iterdir() if p.is_dir()]
                if not dirs:
                    raise RuntimeError("Kunne ikke udpakke GitHub-arkiv")
                src_comp = dirs[0] / "ha_custom_component" / "evledger_server"
                if not src_comp.is_dir():
                    raise RuntimeError("Mangler ha_custom_component/evledger_server i arkivet")
                shutil.copytree(src_comp, INTEGRATION_DIR, dirs_exist_ok=True)
                if latest_sha:
                    LOCAL_COMMIT_FILE.write_text(latest_sha, encoding="utf-8")

        await self.hass.async_add_executor_job(_extract_and_copy)
        self._sha_cache = await self.hass.async_add_executor_job(self._read_local_sha)
        self.async_write_ha_state()
        await self.hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": "EV Ledger – Smart Charge: HA-integration opdateret",
                "message": f"Opdateret til `{latest_sha or 'seneste'}`. Genstart Home Assistant for at aktivere de nye ændringer.",
                "notification_id": "evledger_ha_update_done",
            },
        )
