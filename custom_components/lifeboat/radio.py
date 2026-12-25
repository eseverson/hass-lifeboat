"""Take over the primary's Zigbee radio while it is down, and let go of it at the first sign that it is back.

The radio serves one controller, and each one resets it when it connects. ZHA connects again at once when it loses the radio, so with ZHA running on both servers neither would work. That is why ZHA is only enabled here in an outage, or in a test for which the primary has stopped its own, and disabled as soon as it loses the radio.
"""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from time import monotonic
from time import time as wall_time
from typing import Any, Final
from urllib.parse import urlsplit

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_RESTORED
from homeassistant.core import HassJob, HomeAssistant, callback, split_entity_id
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    DOMAIN,
    RADIO_CHECK_INTERVAL,
    RADIO_FREED_WITHIN,
    RADIO_PAUSE,
    RADIO_PROBE,
    RADIO_REFUSED_WITHIN,
    RADIO_STOP_LIMIT,
    RADIO_TAKE_LIMIT,
    REASON_NO_ANSWER,
    ZIGBEE_TEST_ASK,
    ZIGBEE_TEST_LOOK,
)
from .naming import async_stays_disabled
from .network import tcp_closed_after
from .outage import Probe, Status
from .takeover import Takeover
from .watch import LifeboatConfigEntry, Primary, Watcher
from .zigbee import (
    REASON_OWN_ZHA,
    REASON_STUCK,
    ZHA,
    RadioInUse,
    ZigbeeFailed,
    async_answered,
    async_ask_silent,
    async_is_stopping,
    async_load_zha,
    async_release_network,
    async_stop_zha,
    async_why_in_use,
    async_why_unusable,
    async_zha_entries,
    async_zigbee_id,
)

_LOGGER = logging.getLogger(__name__)

# Why the standby does not have the radio, for the user.
_NO_ENTRY: Final = "The standby has no ZHA entry for the Zigbee network. The main server creates it with the next copy"
_NO_ADDRESS: Final = "The address of the Zigbee radio cannot be read from the ZHA entry on the standby"
_LOST: Final = "The connection to the Zigbee radio was lost"
_TOO_SLOW: Final = f"ZHA did not start on the standby within {RADIO_TAKE_LIMIT // 60} minutes"
_FAILED: Final = "The standby could not take over the Zigbee radio: see the log there"

# Why it is not even trying to get the radio, for the user.
_NO_ROUTER: Final = "The router does not answer, so the standby cannot tell whether the main server is still down"
_PORT_OPEN: Final = "The main server may be starting again, so the standby leaves the Zigbee radio to it"
_STILL_STOPPING: Final = "ZHA has not stopped on the standby yet. If this does not change, restart Home Assistant there"

# Why there was no test, or how it ended.
_NOT_NOW: Final = "The standby is using the Zigbee radio already, or is about to: try again in a few minutes"
_ENDED: Final = "The standby has ended the test early, because the main server connected again or shut down, or because Lifeboat stops there"
_NOT_READY: Final = "The standby was not ready to take over the Zigbee radio in time"


class _NotAdmitted(Exception):
    """The radio was not even reached, so nobody was disturbed. The text is for the user. It is lasting if the next attempt can only end the same way until somebody does something about it."""

    def __init__(self, reason: str, *, lasting: bool = True) -> None:
        super().__init__(reason)
        self.lasting = lasting


class _Closed(_NotAdmitted):
    """The connection was closed at once."""


class _Lost(Exception):
    """There was a connection to the radio, which somebody else may have lost for it. The text is for the user."""


class _CalledOff(Exception):
    """The primary may be back, or cannot be seen any more."""


@callback
def _running(task: asyncio.Task[Any] | None) -> bool:
    return task is not None and not task.done()


