"""Tests for taking over the Zigbee radio and letting go of it. ZHA's component is Home Assistant's own; the radio, the primary and the time are simulated."""

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant, ServiceCall, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_platform import EntityPlatform, async_get_platforms
from homeassistant.setup import async_set_domains_to_be_loaded, async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_test_home_assistant, mock_component

from custom_components.lifeboat.const import CALL_TIMEOUT, PROTOCOL, RADIO_FREE_LIMIT, RADIO_FREE_TIMEOUT
from custom_components.lifeboat.keeper import Keeper
from custom_components.lifeboat.link import StandbyError, StandbyUnavailable
from custom_components.lifeboat.outage import Probe, Status
from custom_components.lifeboat.radio import Radio
from custom_components.lifeboat.watch import Watcher
from custom_components.lifeboat.zigbee import REASON_OWN_ZHA, async_prepare, pack, store

from .conftest import World
from .fake_zigbee import SECONDS, Clock, FakePrimary, FakeRadio, FakeZHA, Hosts, Second
from .test_zigbee import DATA, ENTRY_ID, OPTIONS, db, network

STORE = "lifeboat.standby"
HOUR = 3600
LEAK = "binary_sensor.kitchen_sink_water"
NO_ROUTER = "The router does not answer, so the standby cannot tell whether the main server is still down"
PORT_OPEN = "The main server may be starting again, so the standby leaves the Zigbee radio to it"


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """A folder of its own for each test, because the database goes there."""
    return hass_tmp_config_dir


@pytest.fixture(autouse=True)
def usb() -> Iterator[None]:
    """Keep ZHA from looking at what is plugged into the computer that runs the tests."""
    with patch("homeassistant.components.usb.scan_serial_ports", return_value=[]), patch("homeassistant.components.usb.utils.scan_serial_ports", return_value=[]):
        yield


@pytest.fixture
def database(hass: HomeAssistant) -> Path:
    return Path(hass.config.path("zigbee.db"))


@pytest.fixture
def second() -> Second:
    """What the radio does with a second connection, unless a test says otherwise. This is what the owner's does."""
    return "accept_both"


class Line:
    """The primary's connection to the standby. Without a network in between, because that would not follow the simulated time."""

    user = SimpleNamespace(is_admin=True)

    def __init__(self) -> None:
        self._answers: list[asyncio.Future[dict[str, Any]]] = []
        # What Home Assistant calls when the connection is closed.
        self.subscriptions: dict[Any, Any] = {}

    def expect(self) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        """The number of the next command, and what will be its answer."""
        self._answers.append(asyncio.get_running_loop().create_future())
        return len(self._answers) - 1, self._answers[-1]

    def send_result(self, number: int, result: dict[str, Any]) -> None:
        # The primary may have stopped waiting.
        if not self._answers[number].done():
            self._answers[number].set_result(result)

    def send_error(self, number: int, code: str, message: str) -> None:
        self.send_result(number, {"code": code, "message": message})


@dataclass
class Scene:
    """A house with two servers and one radio."""

    hass: HomeAssistant
    clock: Clock
    radio: FakeRadio
    zha: FakeZHA
    lifeboat: MockConfigEntry
    # Titles of the messages on the phone, with the time.
    phone: list[tuple[float, str]]
    primary: FakePrimary = None
    line: Line = field(default_factory=Line)

    @property
    def watcher(self) -> Watcher | None:
        return self.lifeboat.runtime_data if self.lifeboat.state is ConfigEntryState.LOADED else None

    @property
    def runner(self) -> Radio:
        return self.watcher.radio

    @property
    def entry(self) -> Any:
        """ZHA's on the standby."""
        return self.hass.config_entries.async_get_entry(ENTRY_ID)

    @property
    def is_off(self) -> bool:
        """Whether ZHA does not run on the standby, and will not by itself."""
        return self.entry.disabled_by is ConfigEntryDisabler.USER and self.entry.state is ConfigEntryState.NOT_LOADED

    @property
    def titles(self) -> list[str]:
        return [title for _, title in self.phone]

    async def outage(self) -> None:
        """The primary crashes, and the standby has the radio."""
        self.primary.crash()
        await self.clock.until(lambda: self.runner.holding, 300)
        assert self.radio.users == ["standby"]

    async def enable(self) -> None:
        """Somebody presses "Enable" for ZHA on the standby."""
        self.hass.async_create_task(self.hass.config_entries.async_set_disabled_by(ENTRY_ID, None))
        await self.clock.settle()

    async def reload(self) -> None:
        assert await self.clock.run(self.hass.config_entries.async_reload(self.lifeboat.entry_id))

    async def ask(self, command: str = "lifeboat/free_radio", *, line: Line | None = None, **fields: Any) -> dict[str, Any]:
        """The primary sends a command, by default to have the radio. Returns the result or the error."""
        line = line or self.line
        number, answer = line.expect()
        handler, schema = self.hass.data["websocket_api"][command]
        handler(self.hass, line, schema({"id": number, "type": command, **fields}))
        return await answer

    async def connect(self) -> None:
        """The primary has a new connection, and says hello."""
        self.line = Line()
        await self.greet(self.line)

    async def greet(self, line: Line) -> None:
        """The primary says hello over this connection."""
        assert "code" not in await self.ask("lifeboat/hello", line=line, protocol=PROTOCOL, primary_name="noir", primary_host="primary.test", primary_port=8123, router_host="router.test")


@dataclass
class MainServer:
    """The primary's side of the return as it really is. FakePrimary has only the outside of that server."""

    keeper: Keeper
    zha: MockConfigEntry
    hass: HomeAssistant
    # What ZHA does there.
    fake: FakeZHA

    @property
    def problem(self) -> str | None:
        """Why the standby may still be using the radio, as Repairs shows it."""
        issue = ir.async_get(self.hass).async_get_issue("lifeboat", "zigbee_radio_not_free")
        return issue and issue.translation_placeholders["reason"]


@asynccontextmanager
async def main_server(scene: Scene, config_dir: str | None = None) -> AsyncIterator[MainServer]:
    """A Home Assistant of its own with a ZHA for the same radio, and a keeper whose questions arrive at the standby at once."""
    zha = FakeZHA(scene.radio, "primary")

    def on(hass: HomeAssistant) -> FakeZHA:
        return scene.zha if hass is scene.hass else zha

    async def call(command: str, *, timeout: float = CALL_TIMEOUT, **fields: Any) -> dict[str, Any]:
        try:
            async with asyncio.timeout(timeout):
                reply = await scene.ask(command, **fields)
        except TimeoutError:
            raise StandbyUnavailable("The standby did not answer in time") from None
        if "code" in reply:
            raise StandbyError(**reply)
        return reply

    with (
        patch("homeassistant.components.zha.async_setup_entry", lambda hass, entry: on(hass).setup_entry(hass, entry)),
        patch("homeassistant.components.zha.async_unload_entry", lambda hass, entry: on(hass).unload_entry(hass, entry)),
    ):
        async with async_test_home_assistant(config_dir=config_dir) as hass:
            # The real one registers something for the whole process, which works only once.
            mock_component(hass, "usb")
            # From 2027.1 on, ZHA registers there for radios that are plugged in again.
            hass.data["usb"] = Mock()
            entry = MockConfigEntry(domain="zha", entry_id=ENTRY_ID, title="SLZB-06M", unique_id="epid=aa:bb", data=DATA, options=OPTIONS, version=5, minor_version=2)
            lifeboat = MockConfigEntry(domain="lifeboat", data={"role": "primary", "label": "critical"})
            for added in (entry, lifeboat):
                added.add_to_hass(hass)
            keeper = Keeper(hass, lifeboat, SimpleNamespace(connected=True, info=None, call=call, refresh=lambda: scene.greet(scene.line)))
            try:
                yield MainServer(keeper, entry, hass, zha)
            finally:
                keeper.halt()
                zha.unloads = 0.5
                if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY):
                    await scene.clock.run(hass.config_entries.async_unload(entry.entry_id))
                await scene.clock.run(hass.async_stop(force=True))


@contextmanager
def without_power(world: World) -> Iterator[None]:
    """A computer that is off refuses nothing, it just does not answer, and that takes a while to find out."""

    async def tcp_open(host: str, port: int, timeout: float = 5) -> bool:
        if host not in world.open_hosts:
            await asyncio.sleep(timeout)
            return False
        return True

    with patch("custom_components.lifeboat.watch.tcp_open", tcp_open), patch("custom_components.lifeboat.outbox.tcp_open", tcp_open):
        yield


@pytest.fixture
async def stage(hass: HomeAssistant, world: World, second: Second) -> AsyncIterator[Scene]:
    """The house before anything has happened. Lifeboat is not running on the standby yet."""
    await hass.config.async_set_time_zone("Europe/Helsinki")
    phone: list[tuple[float, str]] = []

    async def ring(call: ServiceCall) -> None:
        phone.append((world.mono, call.data["title"]))

    hass.services.async_register("notify", "phone", ring)
    lifeboat = MockConfigEntry(domain="lifeboat", data={"role": "standby"}, options={"notify_actions": ["notify.phone"], "away_hint": ""})
    lifeboat.add_to_hass(hass)
    world.open_hosts.discard("primary.test")
    with Clock(hass, world) as clock:
        radio = FakeRadio(second, lambda: clock.now)
        world.open_hosts = Hosts(world.open_hosts, radio)
        zha = FakeZHA(radio)
        scene = Scene(hass, clock, radio, zha, lifeboat, phone)
        scene.primary = FakePrimary(world, radio, lambda: scene.watcher)
        with (
            patch("custom_components.lifeboat.radio.monotonic", lambda: world.mono),
            patch("homeassistant.components.zha.async_setup_entry", zha.setup_entry),
            patch("homeassistant.components.zha.async_unload_entry", zha.unload_entry),
            patch("homeassistant.components.zha.binary_sensor.async_setup_entry", zha.setup_platform),
            patch("asyncio.open_connection", radio.open_connection),
        ):
            yield scene
            scene.primary.stop()
            zha.hangs = False
            if scene.watcher is not None:
                await clock.run(hass.config_entries.async_unload(lifeboat.entry_id), 200)
            # Whatever happens, Lifeboat leaves nothing behind that uses the radio.
            assert scene.entry is None or scene.is_off or scene.entry.state is ConfigEntryState.FAILED_UNLOAD
            await clock.advance(120)


