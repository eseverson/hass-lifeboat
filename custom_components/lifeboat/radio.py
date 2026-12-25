"""Take over the primary's Zigbee radio while it is down, and let go of it at the first sign that it is back.

The radio serves one controller, and each one resets it when it connects. ZHA connects again at once when it loses the radio, so with ZHA running on both servers neither would work. That is why ZHA is only enabled here in an outage, and disabled as soon as it loses the radio.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from time import monotonic
from typing import Final
from urllib.parse import urlsplit

from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler, ConfigEntryState, UnknownEntry
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, RADIO_CHECK_INTERVAL, RADIO_PAUSE, RADIO_PROBE, RADIO_REFUSED_WITHIN, RADIO_STOP_LIMIT, RADIO_TAKE_LIMIT
from .network import tcp_closed_after
from .outage import Probe, Status
from .takeover import Takeover
from .watch import LifeboatConfigEntry, Watcher
from .zigbee import REASON_OWN_ZHA, ZHA, ZigbeeFailed, _async_load, _entries, async_release_network, async_why_unusable

_LOGGER = logging.getLogger(__name__)

# Why the standby does not have the radio, for the user.
_NO_ENTRY: Final = "The standby has no ZHA entry for the Zigbee network. The main server creates it with the next copy"
_NO_ADDRESS: Final = "The address of the Zigbee radio cannot be read from the ZHA entry on the standby"
_STUCK: Final = "ZHA could not be stopped on the standby, and may still be using the Zigbee radio: restart Home Assistant there"
_LOST: Final = "The connection to the Zigbee radio was lost"
_TOO_SLOW: Final = f"ZHA did not start on the standby within {RADIO_TAKE_LIMIT // 60} minutes"
_FAILED: Final = "The standby could not take over the Zigbee radio: see the log there"


class _NotAdmitted(Exception):
    """The radio was not even reached, so nobody was disturbed. The text is for the user."""


class _Lost(Exception):
    """There was a connection to the radio, which somebody else may have lost for it. The text is for the user."""


class _CalledOff(Exception):
    """The primary may be back, or cannot be seen any more."""


@callback
def _running(task: asyncio.Task[None] | None) -> bool:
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
        self._attempt: asyncio.Task[None] | None = None
        self._letting_go: asyncio.Task[None] | None = None
        self._stopped = False
        # The reason that is in the log already, and whether an error of the checks is.
        self._logged: str | None = None
        self._failing = False

    @property
    def holding(self) -> bool:
        """Whether ZHA runs here with the radio."""
        return self._takeover.holding

    @property
    def warning(self) -> str | None:
        """Why the standby does not get the radio, once that is worth a warning. After a restart it is None at first, also if it has given up."""
        return self._takeover.warning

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

    async def async_let_go(self) -> None:
        """Stop ZHA, whoever has started it. Returns once it is unloaded and its entry disabled. If the outage goes on, the standby takes the radio again once the primary's port has been closed for some minutes."""
        # If the caller is canceled, this goes on.
        await asyncio.shield(self._let_go())

    async def async_try_again(self) -> None:
        """Forget the failures because the user asks for that, and look at once whether the standby may have the radio."""
        self._takeover.try_again(monotonic())
        self._save()
        await self._async_check()

    @callback
    def heard(self) -> None:
        """The primary has spoken, so whatever happened in this outage is over."""
        self._takeover.heard(monotonic())
        self._logged = None
        self._save()
        if self._is_enabled() or _running(self._attempt):
            self._let_go()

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
        if self._watcher.zigbee is not None or _entries(self.hass)[0] is None:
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
        entry, _ = _entries(self.hass)
        return entry is not None and entry.disabled_by is None

    @callback
    def _is_stopping(self) -> bool:
        """Whether ZHA may not have stopped yet, because Lifeboat lets go of the radio or has just lost it."""
        entry, _ = _entries(self.hass)
        return _running(self._letting_go) or (entry is not None and entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS)

    async def _async_check(self) -> None:
        """Look at the network, and act on it."""
        primary, probe = self._watcher.primary, self._watcher.probe
        # As long as the primary is up, what the watch has seen is good enough.
        if self._is_wanted():
            probe = await self._watcher.async_look(primary)
        if not self._stopped and primary == self._watcher.primary:
            self._decide(probe)

    @callback
    def _decide(self, probe: Probe | None) -> None:
        """Take the radio, let go of it, or leave everything as it is. Nothing in here waits, so that two looks at the same time do not lead to two attempts."""
        wanted, enabled = self._is_wanted(), self._is_enabled()
        if enabled or _running(self._attempt):
            if not wanted or probe is None or probe.primary_port_open:
                self._let_go()
            elif not self.holding and not _running(self._attempt):
                # Somebody has enabled it by hand, or the standby crashed while it had the radio.
                if probe.router_ok and not self.given_up:
                    self._try()
                else:
                    self._let_go()
        # The state machine would allow another take until it knows how this one ends.
        if _running(self._attempt) or probe is None:
            return
        # Asked in any case, because this is how it learns of the primary's port and of the time.
        may = self._takeover.may_take(monotonic(), down=wanted and not self._is_stopping(), port_open=probe.primary_port_open, router_ok=probe.router_ok)
        self._save()
        if may:
            self._try()

    @callback
    def _try(self) -> None:
        self._attempt = self.entry.async_create_background_task(self.hass, self._async_attempt(), f"{DOMAIN} takeover")

    async def _async_attempt(self) -> None:
        """Try to get the radio, and note how that ended. If this is canceled, whoever does that takes care of the rest."""
        try:
            entry = await self._async_take()
        except _CalledOff:
            self._takeover.let_go(monotonic())
        except _NotAdmitted as err:
            self._failed(self._takeover.not_admitted, str(err))
        except _Lost as err:
            self._failed(self._takeover.lost, str(err))
        except Exception:
            _LOGGER.exception("Could not take over the Zigbee radio")
            # Nobody knows how far it got.
            self._failed(self._takeover.lost, _FAILED)
        else:
            _LOGGER.info("The standby has taken over the Zigbee radio")
            self._logged = None
            self._takeover.taken(monotonic())
            self._follow(entry)
        self._save()

    async def _async_take(self) -> ConfigEntry:
        """Have ZHA run with the radio, and return its entry. Raises _NotAdmitted, _Lost or _CalledOff."""
        # Comes first, because the copy makes way for theirs, which would be the wrong reason.
        if _entries(self.hass)[1]:
            raise _NotAdmitted(REASON_OWN_ZHA)
        # If this is cut off, that goes on: Home Assistant would take a start of ZHA's component that was cut off for its result until it restarts.
        if reason := await asyncio.shield(self.hass.async_create_task(self._async_why_not(), f"{DOMAIN} copy")):
            raise _NotAdmitted(reason)
        entry, _ = _entries(self.hass)
        if entry is None:
            raise _NotAdmitted(_NO_ENTRY)
        if entry.disabled_by is None:
            await self._async_adopt(entry)
        else:
            await self._async_ask(entry)
            # Up to here, none of ZHA's entities has a state. What has to be known before they get one, as which sensors were on in the copy, belongs here.
            await self._async_enable(entry)
        if entry.state is not ConfigEntryState.LOADED:
            raise _Lost("ZHA could not start with the Zigbee radio" + (f": {entry.reason}" if entry.reason else ""))
        return entry

    async def _async_why_not(self) -> str | None:
        """Why ZHA must not be enabled here, or None if it can be."""
        try:
            # Only once ZHA's component runs, it is known which database it uses. The radio is not contacted for that, unless the entry is enabled already.
            await _async_load(self.hass, start=True)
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
        starting = self.hass.async_create_task(self.hass.config_entries.async_set_disabled_by(entry.entry_id, None), f"{DOMAIN} start ZHA")
        try:
            await asyncio.wait([starting], timeout=RADIO_TAKE_LIMIT)
        finally:
            if not starting.done():
                # If it were cut off while it creates its entities, it could not start again until Home Assistant restarts. That part does not take long.
                if not async_get_platforms(self.hass, ZHA):
                    starting.cancel()
                await asyncio.wait([starting])
        if starting.cancelled():
            raise _Lost(_TOO_SLOW)
        starting.result()

    async def _async_ask(self, entry: ConfigEntry) -> None:
        """Make sure that the radio lets the standby in, and that the primary is still away right before ZHA is enabled."""
        if entry.state is not ConfigEntryState.NOT_LOADED:
            raise _NotAdmitted(_STUCK)
        await self._async_probe(entry)
        await asyncio.sleep(RADIO_PAUSE)
        primary = self._watcher.primary
        probe = await self._watcher.async_look(primary) if self._is_wanted() else None
        if probe is None or probe.primary_port_open or not probe.router_ok or not self._is_wanted() or primary != self._watcher.primary:
            raise _CalledOff

    async def _async_probe(self, entry: ConfigEntry) -> None:
        """See whether the radio lets the standby in, with a connection that sends nothing and so disturbs nobody."""
        address = urlsplit(entry.data["device"]["path"])
        if not address.hostname or not address.port:
            raise _NotAdmitted(_NO_ADDRESS)
        try:
            closed_after = await tcp_closed_after(address.hostname, address.port, RADIO_PROBE)
        except (OSError, UnicodeError) as err:
            raise _NotAdmitted(f"The Zigbee radio at {address.hostname} does not accept a connection from the standby") from err
        if closed_after is None:
            return
        if closed_after <= RADIO_REFUSED_WITHIN:
            raise _NotAdmitted(f"The Zigbee radio at {address.hostname} closes a connection from the standby at once: it may be in use, or not allow the standby's address")
        # A radio that drops its first client for a second one lets the standby in, until the primary, which had the radio, connects again.
        raise _Lost(f"The Zigbee radio at {address.hostname} has closed the connection: something else may be using it")

    @callback
    def _failed(self, note: Callable[[float, str], None], reason: str) -> None:
        """Note a failure in the state machine, and make sure that ZHA does not try again by itself."""
        _LOGGER.log(logging.DEBUG if reason == self._logged else logging.WARNING, "The standby does not have the Zigbee radio: %s", reason)
        self._logged = reason
        note(monotonic(), reason)
        # Nobody waits for this one, and nothing that ends the attempt may end it.
        self.hass.async_create_task(self._async_disable(), f"{DOMAIN} disable ZHA")

    @callback
    def _follow(self, entry: ConfigEntry) -> None:
        """Notice when ZHA stops without having been told to."""

        @callback
        def changed() -> None:
            # Not if Lifeboat has let go of the radio.
            if self.holding and entry.state is not ConfigEntryState.LOADED:
                # ZHA has lost the radio and is being reloaded. That is over if the entry is disabled by the time it has stopped, so it does not connect again.
                self._failed(self._takeover.lost, _LOST)
                self._save()

        # It is called once more when ZHA begins to unload, and gone when that is done.
        entry.async_on_unload(entry.async_on_state_change(changed))

    @callback
    def _let_go(self) -> asyncio.Task[None]:
        """Begin to let go of the radio, unless that is going on already."""
        if not _running(self._letting_go):
            self._letting_go = self.hass.async_create_task(self._async_let_go(), f"{DOMAIN} let go of the radio")
        return self._letting_go

    async def _async_let_go(self) -> None:
        if _running(attempt := self._attempt):
            attempt.cancel()
            await asyncio.wait([attempt])
        if self.holding:
            _LOGGER.info("The standby lets go of the Zigbee radio")
        self._takeover.let_go(monotonic())
        self._save()
        await self._async_disable()

    async def _async_disable(self) -> None:
        """Stop ZHA for good, and return once it has stopped."""
        entry, _ = _entries(self.hass)
        if entry is None:
            return
        was_enabled = entry.disabled_by is None
        try:
            await self.hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
            # If something else has just disabled it, that returns at once, but ZHA may still be stopping.
            async with entry.setup_lock:
                pass
        except UnknownEntry:
            # Deleted in the meantime.
            return
        except Exception:
            _LOGGER.exception("Could not disable ZHA")
        if was_enabled and entry.state is ConfigEntryState.FAILED_UNLOAD:
            _LOGGER.error(_STUCK)

    @callback
    def _save(self) -> None:
        """Save the counts if they have changed, so that they survive a restart. Called after each step of the state machine, which can also change what the page shows."""
        counts = self._takeover.losses, self._takeover.given_up
        if counts != self._saved and (record := self._watcher.zigbee) is not None:
            self._saved = counts
            self.entry.async_create_task(self.hass, self._watcher.async_set_zigbee(replace(record, losses=counts[0], given_up=counts[1])), f"{DOMAIN} save")
        self._watcher.zigbee_changed()
