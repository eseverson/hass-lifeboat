"""The keeper's part for Zigbee: have the standby keep a copy of the network for as long as a Zigbee device has the label."""

import asyncio
import logging
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import AsyncIterator, Collection, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any, Final

import probatio as vol
from homeassistant.const import EVENT_STATE_CHANGED, STATE_ON
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import (
    DOMAIN,
    ENTRY_TIMEOUT,
    RADIO_ASK_AGAIN,
    RADIO_FREE_LIMIT,
    RADIO_FREE_TIMEOUT,
    RADIO_RELOAD_WITHIN,
    RADIO_TAKE_LIMIT,
    REASON_NO_TEST,
    REASON_UPDATE,
    RETRY_AFTER,
    ZIGBEE_CHANGE_COPIES,
    ZIGBEE_CHANGE_PERIOD,
    ZIGBEE_COPY_DELAY,
    ZIGBEE_COPY_INTERVAL,
    ZIGBEE_COPY_MAX,
    ZIGBEE_COPY_PAUSE,
    ZIGBEE_LOOK_INTERVAL,
    ZIGBEE_TEST_LIMIT,
    ZIGBEE_TEST_MARGIN,
)
from .entry_sharing import REASON_NOT_CONNECTED
from .link import StandbyError, StandbyLink, StandbyUnavailable, describe_error
from .matter_sharing import REASON_UNEXPECTED, Refused
from .naming import async_area, async_name, told_apart
from .plan import Adopted, Kind, Target, safety_class
from .zigbee import PausedZHA, ZigbeeFailed, async_fingerprint, async_make_copy, async_reload_once_waiting, async_resume_zha, async_why_not_handed_over, async_why_not_shared

if TYPE_CHECKING:
    from .primary import PrimaryConfigEntry

_LOGGER = logging.getLogger(__name__)

NOT_RELEASED_ISSUE: Final = "zigbee_not_released"
RADIO_ISSUE: Final = "zigbee_radio_not_free"

REASON_TOO_LARGE: Final = "The Zigbee network is too large to be copied to the standby"

# Why there is no takeover test, or no result of one.
_STARTING: Final = "Home Assistant is still starting on this server"
_ANOTHER_TEST: Final = "Another test is running"
_NOTHING_LABELED: Final = "No Zigbee device has the label"
_NOT_STOPPED: Final = "ZHA could not be stopped on this server: restart Home Assistant"
_NOT_BEGUN: Final = "ZHA was started again on this server before the standby could begin"
_TOO_LATE: Final = "Stopping ZHA on this server has left too little time for the test"
_HALTED: Final = "Lifeboat was stopped"
# Whatever has become of the test.
_NOT_BACK: Final = "ZHA is not running again on this server: see Settings > Devices & services"


class _NotNow(StandbyUnavailable):
    """The standby is told nothing about the network at the moment. What ends that also starts another run."""