@pytest.fixture
async def scene(stage: Scene, tmp_path: Path) -> Scene:
    """Everything is fine: the primary has the radio, and the standby has a copy of the network."""
    assert await stage.hass.config_entries.async_setup(stage.lifeboat.entry_id)
    stage.primary.boot()
    await stage.clock.advance(60)
    await stage.connect()
    await async_prepare(stage.hass, stage.watcher, network(tmp_path))
    assert stage.primary.has_radio and stage.is_off
    return stage


# Taking it.


async def test_the_standby_takes_the_radio_in_an_outage(scene: Scene) -> None:
    scene.primary.crash()
    crashed = scene.clock.now
    await scene.clock.advance(150)
    assert (scene.radio.probes, scene.zha.starts, scene.runner.holding) == ([], 0, False)
    await scene.clock.until(lambda: scene.runner.holding, 90)
    # Declared after 3 minutes without a heartbeat. The web port has to be closed for as long, which is noticed within 20 s. Then 3 s for the probe, and what ZHA needs.
    assert scene.clock.now - crashed < 220
    assert scene.entry.state is ConfigEntryState.LOADED and scene.entry.disabled_by is None
    assert scene.radio.users == ["standby"]
    await scene.clock.advance(6 * HOUR)
    assert scene.runner.holding and scene.radio.users == ["standby"]
    assert (scene.zha.starts, scene.radio.since(crashed), len(scene.radio.probes)) == (1, 1, 1)
    assert (scene.runner.warning, scene.runner.given_up) == (None, False)


async def test_the_silent_probe_is_over_before_zha_connects(scene: Scene) -> None:
    """A gate lets only one in, and a radio needs a moment to notice that somebody has left."""
    await scene.outage()
    [probed] = scene.radio.probes
    [(connected, _)] = [connection for connection in scene.radio.connections if connection[1] == "standby"]
    # 2 s of silence, 1 s of nothing, and what ZHA does before it connects and resets the radio.
    assert connected - probed == pytest.approx(3 + scene.zha.loads + 2)


@pytest.mark.parametrize("hangs", [False, True])
async def test_the_alert_goes_out_before_the_takeover(scene: Scene, hangs: bool) -> None:
    scene.zha.hangs = hangs
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.probes, 300)
    assert scene.titles == ["noir is down"]
    [(alerted, _)] = scene.phone
    assert alerted < scene.radio.probes[0]


async def test_nothing_waits_for_a_zha_that_hangs(scene: Scene) -> None:
    await scene.watcher.async_set_shown([LEAK])
    scene.hass.states.async_set(LEAK, "off", {"device_class": "moisture"})
    scene.zha.hangs = True
    scene.primary.crash()
    await scene.clock.until(lambda: scene.zha.starts, 300)
    await scene.clock.advance(20)
    assert scene.entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    scene.hass.states.async_set(LEAK, "on", {"device_class": "moisture"})
    await scene.clock.settle()
    assert scene.titles[1:] == [f"Water detected: {LEAK.split('.')[1].replace('_', ' ')}"]
    async with asyncio.timeout(0):
        # Without letting any time pass.
        await scene.primary.beat()
    assert scene.watcher.status is Status.UP
    assert scene.titles[2:] == ["noir is back"]
    await scene.clock.advance(1)
    assert scene.is_off


async def test_a_zha_that_hangs_is_given_up_on(scene: Scene) -> None:
    """It would keep the radio busy, and nothing would ever say why the lights do not work."""
    scene.zha.hangs = True
    scene.primary.crash()
    await scene.clock.until(lambda: scene.zha.starts, 300)
    await scene.clock.advance(119)
    assert scene.entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    await scene.clock.advance(3)
    assert scene.is_off and scene.radio.users == []
    assert scene.watcher.zigbee.losses == 1
    scene.zha.hangs = False
    await scene.clock.until(lambda: scene.runner.holding, 90)


@pytest.mark.parametrize("answer", ["port", "heartbeat", "hello", "router"])
async def test_the_port_is_checked_again_right_before(scene: Scene, world: World, answer: str) -> None:
    """The primary is back between the declaration and the takeover: here after the probe, in the last second."""
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.probes, 300)
    await scene.clock.advance(2.5)
    probed = len(world.probed)
    match answer:
        case "port":
            world.open_hosts.add("primary.test")
        case "heartbeat":
            await scene.primary.beat()
        case "hello":
            await scene.primary.greet()
        case "router":
            world.open_hosts.discard("router.test")
    await scene.clock.advance(1)
    # Not by one of the regular checks, which come every 5 s.
    assert len(world.probed) - probed <= 2
    await scene.clock.advance(60)
    assert scene.zha.starts == 0 and scene.is_off
    assert scene.watcher.zigbee.losses == 0
    assert scene.runner.warning == {"port": PORT_OPEN, "router": NO_ROUTER}.get(answer)


# What keeps the standby from trying.


async def test_it_says_what_it_waits_for(scene: Scene, world: World) -> None:
    scene.primary.crash()
    await scene.clock.until(lambda: scene.watcher.status is Status.DOWN, 300)
    for host, is_there, reason in (("router.test", False, NO_ROUTER), ("primary.test", True, PORT_OPEN)):
        (world.open_hosts.add if is_there else world.open_hosts.discard)(host)
        await scene.clock.advance(11)
        assert scene.runner.warning == reason
        await scene.clock.advance(600)
        assert (scene.runner.warning, scene.radio.probes) == (reason, [])
        (world.open_hosts.discard if is_there else world.open_hosts.add)(host)
        # From now on it waits only for itself.
        await scene.clock.advance(11)
        assert scene.runner.warning is None and not scene.runner.holding
    await scene.clock.until(lambda: scene.runner.holding, 200)


@pytest.mark.parametrize("busy", ["holding", "starting", "probing", "losing"])
async def test_what_lets_go_for_the_port_says_so_at_once(scene: Scene, world: World, busy: str) -> None:
    """There is nothing to wait for: a port that answers does so for a reason, unlike a router that does not."""
    scene.zha.loads = 10
    scene.primary.crash()
    await scene.clock.until(lambda: {"holding": scene.runner.holding, "starting": scene.zha.starts, "probing": scene.radio.probes, "losing": scene.runner.holding}[busy], 300)
    if busy != "probing":
        # Right after a look, so that there is no other one before the end of what is looked at here. An attempt begins with one.
        looks = len(world.probed)
        await scene.clock.until(lambda: len(world.probed) > looks)
    assert scene.runner.warning is None
    world.open_hosts.add("primary.test")
    if busy == "losing":
        # As a gate does it, which has seen the port open.
        scene.radio.open[0].drop()
        await scene.clock.advance(0.25)
    else:
        await scene.clock.until(lambda: scene.entry.disabled_by is not None and not scene.runner.is_busy, 8)
    assert scene.runner.warning == PORT_OPEN
    assert scene.watcher.zigbee.losses == 0
    await scene.clock.advance(60)
    assert scene.runner.warning == PORT_OPEN and scene.is_off


async def test_with_the_radio_the_router_does_not_matter(scene: Scene, world: World) -> None:
    await scene.outage()
    world.open_hosts.discard("router.test")
    await scene.clock.advance(60)
    assert scene.runner.holding and scene.runner.warning is None


async def test_during_an_attempt_the_router_does_not_matter(scene: Scene, world: World) -> None:
    """The primary was seen to be away right before ZHA was enabled, and nothing stops ZHA after that."""
    scene.zha.loads = 60
    scene.primary.crash()
    await scene.clock.until(lambda: scene.zha.starts, 300)
    world.open_hosts.discard("router.test")
    for _ in range(11):
        await scene.clock.advance(5)
        assert (scene.runner.warning, scene.runner.holding) == (None, False)
    await scene.clock.until(lambda: scene.runner.holding, 30)
    assert scene.zha.starts == 1


async def test_during_an_attempt_the_port_does(scene: Scene, world: World) -> None:
    scene.zha.loads = 60
    scene.primary.crash()
    await scene.clock.until(lambda: scene.zha.starts, 300)
    world.open_hosts.add("primary.test")
    await scene.clock.advance(11)
    assert scene.is_off and scene.runner.warning == PORT_OPEN


async def test_one_look_alone_changes_nothing_that_is_said(scene: Scene) -> None:
    """A router can miss an answer."""
    scene.radio.probed = ConnectionRefusedError()
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.probes, 300)
    said = ""
    # Where there is an x, the router does not answer.
    for look in ".x.x.xx.x..xx":
        with patch.object(scene.runner, "_async_look", return_value=Probe(primary_port_open=False, router_ok=look == ".")):
            await scene.clock.advance(5)
        said += "x" if scene.runner.warning == NO_ROUTER else "."
    assert said == "......xxxx..x"


