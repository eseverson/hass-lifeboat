"""Lifeboat: keep a standby Home Assistant ready to control critical devices."""

import logging
from types import ModuleType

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
from .link import StandbyLink
from .primary import PrimaryConfigEntry, PrimaryData, async_register_test_alert
from .watch import LifeboatConfigEntry, Watcher, async_get_watcher, standby_store

# Only what the outage alert needs is imported here, by these modules and by the config flow, without which Home Assistant does not set up the entry. All else is loaded by _async_load where it can fail: an update of Home Assistant can remove what it is built on.

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
STANDBY_PLATFORMS = [Platform.BINARY_SENSOR]
PRIMARY_PLATFORMS = [Platform.SENSOR]
NO_ACTIONS_ISSUE = "no_notify_actions"
SHARING_ISSUE = "sharing_not_started"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the commands and actions once; the commands cannot be unregistered with an entry."""
    await async_register_commands(hass)
    async_register_test_alert(hass)
    try:
        (await _async_load(hass, "keeper")).async_register_actions(hass)
    except Exception:
        _LOGGER.exception("The actions about devices are not available. Outages are announced all the same")
    _register_retry(hass)
    return True


async def _async_load(hass: HomeAssistant, name: str) -> ModuleType:
    """Import a module that the outage alert does not need. Can raise anything."""
    return await async_import_module(hass, f"{__package__}.{name}")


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
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await _async_withhold_updates(hass, entry)
    await _async_add_sensor(hass, entry)
    return True


async def _async_add_radio(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Take over the Zigbee radio in an outage, if possible. The alerts have to work without it."""
    try:
        radio = (await _async_load(hass, "radio")).Radio(hass, entry, entry.runtime_data)
        await radio.async_start()
    except Exception:
        _LOGGER.exception("The standby will not take over the Zigbee radio. Outages are announced all the same")
        return
    entry.runtime_data.radio = radio


async def _async_add_page(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Add the page if possible. It is built on parts of Home Assistant that can change with any update, even so that it cannot be imported, and the alerts have to work without it."""
    try:
        (await _async_load(hass, "dashboard")).async_setup_dashboard(hass, entry)
    except Exception:
        _LOGGER.exception("Could not add the page to control the essentials. Outages are announced all the same")


async def _async_withhold_updates(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Leave firmware updates to the primary, if possible."""
    try:
        entry.async_on_unload((await _async_load(hass, "updates")).async_withhold_updates(hass))
    except Exception:
        _LOGGER.exception("The standby may offer firmware updates, which are up to the main server. Outages are announced all the same")


async def _async_add_sensor(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Show in a sensor whether the primary is reachable, if possible."""
    try:
        await hass.config_entries.async_forward_entry_setups(entry, STANDBY_PLATFORMS)
    except Exception:
        _LOGGER.exception("Could not add the sensor for the main server. Outages are announced all the same")
        return
    entry.runtime_data.has_sensor = True


async def _async_setup_primary(hass: HomeAssistant, entry: PrimaryConfigEntry) -> bool:
    link = StandbyLink(hass, entry)
    primary = entry.runtime_data = PrimaryData(link)
    # Not on EVENT_HOMEASSISTANT_STOP: Home Assistant cancels background tasks, the connection's among them, before firing it.
    entry.async_on_unload(hass.async_add_shutdown_job(HassJob(primary.stop, f"{DOMAIN} goodbye")))
    await _async_start_sharing(hass, entry, primary)
    await _async_compare_versions(hass, entry, link)
    await link.start()
    return True


async def _async_start_sharing(hass: HomeAssistant, entry: PrimaryConfigEntry, primary: PrimaryData) -> None:
    """Share devices with the standby, if possible. Without heartbeats, the standby could not tell an outage, so the link has to work without this."""
    try:
        primary.keeper = (await _async_load(hass, "keeper")).Keeper(hass, entry, primary.link)
        primary.coverage = (await _async_load(hass, "coverage")).Coverage(hass, entry, primary.link, primary.keeper)
        await primary.coverage.async_start()
        await primary.keeper.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, PRIMARY_PLATFORMS)
    except Exception:
        _LOGGER.exception("The devices on the standby are not kept up to date. It announces outages all the same")
        primary.give_up_sharing()
        ir.async_create_issue(hass, DOMAIN, SHARING_ISSUE, is_fixable=False, severity=ir.IssueSeverity.ERROR, translation_key=SHARING_ISSUE)


async def _async_compare_versions(hass: HomeAssistant, entry: PrimaryConfigEntry, link: StandbyLink) -> None:
    """Tell the user when the standby runs older versions, if possible."""
    try:
        await (await _async_load(hass, "versions")).Versions(hass, entry, link).async_start()
    except Exception:
        _LOGGER.exception("Nobody is told when the standby runs older versions. It announces outages all the same")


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
        primary = entry.runtime_data
        if primary.coverage is not None and not await hass.config_entries.async_unload_platforms(entry, PRIMARY_PLATFORMS):
            return False
        await primary.stop()
        ir.async_delete_issue(hass, DOMAIN, SHARING_ISSUE)
        return True
    watcher = entry.runtime_data
    if watcher.has_sensor and not await hass.config_entries.async_unload_platforms(entry, STANDBY_PLATFORMS):
        return False
    if watcher.radio is not None:
        await watcher.radio.async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: LifeboatConfigEntry | PrimaryConfigEntry) -> None:
    """Forget the primary, or what the standby holds.

    The devices stay paired with the standby: unpairing them could fail halfway, and they can still be controlled there. If the entry is added again, the keeper finds those pairings through lifeboat/find_matter. The WLED and ESPHome entries on the standby stay too, and count as the user's from then on: nothing says any more that Lifeboat created them. Its HomeKit entries stay as well, but Lifeboat still knows them by their source if it is added again. Only the identity with which it would connect to more accessories is deleted. The disabled ZHA entry and the copy of the Zigbee network are deleted: the entry would take the radio from the primary if somebody enabled it, and the copy has the key of the network in it.
    """
    if entry.data[CONF_ROLE] == ROLE_PRIMARY:
        # The role clears its own issues when unloaded.
        await (await _async_load(hass, "keeper")).keeper_store(hass).async_remove()
        await (await _async_load(hass, "coverage")).coverage_store(hass).async_remove()
        await (await _async_load(hass, "versions")).versions_store(hass).async_remove()
        return
    ir.async_delete_issue(hass, DOMAIN, NO_ACTIONS_ISSUE)
    await _async_release_network(hass, entry)
    await standby_store(hass).async_remove()
    await (await _async_load(hass, "homekit_entry")).async_forget_controller(hass)


async def _async_release_network(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Delete what the standby holds of the primary's Zigbee network. Home Assistant removes Lifeboat in any case, so this is the last time that something can be said about it."""
    watcher = Watcher(hass, entry)
    try:
        zigbee = await _async_load(hass, "zigbee")
        await watcher.async_load()
        try:
            await zigbee.async_release_network(hass, watcher)
        except zigbee.ZigbeeFailed as err:
            _LOGGER.warning("Lifeboat is removed and will not try this again, so please delete it yourself. %s", err)
    except Exception:
        _LOGGER.exception("Could not delete the copy of the Zigbee network with its network key, which is in zigbee.db unless ZHA's settings name another file. Lifeboat is removed and will not try this again, so please delete it yourself")