@dataclass(frozen=True)
class NetworkRecord:
    """That the standby has a copy of the Zigbee network, or may have one."""

    # Of the ZHA entry whose network it is.
    entry_id: str
    # Set once no Zigbee device has the label any more. From then on, the standby is told to delete the copy until it has, also if the label itself disappears.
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
    targets: list[Target] | None
    zigbee_copied: float | None
    is_testing: bool
    takeover_tests: int
    _lock: asyncio.Lock
    _unreadable: dict[str, Any]
    _stopped: bool
    _network: NetworkRecord | None
    _network_wanted: bool
    _network_problem: str | None
    _copy_due: bool
    _change_due: bool
    _copy_sent: float | None
    _change_copies: deque[float]
    _cancel_copy: CALLBACK_TYPE | None
    _cancel_retry: CALLBACK_TYPE | None
    _fingerprint: str | None
    _safety_sensors: dict[str, str]
    _alarms_sent: list[str]
    _zigbee_call: asyncio.Lock
    _radio_problem: str | None
    _cancel_ask: CALLBACK_TYPE | None
    _cancel_reload: CALLBACK_TYPE | None

    @abstractmethod
    def _follow_up(self) -> None: ...

    @abstractmethod
    def _run_in_background[T](self, job: Coroutine[Any, Any, T]) -> asyncio.Task[T]: ...

    @abstractmethod
    def _notify(self, done: bool) -> None: ...

    @abstractmethod
    def _find_labeled(self) -> list[Target]: ...

    @abstractmethod
    async def _describe_and_copy(self, targets: list[Target], release: list[str]) -> bool: ...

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

    # Taking the radio back.

    @callback
    def _async_ask_for_radio(self, *_: Any) -> None:
        if not self._stopped:
            self._run_in_background(self._take_radio_back())

    async def _take_radio_back(self) -> str | None:
        """Have the standby let go of the Zigbee radio, which it may have taken in an outage, and start this server's own ZHA if that is waiting for it. Returns why the standby may still be using the radio, or None.

        It does not wait for the keeper's lock, because a copy that is being made holds that for long. The standby still gets one command about Zigbee after the other.
        """
        async with self._zigbee_call:
            for cancel in (self._cancel_ask, self._cancel_reload):
                if cancel is not None:
                    cancel()
            self._cancel_ask = self._cancel_reload = None
            try:
                reply = await self.link.call("lifeboat/free_radio", timeout=RADIO_FREE_TIMEOUT)
            except (StandbyUnavailable, StandbyError) as err:
                match getattr(err, "code", None):
                    case "unknown_command" | "not_standby":
                        # A version without Zigbee, or a server that is no standby any more. Neither can have the radio.
                        self._note_radio_free()
                        return None
                    case "protocol":
                        # The link sends it nothing else, but the hello has just made it let go of the radio, if it had it.
                        reply = {}
                    case _:
                        return self._note_radio_in_use(describe_error(err))
            self._note_radio_free()
            if reply.get("held"):
                _LOGGER.info("The standby has let go of the Zigbee radio")
            self._cancel_reload = async_reload_once_waiting(self.hass, RADIO_RELOAD_WITHIN)
            return None

    @callback
    def _note_radio_free(self) -> None:
        """Show no longer that the standby may be using the radio, and do what has waited for that."""
        self._clear_issue(RADIO_ISSUE)
        async_resume_zha(self.hass)
        if self._radio_problem is not None:
            self._radio_problem = None
            # Until everything is loaded, a labeled helper looks like the device behind it. The run at the end of the start makes the copy.
            if self.hass.state is CoreState.running:
                self._run_in_background(self._copy_again())

    @callback
    def _note_radio_in_use(self, reason: str) -> str:
        """Show why the standby may still be using the radio, and ask again soon. Meanwhile, ZHA goes on trying by itself."""
        if not self.link.connected:
            # The next connection asks again, and Repairs already shows a standby that stays away.
            return reason
        if reason != self._radio_problem:
            _LOGGER.warning("The standby may still be using the Zigbee radio: %s", reason)
        self._radio_problem = reason
        self._raise_issue(RADIO_ISSUE, RADIO_ISSUE, {"reason": reason})
        self._cancel_ask = async_call_later(self.hass, RADIO_ASK_AGAIN, self._async_ask_for_radio)
        return reason

    @callback
    def _check_ready(self) -> None:
        """Raise _NotNow if the standby cannot be reached, or may still be using the radio. It could then only refuse a command about the network, or answer it once ZHA has stopped, and until then nobody could ask for the radio again."""
        if not self.link.connected:
            raise _NotNow(REASON_NOT_CONNECTED)
        if self._radio_problem is not None:
            raise _NotNow(self._radio_problem)

    @asynccontextmanager
    async def _command(self) -> AsyncIterator[None]:
        """Wait for the last command to the standby about Zigbee before the next one. Raises _NotNow, also for what has changed in the meantime."""
        self._check_ready()
        async with self._zigbee_call:
            self._check_ready()
            yield

    # The takeover test.

    async def async_test_takeover(self) -> dict[str, Any]:
        """Let the standby have the radio for a few minutes, and return for each labeled Zigbee device whether it could reach it, with a warning if ZHA does not run here afterwards. Raises ServiceValidationError if that is not possible now, and HomeAssistantError if nothing came of it."""
        if (reason := _ANOTHER_TEST if self.is_testing else self._why_no_test(self.targets or [])) is not None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="takeover_test_not_now", translation_placeholders={"reason": reason})
        self.is_testing = True
        # On its own, so that it comes to a proper end if the action is canceled.
        test = self._run_in_background(self._test_takeover())
        await asyncio.wait([test])
        result = _HALTED if test.cancelled() else test.result()
        if isinstance(result, str):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="takeover_test_failed", translation_placeholders={"reason": result})
        return result

    @callback
    def _why_no_test(self, targets: list[Target]) -> str | None:
        """Why there can be no test of these now, or None."""
        if self.hass.state is not CoreState.running:
            # ZHA may only just be getting the radio, and a labeled helper still looks like the device behind it.
            return _STARTING
        if not self.link.connected:
            return REASON_NOT_CONNECTED
        return self._radio_problem or async_why_not_handed_over(self.hass) or (None if any(target.kind is Kind.ZHA for target in targets) else _NOTHING_LABELED)

    async def _test_takeover(self) -> dict[str, Any] | str:
        """The test from beginning to end. Returns why there is no result, if so."""
        try:
            # This keeps everything else away from the network until ZHA is back.
            async with self._lock:
                result = await self._copy_and_hand_over()
        except Exception:
            _LOGGER.exception("Unexpected error while testing the Zigbee takeover")
            result = REASON_UNEXPECTED
        finally:
            self.is_testing = False
        self.takeover_tests += 1
        self._notify(True)
        return result

    async def _copy_and_hand_over(self) -> dict[str, Any] | str:
        # The keeper's lock may have taken minutes, and so may the copy.
        targets = self._find_labeled()
        if (reason := self._why_no_test(targets)) is not None:
            return reason
        self._copy_due = True
        if not await self._describe_and_copy(targets, []):
            return self._network_problem or REASON_UNEXPECTED
        try:
            # The standby refuses the test over any connection but that of the last hello, which can have been another one: that of the form where the user enters the standby.
            await self.link.refresh()
        except (StandbyUnavailable, StandbyError) as err:
            return describe_error(err)
        return self._why_no_test(targets) or await self._hand_over([target for target in targets if target.kind is Kind.ZHA])

    async def _hand_over(self, targets: list[Target]) -> dict[str, Any] | str:
        """Stop ZHA, have the standby take over, and start ZHA again once the standby has let go, or when the time is up."""
        entities = er.async_get(self.hass)
        wanted = [{"key": entry.unique_id, "entity_id": entity_id} for target in targets for entity_id in target.entity_ids if (entry := entities.async_get(entity_id))]
        paused = PausedZHA(self.hass, ZIGBEE_TEST_LIMIT)
        if not await paused.async_stop():
            paused.start()
            return _NOT_STOPPED
        problem = None
        try:
            async with self._command():
                if paused.is_over:
                    raise _NotNow(_NOT_BEGUN)
                # The standby still has to stop its ZHA, and to say so, before the one here starts.
                if (limit := paused.left - RADIO_FREE_LIMIT - ZIGBEE_TEST_MARGIN) < RADIO_TAKE_LIMIT:
                    raise _NotNow(_TOO_LATE)
                reply = await self.link.call("lifeboat/test_zigbee_takeover", timeout=paused.left, entities=wanted, limit=limit)
        except _NotNow as err:
            # It was not even asked.
            problem = str(err)
            paused.start()
        except (StandbyUnavailable, StandbyError) as err:
            problem = describe_error(err)
            # It may still have the radio. Once it says that it does not, ZHA is started. If the connection is gone, the next one asks.
            self._async_ask_for_radio()
        else:
            paused.start()
        is_back = await paused.async_wait()
        if problem is not None:
            return problem if is_back else f"{problem}; {_NOT_BACK}"
        # First, because the list can be long.
        warning = {} if is_back else {"warning": _NOT_BACK}
        return {**warning, "devices": self._report(targets, reply.get("results"))}

    @callback
    def _report(self, targets: list[Target], results: Any) -> list[dict[str, Any]]:
        """What the user gets to read about each device. What the standby says nothing about, it has not tested."""
        found = results if isinstance(results, dict) else {}
        report = []
        names = told_apart([(async_name(self.hass, target.device_id), async_area(self.hass, target.device_id)) for target in targets])
        for name, target in zip(names, targets, strict=True):
            reasons = [None if (reason := found.get(entity_id, REASON_NO_TEST)) is None else reason if reason and isinstance(reason, str) else REASON_NO_TEST for entity_id in target.entity_ids]
            # Several entities can have the same one.
            problems = dict.fromkeys(filter(None, reasons))
            report.append({"name": name, "ok": not problems, "reason": "; ".join(problems) or None})
        return sorted(report, key=lambda device: device["name"].casefold())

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
    def _copy_after_change(self) -> None:
        """Make a copy once nothing has changed for a while. If that never happens, there is still the hourly one."""
        if self._stopped:
            return
        if self._cancel_copy is not None:
            self._cancel_copy()
        self._cancel_copy = async_call_later(self.hass, ZIGBEE_COPY_DELAY, self._async_settled_down)

    @callback
    def _async_settled_down(self, now: Any) -> None:
        self._cancel_copy = None
        if (pause := self._pause_left()) > 0:
            self._cancel_copy = async_call_later(self.hass, pause, self._async_settled_down)
            return
        self._change_due = True
        self._async_copy_now(now)

    @callback
    def _pause_left(self) -> float:
        """How long the next copy because of a change still has to wait, for example if a sensor keeps changing."""
        now = monotonic()
        if self._copy_sent is None or len(self._change_copies) < ZIGBEE_CHANGE_COPIES or now - self._change_copies[0] >= ZIGBEE_CHANGE_PERIOD:
            return 0
        return self._copy_sent + ZIGBEE_COPY_PAUSE - now

    @callback
    def _copy_for_connection(self) -> None:
        """Have the next run make a copy, because the standby can be another one or restored from an old backup. But not every time that a bad connection comes back, or a standby that the last copy has brought down."""
        if self._copy_sent is None or monotonic() - self._copy_sent >= ZIGBEE_COPY_PAUSE:
            self._copy_due = True

    @callback
    def _async_copy_now(self, _now: Any) -> None:
        # One that waits for a change goes out all the same: ZHA may not have written the change yet.
        if self._network_wanted and not self._stopped:
            self._copy_due = True
            self._run_in_background(self._copy_again())

    @callback
    def _async_compare_network(self, _now: Any) -> None:
        """Notice changed settings of the network, which nothing announces, and that ZHA has stopped or is running again."""
        # ZHA is only away for the test.
        if self.is_testing:
            return
        fingerprint = async_fingerprint(self.hass)
        if self._fingerprint is None:
            # Nothing has changed, and the first copy is still to come.
            self._fingerprint = fingerprint
        elif self._fingerprint != (fingerprint or ""):
            self._fingerprint = fingerprint or ""
            self._copy_after_change()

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
            self._copy_after_change()

    @callback
    def _is_safety_sensor(self, data: EventStateChangedData) -> bool:
        return data["entity_id"] in self._safety_sensors

    @callback
    def _async_sensor_changed(self, event: Event[EventStateChangedData]) -> None:
        # During a test, ZHA here cannot say anything about it, and the copy was made right before.
        if not self.is_testing and _is_on(event.data["old_state"]) is not _is_on(event.data["new_state"]):
            self._copy_after_change()

    @callback
    def _alarms(self) -> list[str]:
        """The unique IDs of the safety sensors that are on. If that changes, the standby gets a new copy soon, because its page shows their states from there."""
        return sorted(unique_id for entity_id, unique_id in self._safety_sensors.items() if _is_on(self.hass.states.get(entity_id)))

    # Sharing and releasing.

    async def _share_zigbee(self, targets: list[Target], release: list[str], *, may_release: bool = True) -> None:
        """Record the Zigbee devices, and whether the standby is to have the network. That takes no time, unlike what _update_network then does about it. Without the label, no release may begin."""
        self._drop_records(Kind.ZHA, release)
        if self.zigbee_copied is not None:
            self._record_by_entities(targets, Kind.ZHA)
        if zigbee := [target for target in targets if target.kind is Kind.ZHA]:
            entities = er.async_get(self.hass)
            entries = [entry for target in zigbee for entity_id in target.entity_ids if (entry := entities.async_get(entity_id))]
            self._safety_sensors = {entry.entity_id: entry.unique_id for entry in entries if safety_class(entry)}
        # A record that cannot be read may be of a Zigbee device too.
        held = any(held.kind is Kind.ZHA for held in self.adopted.values()) or any(isinstance(record, dict) and record.get("kind") == Kind.ZHA for record in self._unreadable.values())
        self._network_wanted = bool(zigbee) or held
        if self._network is not None and may_release and not self._network_wanted:
            self._network = replace(self._network, releasing=True)
        await self._async_save()

    async def _update_network(self, targets: list[Target]) -> bool:
        """Give the standby a copy of the network if one is due, or have it delete the last one if a release has begun. That can take minutes. Returns whether it has a new copy."""
        copied = False
        if self._network_wanted:
            self._clear_issue(NOT_RELEASED_ISSUE)
            before = self._network_problem
            if self._copy_due:
                copied = await self._copy_network()
            elif self._cancel_copy is None and self._cancel_retry is None and self._alarms() != self._alarms_sent:
                # A sensor that was on already has got the label.
                self._copy_after_change()
            self._show_problem([target for target in targets if target.kind is Kind.ZHA], before)
            if copied:
                self._record_by_entities(targets, Kind.ZHA)
        else:
            self._copy_due = True
            if self._network is not None and self._network.releasing:
                await self._release_network()
        await self._async_save()
        return copied

    @callback
    def _show_problem(self, targets: list[Target], before: str | None) -> None:
        """Say with each of the devices why the standby has no copy of the network they are in, or no longer. Before is what that was until now."""
        labeled = {target.device_id for target in targets}
        # Also with those that are only on record, as while the label is missing.
        said = {device_id for device_id in labeled | {device_id for device_id, held in self.adopted.items() if held.kind is Kind.ZHA} if self.problems.get(device_id) == before}
        if self._network_problem is not None:
            self.problems |= dict.fromkeys(labeled | said, self._network_problem)
            return
        for device_id in said:
            self.problems.pop(device_id, None)

    async def _copy_network(self) -> bool:
        """Give the standby a copy of the network as it is now, or remember what kept that from happening."""
        # Before the copy is made, because of what changes while it is on its way. After a failure, not every run sends one: each can take the standby minutes.
        self._copy_due = False
        is_change, self._change_due = self._change_due, False
        if self._cancel_retry is not None:
            self._cancel_retry()
            self._cancel_retry = None
        try:
            await self._send_copy(is_change)
        except _NotNow as err:
            self._copy_due, self._change_due = True, self._change_due or is_change
            self._network_problem = str(err)
            return False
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
        # Apart from the wait after a change, so that neither replaces the other.
        self._cancel_retry = async_call_later(self.hass, RETRY_AFTER, self._async_copy_now)
        return False

    async def _send_copy(self, is_change: bool) -> None:
        self._check_ready()
        # Also if there will be no copy, so that a change is noticed that makes one possible.
        if self._fingerprint is None:
            self._fingerprint = async_fingerprint(self.hass) or ""
        if (reason := async_why_not_shared(self.hass)) is not None:
            raise Refused(reason)
        alarms = self._alarms()
        shared = await async_make_copy(self.hass)
        if len(shared.token) > ZIGBEE_COPY_MAX:
            raise Refused(REASON_TOO_LARGE)
        async with self._command():
            before = self._network
            # First, because the standby can have the copy even if its reply never arrives.
            self._network = NetworkRecord(shared.entry_id)
            await self._async_save()
            self._copy_sent = monotonic()
            if is_change:
                self._change_copies.append(self._copy_sent)
            try:
                await self.link.call("lifeboat/prepare_zigbee", timeout=ENTRY_TIMEOUT, **shared.as_fields())
            except StandbyError as err:
                if err.code == "unknown_command":
                    # It has not looked at what was sent, and once it is updated, it gets a copy as soon as it connects.
                    self._network, self._copy_sent = before, None
                    raise Refused(REASON_UPDATE) from None
                raise
        self.zigbee_copied = shared.made
        self._alarms_sent = alarms

    async def _release_network(self) -> None:
        """Have the standby delete its copy, if it has one. No device is left that could show a failure, and the key of the network is in the copy, so Repairs shows it until this has worked."""
        self.zigbee_copied = None
        try:
            # As long as for a copy: the standby finishes one that it is storing, and Home Assistant loads ZHA to delete the entry, which can include installing it. One that is not that far yet, the standby refuses from now on.
            async with self._command():
                await self.link.call("lifeboat/release_zigbee", timeout=ENTRY_TIMEOUT)
        except (StandbyUnavailable, StandbyError) as err:
            if self._network_problem != (reason := describe_error(err)):
                _LOGGER.warning("The standby may still have a copy of the Zigbee network: %s", reason)
            self._network_problem = reason
            self._raise_issue(NOT_RELEASED_ISSUE, NOT_RELEASED_ISSUE, {"reason": reason})
            self._follow_up()
            return
        self._network = self._network_problem = None
        self._clear_issue(NOT_RELEASED_ISSUE)
