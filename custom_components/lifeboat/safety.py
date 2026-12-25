"""Tell the user about water, smoke, gas, carbon monoxide and heat that the primary is not there to report."""

import logging
from datetime import datetime
from time import monotonic
from typing import TYPE_CHECKING, Final

from homeassistant.const import ATTR_DEVICE_CLASS, EVENT_STATE_CHANGED, STATE_OFF, STATE_ON, Platform
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback, split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later

from .const import SAFETY_CLASSES, SAFETY_CLEAR_AFTER
from .naming import async_name
from .outage import Status
from .outbox import Outbox, compose
from .plan import Kind, effective_class

if TYPE_CHECKING:
    from .watch import LifeboatConfigEntry, Watcher

_LOGGER = logging.getLogger(__name__)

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
    device_class = (state and state.attributes.get(ATTR_DEVICE_CLASS)) or (entry and effective_class(entry))
    if device_class not in SAFETY_CLASSES:
        return None
    return "water" if device_class == "moisture" else device_class.replace("_", " ")


class SafetyWatch:
    """Follow the safety sensors on the page all the time, and announce in an outage which of them have turned on since the primary was last heard from.

    The alarms are in the watcher, which stores them: noted while it is not known yet that the primary is down, and then announced.

    Zigbee sensors reach the standby only while it has the radio, and then nobody else hears them. What they were before that is known from the copy of the network, except for those whose last word here was off.
    """

    def __init__(self, hass: HomeAssistant, entry: LifeboatConfigEntry, watcher: Watcher, outbox: Outbox) -> None:
        self.hass = hass
        self.entry = entry
        self._watcher = watcher
        self._outbox = outbox
        # What each sensor said last here. It stays through a time in which the sensor is unavailable.
        self._on: dict[str, bool] = {}
        # Since when each sensor has been off, on the monotonic clock. Only looked at while it has an alarm, which it gets by turning on.
        self._off_since: dict[str, float] = {}
        # The sensors that had an alarm when this started and have not said on since.
        self._not_on_yet: set[str] = set()
        self._cancel_timer: CALLBACK_TYPE | None = None

    @callback
    def start(self) -> None:
        """Go on after a restart."""
        # What is known of the sensors before any of them has said something.
        self._on = dict.fromkeys((*self._watcher.noted, *self._watcher.announced), True)
        self._not_on_yet = {*self._on}
        self.entry.async_on_unload(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._changed, event_filter=self._concerns))
        self.entry.async_on_unload(self._stop_waiting)
        for entity_id in self._watcher.shown:
            self._note(entity_id)
        self._announce()

    @callback
    def heard(self) -> None:
        """Forget the alarms: the primary was there to report them. Only a Zigbee sensor that still speaks here is not heard by the primary. Once it does not, what it said here is out of date."""
        speaking = {entity_id for entity_id in self._watcher.shown if self._zigbee_id(entity_id) is not None and _is_on(self.hass.states.get(entity_id)) is not None}
        self._on = {entity_id: on for entity_id, on in self._on.items() if self._zigbee_id(entity_id) is None or entity_id in speaking}
        going_on = [entity_id for entity_id in self._watcher.announced if entity_id in speaking]
        if self._watcher.noted or self._watcher.announced != going_on:
            self._watcher.set_alarms([], going_on)

    @callback
    def went_down(self) -> None:
        """Announce what was noted while it was not known yet that the primary is down."""
        self._announce()

    @callback
    def shown_changed(self) -> None:
        """Forget all about the sensors that have left the page. Those that are new there are taken as they are: the primary has just shared them, so it is there."""
        shown, noted, announced = self._watcher.shown, self._watcher.noted, self._watcher.announced
        found = {entity_id: self._on.get(entity_id, _is_on(self.hass.states.get(entity_id))) for entity_id in shown}
        self._on = {entity_id: on for entity_id, on in found.items() if on is not None}
        if not {*noted, *announced} <= {*shown}:
            self._watcher.set_alarms([entity_id for entity_id in noted if entity_id in shown], [entity_id for entity_id in announced if entity_id in shown])

    @callback
    def _zigbee_id(self, entity_id: str) -> str | None:
        """The unique ID of a Zigbee sensor, or None if it is something else. Looked up each time, because the copy arrives before its sensors are registered."""
        entry = er.async_get(self.hass).async_get(entity_id)
        return entry.unique_id if entry is not None and (entry.domain, entry.platform) == (Platform.BINARY_SENSOR, Kind.ZHA) else None

    @callback
    def _is_surely_off(self, entity_id: str) -> bool:
        """Whether a sensor whose last word was off can be taken at that. A Zigbee sensor cannot if the radio is gone since, nor after a power cut, when ZHA's database may still have the off from before the alarm."""
        return self._zigbee_id(entity_id) is None or (entity_id not in self._not_on_yet and _is_on(self.hass.states.get(entity_id)) is False)

    @callback
    def _concerns(self, data: EventStateChangedData) -> bool:
        return data["entity_id"] in self._watcher.shown

    @callback
    def _changed(self, event: Event[EventStateChangedData]) -> None:
        self._note(event.data["entity_id"])
        self._announce()

    @callback
    def _note(self, entity_id: str) -> None:
        """Compare what a sensor says with what it said last. If that is not known, on is news: an alert too many is better than one too few."""
        if on := _is_on(self.hass.states.get(entity_id)):
            self._not_on_yet.discard(entity_id)
        if on is None or on is (before := self._on.get(entity_id)):
            return
        self._on[entity_id] = on
        now = monotonic()
        is_hazard = _hazard(self.hass, entity_id) is not None
        is_reported = False
        if is_hazard and (unique_id := self._zigbee_id(entity_id)) is not None:
            is_reported = before is None and self._watcher.is_on_in_copy(unique_id)
            self._watcher.set_off_here(unique_id, off=not on)
        if not on:
            self._off_since[entity_id] = now
            return
        # The primary was there to report it.
        if is_reported:
            return
        off_for = now - self._off_since.pop(entity_id, now)
        noted, announced = self._watcher.noted, self._watcher.announced
        same_alarm = entity_id in (*noted, *announced) and off_for < SAFETY_CLEAR_AFTER
        if same_alarm or not is_hazard:
            return
        # Also one that was announced, if it ended while nothing could be said about it.
        self._watcher.set_alarms([*(other for other in noted if other != entity_id), entity_id], [other for other in announced if other != entity_id])

    @callback
    def _announce(self, _now: datetime | None = None) -> None:
        """Say which sensors have turned on, and which of those that this was said of have been off for long enough. If the primary is not down, only of the Zigbee sensors: whatever they say here, nobody else hears."""
        self._stop_waiting()
        now = monotonic()
        is_down = self._watcher.status is Status.DOWN
        noted, announced = self._watcher.noted, self._watcher.announced
        alarms = [entity_id for entity_id in (*announced, *noted) if is_down or self._zigbee_id(entity_id) is not None]
        new = [entity_id for entity_id in alarms if entity_id in noted]
        over = [entity_id for entity_id in alarms if now - self._off_since.get(entity_id, now) >= SAFETY_CLEAR_AFTER]
        # A missing all-clear is better than a false one. The alarm ends all the same, so that the next on is announced.
        cleared = [entity_id for entity_id in over if self._is_surely_off(entity_id)]
        for entity_id, on in (*((entity_id, True) for entity_id in new), *((entity_id, False) for entity_id in cleared)):
            try:
                self._send(entity_id, on=on)
            # One sensor must not cost the others their alert.
            except Exception:
                _LOGGER.exception("Could not announce %s", entity_id)
        if new or over:
            self._watcher.set_alarms([entity_id for entity_id in noted if entity_id not in new], [entity_id for entity_id in (*announced, *new) if entity_id not in over])
        if off_since := [self._off_since[entity_id] for entity_id in alarms if entity_id not in over and entity_id in self._off_since]:
            self._cancel_timer = async_call_later(self.hass, min(off_since) + SAFETY_CLEAR_AFTER - now, self._announce)

    @callback
    def _stop_waiting(self) -> None:
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None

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
        reason = f"{primary} is down" if self._watcher.status is Status.DOWN else "it has the Zigbee radio"
        text = f"Noticed by the standby while {reason}."
        if area:
            text = f"{area.name}. {text}"
        # An alarm that has not even got through yet is not sent again, so that a sensor that keeps changing neither piles up messages nor holds up the one that counts.
        self._outbox.send(entity_id, compose(title, text), urgent=_URGENT, unless_pending=on)