async def test_a_zha_that_takes_long_to_stop(scene: Scene) -> None:
    """Until it has, there is no other attempt."""
    await scene.outage()
    scene.zha.unloads = 60
    scene.radio.open[0].drop()
    await scene.clock.advance(4)
    assert scene.runner.warning is None
    await scene.clock.advance(20)
    assert "has not stopped" in scene.runner.warning
    await scene.clock.advance(50)
    assert scene.runner.warning is None
    scene.zha.unloads = 0.5
    await scene.clock.until(lambda: scene.runner.holding, 90)


async def test_after_giving_up_the_last_loss_is_the_reason(scene: Scene, world: World) -> None:
    """Without the router there would be no attempt either, but that is not why it has stopped."""
    scene.radio.probed = 1.0
    scene.primary.crash()
    await scene.clock.advance(HOUR)
    reason = scene.runner.warning
    assert scene.runner.given_up and "closed the connection" in reason
    world.open_hosts.discard("router.test")
    await scene.clock.advance(60)
    assert scene.runner.warning == reason


@pytest.mark.parametrize("fault", ["copy", "own ZHA", "entry"])
async def test_what_will_not_go_away_is_said_at_once(scene: Scene, database: Path, fault: str) -> None:
    match fault:
        case "copy":
            database.unlink()
        case "own ZHA":
            MockConfigEntry(domain="zha", data=DATA).add_to_hass(scene.hass)
        case "entry":
            await scene.hass.config_entries.async_remove(ENTRY_ID)
    scene.primary.crash()
    await scene.clock.until(lambda: scene.watcher.status is Status.DOWN, 300)
    await scene.clock.until(lambda: scene.runner.warning, 25)


async def test_only_one_attempt_at_a_time(scene: Scene) -> None:
    """ZHA takes long, and every 5 s something looks whether the standby may have the radio."""
    scene.zha.loads = 90
    scene.primary.crash()
    with patch.object(scene.runner._takeover, "may_take", wraps=scene.runner._takeover.may_take) as may_take:
        await scene.clock.until(lambda: scene.radio.probes, 300)
        asked = may_take.call_count
        await scene.clock.advance(92)
        # The state machine allows a second take until it knows how the first one ended.
        assert may_take.call_count == asked
    await scene.runner.async_try_again()
    await scene.clock.until(lambda: scene.runner.holding)
    assert (scene.zha.starts, len(scene.radio.probes)) == (1, 1)


@pytest.mark.parametrize("after", [0, 1, 2, 3, 4])
async def test_looks_that_overlap(scene: Scene, world: World, after: int) -> None:
    """To find out that a server has no power takes as long as there is between two looks."""
    with without_power(world):
        await scene.outage()
        await scene.clock.advance(HOUR + after)
        assert (scene.zha.starts, len(scene.radio.probes)) == (1, 1)
        scene.primary.boot()
        await scene.clock.advance(8)
        assert scene.is_off and scene.radio.users == []
        await scene.clock.advance(60)
        assert scene.primary.has_radio and scene.primary.losses == 0 and scene.zha.starts == 1


@pytest.mark.parametrize(("fault", "reason"), [("missing", "no copy"), ("damaged", "damaged"), ("too_new", "newer ZHA"), ("keyless", "no backup")])
async def test_never_enabled_without_a_good_copy(scene: Scene, database: Path, tmp_path: Path, fault: str, reason: str) -> None:
    match fault:
        case "missing":
            database.unlink()
        case "damaged":
            database.write_bytes(b"This is a text. " * 1000)
        case "too_new":
            database.write_bytes(db(tmp_path / "bad", version=18).read_bytes())
        case "keyless":
            database.write_bytes(db(tmp_path / "bad", backups=0).read_bytes())
    scene.primary.crash()
    await scene.clock.advance(HOUR)
    assert scene.zha.starts == 0 and scene.is_off
    # It does not even ask the radio.
    assert scene.radio.probes == []
    assert reason in scene.runner.warning
    assert not scene.runner.given_up


async def test_a_record_without_its_entry(scene: Scene) -> None:
    """The user has deleted it by hand."""
    await scene.hass.config_entries.async_remove(ENTRY_ID)
    scene.primary.crash()
    await scene.clock.advance(HOUR)
    assert scene.titles == ["noir is down"]
    assert "no ZHA entry" in scene.runner.warning
    assert scene.hass.config_entries.async_entries("zha") == []


@pytest.mark.parametrize("copy", ["there", "gone"])
async def test_a_zha_of_the_users_is_left_alone(scene: Scene, database: Path, copy: str) -> None:
    """Two at a time cannot work, and theirs may use another radio. The copy makes way for theirs, but that is not what the user has to know."""
    if copy == "gone":
        database.unlink()
    theirs = MockConfigEntry(domain="zha", data=DATA, disabled_by=ConfigEntryDisabler.USER)
    theirs.add_to_hass(scene.hass)
    scene.primary.crash()
    await scene.clock.advance(HOUR)
    assert scene.zha.starts == 0 and scene.is_off
    assert scene.runner.warning == REASON_OWN_ZHA


async def test_no_zigbee_no_radio(stage: Scene) -> None:
    """Most standbys have nothing to do with Zigbee."""
    assert await stage.hass.config_entries.async_setup(stage.lifeboat.entry_id)
    # There is not even a primary yet.
    assert await stage.runner.async_try_again() is False
    stage.primary.boot()
    await stage.clock.advance(60)
    stage.primary.crash()
    await stage.clock.advance(HOUR)
    assert stage.titles == ["noir is down"]
    assert "zha" not in stage.hass.config.components
    assert (stage.runner.holding, stage.runner.warning, stage.runner.given_up) == (False, None, False)


# Losing it.


async def test_a_lost_radio_is_not_reconnected(scene: Scene) -> None:
    """The radio hangs up now and then. ZHA would connect again at once."""
    crashed = scene.clock.now
    await scene.outage()
    for attempt in (1, 2, 3):
        assert (scene.zha.starts, scene.radio.since(crashed)) == (attempt, attempt)
        [connection] = scene.radio.open
        connection.drop()
        await scene.clock.advance(1)
        assert scene.is_off and not scene.runner.holding
        if attempt < 3:
            await scene.clock.advance(55)
            assert scene.zha.starts == attempt and len(scene.radio.probes) == attempt
            await scene.clock.until(lambda: scene.runner.holding)
            assert scene.runner.warning is None
    # It had the radio in between, but not for long enough to forget that.
    assert scene.runner.given_up and "lost" in scene.runner.warning
    await scene.clock.advance(24 * HOUR)
    assert (scene.zha.starts, len(scene.radio.probes)) == (3, 3)


@pytest.mark.parametrize("probed", [ConnectionRefusedError(), OSError("No route to host"), TimeoutError(), 0.0, 0.41, 0.7], ids=["refused", "unreachable", "no answer", "closed at once", "closed by the gate with the radio off", "the same on a busy computer"])
async def test_a_refusal_or_an_immediate_close_is_no_loss(scene: Scene, probed: OSError | float) -> None:
    scene.radio.probed = probed
    scene.primary.crash()
    await scene.clock.advance(6 * HOUR)
    assert scene.zha.starts == 0 and scene.is_off
    assert (scene.watcher.zigbee.losses, scene.runner.given_up) == (0, False)
    assert "192.0.2.9" in scene.runner.warning
    # At once, after 1 and 5 minutes, and then every 15.
    assert 24 <= len(scene.radio.probes) <= 27
    scene.radio.probed = None
    await scene.clock.until(lambda: scene.runner.holding, 1000)
    assert scene.runner.warning is None


@pytest.mark.parametrize("probed", [0.9, 1.9])
async def test_a_later_close_is_a_loss(scene: Scene, probed: float) -> None:
    """A radio that drops its first client for a second one does that to the probe when the first one is back."""
    scene.radio.probed = probed
    scene.primary.crash()
    await scene.clock.advance(6 * HOUR)
    assert scene.zha.starts == 0 and scene.is_off
    assert len(scene.radio.probes) == 3
    assert scene.runner.given_up and scene.watcher.zigbee.losses == 3


@pytest.mark.parametrize("again", [False, True])
async def test_a_slow_zha_is_not_cut_off_while_it_creates_its_entities(scene: Scene, again: bool) -> None:
    """It could not start again until Home Assistant restarts."""
    if again:
        await scene.outage()
        assert await scene.clock.run(scene.runner.async_let_go())
    scene.zha.loads = 110
    scene.zha.creates = 20
    scene.primary.crash()
    await scene.clock.until(lambda: scene.runner.holding, 400)
    assert scene.zha.starts == 1 + again and scene.watcher.zigbee.losses == 0


async def test_a_zha_that_does_not_start_is_a_loss(scene: Scene) -> None:
    """It has had the radio, so somebody else may have lost it."""
    scene.zha.error = ValueError("secret")
    scene.primary.crash()
    await scene.clock.advance(6 * HOUR)
    assert scene.is_off and scene.zha.starts == 3
    assert scene.runner.given_up and "could not start" in scene.runner.warning
    assert "secret" not in scene.runner.warning


async def test_the_reason_that_zha_gives_is_passed_on(scene: Scene) -> None:
    from homeassistant.exceptions import ConfigEntryError  # noqa: PLC0415

    scene.zha.error = ConfigEntryError("Network settings do not match most recent backup")
    scene.primary.crash()
    await scene.clock.advance(HOUR)
    assert "Network settings do not match most recent backup" in scene.runner.warning