class Radio:
    """Run the takeover's state machine against the clock and the network, and do what it says.

    It looks at the network every few seconds. That waits neither for ZHA to start nor for it to stop, which can take long: each of the two has a task of its own, and there is at most one of either.
    """

    def __init__(self, hass: HomeAssistant, entry: LifeboatConfigEntry, watcher: Watcher) -> None:
        """Resume the counts of the watcher, which has to be started already."""
        self.hass = hass
        self.entry = entry
        self._watcher = watcher
        losses, given_up = (record.losses, record.given_up) if (record := watcher.zigbee) else (0, False)
        # What the primary has done while the standby was off is not known, so its port has to stay closed for a while first.
        self._takeover = Takeover(monotonic(), losses=losses, given_up=given_up, must_wait=True)
        self._saved = losses, given_up
        # Getting the radio, or finding out why it was lost, or a whole test.
        self._attempt: asyncio.Task[Any] | None = None
        self._testing = False
        self._letting_go: asyncio.Task[bool] | None = None
        # The radio is lost, but it is not known yet whether that was the primary. Only then the state machine learns of it.
        self._losing = False
        # When the standby began to take the radio, on the wall clock. What ZHA has heard since then counts.
        self._since = wall_time()
        self._stopped = False
        # What keeps it from trying, and what the last look alone has found.
        self._obstacle: str | None = None
        self._seen: str | None = None
        # The reason that is in the log already, and whether an error of the checks is, one of noting the proof, and one of asking devices.
        self._logged: str | None = None
        self._failing = False
        self._noting_fails = False
        self._asking_fails = False

    @property
    def holding(self) -> bool:
        """Whether ZHA runs here with the radio."""
        return self._takeover.holding and not self._losing

    @property
    def is_busy(self) -> bool:
        """Whether ZHA may be using the radio here: it has it, is getting it, or has not stopped yet."""
        return self.holding or _running(self._attempt) or _running(self._letting_go) or async_is_stopping(self.hass)

    @property
    def warning(self) -> str | None:
        """Why the standby does not get the radio, or is not even trying to, once that is worth a warning. After a restart it is None at first, also if it has given up."""
        if self.holding or self.given_up:
            return self._takeover.warning
        return self._obstacle or self._takeover.warning

    @property
    def given_up(self) -> bool:
        """Whether it has lost the radio so often that it leaves it alone until the primary is heard from or the user asks for it."""
        return self._takeover.given_up

    async def async_start(self) -> None:
        """Look at once, because a standby that crashed with the radio starts with ZHA enabled, and then again and again."""
        self.entry.async_on_unload(self.hass.async_add_shutdown_job(HassJob(self.async_stop, f"{DOMAIN} radio")))
        self.entry.async_create_background_task(self.hass, self._async_begin(), f"{DOMAIN} radio")

    async def async_stop(self) -> None:
        """Let go of the radio because Lifeboat or Home Assistant stops."""
        self._stopped = True
        try:
            async with asyncio.timeout(RADIO_STOP_LIMIT):
                await self.async_let_go()
        except TimeoutError:
            _LOGGER.warning("ZHA has not stopped within %s seconds. Lifeboat does not wait any longer", RADIO_STOP_LIMIT)

    async def async_let_go(self) -> bool:
        """Stop ZHA, whoever has started it, and return whether the radio is free: True once ZHA is unloaded and its entry disabled, False if that was not possible. If the outage goes on, the standby takes the radio again once the primary's port has been closed for some minutes."""
        # If the caller is canceled, this goes on.
        return await asyncio.shield(self._let_go())

    async def async_try_again(self) -> bool:
        """Forget the failures because the user asks for that, and look at once whether the standby may have the radio. Returns False if it has done nothing.

        Only while the primary is down and seen to be away. At any other time this would do nothing but spare the standby the wait in a later outage.
        """
        primary = self._watcher.primary
        if not self._is_wanted():
            return False
        probe = await self._async_look(primary)
        if self._stopped or not self._is_wanted() or primary != self._watcher.primary:
            return False
        if is_away := probe.router_ok and not probe.primary_port_open:
            self._takeover.try_again(monotonic())
            self._save()
        self._decide(probe)
        return is_away

    async def async_test(self, entities: list[dict[str, Any]], limit: float) -> dict[str, str | None]:
        """Take the radio although the primary is up, which has let go of it, see which devices answer, and let go of it again. Returns why an entity would not work from here, or None if it would, by the ID that the primary has for it. Nothing is switched. The limit is for all of it but the stop of ZHA. Raises ZigbeeFailed if there was no test or it was ended early, and RadioInUse if ZHA could not be stopped afterwards.

        It is no outage, so the state machine learns nothing of it: a failure is only in the result, and there is no second attempt.
        """
        if self._stopped or self._is_wanted() or self.is_busy or self._is_enabled():
            raise ZigbeeFailed(_NOT_NOW)
        attempt = self._attempt = self.entry.async_create_background_task(self.hass, self._async_test(entities, limit), f"{DOMAIN} takeover test")
        await asyncio.wait([attempt])
        if attempt.cancelled():
            raise ZigbeeFailed(_ENDED)
        results, in_use = attempt.result()
        await self._async_note_results(entities, results)
        if in_use is not None:
            raise RadioInUse(in_use)
        return results

    @callback
    def end_test(self) -> None:
        """Let go of the radio if this is only a test, because the primary is about to use it."""
        if self._testing:
            self._let_go()

    @callback
    def heard(self) -> None:
        """The primary has spoken, so whatever happened in this outage is over. A test goes on, because the primary is up all the time then."""
        self._takeover.heard(monotonic())
        self._logged = None
        if not self._testing and (self._is_enabled() or _running(self._attempt)):
            self._let_go()
        else:
            # The next outage needs its own quiet time, also if the last one ended with a loss.
            self._takeover.let_go(monotonic())
        self._save()

    async def _async_begin(self) -> None:
        await self._async_delete_orphan()
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=RADIO_CHECK_INTERVAL)))
        await self._async_tick()

    async def _async_tick(self, _now: datetime | None = None) -> None:
        try:
            await self._async_check()
            self._failing = False
        except Exception:
            # Said once. The next check can already work again.
            if not self._failing:
                _LOGGER.exception("Could not check whether the standby may have the Zigbee radio, trying again every %s seconds", RADIO_CHECK_INTERVAL)
            self._failing = True

    async def _async_delete_orphan(self) -> None:
        """Delete a ZHA entry of Lifeboat's that nothing is known about any more, as after a power cut right after it was released. This begins before the primary can send a new copy, which then waits for it."""
        if self._watcher.zigbee is not None or async_zha_entries(self.hass)[0] is None:
            return
        try:
            await async_release_network(self.hass, self._watcher)
        except ZigbeeFailed:
            # It is in the log.
            pass
        except Exception:
            _LOGGER.exception("Could not delete the ZHA entry that Lifeboat has left here. It stays disabled")

    @callback
    def _is_wanted(self) -> bool:
        """Whether there is an outage in which the standby should have the radio."""
        return self._watcher.status is Status.DOWN and self._watcher.zigbee is not None and self._watcher.primary is not None

    @callback
    def _is_enabled(self) -> bool:
        entry, _ = async_zha_entries(self.hass)
        return entry is not None and entry.disabled_by is None

    async def _async_check(self) -> None:
        """Look at the network, and act on it."""
        primary, probe = self._watcher.primary, self._watcher.probe
        # As long as the primary is up, what the watch has seen is good enough.
        if self._is_wanted():
            probe = await self._async_look(primary)
        if not self._stopped and primary == self._watcher.primary:
            self._decide(probe)
            self._note_obstacle(probe)
        if self.holding:
            await self._async_note_proof()

    async def _async_look(self, primary: Primary) -> Probe:
        """See whether the primary answers, and if not, whether that means anything. An answer is enough: its ZHA starts a few seconds later, and a router that is away takes that long to say nothing."""
        if await self._watcher.async_port_open(primary):
            return Probe(primary_port_open=True, router_ok=True)
        return Probe(primary_port_open=False, router_ok=await self._watcher.async_router_ok(primary))

    @callback
    def _note_obstacle(self, probe: Probe | None) -> None:
        """Note what keeps the standby from trying to get the radio while the primary is down. It counts once two looks in a row agree, because a router can miss an answer. An attempt that is under way looks for the router itself, before ZHA is enabled."""
        found = None
        if self._is_wanted() and probe is not None:
            if probe.primary_port_open:
                found = _PORT_OPEN
            elif not probe.router_ok and not _running(self._attempt):
                found = _NO_ROUTER
            elif async_is_stopping(self.hass):
                found = _STILL_STOPPING
        if found == self._seen:
            self._obstacle = found
        self._seen = found
        self._watcher.zigbee_changed()

    @callback
    def _note_port_open(self) -> None:
        """Note that the standby lets go of the radio because of the primary's port. That is certain after one look, and the page follows at once."""
        self._seen = self._obstacle = _PORT_OPEN

    @callback
    def _decide(self, probe: Probe | None) -> None:
        """Take the radio, let go of it, or leave everything as it is. Nothing in here waits, so that two looks at the same time do not lead to two attempts."""
        wanted, enabled = self._is_wanted(), self._is_enabled()
        if self._testing:
            if probe is not None:
                # Only so that it learns of the primary's port and of the time.
                self._takeover.may_take(monotonic(), down=False, port_open=probe.primary_port_open, router_ok=probe.router_ok)
            if wanted:
                # The primary has gone down in the middle of the test. Once ZHA has stopped, this is an outage like any other.
                self._attempt.cancel()
            return
        if enabled or _running(self._attempt):
            if not wanted or probe is None or probe.primary_port_open:
                if wanted and probe is not None and probe.primary_port_open:
                    self._note_port_open()
                self._let_go()
            elif not self.holding and not _running(self._attempt) and not async_is_stopping(self.hass):
                # Somebody has enabled it by hand, or the standby crashed while it had the radio.
                if probe.router_ok and not self.given_up:
                    self._try()
                else:
                    self._let_go()
        # The state machine would allow another take until it knows how this one ends.
        if _running(self._attempt) or probe is None:
            return
        if wanted and probe.primary_port_open:
            # Also if there is nothing to let go of: a primary that restarts again and again has to be gone for a while first, each time.
            self._takeover.let_go(monotonic())
        # Asked in any case, because this is how it learns of the primary's port and of the time.
        may = self._takeover.may_take(monotonic(), down=wanted and not async_is_stopping(self.hass), port_open=probe.primary_port_open, router_ok=probe.router_ok)
        self._save()
        if may:
            self._try()

    async def _async_test(self, entities: list[dict[str, Any]], limit: float) -> tuple[dict[str, str | None], str | None]:
        """The test itself. Returns the results, and why ZHA may still be using the radio, or None."""
        self._testing = True
        try:
            try:
                results = await self._async_who_answers(entities, limit)
            finally:
                # Also if this is canceled. The primary starts its ZHA as soon as it has the answer.
                in_use = await async_why_in_use(async_stop_zha(self.hass))
        finally:
            self._testing = False
        return results, in_use

    async def _async_who_answers(self, entities: list[dict[str, Any]], limit: float) -> dict[str, str | None]:
        """Run ZHA until everything has answered, or the time is up."""
        results: dict[str, str | None] = {}
        waiting: dict[str, er.RegistryEntry] = {}
        for wanted in entities:
            entity_id = wanted["entity_id"]
            if (entry := self._entity(wanted)) is None:
                results[entity_id] = f"The standby does not have {entity_id}"
            elif async_stays_disabled(self.hass, entry):
                results[entity_id] = f"Disabled on the standby: {entry.entity_id}"
            else:
                waiting[entity_id] = entry
        if not waiting:
            return results
        since = self._start_of_proof()
        reason = _NOT_READY
        try:
            async with asyncio.timeout(limit):
                zha = await self._async_take()
                reason = REASON_NO_ANSWER
                await self._async_wait_for(zha, waiting, results, since)
        except TimeoutError:
            pass
        except (_NotAdmitted, _Lost) as err:
            reason = str(err)
        except Exception:
            _LOGGER.exception("Could not test whether the standby can take over the Zigbee radio")
            reason = _FAILED
        for entity_id, entry in waiting.items():
            state = self.hass.states.get(entry.entity_id)
            # Home Assistant marks what only the registry knows. If ZHA is not running, that goes for everything.
            is_missing = reason == REASON_NO_ANSWER and (state is None or state.attributes.get(ATTR_RESTORED))
            results[entity_id] = f"The standby does not have {entity_id}" if is_missing else reason
        return results

    async def _async_wait_for(self, zha: ConfigEntry, waiting: dict[str, er.RegistryEntry], results: dict[str, str | None], since: float) -> None:
        """Move the entities from what is waited for to the results as they answer, and return once all have. Raises _Lost if ZHA loses the radio."""
        lost = asyncio.Event()

        @callback
        def changed() -> None:
            if zha.state is not ConfigEntryState.LOADED:
                # It is being reloaded, and would connect again unless this ends the test before it has stopped.
                lost.set()

        stop_following = zha.async_on_state_change(changed)
        asking: asyncio.Task[None] | None = None
        ask_at = monotonic() + ZIGBEE_TEST_ASK
        try:
            while True:
                for entity_id in [entity_id for entity_id, entry in waiting.items() if async_answered(self.hass, entry.unique_id, since)]:
                    del waiting[entity_id]
                    results[entity_id] = None
                if not waiting:
                    return
                if monotonic() >= ask_at and not _running(asking):
                    asking = self.hass.async_create_background_task(self._async_ask_devices({entry.unique_id for entry in waiting.values()}, since), f"{DOMAIN} ask Zigbee devices")
                    ask_at = monotonic() + ZIGBEE_TEST_ASK
                with suppress(TimeoutError):
                    async with asyncio.timeout(ZIGBEE_TEST_LOOK):
                        await lost.wait()
                if lost.is_set():
                    raise _Lost(_LOST)
        finally:
            stop_following()
            if asking is not None:
                asking.cancel()

    async def _async_ask_devices(self, unique_ids: set[str], since: float) -> None:
        try:
            await async_ask_silent(self.hass, unique_ids, since)
        except Exception:
            # Of any type, as in _async_note_proof().
            if not self._asking_fails:
                _LOGGER.exception("Could not ask the Zigbee devices that have not answered yet")
            self._asking_fails = True

    async def _async_note_results(self, entities: list[dict[str, Any]], results: dict[str, str | None]) -> None:
        """Note which of the tested devices work with the standby, and forget it of those that did not this time."""
        works: dict[str, bool] = {}
        for wanted in entities:
            if (entry := self._entity(wanted)) is not None:
                device = async_zigbee_id(self.hass, entry)
                works[device] = works.get(device, True) and results[wanted["entity_id"]] is None
        if (record := self._watcher.zigbee) is not None:
            proven = {device: when for device, when in record.proven.items() if device not in works}
            await self._watcher.async_set_zigbee(replace(record, proven=proven | {device: wall_time() for device, worked in works.items() if worked}))

    @callback
    def _entity(self, wanted: dict[str, Any]) -> er.RegistryEntry | None:
        """The entity here that the primary names like this."""
        entities = er.async_get(self.hass)
        return entities.async_get(entities.async_get_entity_id(split_entity_id(wanted["entity_id"])[0], ZHA, wanted["key"]) or "")

    async def _async_note_proof(self) -> None:
        """Note which of the devices on the page work with the standby, each once in a takeover. That is as good as a test."""
        entities = er.async_get(self.hass)
        by_device: dict[str, list[str]] = {}
        try:
            for entity_id in self._watcher.shown:
                if (entry := entities.async_get(entity_id)) is not None and entry.platform == ZHA:
                    by_device.setdefault(async_zigbee_id(self.hass, entry), []).append(entry.unique_id)
            record = self._watcher.zigbee
            answered = [device for device, unique_ids in by_device.items() if record.proven.get(device, 0) < self._since and all(async_answered(self.hass, unique_id, self._since) for unique_id in unique_ids)]
        except Exception:
            # Of any type: a later ZHA may have these things elsewhere.
            if not self._noting_fails:
                _LOGGER.exception("Could not note which Zigbee devices work with the standby")
            self._noting_fails = True
            return
        if answered:
            await self._watcher.async_set_zigbee(replace(record, proven=record.proven | dict.fromkeys(answered, wall_time())))

    @callback
    def _start_of_proof(self) -> float:
        """What a device says from now on counts. By the primary's clock, that can be later than now, and the copy has when that heard from the devices."""
        return max(wall_time(), self._watcher.zigbee.made if self._watcher.zigbee else 0)

    @callback
    def _try(self) -> None:
        self._since = self._start_of_proof()
        self._attempt = self.entry.async_create_background_task(self.hass, self._async_attempt(), f"{DOMAIN} takeover")

    async def _async_attempt(self) -> None:
        """Try to get the radio, and note how that ended. If this is canceled, whoever does that takes care of the rest."""
        try:
            entry = await self._async_take()
        except _CalledOff:
            self._takeover.let_go(monotonic())
        except _NotAdmitted as err:
            async_stop_zha(self.hass)
            self._failed(partial(self._takeover.not_admitted, lasting=err.lasting), str(err))
        except _Lost as err:
            await self._async_lose(str(err))
        except Exception:
            _LOGGER.exception("Could not take over the Zigbee radio")
            # Nobody knows how far it got.
            await self._async_lose(_FAILED)
        else:
            _LOGGER.info("The standby has taken over the Zigbee radio")
            self._logged = None
            self._takeover.taken(monotonic())
            self._follow(entry)
        self._save()

    async def _async_take(self) -> ConfigEntry:
        """Have ZHA run with the radio, and return its entry. Raises _NotAdmitted, _Lost or _CalledOff."""
        # Comes first, because the copy makes way for theirs, which would be the wrong reason.
        if async_zha_entries(self.hass)[1]:
            raise _NotAdmitted(REASON_OWN_ZHA)
        # If this is cut off, that goes on: Home Assistant would take a start of ZHA's component that was cut off for its result until it restarts.
        if reason := await asyncio.shield(self.hass.async_create_task(self._async_why_not(), f"{DOMAIN} copy")):
            raise _NotAdmitted(reason)
        entry, _ = async_zha_entries(self.hass)
        if entry is None:
            raise _NotAdmitted(_NO_ENTRY)
        if entry.disabled_by is not None:
            try:
                await self._async_ask(entry)
            except (_NotAdmitted, _Lost):
                # Unless somebody has enabled it meanwhile. Then it may be that ZHA for which the radio has closed the connection.
                if entry.disabled_by is not None:
                    raise
        if entry.disabled_by is None:
            await self._async_adopt(entry)
        else:
            await self._async_enable(entry)
        if entry.state is not ConfigEntryState.LOADED:
            raise _Lost("ZHA could not start with the Zigbee radio" + (f": {entry.reason}" if entry.reason else ""))
        return entry

    async def _async_why_not(self) -> str | None:
        """Why ZHA must not be enabled here, or None if it can be."""
        try:
            # Only once ZHA's component runs, it is known which database it uses. The radio is not contacted for that, unless the entry is enabled already.
            await async_load_zha(self.hass, start=True)
        except ZigbeeFailed as err:
            return str(err)
        return await async_why_unusable(self.hass)

    async def _async_adopt(self, entry: ConfigEntry) -> None:
        """Wait for how ZHA starts, because somebody else has enabled it."""
        try:
            async with asyncio.timeout(RADIO_TAKE_LIMIT), entry.setup_lock:
                pass
        except TimeoutError:
            raise _Lost(_TOO_SLOW) from None

    async def _async_enable(self, entry: ConfigEntry) -> None:
        """Enable ZHA, and wait for how it starts. If that takes too long, or this is canceled, ZHA is cut off, which makes it close its connection."""
        # Any that are left of an earlier ZHA say nothing about this one. Home Assistant changes the list itself, so this has to be a copy.
        before = list(async_get_platforms(self.hass, ZHA))
        starting = self.hass.async_create_task(self.hass.config_entries.async_set_disabled_by(entry.entry_id, None), f"{DOMAIN} start ZHA")
        try:
            await asyncio.wait([starting], timeout=RADIO_TAKE_LIMIT)
        finally:
            if not starting.done():
                # If it were cut off while it creates its entities, it could not start again until Home Assistant restarts. That part does not take long.
                if all(platform in before for platform in async_get_platforms(self.hass, ZHA)):
                    starting.cancel()
                await asyncio.wait([starting])
        if starting.cancelled():
            raise _Lost(_TOO_SLOW)
        starting.result()

    async def _async_ask(self, entry: ConfigEntry) -> None:
        """Make sure that the radio lets the standby in, and that the primary is still away right before ZHA is enabled."""
        if entry.state is not ConfigEntryState.NOT_LOADED:
            raise _NotAdmitted(REASON_STUCK)
        await self._async_be_let_in(entry)
        await asyncio.sleep(RADIO_PAUSE)
        if self._testing:
            # The primary is up, but its ZHA is not running.
            return
        primary = self._watcher.primary
        probe = await self._async_look(primary) if self._is_wanted() else None
        if probe is None or not self._is_wanted() or primary != self._watcher.primary:
            raise _CalledOff
        if probe.primary_port_open:
            self._note_port_open()
        if probe.primary_port_open or not probe.router_ok:
            raise _CalledOff

    async def _async_be_let_in(self, entry: ConfigEntry) -> None:
        """See whether the radio lets the standby in. In a test, a gate can still take the primary for connected, so the standby goes on trying for a few seconds."""
        began = monotonic()
        # If somebody enables ZHA meanwhile, the radio could drop that for the next probe.
        while entry.disabled_by is not None:
            try:
                await self._async_probe(entry)
            except _Closed:
                if not self._testing or monotonic() - began >= RADIO_FREED_WITHIN:
                    raise
                await asyncio.sleep(RADIO_PAUSE)
            else:
                return

    async def _async_probe(self, entry: ConfigEntry) -> None:
        """See whether the radio lets the standby in, with a connection that sends nothing and so disturbs nobody."""
        address = urlsplit(entry.data["device"]["path"])
        if not address.hostname or not address.port:
            raise _NotAdmitted(_NO_ADDRESS)
        try:
            closed_after = await tcp_closed_after(address.hostname, address.port, RADIO_PROBE)
        except (OSError, UnicodeError) as err:
            raise _NotAdmitted(f"The Zigbee radio at {address.hostname} does not accept a connection from the standby", lasting=False) from err
        if closed_after is None:
            return
        if closed_after <= RADIO_REFUSED_WITHIN:
            raise _Closed(f"The Zigbee radio at {address.hostname} closes a connection from the standby at once: it may be in use, or not allow the standby's address", lasting=False)
        # A radio that drops its first client for a second one lets the standby in, until the primary, which had the radio, connects again.
        raise _Lost(f"The Zigbee radio at {address.hostname} has closed the connection: something else may be using it")

    async def _async_lose(self, reason: str) -> None:
        """ZHA has lost the radio, or could not start with it. Keep it from trying again, and note that as a loss, unless the primary is back: a gate drops the standby for it, often before the next look at its port."""
        self._losing = True
        try:
            async_stop_zha(self.hass)
            is_back = not self._is_wanted()
            if not is_back and await self._watcher.async_port_open(self._watcher.primary):
                is_back = True
                self._note_port_open()
        except Exception:
            _LOGGER.exception("Could not look whether the main server is back after the Zigbee radio was lost")
            is_back = False
        finally:
            self._losing = False
        if is_back:
            _LOGGER.info("The standby does not have the Zigbee radio any more, because the main server is back")
            self._takeover.let_go(monotonic())
        else:
            self._failed(self._takeover.lost, reason)
        self._save()

    @callback
    def _failed(self, note: Callable[[float, str], None], reason: str) -> None:
        """Note a failure in the state machine and in the log."""
        _LOGGER.log(logging.DEBUG if reason == self._logged else logging.WARNING, "The standby does not have the Zigbee radio: %s", reason)
        self._logged = reason
        note(monotonic(), reason)

    @callback
    def _follow(self, entry: ConfigEntry) -> None:
        """Notice when ZHA stops without having been told to."""

        @callback
        def changed() -> None:
            # Not if Lifeboat has let go of the radio.
            if self.holding and entry.state is not ConfigEntryState.LOADED:
                # ZHA has lost the radio and is being reloaded. That is over if the entry is disabled by the time it has stopped, so it does not connect again.
                self._attempt = self.entry.async_create_background_task(self.hass, self._async_lose(_LOST), f"{DOMAIN} loss")

        # It is called once more when ZHA begins to unload, and gone when that is done.
        entry.async_on_unload(entry.async_on_state_change(changed))

    @callback
    def _let_go(self) -> asyncio.Task[bool]:
        """Begin to let go of the radio, unless that is going on already."""
        if not _running(self._letting_go):
            self._letting_go = self.hass.async_create_task(self._async_let_go(), f"{DOMAIN} let go of the radio")
        return self._letting_go

    async def _async_let_go(self) -> bool:
        if self.holding:
            _LOGGER.info("The standby lets go of the Zigbee radio")
        # First, so that what follows does not pass for a loss.
        self._takeover.let_go(monotonic())
        self._save()
        attempt = self._attempt
        if _running(attempt):
            attempt.cancel()
        # Before anything is waited for, because the standby can crash meanwhile, and would start with ZHA enabled.
        stopping = async_stop_zha(self.hass)
        if attempt is not None:
            await asyncio.wait([attempt])
        return await stopping

    @callback
    def _save(self) -> None:
        """Save the counts if they have changed, so that they survive a restart. Called after each step of the state machine, which can also change what the page shows."""
        counts = self._takeover.losses, self._takeover.given_up
        if counts != self._saved and (record := self._watcher.zigbee) is not None:
            self._saved = counts
            self.entry.async_create_task(self.hass, self._watcher.async_set_zigbee(replace(record, losses=counts[0], given_up=counts[1])), f"{DOMAIN} save")
        self._watcher.zigbee_changed()
