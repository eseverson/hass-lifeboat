"""How many of the labeled devices would work from the standby."""

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import COVERAGE_SENSOR, DOMAIN
from .coverage import Coverage
from .primary import PrimaryConfigEntry


async def async_setup_entry(hass: HomeAssistant, entry: PrimaryConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([CoverageSensor(entry.runtime_data.coverage)])


class CoverageSensor(SensorEntity):
    """The number of covered devices, and why the others are not."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "coverage"
    # The list can be long, and changes with every test.
    _unrecorded_attributes = frozenset({"devices"})

    def __init__(self, coverage: Coverage) -> None:
        self._coverage = coverage
        # Automations refer to this ID, so it must not depend on the system language.
        self.entity_id = COVERAGE_SENSOR
        self._attr_unique_id = f"{coverage.entry.entry_id}_coverage"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coverage.entry.entry_id)}, name="Lifeboat", entry_type=DeviceEntryType.SERVICE)

    @property
    def native_value(self) -> int | None:
        if self._coverage.devices is None:
            return None
        return sum(device["covered"] for device in self._coverage.devices)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self._coverage.devices is None:
            return {}
        attributes = {"total": len(self._coverage.devices), "devices": self._coverage.devices}
        if (info := self._coverage.link.info) is not None:
            attributes |= {"standby_home_assistant": info.ha_version, "standby_lifeboat": info.lifeboat_version}
        return attributes

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._coverage.async_listen(self.async_write_ha_state))
        self.async_on_remove(self._coverage.link.on_connected(self.async_write_ha_state))