async def test_a_change_to_the_count_is_saved_at_once(scene: Scene, hass_storage: dict[str, Any]) -> None:
    def saved() -> tuple[int, bool]:
        zigbee = hass_storage[STORE]["data"]["zigbee"]
        return zigbee["losses"], zigbee["given_up"]

    await scene.outage()
    for losses in (1, 2):
        scene.radio.open[0].drop()
        await scene.clock.advance(1)
        assert saved() == (losses, False)
        await scene.clock.until(lambda: scene.runner.holding, 400)
    # A long time with the radio ends the count, also without any other event.
    await scene.clock.advance(1700)
    assert saved() == (2, False)
    await scene.clock.advance(110)
    assert scene.runner.holding and saved() == (0, False)
    for _ in range(3):
        scene.radio.open[0].drop()
        await scene.clock.advance(1)
        await scene.clock.advance(400)
    assert saved() == (3, True)
    # What the copy has brought is still there.
    assert scene.watcher.zigbee.made == 1766585100.5
    await scene.primary.beat()
    await scene.clock.settle()
    assert saved() == (0, False)


async def test_the_count_survives_a_restart(scene: Scene) -> None:
    await scene.outage()
    for losses in (1, 2):
        scene.radio.open[0].drop()
        await scene.clock.advance(1)
        await scene.reload()
        assert scene.watcher.zigbee.losses == losses
        await scene.clock.until(lambda: scene.runner.holding, 400)
    scene.radio.open[0].drop()
    await scene.clock.advance(1)
    assert scene.runner.given_up
    await scene.reload()
    assert scene.runner.given_up and not scene.runner.holding
    starts = scene.zha.starts
    await scene.clock.advance(24 * HOUR)
    assert scene.zha.starts == starts


async def test_whoever_shows_this_sees_each_change(scene: Scene, world: World) -> None:
    """The page is updated when the runner saves, so by then everything has to be as it stays."""
    seen: list[tuple[bool, str | None, bool]] = []
    save = Radio._save

    def shown(runner: Radio) -> None:
        save(runner)
        seen.append((runner.holding, runner.warning, runner.given_up))

    with patch.object(Radio, "_save", shown):
        await scene.outage()
        assert seen[-1] == (True, None, False)
        for losses in (1, 2, 3):
            scene.radio.open[0].drop()
            await scene.clock.advance(1)
            assert seen[-1] == (False, scene.runner.warning, losses == 3)
            if losses < 3:
                await scene.clock.until(lambda: scene.runner.holding, 90)
                assert seen[-1] == (True, None, False)
        assert scene.runner.warning is not None
        await scene.runner.async_try_again()
        assert seen[-1] == (False, None, False)
        await scene.clock.until(lambda: scene.runner.holding, 90)
        assert seen[-1] == (True, None, False)
        world.open_hosts.add("primary.test")
        await scene.clock.advance(6)
        assert seen[-1] == (False, PORT_OPEN, False)


async def test_a_loss_is_no_longer_holding_while_it_is_looked_into(scene: Scene, world: World) -> None:
    """A primary without power leaves that open for seconds."""
    await scene.outage()
    with without_power(world):
        scene.radio.open[0].drop()
        await scene.clock.advance(1)
        assert scene.is_off and not scene.runner.holding
        await scene.clock.advance(5)
    assert not scene.runner.holding and scene.watcher.zigbee.losses == 1


async def test_a_loss_counts_if_nobody_can_say_whether_the_primary_is_back(scene: Scene, caplog: pytest.LogCaptureFixture) -> None:
    """The look at its port fails with an error that nobody has thought of. ZHA is off by then, so the standby must not go on as if it had the radio."""
    await scene.outage()
    with patch.object(scene.watcher, "async_port_open", side_effect=ValueError("broken")):
        scene.radio.open[0].drop()
        await scene.clock.advance(1)
    assert scene.is_off and not scene.runner.holding
    assert scene.watcher.zigbee.losses == 1
    assert "ValueError: broken" in caplog.text
    await scene.clock.until(lambda: scene.runner.holding, 90)


async def test_try_again(scene: Scene) -> None:
    scene.radio.probed = 1.0
    scene.primary.crash()
    await scene.clock.advance(HOUR)
    assert scene.runner.given_up
    scene.radio.probed = None
    assert await scene.runner.async_try_again() is True
    assert (scene.runner.given_up, scene.runner.warning, scene.watcher.zigbee.losses) == (False, None, 0)
    await scene.clock.until(lambda: scene.runner.holding, 15)


async def test_try_again_while_zha_is_still_stopping(scene: Scene, caplog: pytest.LogCaptureFixture) -> None:
    """The last loss is what the user reacts to, and to stop ZHA can take a while."""
    await scene.outage()
    for _ in range(2):
        scene.radio.open[0].drop()
        await scene.clock.advance(1)
        await scene.clock.until(lambda: scene.runner.holding, 90)
    scene.zha.unloads = 12
    scene.radio.open[0].drop()
    await scene.clock.advance(1)
    assert scene.runner.given_up
    probes = len(scene.radio.probes)
    await scene.runner.async_try_again()
    await scene.clock.advance(10)
    assert scene.entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS and len(scene.radio.probes) == probes
    await scene.clock.until(lambda: scene.runner.holding, 20)
    # It is not stuck, so nobody has to restart anything.
    assert "restart Home Assistant" not in caplog.text


async def test_try_again_does_not_take_it_from_a_primary_that_is_there(scene: Scene) -> None:
    assert await scene.runner.async_try_again() is False
    await scene.clock.advance(HOUR)
    assert scene.zha.starts == 0 and scene.radio.probes == []


@pytest.mark.parametrize("when", ["it is up", "it boots", "it speaks meanwhile", "the router is away"])
async def test_try_again_only_counts_while_the_primary_is_seen_to_be_away(scene: Scene, world: World, when: str) -> None:
    """Otherwise the standby would not wait for 3 quiet minutes the next time, whenever that is."""
    await scene.outage()
    scene.radio.open[0].drop()
    await scene.clock.advance(1)
    if when == "it is up":
        await scene.primary.beat()
    # Without heartbeats, it is declared down as soon as its port closes.
    scene.primary.speaks_after = None
    if when in ("it is up", "it boots"):
        scene.primary.boot()
        await scene.clock.advance(20)
        assert scene.watcher.status is (Status.UP if when == "it is up" else Status.DOWN)
        assert await scene.runner.async_try_again() is False
    else:
        if when == "the router is away":
            world.open_hosts.discard("router.test")
        with without_power(world):
            asked = asyncio.ensure_future(scene.runner.async_try_again())
            await scene.clock.advance(2)
            if when == "it speaks meanwhile":
                await scene.primary.beat()
            await scene.clock.until(asked.done)
        assert asked.result() is False
        scene.primary.boot()
    assert scene.watcher.zigbee.losses == (0 if when in ("it is up", "it speaks meanwhile") else 1)
    await scene.clock.advance(300)
    world.open_hosts.add("router.test")
    await scene.clock.advance(20)
    scene.primary.crash()
    probes = len(scene.radio.probes)
    waited = await scene.clock.until(lambda: len(scene.radio.probes) > probes, 400)
    assert waited >= 180


# Letting go of it.


async def test_it_lets_go_when_the_web_port_answers(scene: Scene, world: World) -> None:
    await scene.outage()
    scene.radio.open[0].drop()
    await scene.clock.advance(1)
    await scene.clock.until(lambda: scene.runner.holding, 90)
    world.open_hosts.add("primary.test")
    await scene.clock.advance(5 + scene.zha.unloads)
    assert scene.is_off and scene.radio.users == []
    # That it lets go is no loss, and the web port is not enough to forget the one before.
    assert scene.watcher.zigbee.losses == 1
    starts = scene.zha.starts
    await scene.clock.advance(HOUR)
    assert scene.zha.starts == starts


@pytest.mark.parametrize("sign", ["beat", "greet"])
async def test_it_lets_go_when_the_primary_speaks(scene: Scene, sign: str) -> None:
    """Even if its web port is not where the standby looks for it."""
    await scene.outage()
    scene.radio.open[0].drop()
    await scene.clock.advance(1)
    await scene.clock.until(lambda: scene.runner.holding, 90)
    await getattr(scene.primary, sign)()
    await scene.clock.advance(scene.zha.unloads)
    assert scene.is_off and scene.radio.users == []
    assert scene.watcher.zigbee.losses == 0


async def test_letting_go_returns_once_zha_has_stopped(scene: Scene) -> None:
    await scene.outage()
    scene.zha.unloads = 7
    # Both the regular check and the primary's request can want it.
    several = [asyncio.ensure_future(scene.runner.async_let_go()) for _ in range(3)]
    await scene.clock.advance(6.9)
    assert not any(task.done() for task in several)
    await scene.clock.advance(0.2)
    assert all(task.done() for task in several)
    assert scene.is_off and scene.radio.users == []
    assert scene.watcher.zigbee.losses == 0


async def test_letting_go_waits_for_a_zha_that_is_stopping_already(scene: Scene) -> None:
    """The radio is lost a moment before the primary asks for it: the entry is disabled at once, but ZHA is not finished."""
    await scene.outage()
    scene.zha.unloads = 7
    scene.radio.open[0].lost.set()
    await scene.clock.advance(0.1)
    assert scene.entry.disabled_by is ConfigEntryDisabler.USER
    letting_go = asyncio.ensure_future(scene.runner.async_let_go())
    await scene.clock.advance(6)
    assert not letting_go.done()
    await scene.clock.advance(2)
    assert letting_go.done() and scene.is_off


