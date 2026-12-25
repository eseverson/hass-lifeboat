"""Keep the standby from offering firmware updates: that is up to the primary, which offers the same ones."""

from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_added_domain

from .const import DOMAIN
from .plan import Kind

# In the options of an entity: that this was done, so that one the user enables stays.
_WITHHELD = "update_withheld"


@callback
def async_withhold_updates(hass: HomeAssistant) -> CALLBACK_TYPE:
    """Disable the update entities of the kinds of devices that are shared, now and whenever one is added. Returns what ends that."""

    # Not when an entity is registered: the one being added would not notice, and stay.
    @callback
    def added(event: Event[EventStateChangedData]) -> None:
        _withhold(hass, event.data["entity_id"])

    for entity_id in hass.states.async_entity_ids(Platform.UPDATE):
        _withhold(hass, entity_id)
    return async_track_state_added_domain(hass, Platform.UPDATE, added)


@callback
def _withhold(hass: HomeAssistant, entity_id: str) -> None:
    entities = er.async_get(hass)
    entry = entities.async_get(entity_id)
    if entry is None or entry.platform not in set(Kind) or _WITHHELD in entry.options.get(DOMAIN, {}):
        return
    entities.async_update_entity_options(entity_id, DOMAIN, {_WITHHELD: True})
    entities.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION)
