"""The keeper's part for Zigbee: have the standby keep a copy of the network for as long as a Zigbee device has the label."""

import logging
from abc import ABC, abstractmethod
from collections.abc import Collection, Coroutine
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

import probatio as vol
from homeassistant.const import EVENT_STATE_CHANGED, STATE_ON
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import ENTRY_TIMEOUT, REASON_UPDATE, RETRY_AFTER, ZIGBEE_COPY_DELAY, ZIGBEE_COPY_INTERVAL, ZIGBEE_COPY_MAX, ZIGBEE_LOOK_INTERVAL
from .entry_sharing import REASON_NOT_CONNECTED
from .link import StandbyError, StandbyLink, StandbyUnavailable, describe_error
from .matter_sharing import REASON_UNEXPECTED, Refused
from .plan import Adopted, Kind, Target, safety_class
from .zigbee import ZigbeeFailed, async_fingerprint, async_make_copy, async_why_not_shared

if TYPE_CHECKING:
    from .keeper import PrimaryConfigEntry

_LOGGER = logging.getLogger(__name__)

NOT_RELEASED_ISSUE: Final = "zigbee_not_released"

REASON_TOO_LARGE: Final = "The Zigbee network is too large to be copied to the standby"


@dataclass(frozen=True)
class NetworkRecord:
    """That the standby has a copy of the Zigbee network, or may have one."""

    # Of the ZHA entry whose network it is.
    entry_id: str
    # Set before the standby is told to delete the copy, which is finished whatever happens to the label.
    releasing: bool = False


_NETWORK: Final = vol.Schema({vol.Required("entry_id"): str, vol.Optional("releasing"): bool}, extra=vol.REMOVE_EXTRA)


def load_network(stored: Any) -> NetworkRecord | None:
    """The stored record. One that cannot be read still means that the standby may have the key of the network."""
    if stored is None:
        return None
    try:
        return NetworkRecord(**_NETWORK(stored))
    except vol.Invalid as err:
        _LOGGER.warning("The record of the Zigbee network cannot be read, so the standby is told to delete its copy unless a Zigbee device has the label: %s", err)
        return NetworkRecord("")


def _is_on(state: State | None) -> bool:
    return state is not None and state.state == STATE_ON