async def test_letting_go_waits_for_a_zha_that_somebody_else_stops(scene: Scene) -> None:
    """Somebody presses "Disable" for it a moment before the primary asks for the radio."""
    await scene.outage()
    scene.zha.unloads = 7
    scene.hass.async_create_task(scene.hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER))
    await scene.clock.advance(0.1)
    letting_go = asyncio.ensure_future(scene.runner.async_let_go())
    await scene.clock.advance(6)
    assert not letting_go.done()
    await scene.clock.advance(2)
    assert letting_go.result() is True and scene.is_off


async def test_letting_go_waits_for_the_silent_probe(scene: Scene) -> None:
    """The gate serves one at a time, so the primary would not get in as long as that is connected."""
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.probes, 300)
    assert scene.radio.open != []
    assert await scene.runner.async_let_go() is True
    assert scene.radio.open == []


async def test_letting_go_says_whether_zha_has_stopped(scene: Scene) -> None:
    """The primary gets this for an answer, and takes the radio back on the strength of it."""
    assert await scene.runner.async_let_go() is True
    await scene.outage()
    assert await scene.clock.run(scene.runner.async_let_go()) is True
    await scene.hass.config_entries.async_remove(ENTRY_ID)
    assert await scene.runner.async_let_go() is True


@pytest.mark.parametrize("greets", [False, True])
async def test_the_primary_gets_its_answer_once_the_radio_is_free(scene: Scene, greets: bool) -> None:
    """It says hello right before that, which makes the standby let go already."""
    await scene.outage()
    scene.zha.unloads = 7
    if greets:
        await scene.primary.greet()
    asked = asyncio.ensure_future(scene.ask())
    await scene.clock.advance(6.9)
    assert not asked.done() and scene.radio.users == ["standby"]
    await scene.clock.until(asked.done, 1)
    assert asked.result() == {"held": True}
    assert scene.is_off and scene.radio.users == []
    # Nothing has changed since, so this does not take any time.
    assert await scene.ask() == {"held": False}
    assert scene.watcher.zigbee.losses == 0


async def test_the_answer_waits_for_an_attempt_that_is_under_way(scene: Scene) -> None:
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.users == ["standby"], 300)
    assert not scene.runner.holding
    assert await scene.clock.run(scene.ask(), 5) == {"held": True}
    assert scene.is_off and scene.radio.users == []


@pytest.mark.parametrize("trouble", ["it fails to stop", "it does not stop", "it is enabled again"])
async def test_a_radio_that_is_not_free_is_no_answer_but_an_error(scene: Scene, world: World, trouble: str) -> None:
    """The primary would start its ZHA on the strength of an answer, and it must not wait forever for one."""
    await scene.outage()

    @callback
    def enable() -> None:
        if trouble == "it is enabled again" and scene.entry.disabled_by is not None:
            scene.hass.async_create_task(scene.hass.config_entries.async_set_disabled_by(ENTRY_ID, None))

    stop = scene.entry.async_on_state_change(enable)
    # Until the answer, it would start more often than Lifeboat stops it in a row.
    scene.zha.loads, scene.radio.takes = 0.1, 0.1
    scene.zha.unloads = 10000 if trouble == "it does not stop" else 0.5
    error = ValueError if trouble == "it fails to stop" else None
    world.open_hosts.add("primary.test")
    with patch.object(scene.hass.config_entries, "async_unload_platforms_or_raise", wraps=scene.hass.config_entries.async_unload_platforms_or_raise, side_effect=error):
        started = scene.clock.now
        reply = await scene.clock.run(scene.ask(), RADIO_FREE_TIMEOUT)
        assert reply["code"] == "radio_in_use" and "ZHA" in reply["message"]
        assert scene.clock.now - started <= RADIO_FREE_LIMIT + 1
    stop()
    if trouble == "it fails to stop":
        return
    # It goes on after that, so a later question gets the right answer.
    await scene.clock.advance(10000)
    assert await scene.clock.run(scene.ask()) == {"held": False}
    assert scene.is_off and scene.radio.users == []


@pytest.mark.parametrize("after", [0.5, 3, 6.9])
@pytest.mark.parametrize("lost", [False, True])
async def test_somebody_enables_zha_while_it_stops(scene: Scene, lost: bool, after: float) -> None:
    """Home Assistant then starts it again as part of the same reload."""
    await scene.outage()
    scene.zha.unloads = 7
    if lost:
        scene.radio.open[0].lost.set()
        await scene.clock.settle()
    letting_go = asyncio.ensure_future(scene.runner.async_let_go()) if not lost else None
    await scene.clock.advance(after)
    assert scene.entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS
    await scene.enable()
    if letting_go is None:
        # Long enough to start it once more in between, but no later than the next attempt.
        await scene.clock.until(lambda: scene.is_off, 50)
        # Nobody has taken it for a ZHA that somebody wants to run.
        assert (scene.watcher.zigbee.losses, len(scene.radio.probes)) == (1, 1)
    else:
        await scene.clock.until(letting_go.done)
        assert letting_go.result() is True
        assert scene.watcher.zigbee.losses == 0
    assert scene.is_off and scene.radio.users == []


async def test_somebody_enables_zha_again_and_again(scene: Scene, world: World, caplog: pytest.LogCaptureFixture) -> None:
    """An automation may do that. The primary has to get an answer, and it must not be that the radio is free."""
    await scene.outage()

    @callback
    def enable() -> None:
        if scene.entry.disabled_by is not None:
            scene.hass.async_create_task(scene.hass.config_entries.async_set_disabled_by(ENTRY_ID, None))

    world.open_hosts.add("primary.test")
    for times in (1, 2):
        stop = scene.entry.async_on_state_change(enable)
        await scene.enable()
        assert await scene.clock.run(scene.runner.async_let_go(), 200) is False
        await scene.clock.advance(600)
        # Not each time that Lifeboat tries, but again if it has worked in between.
        assert len([record for record in caplog.records if "enabled again" in record.getMessage()]) == times
        stop()
        await scene.clock.advance(20)
        assert scene.is_off


@pytest.mark.parametrize("creates", [0.5, 20])
async def test_the_entry_is_disabled_before_anything_is_waited_for(scene: Scene, world: World, creates: float) -> None:
    """If the standby crashes meanwhile, it would start with ZHA enabled. Its entities are being created, so it cannot be cut off."""
    scene.zha.creates = creates
    scene.primary.crash()
    await scene.clock.until(lambda: async_get_platforms(scene.hass, "zha"), 300)
    letting_go = asyncio.ensure_future(scene.runner.async_let_go())
    await scene.clock.settle()
    assert scene.entry.state is ConfigEntryState.SETUP_IN_PROGRESS and scene.entry.disabled_by is ConfigEntryDisabler.USER
    await scene.clock.until(letting_go.done)
    assert letting_go.result() is True and scene.is_off


async def test_what_is_left_of_an_earlier_zha_does_not_keep_this_one(scene: Scene) -> None:
    """A platform that Home Assistant has kept says nothing about whether this ZHA creates its entities."""
    EntityPlatform(hass=scene.hass, logger=logging.getLogger(__name__), domain="sensor", platform_name="zha", platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None).async_prepare()
    scene.zha.hangs = True
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.users == ["standby"], 300)
    scene.primary.boot()
    await scene.clock.advance(8)
    assert scene.is_off and scene.radio.users == []


@pytest.mark.parametrize("after", [step / 2 for step in range(10)])
async def test_an_open_port_is_enough(scene: Scene, world: World, after: float) -> None:
    """The primary's ZHA starts 8 s after it, and a router that is away takes long to say nothing."""
    await scene.outage()
    with without_power(world):
        world.open_hosts.discard("router.test")
        await scene.clock.advance(60 + after)
        assert scene.runner.holding
        world.open_hosts.add("primary.test")
        await scene.clock.advance(5 + scene.zha.unloads)
        assert scene.is_off and scene.radio.users == []


@pytest.mark.parametrize("lost", [False, True])
async def test_the_next_outage_needs_3_quiet_minutes_of_its_own(scene: Scene, lost: bool) -> None:
    """Whatever happened in this one: a primary whose Lifeboat is silent is declared down as soon as its port closes."""
    await scene.outage()
    if lost:
        scene.radio.open[0].drop()
        await scene.clock.advance(1)
    await scene.primary.beat()
    scene.primary.speaks_after = None
    scene.primary.boot()
    await scene.clock.advance(300)
    assert scene.watcher.status is Status.UP and scene.primary.has_radio
    probes = len(scene.radio.probes)
    scene.primary.crash()
    assert await scene.clock.until(lambda: len(scene.radio.probes) > probes, 400) >= 180


async def test_after_letting_go_it_takes_a_new_outage(scene: Scene, world: World) -> None:
    await scene.outage()
    world.open_hosts.add("primary.test")
    await scene.clock.advance(30)
    starts = scene.zha.starts
    world.open_hosts.discard("primary.test")
    await scene.clock.advance(170)
    assert (scene.zha.starts, len(scene.radio.probes)) == (starts, 1)
    await scene.clock.until(lambda: scene.runner.holding, 30)


@pytest.mark.parametrize("end", ["unload", "shutdown"])
async def test_it_lets_go_when_lifeboat_stops(scene: Scene, hass_storage: dict[str, Any], end: str) -> None:
    await scene.outage()
    if end == "unload":
        assert await scene.clock.run(scene.hass.config_entries.async_unload(scene.lifeboat.entry_id))
    else:
        await scene.clock.run(scene.hass.async_stop(force=True), 200)
    assert scene.is_off and scene.radio.users == []
    await scene.clock.advance(HOUR)
    assert scene.zha.starts == 1
    # On the disk too, or the next start would take the radio.
    [saved] = [entry for entry in hass_storage["core.config_entries"]["data"]["entries"] if entry["entry_id"] == ENTRY_ID]
    assert saved["disabled_by"] == "user"
    # Nothing was deleted.
    assert Path(scene.hass.config.path("zigbee.db")).exists()
    assert hass_storage[STORE]["data"]["zigbee"]["losses"] == 0


