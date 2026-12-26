"""Lifeboat: keep a standby Home Assistant ready to control critical devices."""

import logging

import probatio as vol
from homeassistant.const import Platform
from homeassistant.core import HassJob, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.importlib import async_import_module
from homeassistant.helpers.typing import ConfigType

from .api import async_register_commands
from .const import CONF_NOTIFY_ACTIONS, CONF_ROLE, DOMAIN, RETRY_ZIGBEE_TAKEOVER, ROLE_PRIMARY
from .coverage import Coverage, coverage_store
from .homekit_entry import async_forget_controller
from .keeper import Keeper, PrimaryConfigEntry, PrimaryData, async_register_actions, keeper_store
from .link import StandbyLink
from .radio import Radio
from .updates import async_withhold_updates
from .versions import Versions, versions_store
from .watch import LifeboatConfigEntry, Watcher, async_get_watcher, standby_store
from .zigbee import ZigbeeFailed, async_release_network

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
STANDBY_PLATFORMS = [Platform.BINARY_SENSOR]
PRIMARY_PLATFORMS = [Platform.SENSOR]
NO_ACTIONS_ISSUE = "no_notify_actions"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the commands and actions once; the commands cannot be unregistered with an entry."""
    async_register_commands(hass)
    async_register_actions(hass)
    _register_retry(hass)
    return True


@callback
def _register_retry(hass: HomeAssistant) -> None:
    """Register what the page's "Try again" button does. Like the page, it is not only for administrators."""

    async def retry_zigbee_takeover(_call: ServiceCall) -> None:
        if (watcher := async_get_watcher(hass)) is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_standby")
        if watcher.radio is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_takeover")
        if not await watcher.radio.async_try_again():
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="takeover_not_due")

    hass.services.async_register(DOMAIN, RETRY_ZIGBEE_TAKEOVER, retry_zigbee_takeover, vol.Schema({}))


async def async_setup_entry(hass: HomeAssistant, entry: LifeboatConfigEntry | PrimaryConfigEntry) -> bool:
    """Start the role this instance was set up as."""
    if entry.data[CONF_ROLE] == ROLE_PRIMARY:
        return await _async_setup_primary(hass, entry)
    watcher = Watcher(hass, entry)
    await watcher.async_start()
    entry.runtime_data = watcher
    await _async_add_radio(hass, entry)
    await _async_add_page(hass, entry)
    _check_notify_actions(hass, entry)
    entry.async_on_unload(async_withhold_updates(hass))
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, STANDBY_PLATFORMS)
    return True


async def _async_add_radio(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Take over the Zigbee radio in an outage, if possible. The alerts have to work without it."""
    try:
        radio = Radio(hass, entry, entry.runtime_data)
        await radio.async_start()
    except Exception:
        _LOGGER.exception("The standby will not take over the Zigbee radio. Outages are announced all the same")
        return
    entry.runtime_data.radio = radio


async def _async_add_page(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Add the page if possible. It is built on parts of Home Assistant that can change with any update, even so that it cannot be imported, and the alerts have to work without it."""
    try:
        dashboard = await async_import_module(hass, f"{__package__}.dashboard")
        dashboard.async_setup_dashboard(hass, entry)
    except Exception:
        _LOGGER.exception("Could not add the page to control the essentials. Outages are announced all the same")


async def _async_setup_primary(hass: HomeAssistant, entry: PrimaryConfigEntry) -> bool:
    link = StandbyLink(hass, entry)
    keeper = Keeper(hass, entry, link)
    primary = entry.runtime_data = PrimaryData(link, keeper, Coverage(hass, entry, link, keeper))
    # Not on EVENT_HOMEASSISTANT_STOP: Home Assistant cancels background tasks, the connection's among them, before firing it.
    entry.async_on_unload(hass.async_add_shutdown_job(HassJob(primary.stop, f"{DOMAIN} goodbye")))
    await primary.coverage.async_start()
    await primary.keeper.async_start()
    await Versions(hass, entry, link).async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PRIMARY_PLATFORMS)
    await link.start()
    return True


@callback
def _check_notify_actions(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Say so when an outage would be announced to nobody."""
    if entry.options.get(CONF_NOTIFY_ACTIONS):
        ir.async_delete_issue(hass, DOMAIN, NO_ACTIONS_ISSUE)
    else:
        ir.async_create_issue(hass, DOMAIN, NO_ACTIONS_ISSUE, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=NO_ACTIONS_ISSUE)


async def _async_options_updated(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    _check_notify_actions(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: LifeboatConfigEntry | PrimaryConfigEntry) -> bool:
    """Stop watching and let go of the Zigbee radio, or say goodbye to the standby."""
    if entry.data[CONF_ROLE] == ROLE_PRIMARY:
        if unloaded := await hass.config_entries.async_unload_platforms(entry, PRIMARY_PLATFORMS):
            await entry.runtime_data.stop()
        return unloaded
    if (unloaded := await hass.config_entries.async_unload_platforms(entry, STANDBY_PLATFORMS)) and (radio := entry.runtime_data.radio) is not None:
        await radio.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: LifeboatConfigEntry | PrimaryConfigEntry) -> None:
    """Forget the primary, or what the standby holds.

    The devices stay paired with the standby: unpairing them could fail halfway, and they can still be controlled there. If the entry is added again, the keeper finds those pairings through lifeboat/find_matter. The WLED and ESPHome entries on the standby stay too, and count as the user's from then on: nothing says any more that Lifeboat created them. Its HomeKit entries stay as well, but Lifeboat still knows them by their source if it is added again. Only the identity with which it would connect to more accessories is deleted. The disabled ZHA entry and the copy of the Zigbee network are deleted: the entry would take the radio from the primary if somebody enabled it, and the copy has the key of the network in it.
    """
    if entry.data[CONF_ROLE] == ROLE_PRIMARY:
        # The role clears its own issues when unloaded.
        await keeper_store(hass).async_remove()
        await coverage_store(hass).async_remove()
        await versions_store(hass).async_remove()
        return
    ir.async_delete_issue(hass, DOMAIN, NO_ACTIONS_ISSUE)
    await _async_release_network(hass, entry)
    await standby_store(hass).async_remove()
    await async_forget_controller(hass)


async def _async_release_network(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Delete what the standby holds of the primary's Zigbee network. Home Assistant removes Lifeboat in any case, so this is the last time that something can be said about it."""
    watcher = Watcher(hass, entry)
    try:
        await watcher.async_load()
        await async_release_network(hass, watcher)
    except ZigbeeFailed as err:
        _LOGGER.warning("Lifeboat is removed and will not try this again, so please delete it yourself. %s", err)
    except Exception:
        _LOGGER.exception("Could not delete the copy of the Zigbee network with its network key, which is in zigbee.db unless ZHA's settings name another file. Lifeboat is removed and will not try this again, so please delete it yourself")
