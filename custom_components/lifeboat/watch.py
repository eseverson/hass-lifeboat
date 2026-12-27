"""Watch the primary and tell the user when it goes down or comes back."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from time import monotonic
from time import time as wall_time
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.importlib import async_import_module
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import CONF_AWAY_HINT, CONF_NOTIFY_ACTIONS, DOMAIN, DOWN_AFTER, EVALUATE_INTERVAL, REASON_NO_COPY, REASON_NO_RADIO, ROUTER_PORT
from .network import tcp_open
from .outage import Event, OutageDetector, Probe, Status
from .outbox import OUTAGE, Outbox, compose
from .storage import async_save

if TYPE_CHECKING:
    from .radio import Radio
    from .safety import SafetyWatch

_LOGGER = logging.getLogger(__name__)

type LifeboatConfigEntry = ConfigEntry[Watcher]

NO_ACTION = "No notify action is chosen on the standby: choose one there in the Lifeboat options"


_SAFETY_BROKEN = "The alerts about leaks, smoke and gas do not work"
NO_SAFETY = "The alerts about leaks, smoke and gas could not be started on the standby: see the log there"


class AlertNotAccepted(Exception):
    """A test alert did not get through. The user gets to read the text."""


@dataclass(frozen=True)
class Primary:
    """What the primary told us about itself."""

    name: str
    host: str
    port: int
    router_host: str | None = None
    # Home Assistant's ID of that instance. A restored backup has the same one, and an older version of Lifeboat does not send it.
    instance_id: str | None = None


_PRIMARY = vol.Schema({vol.Required("name"): str, vol.Required("host"): str, vol.Required("port"): int, vol.Optional("router_host"): vol.Any(str, None), vol.Optional("instance_id"): vol.Any(str, None)}, extra=vol.REMOVE_EXTRA)


def _load_primary(stored: Any) -> Primary | None:
    """The stored primary. Without it, the next heartbeat is refused, and the primary says hello again."""
    if stored is None:
        return None
    try:
        return Primary(**_PRIMARY(stored))
    except vol.Invalid as err:
        _LOGGER.warning("The record of the main server cannot be read, so there is no outage alert until it is in contact again: %s", err)
        return None


@dataclass(frozen=True)
class ZigbeeRecord:
    """What the standby knows about its copy of the primary's Zigbee network."""

    # The ID of the ZHA entry that Lifeboat created here. The primary's has the same one.
    entry_id: str
    # Wall-clock time at which the copy was made. 0 while the first one is being stored.
    made: float
    # When a takeover last worked, by device, on the wall clock.
    proven: dict[str, float] = field(default_factory=dict)
    # How often the radio was lost in this outage, and whether the standby has given up on it.
    losses: int = 0
    given_up: bool = False
    # The paths of all databases here that have the key of the primary's network in them, or may have. None if that is not known.
    copies: list[str] | None = None


_ZIGBEE = vol.Schema(
    {
        vol.Required("entry_id"): str,
        vol.Required("made"): vol.Coerce(float),
        vol.Optional("proven"): {str: vol.Coerce(float)},
        vol.Optional("losses"): int,
        vol.Optional("given_up"): bool,
        vol.Optional("copies"): vol.Any([str], None),
    },
    extra=vol.REMOVE_EXTRA,
)


def _load_zigbee(stored: Any) -> ZigbeeRecord | None:
    """The stored record of the Zigbee network. Without it, the next copy counts as the first one."""
    if stored is None:
        return None
    try:
        return ZigbeeRecord(**_ZIGBEE(stored))
    except vol.Invalid as err:
        _LOGGER.warning("The record of the Zigbee network cannot be read, so the standby does not take it over until the main server has sent it again: %s", err)
        return None