async def test_a_zha_that_does_not_stop_does_not_hold_up_lifeboat(scene: Scene, caplog: pytest.LogCaptureFixture) -> None:
    await scene.outage()
    scene.zha.unloads = 10000
    assert await scene.clock.run(scene.hass.config_entries.async_unload(scene.lifeboat.entry_id), 40)
    assert "ZHA" in caplog.records[-1].getMessage()
    await scene.clock.advance(10000)
    assert scene.is_off


async def test_a_zha_that_cannot_be_stopped(scene: Scene, world: World, caplog: pytest.LogCaptureFixture) -> None:
    """Home Assistant cannot start or stop it again until it restarts. The user has to know, because it may still have the radio."""
    await scene.outage()
    with patch.object(scene.hass.config_entries, "async_unload_platforms_or_raise", side_effect=ValueError):
        world.open_hosts.add("primary.test")
        await scene.clock.advance(10)
    assert scene.entry.state is ConfigEntryState.FAILED_UNLOAD and scene.entry.disabled_by is ConfigEntryDisabler.USER
    # Whoever asks is told, as often as they ask, but the log says it once.
    for _ in range(2):
        assert await scene.clock.run(scene.runner.async_let_go()) is False
    [error] = [record.getMessage() for record in caplog.records if record.name.endswith("lifeboat.zigbee") and record.levelno == logging.ERROR]
    assert "restart" in error
    world.open_hosts.discard("primary.test")
    await scene.clock.advance(HOUR)
    assert scene.zha.starts == 1 and "restart" in scene.runner.warning


async def test_a_zha_that_goes_on_although_its_entry_is_disabled(scene: Scene, caplog: pytest.LogCaptureFixture) -> None:
    """Home Assistant sets the flag first and stops ZHA last, and something in between can fail."""
    await scene.outage()
    with patch.object(scene.hass.config_entries, "async_reload", side_effect=ValueError):
        assert await scene.runner.async_let_go() is False
    assert scene.entry.disabled_by is ConfigEntryDisabler.USER and scene.radio.users == ["standby"]
    assert await scene.runner.async_let_go() is False
    [*_, error] = [record.getMessage() for record in caplog.records if record.name.endswith("lifeboat.zigbee") and record.levelno >= logging.WARNING]
    assert "restart" in error and "enabled again" not in caplog.text
    await scene.clock.run(scene.hass.config_entries.async_unload(ENTRY_ID))


@pytest.mark.parametrize("second", ["accept_both", "gate"])
@pytest.mark.parametrize("after", [step / 2 for step in range(30)])
async def test_the_primary_returns_at_any_moment_of_a_takeover(scene: Scene, second: Second, after: float) -> None:
    """From the first look at the radio to a ZHA that has just started. Whatever that cuts off has to leave the radio alone, and work the next time."""
    if second == "gate":
        # Its Lifeboat would make up for what was wrongly taken for a loss.
        scene.primary.speaks_after = None
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.probes, 300)
    await scene.clock.advance(after)
    scene.primary.boot()
    returned = scene.clock.now
    await scene.clock.advance(8)
    # When the primary's ZHA starts.
    assert scene.is_off and scene.radio.users == []
    await scene.clock.advance(60)
    assert scene.primary.has_radio and scene.primary.losses == 0
    assert scene.radio.since(returned + 5) == 0
    assert scene.watcher.zigbee.losses == 0
    await scene.outage()


# Whoever else enables ZHA.


@pytest.mark.parametrize("visible", [True, False])
async def test_an_entry_enabled_by_hand_is_disabled_again(scene: Scene, world: World, visible: bool) -> None:
    """While the primary is up, whether or not its web port answers."""
    if not visible:
        world.open_hosts.discard("primary.test")
        await scene.clock.advance(20)
        assert scene.watcher.status is Status.UP
    await scene.enable()
    await scene.clock.advance(5)
    assert scene.entry.disabled_by is ConfigEntryDisabler.USER
    await scene.clock.advance(15)
    assert scene.is_off
    await scene.clock.advance(60)
    assert scene.primary.has_radio
    assert scene.zha.starts == 1 and scene.watcher.zigbee.losses == 0


async def test_an_entry_enabled_by_hand_in_an_outage_counts_like_a_takeover(scene: Scene) -> None:
    scene.radio.probed = ConnectionRefusedError()
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.probes, 300)
    await scene.clock.advance(5)
    await scene.enable()
    await scene.clock.until(lambda: scene.runner.holding, 20)
    assert scene.zha.starts == 1
    scene.radio.open[0].drop()
    await scene.clock.advance(1)
    assert scene.is_off and scene.watcher.zigbee.losses == 1


@pytest.mark.parametrize(("second", "loads", "after"), [("accept_both", 3, 0.5), ("accept_both", 3, 1.5), ("accept_both", 3, 2.8), ("drop_first", 0.5, 0.1), ("drop_first", 1, 0.5), ("gate", 3, 1.5)])
async def test_an_entry_enabled_by_hand_during_the_probe(scene: Scene, second: Second, loads: float, after: float) -> None:
    """That ZHA starts normally, even if the radio drops the probe for it."""
    scene.zha.loads = loads
    scene.primary.crash()
    await scene.clock.until(lambda: scene.radio.probes, 300)
    await scene.clock.advance(after)
    await scene.enable()
    await scene.clock.until(lambda: scene.runner.holding, 20)
    assert (scene.zha.starts, scene.watcher.zigbee.losses, scene.radio.users) == (1, 0, ["standby"])


async def test_after_giving_up_nobody_else_starts_it_either(scene: Scene) -> None:
    scene.radio.probed = 1.0
    scene.primary.crash()
    await scene.clock.advance(HOUR)
    assert scene.runner.given_up
    await scene.enable()
    await scene.clock.advance(15)
    assert scene.is_off


# A start of the standby.


async def start(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path, *, status: str = "down", enabled: bool = True, record: bool = True, zha_first: bool = True, config: dict[str, Any] | None = None, shown: Sequence[str] = (), **zigbee: Any) -> None:
    """Start the standby's Home Assistant with this on its disk. By default, it crashed while it had the radio."""
    database = Path(stage.hass.config.path("zigbee.db"))
    store(pack(db(tmp_path / "primary")), database, 17)
    copy = {"entry_id": ENTRY_ID, "made": 5.0, "copies": [str(database)], **zigbee}
    primary = {"name": "noir", "host": "primary.test", "port": 8123, "router_host": "router.test"}
    data = {"status": status, "down_since": 1.0 if status == "down" else None, "since": 1.0, "primary": primary, "pending": None, "shown": list(shown), "zigbee": copy if record else None}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": data}
    disabled_by = None if enabled else ConfigEntryDisabler.USER
    MockConfigEntry(domain="zha", source="lifeboat", data=DATA, entry_id=ENTRY_ID, version=5, minor_version=2, disabled_by=disabled_by).add_to_hass(stage.hass)
    stage.hass.set_state(CoreState.starting)
    domains = ["lifeboat"]
    # An integration without settings and with nothing but a disabled entry is not started.
    if enabled or config:
        domains.insert(0 if zha_first else 1, "zha")
    async_set_domains_to_be_loaded(stage.hass, set(domains))
    starting = [stage.hass.async_create_task(async_setup_component(stage.hass, domain, config or {})) for domain in domains]
    await stage.clock.until(lambda: stage.lifeboat.state is ConfigEntryState.LOADED, 5)
    await stage.clock.until(lambda: all(task.done() for task in starting))
    stage.hass.set_state(CoreState.running)


@pytest.mark.parametrize("zha_first", [True, False])
@pytest.mark.parametrize("status", ["up", "down"])
async def test_a_crashed_standby_gives_the_radio_back(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path, status: str, zha_first: bool) -> None:
    """The primary has come back in the meantime."""
    stage.primary.boot()
    await stage.clock.advance(15)
    await start(stage, hass_storage, tmp_path, status=status, zha_first=zha_first)
    assert stage.entry.disabled_by is ConfigEntryDisabler.USER
    await stage.clock.advance(stage.zha.unloads)
    assert stage.is_off
    await stage.clock.advance(60)
    assert stage.primary.has_radio and stage.primary.losses <= 1
    assert stage.zha.starts <= 1 and stage.watcher.zigbee.losses == 0


@pytest.mark.parametrize("zha_first", [True, False])
async def test_a_crashed_standby_keeps_the_radio_while_the_primary_is_down(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path, zha_first: bool) -> None:
    await start(stage, hass_storage, tmp_path, zha_first=zha_first)
    await stage.clock.until(lambda: stage.runner.holding, 15)
    await stage.clock.advance(HOUR)
    assert (stage.zha.starts, stage.radio.users, stage.radio.probes) == (1, ["standby"], [])
    # It is held like any other.
    stage.radio.open[0].drop()
    await stage.clock.advance(1)
    assert stage.is_off and stage.watcher.zigbee.losses == 1


