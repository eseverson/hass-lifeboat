"""Whether the primary is reachable."""

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PRIMARY_SENSOR
from .outage import Status
from .watch import LifeboatConfigEntry, Watcher


async def async_setup_entry(hass: HomeAssistant, entry: LifeboatConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([PrimarySensor(entry.runtime_data)])


class PrimarySensor(BinarySensorEntity):
    """On while heartbeats arrive, or the link is broken and the primary still answers. Off while it is down, and otherwise unknown."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "primary"

    def __init__(self, watcher: Watcher) -> None:
        self._watcher = watcher
        # The dashboard refers to this ID, so it must not depend on the system language.
        self.entity_id = PRIMARY_SENSOR
        self._attr_unique_id = f"{watcher.entry.entry_id}_primary"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, watcher.entry.entry_id)}, name="Lifeboat", entry_type=DeviceEntryType.SERVICE)

    @property
    def is_on(self) -> bool | None:
        if self._watcher.visible_status is Status.UNKNOWN:
            return None
        return self._watcher.visible_status is not Status.DOWN

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self._watcher.since is None or self._watcher.visible_status is Status.UNKNOWN:
            return {}
        return {"since": dt_util.utc_from_timestamp(self._watcher.since)}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._watcher.async_listen(self.async_write_ha_state))
