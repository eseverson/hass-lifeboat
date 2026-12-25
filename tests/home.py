"""A primary's registries, filled by hand."""

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.plan import Target, find_targets


class Home:
    """Devices and entities by integration, some with the label."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.devices = dr.async_get(hass)
        self.entities = er.async_get(hass)
        self.label = lr.async_get(hass).async_create("critical").label_id
        self._entries: dict[str, MockConfigEntry] = {}

    def entry(self, domain: str, **fields: Any) -> MockConfigEntry:
        """The config entry of an integration, created the first time with these fields."""
        if domain not in self._entries:
            self._entries[domain] = MockConfigEntry(domain=domain, **fields)
            self._entries[domain].add_to_hass(self.hass)
        return self._entries[domain]

    def device(self, domain: str, name: str, *, labeled: bool = False, identifier: str | None = None, **changes: Any) -> str:
        device = self.devices.async_get_or_create(config_entry_id=self.entry(domain).entry_id, identifiers={(domain, identifier or name)})
        return self._change_device(device.id, labeled, changes)

    def child(self, domain: str, parent: str, name: str, *, labeled: bool = False, identifier: str | None = None) -> str:
        device = self.devices.async_get_or_create_child(config_entry_id=self.entry(domain).entry_id, identifiers={(domain, identifier or name)}, parent_device_id=parent)
        if labeled:
            self.devices.async_update_child_device(device.id, labels={self.label})
        return device.id

    def _change_device(self, device_id: str, labeled: bool, changes: dict[str, Any]) -> str:
        if labeled:
            changes["labels"] = {self.label}
        if changes:
            self.devices.async_update_device(device_id, **changes)
        return device_id

    def entity(self, entity_id: str, platform: str, device_id: str | None = None, *, labeled: bool = False, **kwargs: Any) -> str:
        domain, object_id = entity_id.split(".")
        entry = self.entities.async_get_or_create(domain, platform, object_id, suggested_object_id=object_id, device_id=device_id, config_entry=self.entry(platform), **kwargs)
        assert entry.entity_id == entity_id
        if labeled:
            self.entities.async_update_entity(entity_id, labels={self.label})
        return entity_id

    def targets(self) -> list[Target]:
        return find_targets(self.hass, self.label)