async def test_a_crashed_standby_that_is_asked_to_try_again_while_it_lets_go(stage: Scene, world: World, hass_storage: dict[str, Any], tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """What Home Assistant has begun to start has to be ready before it can be stopped."""
    world.open_hosts.add("primary.test")
    stage.zha.loads = 20

    async def meanwhile() -> None:
        await asyncio.sleep(5)
        assert stage.entry.state is ConfigEntryState.SETUP_IN_PROGRESS and stage.entry.disabled_by is ConfigEntryDisabler.USER
        world.open_hosts.discard("primary.test")
        await stage.runner.async_try_again()

    asked = asyncio.create_task(meanwhile())
    await start(stage, hass_storage, tmp_path)
    await stage.clock.until(lambda: stage.runner.holding, 90)
    await asked
    assert stage.zha.starts == 2
    assert "restart Home Assistant" not in caplog.text


@pytest.mark.parametrize("reason", ["given up", "no router", "no copy"])
async def test_a_crashed_standby_lets_go_if_it_could_not_have_taken_the_radio(stage: Scene, world: World, hass_storage: dict[str, Any], tmp_path: Path, database: Path, reason: str) -> None:
    if reason == "no router":
        world.open_hosts.clear()
    stage.zha.loads = 0
    if reason == "no copy":
        with patch("custom_components.lifeboat.radio.async_why_unusable", return_value="There is no copy"):
            await start(stage, hass_storage, tmp_path)
            await stage.clock.advance(20)
    else:
        given_up = reason == "given up"
        await start(stage, hass_storage, tmp_path, losses=3 if given_up else 0, given_up=given_up)
        await stage.clock.advance(20)
    assert stage.is_off and stage.zha.starts == 1


async def test_a_standby_that_restarts_in_an_outage_waits_3_minutes(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path) -> None:
    """It let go of the radio when it stopped, and has not seen what the primary has done since. ZHA's component is not running, because its only entry is disabled."""
    await start(stage, hass_storage, tmp_path, enabled=False)
    assert "zha" not in stage.hass.config.components
    await stage.clock.advance(170)
    assert stage.radio.probes == []
    await stage.clock.until(lambda: stage.runner.holding, 40)
    assert stage.zha.starts == 1


async def test_the_primary_returns_while_zhas_component_starts(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path) -> None:
    """Home Assistant would take a start that was cut off for the result, and ZHA could not be used until it restarts."""
    from homeassistant.components.zha import async_setup  # noqa: PLC0415

    begun = []

    async def slow(*args: Any) -> bool:
        begun.append(stage.clock.now)
        await asyncio.sleep(10)
        return await async_setup(*args)

    with patch("homeassistant.components.zha.async_setup", slow):
        await start(stage, hass_storage, tmp_path, enabled=False)
        await stage.clock.until(lambda: begun, 200)
        stage.primary.boot()
        await stage.clock.advance(60)
    assert stage.primary.has_radio and stage.zha.starts == 0
    await stage.outage()


async def test_a_zha_whose_component_does_not_start_is_not_enabled(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path) -> None:
    """Its settings in configuration.yaml name a folder that is not there."""
    await start(stage, hass_storage, tmp_path, enabled=False, config={"zha": {"custom_quirks_path": str(tmp_path / "gone")}})
    await stage.clock.advance(HOUR)
    assert stage.is_off and (stage.zha.starts, stage.radio.probes) == (0, [])
    assert "configuration.yaml" in stage.runner.warning


async def test_the_copy_is_looked_for_where_zha_will(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path, database: Path) -> None:
    """The settings name another place, which is only known once ZHA's component runs."""
    elsewhere = tmp_path / "elsewhere.db"
    await start(stage, hass_storage, tmp_path, enabled=False, config={"zha": {"database_path": str(elsewhere)}}, copies=[str(elsewhere)])
    await stage.clock.advance(HOUR)
    assert database.exists() and stage.zha.starts == 0
    assert "no copy" in stage.runner.warning


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("status", ["up", "down"])
async def test_an_entry_without_a_record_is_deleted(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path, database: Path, status: str, enabled: bool) -> None:
    """The power went right after the primary took its devices back."""
    await start(stage, hass_storage, tmp_path, status=status, record=False, enabled=enabled)
    await stage.clock.advance(HOUR)
    assert stage.hass.config_entries.async_entries("zha") == []
    assert not database.exists()
    assert stage.zha.starts <= enabled and stage.radio.users == []


async def test_a_copy_that_arrives_at_the_start_is_not_deleted_as_an_orphan(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path, database: Path) -> None:
    await start(stage, hass_storage, tmp_path, status="up", record=False, enabled=False)
    await async_prepare(stage.hass, stage.watcher, network(tmp_path))
    await stage.clock.advance(60)
    assert stage.is_off and database.exists() and stage.watcher.zigbee.entry_id == ENTRY_ID


# The two servers together.


@pytest.mark.parametrize("starts_in", [2, 12])
@pytest.mark.parametrize("second", SECONDS)
async def test_a_live_primary_that_cannot_be_seen_loses_the_radio_at_most_3_times(scene: Scene, second: Second, starts_in: float) -> None:
    """The worst case: the standby has every reason to take the radio, and the primary is using it. ZHA on the standby is up before the primary's is back, or not."""
    scene.radio.takes = starts_in
    scene.primary.vanish()
    await scene.clock.advance(24 * HOUR)
    # With a radio that refuses the standby, or lets it wait, the primary notices nothing.
    assert scene.primary.losses == {"refuse": 0, "drop_first": 3, "accept_both": 3, "silent": 0, "gate": 0}[second]
    assert scene.primary.has_radio and scene.is_off
    # Where it disturbs nobody, it goes on, for the time when the primary is really down.
    refused = second in ("refuse", "gate")
    assert scene.runner.given_up is not refused
    assert scene.runner.warning is not None
    attempts = len(scene.radio.probes)
    assert (attempts > 90) if refused else (attempts == 3)
    # It is not over for good.
    scene.primary.seen = True
    await scene.primary.greet()
    assert not scene.runner.given_up


@pytest.mark.parametrize("speaks_after", [20, 1, None])
@pytest.mark.parametrize("second", SECONDS)
async def test_takeover_and_return(scene: Scene, second: Second, speaks_after: float | None) -> None:
    """Whether the primary's Lifeboat is there first, its ZHA, or its Lifeboat never."""
    scene.primary.speaks_after = speaks_after
    for _ in range(3):
        await scene.outage()
        await scene.clock.advance(2 * HOUR)
        assert scene.radio.users == ["standby"]
        scene.primary.boot()
        returned = scene.clock.now
        # Its web port is open before its ZHA starts, and that is enough time.
        await scene.clock.advance(20)
        assert scene.primary.has_radio and scene.primary.losses == 0
        await scene.clock.advance(HOUR)
        assert scene.radio.users == ["primary"] and scene.primary.losses == 0
        assert scene.radio.since(returned) == 0
        assert scene.is_off and scene.watcher.zigbee.losses == 0


@pytest.mark.parametrize("notices", [0.5, 1, 2])
@pytest.mark.parametrize("second", SECONDS)
async def test_a_primary_that_restarts_again_and_again(scene: Scene, second: Second, notices: float) -> None:
    """Its web port opens for a moment, it crashes, and its Lifeboat never gets to say anything. The standby has done nothing wrong, so it has to be there once the primary is gone for good."""
    scene.radio.notices = notices
    scene.primary.speaks_after = None
    await scene.outage()
    for _ in range(8):
        scene.primary.boot()
        await scene.clock.advance(20)
        assert scene.is_off
        scene.primary.crash()
        await scene.clock.advance(100)
    # The port was never closed for long enough.
    assert (scene.zha.starts, len(scene.radio.probes)) == (1, 1)
    assert (scene.watcher.zigbee.losses, scene.runner.warning, scene.primary.losses) == (0, None, 0)
    await scene.clock.until(lambda: scene.runner.holding, 120)


@pytest.mark.parametrize("second", SECONDS)
async def test_a_primary_that_is_back_for_a_moment_after_a_loss(scene: Scene, second: Second) -> None:
    """There is nothing to let go of then, but it may be about to come back for good all the same."""
    await scene.outage()
    scene.radio.open[0].drop()
    await scene.clock.advance(5)
    assert scene.is_off and scene.watcher.zigbee.losses == 1
    scene.primary.speaks_after = None
    scene.primary.boot()
    await scene.clock.advance(20)
    scene.primary.crash()
    await scene.clock.advance(175)
    assert (scene.zha.starts, len(scene.radio.probes)) == (1, 1)
    await scene.clock.until(lambda: scene.runner.holding, 30)


@pytest.mark.parametrize("second", ["gate"])
async def test_a_loss_behind_the_gate_while_the_primary_is_away_counts(scene: Scene, second: Second) -> None:
    """The gate is no reason to try for ever."""
    await scene.outage()
    for losses in (1, 2, 3):
        scene.radio.open[0].drop()
        await scene.clock.advance(1)
        assert scene.is_off and scene.watcher.zigbee.losses == losses
        await scene.clock.advance(90)
    assert scene.runner.given_up and scene.zha.starts == 3


@pytest.mark.parametrize("second", SECONDS)
async def test_a_primary_whose_return_is_not_seen_in_time(scene: Scene, world: World, second: Second) -> None:
    """Its ZHA connects while the standby still has the radio."""
    await scene.outage()
    await scene.clock.advance(HOUR)
    scene.primary.boot()
    scene.primary.vanish()
    returned = scene.clock.now
    await scene.clock.advance(30)
    world.open_hosts.add("primary.test")
    await scene.clock.advance(700)
    assert scene.radio.users == ["primary"] and scene.primary.has_radio
    assert scene.radio.since(returned) <= 2
    assert scene.is_off


@pytest.mark.parametrize("second", SECONDS)
async def test_a_primary_that_asks_gets_the_radio_at_once(scene: Scene, second: Second) -> None:
    """The standby does not see its web port, for example because its address has changed, and its ZHA tries less and less often."""
    await scene.outage()
    async with main_server(scene) as main:
        assert await scene.clock.run(main.hass.config_entries.async_setup(main.zha.entry_id)) is (second in ("drop_first", "accept_both"))
        await scene.clock.advance(100)
        # Where the radio serves whoever came last, or both, its ZHA did not have to wait.
        waits = second not in ("drop_first", "accept_both")
        assert main.zha.state is (ConfigEntryState.SETUP_RETRY if waits else ConfigEntryState.LOADED)
        assert scene.runner.holding is waits
        returned = scene.clock.now
        await scene.primary.greet()
        assert await scene.clock.run(main.keeper._take_radio_back()) is None
        assert scene.is_off and "standby" not in scene.radio.users
        await scene.clock.until(lambda: main.zha.state is ConfigEntryState.LOADED, 10)
        await scene.clock.advance(170)
        assert scene.radio.users == ["primary"] and main.zha.state is ConfigEntryState.LOADED
        assert (scene.radio.since(returned), scene.radio.since(returned, "primary")) == (0, 1 if waits else 0)
        assert main.problem is None


@pytest.mark.parametrize("second", ["gate"])
async def test_a_primary_whose_question_comes_to_nothing_asks_again(scene: Scene) -> None:
    """The standby needs longer to stop ZHA than it has for the answer."""
    await scene.outage()
    scene.zha.unloads = 100
    async with main_server(scene) as main:
        assert not await scene.clock.run(main.hass.config_entries.async_setup(main.zha.entry_id))
        reason = await scene.clock.run(main.keeper._take_radio_back(), RADIO_FREE_TIMEOUT)
        # The standby's own words, because it gives up before the primary does.
        assert "has not stopped on the standby within 60 seconds" in reason
        assert main.problem == reason
        await scene.clock.until(lambda: main.problem is None, 61)
        await scene.clock.until(lambda: main.zha.state is ConfigEntryState.LOADED, 10)
        assert scene.radio.users == ["primary"] and scene.is_off


# What must not depend on any of this.


async def test_a_failing_check_does_not_end_the_checks(scene: Scene, world: World, caplog: pytest.LogCaptureFixture) -> None:
    await scene.outage()
    with patch.object(scene.runner._takeover, "may_take", side_effect=ValueError("broken")):
        await scene.clock.advance(60)
    assert len([record for record in caplog.records if record.name.endswith("lifeboat.radio") and record.levelno >= logging.ERROR]) == 1
    world.open_hosts.add("primary.test")
    await scene.clock.advance(6)
    assert scene.is_off


async def test_a_failing_attempt_leaves_zha_disabled(scene: Scene, caplog: pytest.LogCaptureFixture) -> None:
    scene.primary.crash()
    with patch("custom_components.lifeboat.radio.async_why_unusable", side_effect=ValueError("broken")):
        await scene.clock.advance(HOUR)
    assert scene.is_off and scene.runner.warning is not None
    assert scene.titles == ["noir is down"]


async def test_the_watch_goes_on_without_the_radio(scene: Scene) -> None:
    with patch.object(Radio, "heard", side_effect=ValueError("broken")):
        await scene.clock.advance(60)
        scene.primary.crash()
        await scene.clock.advance(300)
        await scene.primary.beat()
        await scene.clock.settle()
    assert scene.titles == ["noir is down", "noir is back"]


async def test_the_watch_starts_without_the_radio(stage: Scene) -> None:
    with patch.object(Radio, "async_start", side_effect=ValueError("broken")):
        assert await stage.hass.config_entries.async_setup(stage.lifeboat.entry_id)
    stage.primary.boot()
    await stage.clock.advance(60)
    stage.primary.crash()
    await stage.clock.advance(300)
    assert stage.titles == ["noir is down"]
    assert stage.watcher.radio is None
    assert await stage.ask() == {"held": False}


@pytest.mark.parametrize("trouble", [None, "it stops slowly", "it is being stopped already", "it does not stop in time", "it fails to stop"])
async def test_a_crashed_standby_without_the_runner_gives_the_radio_back_too(stage: Scene, hass_storage: dict[str, Any], tmp_path: Path, trouble: str | None) -> None:
    """Home Assistant has started ZHA there, would do so again after every restart, and nothing else of Lifeboat's stops it."""
    with patch.object(Radio, "async_start", side_effect=ValueError("broken")):
        await start(stage, hass_storage, tmp_path)
    assert stage.radio.users == ["standby"] and stage.watcher.radio is None
    stage.zha.unloads = {None: 0.5, "it fails to stop": 0.5, "it does not stop in time": 100}.get(trouble, 40)
    if trouble == "it is being stopped already":
        stage.hass.async_create_task(stage.hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER))
        await stage.clock.advance(1)
        assert stage.entry.disabled_by is ConfigEntryDisabler.USER
    error = ValueError if trouble == "it fails to stop" else None
    with patch.object(stage.hass.config_entries, "async_unload_platforms_or_raise", wraps=stage.hass.config_entries.async_unload_platforms_or_raise, side_effect=error):
        reply = await stage.clock.run(stage.ask(), RADIO_FREE_LIMIT + 1)
    assert stage.entry.disabled_by is ConfigEntryDisabler.USER
    match trouble:
        case "it fails to stop":
            # Also when it is asked again, with the entry disabled by now.
            assert reply["code"] == "radio_in_use"
            assert (await stage.ask())["code"] == "radio_in_use"
        case "it does not stop in time":
            assert reply["code"] == "radio_in_use" and "60 seconds" in reply["message"]
            # It goes on after that.
            assert await stage.clock.run(stage.ask(), 41) == {"held": True}
            assert stage.is_off and stage.radio.users == []
        case _:
            assert reply == {"held": True}
            assert stage.is_off and stage.radio.users == []
            assert await stage.ask() == {"held": False}


