"""A Zigbee radio on the network, the two servers that want it, and a clock that lets hours of that pass in a moment."""

import asyncio
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from custom_components.lifeboat.watch import Primary, Watcher

if TYPE_CHECKING:
    from .conftest import World

RADIO = "192.0.2.9"
PORT = 6638

# What a radio does with a second connection. The last one is no radio but a gate in front of one, as the owner's router has it.
type Second = Literal["refuse", "drop_first", "accept_both", "silent", "gate"]
SECONDS: tuple[Second, ...] = ("refuse", "drop_first", "accept_both", "silent", "gate")


class Clock:
    """Time that only passes in advance(), and there only once nothing is left to do that does not wait for it. So a day takes seconds, and nothing depends on how fast the computer is."""

    def __init__(self, hass: HomeAssistant, world: World) -> None:
        self._loop = hass.loop
        self._world = world
        self._time = self._loop.time()
        self._jobs: set[asyncio.Future[Any]] = set()
        self._advancing = False

    @property
    def now(self) -> float:
        """The monotonic time as Lifeboat sees it."""
        return self._world.mono

    def __enter__(self) -> Clock:
        self._originals = self._loop.time, self._loop.run_in_executor
        self._loop.time = lambda: self._time
        self._loop.run_in_executor = self._run_in_executor
        # That would take each step of the time for a callback that blocked the loop for as long, and it doubles the time these tests take.
        self._debug = self._loop.get_debug()
        self._loop.set_debug(False)
        return self

    def __exit__(self, *_: object) -> None:
        self._loop.time, self._loop.run_in_executor = self._originals
        self._loop.set_debug(self._debug)

    def _run_in_executor(self, *args: Any) -> asyncio.Future[Any]:
        job = self._originals[1](*args)
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)
        return job

    async def settle(self) -> None:
        """Let everything happen that does not wait for the time, work in other threads included."""
        await asyncio.sleep(0)
        while self._loop._ready or self._jobs:
            if self._loop._ready:
                await asyncio.sleep(0)
            else:
                await asyncio.wait(self._jobs, return_when=asyncio.FIRST_COMPLETED)

    async def advance(self, seconds: float) -> None:
        """Let time pass, from one thing that is due to the next."""
        assert not self._advancing, "Two at a time would wait for each other forever"
        self._advancing = True
        end = self._time + seconds
        await self.settle()
        while (due := min((timer.when() for timer in self._loop._scheduled if not timer.cancelled()), default=end + 1)) <= end:
            self._set(max(due, self._time))
            await self.settle()
        self._set(end)
        self._advancing = False

    async def until(self, happened: Callable[[], Any], limit: float = 60) -> float:
        """Let time pass until something has happened, and return how long that took."""
        start = self._time
        while not happened():
            assert self._time - start < limit, "It has not happened"
            await self.advance(0.25)
        return self._time - start

    async def run[T](self, work: Coroutine[Any, Any, T], limit: float = 60) -> T:
        """Let time pass until something is done, and return what came of it."""
        task = asyncio.ensure_future(work)
        await self.until(task.done, limit)
        return task.result()

    def _set(self, time: float) -> None:
        passed = time - self._time
        self._time = time
        self._world.mono += passed
        self._world.wall += passed


class Connection:
    """One client's connection to the radio."""

    def __init__(self, radio: FakeRadio, who: str) -> None:
        self.radio = radio
        self.who = who
        self.sent = False
        # Set once it is of no more use: the radio has closed it, or somebody else has reset the radio.
        self.lost = asyncio.Event()

    def close(self) -> None:
        """The client hangs up."""
        if self in self.radio.open:
            self.radio.open.remove(self)
            self.radio.somebody_left()

    def drop(self) -> None:
        """The radio hangs up."""
        self.close()
        self.lost.set()

    async def start(self) -> None:
        """What ZHA does with a new connection: it always resets the radio, up to three times if there is no answer. Raises an OSError if that comes to nothing."""
        for _ in range(3):
            # A radio may do that by itself.
            await self._stay(2)
            if self.radio.reset(self):
                break
            await self._stay(2.5)
        else:
            raise TimeoutError
        # The settings, and the start of the network.
        await self._stay(self.radio.takes)

    async def _stay(self, seconds: float) -> None:
        try:
            async with asyncio.timeout(seconds):
                await self.lost.wait()
        except TimeoutError:
            return
        raise ConnectionResetError


