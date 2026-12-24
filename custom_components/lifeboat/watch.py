"""Watch the primary and tell the user when it goes down or comes back."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from time import monotonic
from time import time as wall_time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import CONF_AWAY_HINT, CONF_NOTIFY_ACTIONS, DASHBOARD_PATH, DOMAIN, EVALUATE_INTERVAL, NOTIFY_RETRY, ROUTER_PORT
from .outage import Event, OutageDetector, Probe, Status

_LOGGER = logging.getLogger(__name__)

type LifeboatConfigEntry = ConfigEntry[Watcher]


@dataclass(frozen=True)
class Primary:
    """What the primary told us about itself."""

    name: str
    host: str
    port: int
    router_host: str | None = None


def standby_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Where the standby keeps what must survive a restart."""
    return Store(hass, 1, f"{DOMAIN}.standby")


async def tcp_open(host: str, port: int, timeout: float = 5) -> bool:
    """Whether something accepts connections there."""
    try:
        async with asyncio.timeout(timeout):
            _, writer = await asyncio.open_connection(host, port)
    except OSError:  # Includes TimeoutError.
        return False
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    return True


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
        # Wall-clock time of the last change between reachable and down.
        self.since: float | None = None
        # Wall-clock copy of the detector's down_since, which is on the monotonic clock.
        self._down_since: float | None = None
        self._detector = OutageDetector(monotonic())
        self._store = standby_store(hass)
        self._saved: dict[str, Any] | None = None
        self._deliveries: set[asyncio.Task[None]] = set()
        self._listeners: set[Callable[[], None]] = set()
        self._stopped = False

    @property
    def status(self) -> Status:
        return self._detector.status

    async def async_start(self) -> None:
        """Resume from storage and start the evaluation loop."""
        if data := await self._store.async_load():
            self._saved = data
            self.primary = Primary(**data["primary"]) if data["primary"] else None
            self.since = data["since"]
            self._down_since = data["down_since"]
            self._detector = OutageDetector(monotonic(), Status(data["status"]), self._down_since)
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=EVALUATE_INTERVAL)))
        self.entry.async_on_unload(self._stop)

    @callback
    def async_listen(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call the listener after every change of status."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    async def async_hello(self, primary: Primary) -> None:
        self.primary = primary
        await self._async_save()

    async def async_heartbeat(self) -> None:
        await self._async_apply(self._detector.heartbeat(monotonic()))

    @callback
    def async_goodbye(self) -> None:
        self._detector.goodbye(monotonic())

    async def _async_tick(self, _now: datetime | None) -> None:
        if (primary := self.primary) is None:
            return
        port_open, router_ok = await asyncio.gather(tcp_open(primary.host, primary.port), self._async_router_ok(primary))
        # The entry may have been unloaded, or the primary moved, while we were probing.
        if self._stopped or primary != self.primary:
            return
        await self._async_apply(self._detector.evaluate(monotonic(), Probe(port_open, router_ok)))

    async def _async_router_ok(self, primary: Primary) -> bool:
        return not primary.router_host or await tcp_open(primary.router_host, ROUTER_PORT)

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
        for listener in list(self._listeners):
            listener()
        await self._async_save()

    async def _async_save(self) -> None:
        data = {
            "status": self.status.value,
            "down_since": self._down_since,
            "since": self.since,
            "primary": asdict(self.primary) if self.primary else None,
        }
        if data != self._saved:
            self._saved = data
            await self._store.async_save(data)

    @callback
    def _announce(self, event: Event, outage_started: float | None, now: float) -> None:
        """Send one message to every notify action, replacing any that is still being retried."""
        self._cancel_deliveries()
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
        payload = {"title": title, "message": message, "data": {"url": DASHBOARD_PATH, "clickAction": DASHBOARD_PATH}}
        for action in self.entry.options.get(CONF_NOTIFY_ACTIONS, []):
            task = self.entry.async_create_background_task(self.hass, self._async_deliver(action, payload), f"{DOMAIN} {action}")
            self._deliveries.add(task)
            task.add_done_callback(self._deliveries.discard)

    async def _async_deliver(self, action: str, payload: dict[str, Any]) -> None:
        """Call one notify action until it succeeds."""
        domain, _, service = action.partition(".")
        level = logging.WARNING
        while True:
            try:
                await self.hass.services.async_call(domain, service, payload, blocking=True)
                return
            # A notify action can fail in any way its integration likes, and the alert must still get out.
            except Exception as err:  # noqa: BLE001
                _LOGGER.log(level, "Could not notify through %s, retrying every %s seconds: %s", action, NOTIFY_RETRY, err)
                level = logging.DEBUG
            await asyncio.sleep(NOTIFY_RETRY)

    @callback
    def _cancel_deliveries(self) -> None:
        for task in list(self._deliveries):
            task.cancel()

    @callback
    def _stop(self) -> None:
        self._stopped = True
        self._cancel_deliveries()