@pytest.mark.parametrize("runs", [True, False])
async def test_a_zha_of_the_users_goes_on_when_the_primary_asks(stage: Scene, runs: bool) -> None:
    """It may have a radio of its own, and Lifeboat has nothing to do with it, whether or not it could start what takes over the primary's."""
    with patch.object(Radio, "async_start", autospec=True, side_effect=None if runs else ValueError("broken")):
        assert await stage.hass.config_entries.async_setup(stage.lifeboat.entry_id)
    assert (stage.watcher.radio is not None) is runs
    theirs = MockConfigEntry(domain="zha", data=DATA, version=5, minor_version=2)
    theirs.add_to_hass(stage.hass)
    assert await stage.clock.run(stage.hass.config_entries.async_setup(theirs.entry_id))
    await stage.primary.greet()
    assert await stage.clock.run(stage.ask()) == {"held": False}
    await stage.clock.advance(60)
    assert theirs.state is ConfigEntryState.LOADED and theirs.disabled_by is None
    assert stage.radio.users == ["standby"] and stage.zha.starts == 1
    await stage.clock.run(stage.hass.config_entries.async_unload(theirs.entry_id))


# Removing Lifeboat from the standby.


@pytest.mark.parametrize("running", [True, False])
async def test_removing_lifeboat_deletes_the_entry_and_the_copy(scene: Scene, database: Path, hass_storage: dict[str, Any], running: bool) -> None:
    """The entry would take the radio if somebody enabled it, and the copy has the key of the network in it."""
    if running:
        await scene.outage()
    else:
        assert await scene.clock.run(scene.hass.config_entries.async_unload(scene.lifeboat.entry_id))
    await scene.clock.run(scene.hass.config_entries.async_remove(scene.lifeboat.entry_id))
    assert scene.hass.config_entries.async_entries("zha") == []
    assert not database.exists() and "standby" not in scene.radio.users
    assert STORE not in hass_storage


async def test_removing_lifeboat_without_zigbee(stage: Scene, hass_storage: dict[str, Any], database: Path) -> None:
    """What is there is the user's."""
    database.write_bytes(b"theirs")
    MockConfigEntry(domain="zha", data=DATA, disabled_by=ConfigEntryDisabler.USER).add_to_hass(stage.hass)
    assert await stage.hass.config_entries.async_setup(stage.lifeboat.entry_id)
    await stage.clock.run(stage.hass.config_entries.async_remove(stage.lifeboat.entry_id))
    assert len(stage.hass.config_entries.async_entries("zha")) == 1 and database.exists()
    assert STORE not in hass_storage


async def test_a_copy_that_cannot_be_deleted_with_lifeboat_is_named_in_the_log(scene: Scene, database: Path, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    """Home Assistant removes Lifeboat all the same, so nothing else would ever mention it."""
    with patch("custom_components.lifeboat.zigbee._delete_copy", side_effect=PermissionError(13, "Permission denied")):
        await scene.clock.run(scene.hass.config_entries.async_remove(scene.lifeboat.entry_id))
    assert scene.hass.config_entries.async_entries("lifeboat") == []
    assert STORE not in hass_storage
    [warning] = [record.getMessage() for record in caplog.records if record.name == "custom_components.lifeboat" and record.levelno == logging.WARNING]
    assert str(database) in warning and "delete" in warning


async def test_reloading_lifeboat_deletes_nothing(scene: Scene, database: Path) -> None:
    record = scene.watcher.zigbee
    await scene.reload()
    assert database.exists() and scene.is_off
    assert scene.watcher.zigbee == record


async def test_nothing_of_a_takeover_stays_behind(scene: Scene) -> None:
    """ZHA's entry can outlive many starts of Lifeboat."""
    for _ in range(3):
        await scene.outage()
        await scene.reload()
        scene.primary.boot()
        await scene.clock.advance(60)
    assert not scene.entry._on_state_change