class FakeRadio:
    """A network radio that serves one controller, and does one of several things with a second one.

    The gate accepts a second connection and closes it before anything reaches the radio, whoever that is from. The place of a client that has left stays taken for a moment. It also watches the primary's web port: when that opens after an outage, it drops the standby.
    """

    def __init__(self, second: Second, now: Callable[[], float]) -> None:
        self.second = second
        self._now = now
        self.open: list[Connection] = []
        # When a controller has connected, and which one. Lifeboat's silent probe is none, because it disturbs nobody.
        self.connections: list[tuple[float, str]] = []
        # How often somebody has come while another one was still connected.
        self.clashes = 0
        # When there was a silent probe.
        self.probes: list[float] = []
        # How long the radio needs to be ready after a reset.
        self.takes = 2.0
        # Replaces what it does with a probe: how long until it closes the connection, or an error instead of one.
        self.probed: float | OSError | None = None
        # How long the gate needs to notice that the primary's web port has opened. It looks every 2 s, and takes the port for closed after three looks in vain.
        self.notices = 1.0
        # How long the gate keeps the place of a client that has left.
        self.holds = 0.5
        self._left_at: float | None = None
        self._closed_at: float | None = None
        self._noticing: asyncio.TimerHandle | None = None

    @property
    def users(self) -> list[str]:
        """The controllers that are connected."""
        return [connection.who for connection in self.open if connection.sent]

    def since(self, time: float, who: str = "standby") -> int:
        """How often a controller has connected since then."""
        return len([when for when, connected in self.connections if connected == who and when >= time])

    def somebody_left(self) -> None:
        self._left_at = self._now()

    @property
    def is_taken(self) -> bool:
        """Whether the gate has no place for another client."""
        return self.second == "gate" and (bool(self.open) or (self._left_at is not None and self._now() - self._left_at < self.holds))

    @property
    def forgets_after(self) -> float:
        """How long it keeps the connection of a controller that has lost its power."""
        return 27 if self.second == "gate" else 60

    def port_changed(self, is_open: bool) -> None:
        """The primary's web port has opened or closed."""
        if not is_open:
            self._closed_at = self._now()
            if self._noticing is not None:
                self._noticing.cancel()
        elif self.second == "gate" and self._closed_at is not None and self._now() - self._closed_at >= 6:
            self._noticing = asyncio.get_running_loop().call_later(self.notices, self._drop_standby)

    def _drop_standby(self) -> None:
        for connection in list(self.open):
            if connection.who != "primary":
                connection.drop()

    def connect(self, who: str) -> Connection:
        """Connect as the TCP server of the radio has it."""
        self.clashes += bool(self.open)
        if self.open and self.second == "refuse":
            raise ConnectionRefusedError
        if self.second == "drop_first":
            for other in list(self.open):
                other.drop()
        connection = Connection(self, who)
        if self.is_taken:
            connection.drop()
        else:
            self.open.append(connection)
        return connection

    def reset(self, connection: Connection) -> bool:
        """A controller resets the radio, and has an answer if this returns True. Every other controller takes that for a loss."""
        if not connection.sent:
            connection.sent = True
            self.connections.append((self._now(), connection.who))
        if self.second == "silent" and self.open[0] is not connection:
            return False
        for other in self.open:
            if other is not connection and not isinstance(other, _Probe):
                other.lost.set()
        return True

    async def open_connection(self, host: str, port: int) -> tuple[asyncio.StreamReader, _Probe]:
        """In place of asyncio.open_connection, which Lifeboat uses to see whether the radio lets it in. ZHA has ways of its own."""
        assert (host, port) == (RADIO, PORT)
        self.probes.append(self._now())
        self.clashes += bool(self.open)
        if isinstance(self.probed, OSError):
            raise self.probed
        if self.open and self.second == "refuse":
            raise ConnectionRefusedError
        if self.second == "drop_first":
            for other in list(self.open):
                other.drop()
        probe = _Probe(self)
        if self.is_taken:
            probe.drop()
            return probe.reader, probe
        self.open.append(probe)
        if self.probed is not None:
            asyncio.get_running_loop().call_later(self.probed, probe.drop)
        return probe.reader, probe


class _Probe(Connection):
    """A connection that sends nothing. It stands in for the asyncio.StreamWriter as well."""

    def __init__(self, radio: FakeRadio) -> None:
        super().__init__(radio, "probe")
        self.reader = asyncio.StreamReader()

    def drop(self) -> None:
        super().drop()
        self.reader.feed_eof()

    async def wait_closed(self) -> None:
        pass


class Hosts(set[str]):
    """The hosts that answer. The gate has to know when the primary is among them."""

    def __init__(self, hosts: set[str], radio: FakeRadio) -> None:
        super().__init__(hosts)
        self._radio = radio

    def add(self, host: str) -> None:
        if host == "primary.test" and host not in self:
            self._radio.port_changed(True)
        super().add(host)

    def discard(self, host: str) -> None:
        if host == "primary.test" and host in self:
            self._radio.port_changed(False)
        super().discard(host)


