"""Lifeboat: keep a standby Home Assistant ready to control critical devices."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .api import async_register_commands
from .const import DOMAIN
from .watch import LifeboatConfigEntry, Watcher, standby_store

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.BINARY_SENSOR]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the commands once; they cannot be unregistered with an entry."""
    async_register_commands(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LifeboatConfigEntry) -> bool:
    """Start watching the primary."""
    watcher = Watcher(hass, entry)
    await watcher.async_start()
    entry.runtime_data = watcher
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LifeboatConfigEntry) -> bool:
    """Stop watching."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Forget the primary."""
    await standby_store(hass).async_remove()
