"""PC Link: screen-time limits, presence, telemetry and control for Windows PCs.

Talks to the PC Link service on each PC over its local API (REST + WebSocket).
Entities are created from the catalog the PC
publishes, so new users, rules, apps or sensors appear without an update here.
"""
from __future__ import annotations

from typing import Optional

import logging

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .api import PclinkClient
from .const import (
    CONF_FINGERPRINT,
    CONF_ROLLUP,
    CONF_TLS,
    CONF_TOKEN,
    DEFAULT_PORT,
    DOMAIN,
    ISSUE_MOVED,
    ISSUE_WRONG_PC,
    PLATFORMS,
    ROLLUP_DEVICE_ID,
    is_rollup_entry,
    issue_id,
)
from .coordinator import PclinkCoordinator
from .rollup import (MIN_PCS, adopt_rollup_registrations, configured_pcs, get_hub, remove_rollup_entities,
                     rollup_entry)
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# what the roll-up's own entry sets up: its sensors and binary sensors, nothing of a PC
ROLLUP_PLATFORMS = ["sensor", "binary_sensor"]
# the flow source of an entry the integration makes itself (no constant for it in Home Assistant 2024.3)
SOURCE_SYSTEM = getattr(config_entries, "SOURCE_SYSTEM", "system")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the ``pclink.*`` actions once, for as long as the integration is installed.

    They must exist even while no PC is reachable (a PC that is switched off at
    Home Assistant start leaves its entry in "retrying setup"): an automation
    then gets "the PC is not available" instead of "action not found"."""
    hass.data.setdefault(DOMAIN, {})
    async_setup_services(hass)
    return True


def client_for(hass: HomeAssistant, data: dict) -> PclinkClient:
    """The API client for an entry's data (address, token and - for HTTPS - the certificate's fingerprint)."""
    return PclinkClient(async_get_clientsession(hass), data[CONF_HOST], data.get(CONF_PORT, DEFAULT_PORT),
                        data.get(CONF_TOKEN), bool(data.get(CONF_TLS)), data.get(CONF_FINGERPRINT) or None)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if is_rollup_entry(entry):
        return await _async_setup_rollup(hass, entry)
    coordinator = PclinkCoordinator(hass, entry, client_for(hass, dict(entry.data)))
    await coordinator.async_setup()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    get_hub(hass).attach(coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _sync_rollup_entry(hass)
    return True


async def _async_setup_rollup(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """The "all PCs" roll-up (rollup.py): an entry of its own, so that it is listed once, after
    the PCs, and every PC's entry has that PC's device only."""
    if configured_pcs(hass) < MIN_PCS:   # a PC was removed while Home Assistant was not running
        hass.async_create_task(hass.config_entries.async_remove(entry.entry_id))
        return True
    try:
        adopt_rollup_registrations(hass, entry)
    except Exception:  # noqa: BLE001 - the roll-up works without what an older version left behind
        _LOGGER.exception("Could not move the roll-up of all PCs of an older version to its own entry")
    get_hub(hass).owner_entry_id = entry.entry_id
    await hass.config_entries.async_forward_entry_setups(entry, ROLLUP_PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hub = get_hub(hass)
    if is_rollup_entry(entry):
        hub.release(entry.entry_id)
        return await hass.config_entries.async_unload_platforms(entry, ROLLUP_PLATFORMS)
    # The PC's connection goes first: a catalog or state arriving while the platforms are torn
    # down would otherwise hand new entities to platforms that are gone.
    coordinator: PclinkCoordinator = hass.data[DOMAIN][entry.entry_id]
    await coordinator.async_shutdown()
    hub.detach(entry.entry_id)
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if entry.disabled_by:
            _sync_rollup_entry(hass)  # a PC switched off for good may leave only one
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A PC was deleted: with fewer than two PCs left there is no roll-up.  What was stored
    for the PC goes too.  (The roll-up's own entry takes its device and entities with it.)"""
    if is_rollup_entry(entry):
        return
    for kind in (ISSUE_WRONG_PC, ISSUE_MOVED):
        ir.async_delete_issue(hass, DOMAIN, issue_id(kind, entry.entry_id))
    try:
        await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}").async_remove()
    except Exception as exc:  # noqa: BLE001 - a leftover file is no reason to fail the removal
        _LOGGER.debug("could not remove the stored state of %s: %s", entry.title, exc)
    _sync_rollup_entry(hass, leaving=entry.entry_id)


@callback
def _sync_rollup_entry(hass: HomeAssistant, leaving: Optional[str] = None) -> None:
    """Two or more PCs: the roll-up has its entry (made here when it is missing; one the user
    disabled stays disabled).  Fewer: it has none, and nothing of it is left in the registries.
    Whatever goes wrong here, a PC's own setup or removal goes on."""
    try:
        _sync_rollup_entry_now(hass, leaving)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not bring the roll-up of all PCs up to date")


@callback
def _sync_rollup_entry_now(hass: HomeAssistant, leaving: Optional[str]) -> None:
    existing = rollup_entry(hass)
    if configured_pcs(hass, leaving) >= MIN_PCS:
        if existing is None:
            hass.async_create_task(hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_SYSTEM}, data={CONF_ROLLUP: True}))
        return
    get_hub(hass).release(existing.entry_id if existing is not None else "")
    if existing is not None:
        hass.async_create_task(hass.config_entries.async_remove(existing.entry_id))
    elif remove_rollup_entities(hass):   # left by an older version under a PC's entry
        _LOGGER.info("Removed the roll-up of all PCs: fewer than %d PCs are configured", MIN_PCS)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device: DeviceEntry) -> bool:
    """Allow deleting a stale device (e.g. left behind after the PC's ``device.id`` changed).

    The device the entry currently represents cannot be deleted; remove the entry instead
    (the roll-up's entry goes by itself when fewer than two PCs are left)."""
    if is_rollup_entry(entry):
        return (DOMAIN, ROLLUP_DEVICE_ID) not in device.identifiers
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    current = {(DOMAIN, coordinator.pc_id)} if coordinator is not None else {(DOMAIN, str(entry.unique_id))}
    return not (device.identifiers & current)