class FakeZHA:
    """ZHA on one of the servers. The component is Home Assistant's own, except for what uses the radio: these two take the place of its async_setup_entry and async_unload_entry."""

    def __init__(self, radio: FakeRadio, who: str = "standby") -> None:
        self.radio = radio
        self.who = who
        # How often it was started.
        self.starts = 0
        # Before it connects, it loads quirks and its database.
        self.loads = 3.0
        # After it has connected, it creates its entities.
        self.creates = 1.0
        self.unloads = 0.5
        self.hangs = False
        self.error: Exception | None = None

    async def setup_entry(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.starts += 1
        await asyncio.sleep(self.loads)
        try:
            connection = self.radio.connect(self.who)
        except OSError as err:
            raise ConfigEntryNotReady from err
        try:
            await connection.start()
            if self.hangs:
                await asyncio.Event().wait()
        except OSError as err:
            connection.close()
            raise ConfigEntryNotReady from err
        except asyncio.CancelledError:
            # The real one closes the connection then too.
            connection.close()
            raise
        entry.async_on_unload(connection.close)
        if self.error:
            raise self.error

        async def watch() -> None:
            await connection.lost.wait()
            # Exactly this is what the real one does: it reconnects at once.
            hass.config_entries.async_schedule_reload(entry.entry_id)

        entry.async_create_background_task(hass, watch(), "connection to the radio")
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.BINARY_SENSOR])

    async def setup_platform(self, *_: object) -> None:
        """Takes the place of async_setup_entry of ZHA's binary sensors."""
        await asyncio.sleep(self.creates)

    async def unload_entry(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        await asyncio.sleep(self.unloads)
        await hass.config_entries.async_unload_platforms_or_raise(entry, [Platform.BINARY_SENSOR])


class FakePrimary:
    """The main server: its web port, its heartbeats, and its ZHA, which is never told anything about the standby."""

    def __init__(self, world: World, radio: FakeRadio, watcher: Callable[[], Watcher | None]) -> None:
        self._world = world
        self._radio = radio
        self._watcher = watcher
        self._zha: asyncio.Task[None] | None = None
        self._lifeboat: asyncio.Task[None] | None = None
        self._booting: asyncio.Task[None] | None = None
        self._connection: Connection | None = None
        self.seen = True
        # How often its ZHA has lost the radio while it was running.
        self.losses = 0
        # When its Lifeboat greets the standby after the web port has opened, or None if it never does.
        self.speaks_after: float | None = 20
        # How long its ZHA takes to connect again after a loss.
        self.reconnects_after = 1.0

    @property
    def has_radio(self) -> bool:
        """Whether its ZHA works."""
        return self._radio.users == ["primary"] and self._connection is not None and not self._connection.lost.is_set()

    def boot(self) -> None:
        """Start Home Assistant. The web port is open before ZHA starts."""
        self.seen = True
        self._world.open_hosts.add("primary.test")
        self._booting = asyncio.create_task(self._boot())

    def crash(self) -> None:
        """The power goes. Nobody closes the connection to the radio, which finds out by itself after a while."""
        self.stop()
        self._world.open_hosts.discard("primary.test")
        if self._connection is not None:
            asyncio.get_running_loop().call_later(self._radio.forgets_after, self._connection.close)

    def vanish(self) -> None:
        """It keeps running, with the radio, but a fault in the network separates it from the standby, while both still reach the router and the radio."""
        self.seen = False
        self._world.open_hosts.discard("primary.test")

    def stop(self) -> None:
        for task in (self._booting, self._zha, self._lifeboat):
            if task is not None:
                task.cancel()

    def release(self) -> None:
        """Its ZHA is unloaded, while everything else goes on."""
        self._zha.cancel()
        self._connection.close()

    def resume(self) -> None:
        """Its ZHA is set up again."""
        self._zha = asyncio.create_task(self._run_zha())

    async def greet(self) -> None:
        if (watcher := self._watcher()) is not None and self.seen:
            await watcher.async_hello(Primary("noir", "primary.test", 8123, "router.test"))

    async def beat(self) -> None:
        if (watcher := self._watcher()) is not None and self.seen:
            await watcher.async_heartbeat()

    async def _boot(self) -> None:
        if self.speaks_after is not None:
            self._lifeboat = asyncio.create_task(self._run_lifeboat(self.speaks_after))
        await asyncio.sleep(8)
        self._zha = asyncio.create_task(self._run_zha())

    async def _run_lifeboat(self, speaks_after: float) -> None:
        await asyncio.sleep(speaks_after)
        await self.greet()
        while True:
            await self.beat()
            await asyncio.sleep(30)

    async def _run_zha(self) -> None:
        tries = 0
        while True:
            try:
                self._connection = self._radio.connect("primary")
                try:
                    await self._connection.start()
                except OSError:
                    self._connection.close()
                    raise
            except OSError:
                # As Home Assistant does for an integration that is not ready.
                await asyncio.sleep(min(5 * 2**tries, 600))
                tries += 1
                continue
            tries = 0
            await self._connection.lost.wait()
            self.losses += 1
            self._connection.close()
            await asyncio.sleep(self.reconnects_after)