class ZigbeeSharing(ABC):
    """Everything the keeper does with the Zigbee network, which the devices share. The keeper has the state and the methods declared first, and is the only subclass."""

    hass: HomeAssistant
    entry: PrimaryConfigEntry
    link: StandbyLink
    adopted: dict[str, Adopted]
    problems: dict[str, str]
    zigbee_copied: float | None
    _unreadable: dict[str, Any]
    _stopped: bool
    _network: NetworkRecord | None
    _network_wanted: bool
    _network_problem: str | None
    _copy_due: bool
    _cancel_copy: CALLBACK_TYPE | None
    _fingerprint: str | None
    _safety_sensors: dict[str, str]
    _alarms_sent: list[str]

    @abstractmethod
    def _follow_up(self) -> None: ...

    @abstractmethod
    def _run_in_background(self, job: Coroutine[Any, Any, None]) -> None: ...

    @abstractmethod
    async def _copy_again(self) -> None: ...

    @abstractmethod
    def _drop_records(self, kind: Kind, device_ids: Collection[str]) -> None: ...

    @abstractmethod
    def _record_by_entities(self, targets: list[Target], kind: Kind) -> None: ...

    @abstractmethod
    async def _async_save(self) -> None: ...

    @abstractmethod
    def _raise_issue(self, issue_id: str, translation_key: str, placeholders: dict[str, str]) -> None: ...

    @abstractmethod
    def _clear_issue(self, issue_id: str) -> None: ...

    # When to make a copy.

    @callback
    def _follow_network(self) -> None:
        """Make a copy every hour, and soon after something has changed that the standby has to know in an outage."""
        for remove in (
            async_track_time_interval(self.hass, self._async_copy_now, timedelta(seconds=ZIGBEE_COPY_INTERVAL)),
            async_track_time_interval(self.hass, self._async_compare_network, timedelta(seconds=ZIGBEE_LOOK_INTERVAL)),
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._async_device_changed),
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._async_sensor_changed, event_filter=self._is_safety_sensor),
        ):
            self.entry.async_on_unload(remove)

    @callback
    def _copy_later(self, delay: float = ZIGBEE_COPY_DELAY) -> None:
        """Make a copy once nothing has changed for a while. If that never happens, there is still the hourly one."""
        if self._stopped:
            return
        if self._cancel_copy is not None:
            self._cancel_copy()
        self._cancel_copy = async_call_later(self.hass, delay, self._async_settled_down)

    @callback
    def _async_settled_down(self, now: Any) -> None:
        self._cancel_copy = None
        self._async_copy_now(now)

    @callback
    def _async_copy_now(self, _now: Any) -> None:
        # One that waits for a change goes out all the same: ZHA may not have written the change yet.
        if self._network_wanted and not self._stopped:
            self._copy_due = True
            self._run_in_background(self._copy_again())

    @callback
    def _async_compare_network(self, _now: Any) -> None:
        """Notice changed settings of the network, which nothing announces, and that ZHA has stopped or is running again."""
        if (fingerprint := async_fingerprint(self.hass)) != self._fingerprint:
            self._fingerprint = fingerprint
            self._copy_later()

    @callback
    def _async_device_changed(self, event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        """Notice a device that has joined the network or left it."""
        match event.data["action"]:
            case "create":
                device = dr.async_get(self.hass).async_get(event.data["device_id"])
                entry_id = device.config_entry_id if device else None
            case "remove":
                entry_id = event.data["device"]["config_entry_id"]
            case _:
                return
        if self._network is not None and entry_id == self._network.entry_id:
            self._copy_later()

    @callback
    def _is_safety_sensor(self, data: EventStateChangedData) -> bool:
        return data["entity_id"] in self._safety_sensors

    @callback
    def _async_sensor_changed(self, event: Event[EventStateChangedData]) -> None:
        if _is_on(event.data["old_state"]) is not _is_on(event.data["new_state"]):
            self._copy_later()

    @callback
    def _alarms(self) -> list[str]:
        """The unique IDs of the safety sensors that are on. In an outage, they are no news to the user."""
        return sorted(unique_id for entity_id, unique_id in self._safety_sensors.items() if _is_on(self.hass.states.get(entity_id)))

    # Sharing and releasing.

    async def _share_zigbee(self, targets: list[Target], release: list[str]) -> bool:
        """Have the standby keep the network for the Zigbee devices, and delete it once there is none left. Returns whether it has a new copy."""
        before = self._network_problem
        self._drop_records(Kind.ZHA, release)
        targets = [target for target in targets if target.kind is Kind.ZHA]
        if targets:
            entities = er.async_get(self.hass)
            entries = [entry for target in targets for entity_id in target.entity_ids if (entry := entities.async_get(entity_id))]
            self._safety_sensors = {entry.entity_id: entry.unique_id for entry in entries if safety_class(entry)}
        # A record that cannot be read may be of a Zigbee device too.
        held = any(held.kind is Kind.ZHA for held in self.adopted.values()) or any(isinstance(record, dict) and record.get("kind") == Kind.ZHA for record in self._unreadable.values())
        self._network_wanted = bool(targets) or held
        copied = False
        if self._network_wanted:
            self._clear_issue(NOT_RELEASED_ISSUE)
            if self._copy_due:
                copied = await self._copy_network()
            elif self._cancel_copy is None and self._alarms() != self._alarms_sent:
                # A sensor that was on already has got the label.
                self._copy_later()
        else:
            await self._release_network()
        self._show_problem(targets, before)
        if self.zigbee_copied is not None:
            self._record_by_entities(targets, Kind.ZHA)
        await self._async_save()
        return copied

    @callback
    def _show_problem(self, targets: list[Target], before: str | None) -> None:
        """Say with each of the devices why the standby has no copy of the network they are in, or no longer. Before is what that was until now."""
        for target in targets:
            if self._network_problem is not None:
                self.problems[target.device_id] = self._network_problem
            elif self.problems.get(target.device_id) == before:
                self.problems.pop(target.device_id, None)

    async def _copy_network(self) -> bool:
        """Give the standby a copy of the network as it is now, or remember what kept that from happening."""
        if not self.link.connected:
            # Connecting starts another run, for which the copy stays due.
            self._network_problem = REASON_NOT_CONNECTED
            return False
        # Before the copy is made, because of what changes while it is on its way. After a failure, not every run sends one: each can take the standby minutes.
        self._copy_due = False
        try:
            await self._send_copy()
        except Refused as err:
            # Trying again is of no use before the hour is over, or before something changes.
            self._network_problem = str(err)
            return False
        except (ZigbeeFailed, StandbyUnavailable, StandbyError) as err:
            if (reason := describe_error(err)) != self._network_problem:
                _LOGGER.warning("The standby did not get a copy of the Zigbee network: %s", reason)
            self._network_problem = reason
        except Exception as err:
            # Without its text and its traceback, which could quote what was to be sent.
            _LOGGER.error("Unexpected error while copying the Zigbee network to the standby: %s", type(err).__name__)  # noqa: TRY400
            self._network_problem = REASON_UNEXPECTED
        else:
            self._network_problem = None
            return True
        self._copy_later(RETRY_AFTER)
        return False

    async def _send_copy(self) -> None:
        if (reason := async_why_not_shared(self.hass)) is not None:
            raise Refused(reason)
        if self._fingerprint is None:
            self._fingerprint = async_fingerprint(self.hass)
        alarms = self._alarms()
        shared = await async_make_copy(self.hass, alarms)
        if len(shared.token) > ZIGBEE_COPY_MAX:
            raise Refused(REASON_TOO_LARGE)
        before = self._network
        # First, because the standby can have the copy even if its reply never arrives.
        self._network = NetworkRecord(shared.entry_id)
        await self._async_save()
        try:
            await self.link.call("lifeboat/prepare_zigbee", timeout=ENTRY_TIMEOUT, **shared.as_fields())
        except StandbyError as err:
            if err.code == "unknown_command":
                # It has not looked at what was sent.
                self._network = before
                raise Refused(REASON_UPDATE) from None
            raise
        self.zigbee_copied = shared.made
        self._alarms_sent = alarms

    async def _release_network(self) -> None:
        """Have the standby delete its copy, if it may have one. No device is left that could show a failure, and the key of the network is in the copy, so Repairs shows it until this has worked."""
        self.zigbee_copied = None
        self._copy_due = True
        if self._network is None:
            return
        self._network = replace(self._network, releasing=True)
        await self._async_save()
        try:
            # As long as for a copy: the standby may still be storing one, and it loads ZHA to delete the entry, which can include installing it.
            await self.link.call("lifeboat/release_zigbee", timeout=ENTRY_TIMEOUT)
        except (StandbyUnavailable, StandbyError) as err:
            if self._network_problem != (reason := describe_error(err)):
                _LOGGER.warning("The standby still has a copy of the Zigbee network: %s", reason)
            self._network_problem = reason
            self._raise_issue(NOT_RELEASED_ISSUE, NOT_RELEASED_ISSUE, {"reason": reason})
            self._follow_up()
            return
        self._network = self._network_problem = None
        self._clear_issue(NOT_RELEASED_ISSUE)
