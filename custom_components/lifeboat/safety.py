"""Tell the user about water, smoke, gas, carbon monoxide and heat that the primary is not there to report."""

from typing import TYPE_CHECKING, Final

from homeassistant.const import ATTR_DEVICE_CLASS, EVENT_STATE_CHANGED, STATE_OFF, STATE_ON, Platform
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback, split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

from .const import SAFETY_CLASSES
from .naming import async_name
from .outage import Status
from .outbox import Outbox, compose

if TYPE_CHECKING:
    from .watch import LifeboatConfigEntry, Watcher

# So that a phone wakes up for it, and shows it in spite of a focus mode. There is no time to live of 0, which is often used along with this: it drops the message if the phone is offline.
_URGENT: Final = {"priority": "high", "channel": "Lifeboat safety", "importance": "high", "push": {"interruption-level": "time-sensitive"}}


def _is_on(state: State | None) -> bool | None:
    """What a sensor says, or None if it says nothing."""
    return {STATE_ON: True, STATE_OFF: False}.get(state.state) if state else None


def _hazard(hass: HomeAssistant, entity_id: str) -> str | None:
    """What a sensor warns of, in words, or None if it is not a safety sensor."""
    if split_entity_id(entity_id)[0] != Platform.BINARY_SENSOR:
        return None
    state, entry = hass.states.get(entity_id), er.async_get(hass).async_get(entity_id)
    device_class = (state and state.attributes.get(ATTR_DEVICE_CLASS)) or (entry and (entry.device_class or entry.original_device_class))
    if device_class not in SAFETY_CLASSES:
        return None
    return "water" if device_class == "moisture" else device_class.replace("_", " ")


class SafetyWatch:
    """Follow the safety sensors on the page all the time, and announce in an outage which of them have turned on since the primary was last heard from."""

    def __init__(self, hass: HomeAssistant, entry: LifeboatConfigEntry, watcher: Watcher, outbox: Outbox) -> None:
        self.hass = hass
        self.entry = entry
        self._watcher = watcher
        self._outbox = outbox
        # What each sensor said last. It stays through a time in which the sensor is unavailable.
        self._on: dict[str, bool] = {}
        # Those that have turned on since the primary was last heard from, in that order, until they are announced.
        self._tripped: list[str] = []

    @callback
    def start(self) -> None:
        """Go on after a restart."""
        # What is known of the sensors before any of them has said something.
        self._on = dict.fromkeys(self._watcher.announced, True)
        self.entry.async_on_unload(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._changed, event_filter=self._concerns))
        for entity_id in self._watcher.shown:
            self._note(entity_id)
        if self._watcher.status is Status.DOWN:
            self._announce()

    @callback
    def heard(self) -> None:
        """Forget what was noted: the primary was there to report it."""
        self._tripped.clear()
        if self._watcher.announced:
            self._watcher.set_announced([])

    @callback
    def went_down(self) -> None:
        """Announce what was noted while it was not known yet that the primary is down."""
        self._announce()

    @callback
    def _concerns(self, data: EventStateChangedData) -> bool:
        return data["entity_id"] in self._watcher.shown

    @callback
    def _changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        # It may have changed unnoticed while it was not shown.
        if (before := _is_on(event.data["old_state"])) is not None:
            self._on[entity_id] = before
        self._note(entity_id)
        if self._watcher.status is Status.DOWN:
            self._announce()

    @callback
    def _note(self, entity_id: str) -> None:
        """Compare what a sensor says with what it said last. If that is not known, on is news: an alert too many is better than one too few."""
        if (on := _is_on(self.hass.states.get(entity_id))) is None or on is self._on.get(entity_id) or _hazard(self.hass, entity_id) is None:
            return
        self._on[entity_id] = on
        if on and entity_id not in self._tripped:
            self._tripped.append(entity_id)

    @callback
    def _announce(self) -> None:
        """Say which sensors have turned on, and which of those that this was said of are off again."""
        announced = self._watcher.announced
        news = [entity_id for entity_id in self._tripped if entity_id not in announced]
        self._tripped.clear()
        for entity_id in news:
            self._send(entity_id, on=True)
        over = [entity_id for entity_id in (*announced, *news) if not self._on[entity_id]]
        for entity_id in over:
            self._send(entity_id, on=False)
        if news or over:
            self._watcher.set_announced([entity_id for entity_id in (*announced, *news) if entity_id not in over])

    @callback
    def _send(self, entity_id: str, *, on: bool) -> None:
        # Deleted since, or no longer a safety sensor.
        if (hazard := _hazard(self.hass, entity_id)) is None:
            return
        state, entry = self.hass.states.get(entity_id), er.async_get(self.hass).async_get(entity_id)
        name = state.name if state else async_name(self.hass, entity_id)
        area_id = er.async_get_effective_area_id(self.hass, entry) if entry else None
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        primary = self._watcher.primary.name if self._watcher.primary else "the main server"
        title = f"{hazard.capitalize()} detected: {name}" if on else f"No more {hazard}: {name}"
        text = f"Noticed by the standby while {primary} is down."
        if area:
            text = f"{area.name}. {text}"
        # If the last alarm has not even got through yet, this one takes its place, so that a sensor that keeps changing does not pile up messages.
        self._outbox.send(entity_id, compose(title, text, **_URGENT), replace=on)