def standby_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Where the standby keeps what must survive a restart."""
    return Store(hass, 1, f"{DOMAIN}.standby")


async def async_router_answers(host: str) -> bool:
    """Whether the router can be reached, judged by its DNS port."""
    return await tcp_open(host, ROUTER_PORT)


def _status(stored: str) -> Status:
    """The status saved before a restart. One that this version does not have, as "waiting" from an early one, must not end the watch over a primary that was heard from."""
    try:
        return Status(stored)
    except ValueError:
        return Status.UP


def _duration(seconds: float) -> str:
    """Spell out how long an outage lasted."""
    hours, minutes = divmod(max(1, round(seconds / 60)), 60)
    return " ".join(f"{count} {unit}{'s' if count != 1 else ''}" for count, unit in ((hours, "hour"), (minutes, "minute")) if count)


class Watcher:
    """Run the outage detector against the clock and the network, and act on what it says."""

    def __init__(self, hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.primary: Primary | None = None
        # Whether the page is there. Replaced by the page, which nothing here depends on.
        self.has_page: Callable[[], bool] = lambda: False
        # The entities the primary shares, in the order the page lists them.
        self.shown: list[str] = []
        # The config entries that Lifeboat created here. Only these are deleted when the primary takes a device back.
        self.created: list[str] = []
        # The copy of the primary's Zigbee network, if there is one.
        self.zigbee: ZigbeeRecord | None = None
        # Whether the sensor that shows the status could be added.
        self.has_sensor = False
        # What takes over the Zigbee radio. Nothing here depends on it, and it is None if it could not be started.
        self.radio: Radio | None = None
        # The safety sensors that have turned on since the primary was last heard from: those of which this has not been said yet, and those of which it has, but not that they are off again.
        self.noted: list[str] = []
        self.announced: list[str] = []
        # Wall-clock time of the last change between reachable and down.
        self.since: float | None = None
        # Wall-clock copy of the detector's down_since, which is on the monotonic clock.
        self._down_since: float | None = None
        self._detector = OutageDetector(monotonic())
        # When the primary was last heard from, on the monotonic clock. None since this start or its latest goodbye.
        self._heard: float | None = None
        # The latest connection that has sent a heartbeat, by number, and when an earlier one last did so after it. The primary only ever uses its latest one, so that must have been another server with the same ID.
        self._newest = 0
        self._doubled: float | None = None
        self._store = standby_store(hass)
        self.outbox = Outbox(hass, entry, self._async_save)
        # What announces leaks, smoke and gas. Nothing here depends on it, and it is None if it could not be loaded.
        self.safety: SafetyWatch | None = None
        self._saved: dict[str, Any] | None = None
        # What the last look at the network found. None until this primary has been looked for.
        self._probe: Probe | None = None
        self._listeners: set[Callable[[], None]] = set()
        # What the listeners were last told about.
        self._notified: tuple[Any, ...] | None = None
        # The same for what the page says about Zigbee.
        self._zigbee_listeners: set[Callable[[], None]] = set()
        self._zigbee_notified: tuple[Any, ...] | None = None
        self._stopped = False

    @property
    def status(self) -> Status:
        return self._detector.status

    @property
    def visible_status(self) -> Status:
        """What the user is shown. UP takes a recent heartbeat: the detector keeps it where it concludes nothing, as without the router or after a goodbye. An outage and a broken link stay until the primary is heard from."""
        if self.status in (Status.DOWN, Status.LINK_BROKEN):
            return self.status
        return Status.UP if self._heard is not None and monotonic() - self._heard < DOWN_AFTER else Status.UNKNOWN

    @property
    def probe(self) -> Probe | None:
        """What the last regular look at the network found, or None if this primary has not been looked for yet."""
        return self._probe

    @property
    def zigbee_problem(self) -> str | None:
        """Why the Zigbee devices cannot be controlled from here while the primary is down, once that is worth a warning. It says nothing about whether there are any."""
        if self.radio is None:
            return REASON_NO_RADIO
        return REASON_NO_COPY if self.zigbee is None else self.radio.warning

    @property
    def alert_problems(self) -> list[str] | None:
        """Why an outage of the primary would not be announced, or would be announced without one, for the user of the primary. Only true while heartbeats arrive: they prove that the network is fine. None if that cannot be told yet."""
        # While this server starts, an action that will be there may still be missing.
        if self._probe is None or self.hass.state is not CoreState.running:
            return None
        actions = self.entry.options.get(CONF_NOTIFY_ACTIONS, [])
        problems = [] if actions else [NO_ACTION]
        if self._doubled is not None and monotonic() - self._doubled < DOWN_AFTER:
            problems.append(
                f"Two servers report to the standby as {self.primary.name}, as when a copy of it was restored from a backup and is running too. While one of them runs, the standby does not notice that the other is down: switch the copy off, or disable Lifeboat on it. Do not remove the labels there, because that would unpair your devices"
            )
        problems += [f"The action {action} does not exist on the standby: choose another one there in the Lifeboat options" for action in actions if not self.hass.services.has_service(*action.split(".", 1))]
        if self.safety is None:
            problems.append(NO_SAFETY)
        if not self._probe.router_ok:
            problems.append(
                f"The router address {self.primary.router_host} does not answer the standby on port {ROUTER_PORT}, and without that answer the standby takes no silence for an outage: correct it, or leave it empty, by reconfiguring Lifeboat on the main server"
            )
        if not self._probe.primary_port_open:
            problems.append(
                f"The main server does not answer the standby at {self.primary.host} on port {self.primary.port}, so any longer silence would pass for an outage: correct its address by reconfiguring Lifeboat there"
            )
        return problems

    async def async_load(self) -> dict[str, Any] | None:
        """Resume from storage, and return what was there."""
        if data := await self._store.async_load():
            self._saved = data
            self.primary = _load_primary(data["primary"])
            self.since = data["since"]
            self.shown = data.get("shown", [])
            self.created = data.get("created", [])
            self.zigbee = _load_zigbee(data.get("zigbee"))
            self.noted = data.get("noted", [])
            self.announced = data.get("announced", [])
            self._down_since = data["down_since"]
            self._detector = OutageDetector(monotonic(), _status(data["status"]), self._down_since)
        return data

    async def async_start(self) -> None:
        """Resume from storage and start the evaluation loop."""
        data = await self.async_load()
        self._notified = self._listened_to()
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=EVALUATE_INTERVAL)))
        self.entry.async_on_unload(self._stop)
        if data:
            self.outbox.resume(data)
        await self._async_add_safety()

    @callback
    def async_listen(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call the listener after every change of status, of the primary or of what is shown."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def async_listen_zigbee(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call the listener after every change of what the page says about Zigbee: who has the radio, why the standby does not, and how old the copy is."""
        self._zigbee_listeners.add(listener)
        return lambda: self._zigbee_listeners.discard(listener)

    @callback
    def is_other(self, instance_id: str | None) -> bool:
        """Whether this ID is that of another server than the primary. One that does not say its ID has an older version, and may be the primary."""
        return None not in (instance_id, self.primary and self.primary.instance_id) and instance_id != self.primary.instance_id

    async def async_hello(self, primary: Primary) -> None:
        """Remember the primary. Whether it may be the primary has been decided before."""
        if self.is_other(primary.instance_id):
            # Neither an outage of the previous one nor its return is news about this one.
            self._detector = OutageDetector(monotonic())
            self.since = self._down_since = self._heard = self._doubled = None
        elif primary.instance_id is None and self.primary is not None:
            primary = replace(primary, instance_id=self.primary.instance_id)
        if primary != self.primary:
            self._probe = None
        self.primary = primary
        self._tell_safety(lambda safety: safety.heard())
        # It has a new connection, so nobody waits for the result of a test any more.
        self._end_test()
        self._radio_heard()
        self._notify()
        await self._async_save()

    async def async_set_shown(self, shown: list[str]) -> None:
        self.shown = list(shown)
        self._tell_safety(lambda safety: safety.shown_changed())
        self._notify()
        await self._async_save()

    async def async_set_created(self, created: list[str]) -> None:
        self.created = list(created)
        await self._async_save()

    async def async_set_zigbee(self, record: ZigbeeRecord | None) -> None:
        self.zigbee = record
        self.zigbee_changed()
        await self._async_save()

    @callback
    def zigbee_changed(self) -> None:
        """Call the listeners for Zigbee, unless nothing has changed for them. The takeover must not depend on them.

        The others are not called. This can happen when heartbeats are overdue but the watch has not looked yet whether that is an outage, and the sensor would become unknown in between.
        """
        radio = (self.radio.holding, self.radio.given_up) if self.radio else None
        if (current := (radio, self.zigbee_problem, self.zigbee and self.zigbee.made)) == self._zigbee_notified:
            return
        self._zigbee_notified = current
        for listener in list(self._zigbee_listeners):
            self._safely(listener, "The page may be out of date about Zigbee")

    @callback
    def set_alarms(self, noted: list[str], announced: list[str]) -> None:
        """Remember the alarms, and save them along with the messages about them."""
        self.noted, self.announced = noted, announced
        self.entry.async_create_task(self.hass, self._async_save(), f"{DOMAIN} save")

    async def async_heartbeat(self, connection: int = 0) -> None:
        """Note a sign of life. The connections of the primary are numbered in the order in which they said hello."""
        self._heard = monotonic()
        if connection < self._newest:
            self._doubled = self._heard
        self._newest = max(self._newest, connection)
        self._tell_safety(lambda safety: safety.heard())
        self._radio_heard()
        await self._async_apply(self._detector.heartbeat(self._heard))

    @callback
    def async_goodbye(self) -> None:
        self._detector.goodbye(monotonic())
        self._heard = None
        self._tell_safety(lambda safety: safety.heard())
        # After a restart, its ZHA wants the radio before Lifeboat says hello.
        self._end_test()
        self._notify()

    async def _async_tick(self, _now: datetime | None) -> None:
        if (primary := self.primary) is None:
            return
        port_open, router_ok = await asyncio.gather(self.async_port_open(primary), self.async_router_ok(primary))
        # The entry may have been unloaded, or the primary moved, while we were probing.
        if self._stopped or primary != self.primary:
            return
        self._probe = Probe(port_open, router_ok)
        await self._async_apply(self._detector.evaluate(monotonic(), self._probe))

    async def async_port_open(self, primary: Primary) -> bool:
        """Whether the web port of the primary's Home Assistant answers right now."""
        return await tcp_open(primary.host, primary.port)

    async def async_router_ok(self, primary: Primary) -> bool:
        """Whether the router answers right now. Without it, a primary that does not answer may be fine."""
        return not primary.router_host or await async_router_answers(primary.router_host)

    async def _async_apply(self, event: Event | None) -> None:
        """Follow the detector: keep wall-clock times, alert, and save."""
        now = wall_time()
        outage_started = self._down_since
        if event is Event.WENT_DOWN:
            self._down_since = self.since = now - (monotonic() - self._detector.down_since)
        elif self._detector.down_since is None:
            self._down_since = None
            if self.status is not Status.UNKNOWN and (self.since is None or outage_started is not None):
                self.since = now
        # Alert before any await, so a change that arrives meanwhile cannot be announced first and then overtaken by this one.
        if event is not None:
            self._announce(event, outage_started, now)
        if event is Event.WENT_DOWN:
            self._tell_safety(lambda safety: safety.went_down())
        self._notify()
        await self._async_save()

    @callback
    def _safely(self, call: Callable[[], None], problem: str) -> None:
        """Call into what the outage alert has to work without: the safety alerts, and the Zigbee takeover."""
        try:
            call()
        except Exception:
            _LOGGER.exception("%s. Outages are announced all the same", problem)

    async def _async_add_safety(self) -> None:
        """Follow the safety sensors if possible. That takes what knows the devices, which an update of Home Assistant can break."""
        try:
            safety = await async_import_module(self.hass, f"{__package__}.safety")
            self.safety = safety.SafetyWatch(self.hass, self.entry, self, self.outbox)
        except Exception:
            _LOGGER.exception("%s. Outages are announced all the same", _SAFETY_BROKEN)
            return
        self._tell_safety(lambda safety: safety.start())

    @callback
    def _tell_safety(self, news: Callable[[SafetyWatch], None]) -> None:
        if (safety := self.safety) is not None:
            self._safely(lambda: news(safety), _SAFETY_BROKEN)

    @callback
    def _radio_heard(self) -> None:
        """Pass on a sign of life by the primary, which ends a takeover."""
        if self.radio is not None:
            self._safely(self.radio.heard, "The Zigbee takeover does not work")

    @callback
    def _end_test(self) -> None:
        """End a test of the Zigbee takeover, if there is one."""
        if self.radio is not None:
            self._safely(self.radio.end_test, "The Zigbee takeover does not work")

    def _listened_to(self) -> tuple[Any, ...]:
        return self.status, self.visible_status, self.since, self.primary, tuple(self.shown)

    @callback
    def _notify(self) -> None:
        """Call the listeners, unless nothing they read has changed."""
        if (current := self._listened_to()) == self._notified:
            return
        self._notified = current
        for listener in list(self._listeners):
            listener()

    async def _async_save(self) -> None:
        data = {
            "status": self.status.value,
            "down_since": self._down_since,
            "since": self.since,
            "primary": asdict(self.primary) if self.primary else None,
            "shown": self.shown,
            "created": self.created,
            "zigbee": asdict(self.zigbee) if self.zigbee else None,
            "noted": self.noted,
            "announced": self.announced,
            **self.outbox.stored(),
        }
        if data != self._saved:
            self._saved = data
            await async_save(self._store, data)

    @callback
    def _announce(self, event: Event, outage_started: float | None, now: float) -> None:
        """Send one message to every notify action, replacing any about the primary that is still being retried."""
        name = self.primary.name
        match event:
            case Event.WENT_DOWN:
                clock = dt_util.as_local(dt_util.utc_from_timestamp(self._down_since)).strftime("%H:%M")
                title = f"{name} is down"
                message = f"No contact since {clock}. Tap to control the essentials. {self.entry.options.get(CONF_AWAY_HINT, '')}".rstrip()
            case Event.CAME_BACK:
                title = f"{name} is back"
                message = f"It was down for {_duration(now - outage_started)}."
            case Event.LINK_BROKE:
                title = f"Lifeboat lost contact with {name}"
                message = f"{name} still answers, but Lifeboat has stopped reporting. Outage alerts may not work."
            case Event.LINK_RESTORED:
                title = "Lifeboat is working again"
                message = f"Contact with {name} is restored."
        self.outbox.send(OUTAGE, compose(title, message), replace=True)

    async def async_test_alert(self) -> None:
        """Send a message that says it is a test through every notify action, as an alert would be. Once, and beside an alert that is still being sent: that one is neither replaced nor held up."""
        if not self.entry.options.get(CONF_NOTIFY_ACTIONS):
            raise AlertNotAccepted(NO_ACTION)
        payload = compose("Lifeboat test alert", f"This is only a test. In an outage, tap a message like this one to control the essentials. {self.entry.options.get(CONF_AWAY_HINT, '')}".rstrip())
        if failed := await self.outbox.async_try(payload):
            raise AlertNotAccepted("; ".join(failed))

    @callback
    def _stop(self) -> None:
        self._stopped = True
        self.outbox.stop()


@callback
def async_get_watcher(hass: HomeAssistant, *, starting: bool = False) -> Watcher | None:
    """The watcher of the running standby role, if this instance has it. With starting, also while Lifeboat is being set up or unloaded, when the takeover may be at work already."""
    entries = hass.config_entries.async_entries(DOMAIN) if starting else hass.config_entries.async_loaded_entries(DOMAIN)
    return next((data for entry in entries if isinstance(data := getattr(entry, "runtime_data", None), Watcher)), None)
