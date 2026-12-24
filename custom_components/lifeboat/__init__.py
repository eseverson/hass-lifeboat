"""Lifeboat: keep a standby Home Assistant ready to control critical devices."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .api import async_register_commands
from .const import CONF_NOTIFY_ACTIONS, DOMAIN
from .watch import LifeboatConfigEntry, Watcher, standby_store

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.BINARY_SENSOR]
NO_ACTIONS_ISSUE = "no_notify_actions"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the commands once; they cannot be unregistered with an entry."""
    async_register_commands(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LifeboatConfigEntry) -> bool:
    """Start watching the primary."""
    watcher = Watcher(hass, entry)
    await watcher.async_start()
    entry.runtime_data = watcher
    _check_notify_actions(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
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


async def async_unload_entry(hass: HomeAssistant, entry: LifeboatConfigEntry) -> bool:
    """Stop watching."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Forget the primary."""
    ir.async_delete_issue(hass, DOMAIN, NO_ACTIONS_ISSUE)
    await standby_store(hass).async_remove()
