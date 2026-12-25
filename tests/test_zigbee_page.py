"""Tests for the Zigbee takeover together with what the user sees of the standby: what an open page shows while the radio changes hands, and what the sensor does not. The house is that of test_radio.py."""

# The fixtures are imported, and then named again as parameters.
# ruff: noqa: F401, F811

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from math import ceil
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.importlib import async_import_module
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, MockUser

from custom_components.lifeboat.const import DOMAIN, PRIMARY_SENSOR
from custom_components.lifeboat.outage import Status
from custom_components.lifeboat.radio import Radio
from custom_components.lifeboat.zigbee import async_prepare

from .conftest import World
from .fake_zigbee import Clock
from .test_dashboard import ALSO, NOT_AVAILABLE, NOT_YET, TRYING, alert, plain, sections, tiles, under_the_alert
from .test_radio import HOUR, LEAK, Scene, hass_config_dir, scene, second, stage, start, usb
from .test_zigbee import network

DAY = 24 * HOUR
NAME = "Kitchen Sink Water"
GIVEN_UP = "Lifeboat has lost the Zigbee radio several times and has stopped trying."
CLOSED = "Last reason: The Zigbee radio at 192.0.2.9 has closed the connection: something else may be using it."
IN_USE = "Something else may be using it."
BEFORE_RETRY = 'Make sure that the main server is really down, then press "Try again".'


@pytest.fixture(autouse=True)
def calendar(hass: HomeAssistant, world: World, freezer, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the date follow the simulated time, for the page and for timers that are set to a date."""
    # The time of the loop now counts from 1970 as well. In so large a number, the nanosecond by which the loop rounds up is lost, and nothing would ever be due.
    monkeypatch.setattr(hass.loop, "_clock_resolution", 1e-6)
    set_time = Clock._set

    def follow(clock: Clock, time: float) -> None:
        set_time(clock, time)
        # In whole milliseconds, rounded up: a timer that finds itself a fraction of a microsecond early would be set again to the same time, forever.
        freezer.move_to(dt_util.utc_from_timestamp(ceil(world.wall * 1000) / 1000))

    monkeypatch.setattr(Clock, "_set", follow)
    freezer.move_to(dt_util.utc_from_timestamp(world.wall))


class Leak(BinarySensorEntity):
    """What ZHA makes of a leak sensor that has been dry so far."""

    _attr_device_class = BinarySensorDeviceClass.MOISTURE
    _attr_device_info = dr.DeviceInfo(identifiers={("zha", "aa:bb")}, name=NAME)
    _attr_is_on = False
    _attr_unique_id = "leak"


@pytest.fixture
def leak(stage: Scene) -> Iterator[None]:
    """Have ZHA create its entity once it runs, as the real one does."""

    async def create(_hass: HomeAssistant, _entry: MockConfigEntry, async_add_entities: Any) -> None:
        async_add_entities([Leak()])

    with patch("homeassistant.components.zha.binary_sensor.async_setup_entry", create):
        yield


class Browser:
    """A page that somebody has left open: it is loaded once, and then only when Home Assistant says that it has changed."""

    def __init__(self, scene: Scene) -> None:
        self._scene = scene
        self.reloads = 0
        self.config: dict[str, Any] = {}

    async def load(self) -> None:
        self.config = await self._scene.hass.data[LOVELACE_DATA].dashboards["lifeboat"].async_load(False)

    async def changed(self, event: Event) -> None:
        if event.data["url_path"] == "lifeboat":
            self.reloads += 1
            await self.load()

    async def wait(self) -> Browser:
        """Give the page the 3 s that it takes to follow a change."""
        await self._scene.clock.advance(4)
        return self

    @property
    def waiting(self) -> str | None:
        """The devices that cannot be controlled now."""
        heading, *_, names = sections(self.config)[-1]
        return plain(self._scene.hass, names) if heading in (ALSO, NOT_YET, NOT_AVAILABLE) else None

    @property
    def why(self) -> tuple[Any, ...]:
        """What is said about these devices."""
        heading, *cards, _ = sections(self.config)[-1]
        return heading, *(plain(self._scene.hass, card) for card in cards)

    @property
    def tiles(self) -> list[str]:
        return [card["entity"] for card in tiles(self.config)]

    @property
    def notes(self) -> list[str]:
        """What stands under the alert, as text, and the names of the buttons there."""
        hass = self._scene.hass
        return [
            card["name"] if card["type"] == "button" else alert(hass, card, "warning") if card["content"].startswith("<ha-alert") else plain(hass, card)
            for card in under_the_alert(self.config)
        ]


@pytest.fixture
async def browser(scene: Scene, leak: None) -> AsyncIterator[Browser]:
    """The page of a standby that shares one leak sensor, open since before the outage."""
    hass = scene.hass
    device = dr.async_get(hass).async_get_or_create(config_entry_id=scene.entry.entry_id, identifiers={("zha", "aa:bb")}, name=NAME)
    er.async_get(hass).async_get_or_create("binary_sensor", "zha", "leak", suggested_object_id=LEAK.partition(".")[2], config_entry=scene.entry, device_id=device.id)
    await scene.watcher.async_set_shown([LEAK])
    browser = Browser(scene)
    await scene.clock.advance(4)
    await browser.load()
    unsubscribe = hass.bus.async_listen("lovelace_updated", browser.changed)
    yield browser
    unsubscribe()


async def copy(scene: Scene, tmp_path: Path, made: float) -> None:
    """The primary sends a copy that was made then."""
    await async_prepare(scene.hass, scene.watcher, network(tmp_path, made=made))


def clock_time(timestamp: float) -> str:
    return f"{dt_util.as_local(dt_util.utc_from_timestamp(timestamp)):%H:%M}"


async def give_up(scene: Scene) -> None:
    """Something else has the radio: it closes each connection of the standby's after a while."""
    scene.radio.probed = 1.0
    scene.primary.crash()
    await scene.clock.advance(HOUR)
    assert scene.runner.given_up


async def press(hass: HomeAssistant, button: dict[str, Any], user: MockUser) -> None:
    """Do what the frontend does with a button."""
    assert button["type"] == "button" and button["tap_action"]["action"] == "perform-action"
    domain, action = button["tap_action"]["perform_action"].split(".")
    await hass.services.async_call(domain, action, {}, blocking=True, context=Context(user_id=user.id))


async def test_the_page_is_rebuilt_when_the_radio_changes_hands(scene: Scene, browser: Browser, world: World, tmp_path: Path) -> None:
    made = world.wall - 600
    await copy(scene, tmp_path, made)
    assert (browser.waiting, browser.tiles, browser.why) == (NAME, [], (ALSO,))

    await scene.outage()
    await browser.wait()
    assert (browser.waiting, browser.tiles) == (None, [LEAK])
    assert browser.notes == [f"Zigbee states are from {clock_time(made)} unless the device has reported since."]

    [connection] = scene.radio.open
    connection.drop()
    await scene.clock.advance(1)
    assert scene.is_off
    await browser.wait()
    assert (browser.waiting, browser.tiles, browser.notes) == (NAME, [], [])
    assert browser.why == (NOT_YET, TRYING)

    await scene.clock.until(lambda: scene.runner.holding, 90)
    assert (await browser.wait()).tiles == [LEAK]
    scene.primary.boot()
    await scene.clock.advance(60)
    assert (browser.waiting, browser.tiles, browser.why) == (NAME, [], (ALSO,))
    assert [card["type"] for card in sections(browser.config)[0]] == ["tile"]


async def test_during_an_attempt_the_devices_stay_where_they_are(scene: Scene, browser: Browser) -> None:
    """Home Assistant makes its entities unavailable as soon as ZHA is enabled, long before ZHA has anything to say about them."""
    scene.zha.loads = 60
    scene.primary.crash()
    await scene.clock.until(lambda: scene.zha.starts, 300)
    await browser.wait()
    reloads = browser.reloads
    for _ in range(10):
        state = scene.hass.states.get(LEAK)
        assert (state.state, state.attributes["restored"]) == ("unavailable", True)
        assert (browser.waiting, browser.tiles, browser.why) == (NAME, [], (NOT_YET, TRYING))
        await scene.clock.advance(5)
    assert browser.reloads == reloads
    await scene.clock.until(lambda: scene.runner.holding)
    assert (await browser.wait()).tiles == [LEAK]
    assert browser.waiting is None and "restored" not in scene.hass.states.get(LEAK).attributes


async def test_after_a_failed_attempt_nothing_has_moved(scene: Scene, browser: Browser) -> None:
    scene.zha.error = ValueError("broken")
    scene.primary.crash()
    await scene.clock.until(lambda: scene.zha.starts, 300)
    await browser.wait()
    reloads = browser.reloads
    # The second attempt included.
    await scene.clock.until(lambda: scene.zha.starts == 2, 90)
    await scene.clock.advance(30)
    assert scene.is_off and scene.hass.states.get(LEAK) is None
    assert (browser.waiting, browser.tiles, browser.reloads) == (NAME, [], reloads)


async def test_a_device_that_zha_cannot_reach_is_in_its_area(scene: Scene, browser: Browser, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Leak, "_attr_available", False)
    await scene.outage()
    await browser.wait()
    assert scene.hass.states.get(LEAK).state == "unavailable"
    assert (browser.waiting, browser.tiles) == (None, [LEAK])


async def test_the_page_says_why_the_radio_cannot_be_used(scene: Scene, browser: Browser) -> None:
    scene.radio.probed = ConnectionRefusedError()
    scene.primary.crash()
    await scene.clock.until(lambda: len(scene.radio.probes) == 2, 400)
    assert (await browser.wait()).notes == []
    assert browser.why == (NOT_YET, TRYING)
    await scene.clock.until(lambda: len(scene.radio.probes) == 3, 400)
    assert (await browser.wait()).notes == ["Zigbee devices cannot be controlled: The Zigbee radio at 192.0.2.9 does not accept a connection from the standby."]
    assert (browser.waiting, browser.why) == (NAME, (NOT_AVAILABLE,))
    # It has nothing else to say each time that this fails again.
    reloads = browser.reloads
    await scene.clock.advance(HOUR)
    assert len(scene.radio.probes) > 5 and browser.reloads == reloads
    scene.radio.probed = None
    await scene.clock.until(lambda: scene.runner.holding, 1000)
    [age] = (await browser.wait()).notes
    assert age.startswith("Zigbee states are from")


async def test_the_page_says_that_it_has_given_up_when_the_reason_stays_the_same(scene: Scene, browser: Browser) -> None:
    scene.radio.probed = ConnectionRefusedError()
    scene.primary.crash()
    await scene.clock.until(lambda: len(scene.radio.probes) == 3, 700)
    # From now on it is let in, and loses the radio each time.
    scene.radio.probed = 1.0
    await scene.clock.until(lambda: scene.watcher.zigbee.losses == 2, 2000)
    [warning] = (await browser.wait()).notes
    assert "has closed the connection" in warning
    await scene.clock.until(lambda: scene.runner.given_up, 1000)
    assert (await browser.wait()).notes == [f"{GIVEN_UP} {CLOSED} {BEFORE_RETRY}", "Try again"]


async def test_try_again_on_the_page(scene: Scene, browser: Browser, hass_read_only_user: MockUser) -> None:
    await give_up(scene)
    assert browser.notes == [f"{GIVEN_UP} {CLOSED} {BEFORE_RETRY}", "Try again"]
    assert (browser.waiting, browser.why) == (NAME, (NOT_AVAILABLE,))
    # Everybody who can see the page can press it.
    scene.radio.probed = None
    await press(scene.hass, under_the_alert(browser.config)[1], hass_read_only_user)
    assert (await browser.wait()).notes == []
    # So that it shows that something happens.
    assert (browser.waiting, browser.why) == (NAME, (NOT_YET, TRYING))
    await scene.clock.until(lambda: scene.runner.holding, 15)
    assert (await browser.wait()).tiles == [LEAK]


async def test_try_again_in_vain(scene: Scene, browser: Browser, hass_read_only_user: MockUser) -> None:
    await give_up(scene)
    probes = len(scene.radio.probes)
    await press(scene.hass, under_the_alert(browser.config)[1], hass_read_only_user)
    await scene.clock.advance(HOUR)
    # Three more times, and then it is up to the user again.
    assert len(scene.radio.probes) == probes + 3
    assert browser.notes == [f"{GIVEN_UP} {CLOSED} {BEFORE_RETRY}", "Try again"]


async def test_a_restarted_standby_still_offers_to_try_again(scene: Scene, browser: Browser, hass_read_only_user: MockUser) -> None:
    await give_up(scene)
    scene.radio.probed = None
    await scene.reload()
    await browser.load()
    # The reason is not known any more.
    assert browser.notes == [f"{GIVEN_UP} {IN_USE} {BEFORE_RETRY}", "Try again"]
    await press(scene.hass, under_the_alert(browser.config)[1], hass_read_only_user)
    await scene.clock.until(lambda: scene.runner.holding, 15)


async def test_the_page_gives_the_day_once_the_copy_is_a_day_old(scene: Scene, browser: Browser, world: World, tmp_path: Path) -> None:
    """Nothing else changes then, and it is not midnight either."""
    await copy(scene, tmp_path, world.wall - DAY + 600)
    # The one that counts is the last one.
    made = world.wall - DAY + HOUR
    await copy(scene, tmp_path, made)
    await scene.outage()
    await scene.clock.advance(1200)
    assert browser.notes == [f"Zigbee states are from {clock_time(made)} unless the device has reported since."]
    reloads = browser.reloads
    await scene.clock.advance(made + DAY - world.wall - 1)
    assert browser.reloads == reloads
    await scene.clock.advance(5)
    assert browser.reloads == reloads + 1
    assert browser.notes == [f"Zigbee states are from {clock_time(made)} on December 22 unless the device has reported since."]


async def test_the_day_is_added_after_a_restart_too(scene: Scene, browser: Browser, world: World, tmp_path: Path) -> None:
    made = world.wall - DAY + HOUR
    await copy(scene, tmp_path, made)
    await scene.reload()
    await scene.clock.advance(60)
    await scene.outage()
    await scene.clock.advance(made + DAY - world.wall + 5)
    assert "on December 22" in browser.notes[0]


async def test_the_day_is_added_if_the_page_was_slow_to_load(stage: Scene, leak: None, world: World, hass_storage: dict[str, Any], tmp_path: Path) -> None:
    """The standby crashed with the radio, and has it again before it has a page. After that, nothing changes until the copy is a day old."""

    async def load(*args: Any) -> Any:
        module = await async_import_module(*args)
        await asyncio.sleep(4.5)
        assert stage.lifeboat.runtime_data.radio.holding
        return module

    stage.zha.loads = stage.zha.creates = stage.radio.takes = 0
    made = world.wall - DAY + HOUR
    er.async_get(stage.hass).async_get_or_create("binary_sensor", "zha", "leak", suggested_object_id=LEAK.partition(".")[2])
    with patch("custom_components.lifeboat.async_import_module", load):
        await start(stage, hass_storage, tmp_path, made=made, shown=[LEAK])
    browser = Browser(stage)
    await browser.load()
    unsubscribe = stage.hass.bus.async_listen("lovelace_updated", browser.changed)
    await stage.clock.advance(made + DAY - world.wall + 5)
    unsubscribe()
    assert browser.notes == [f"Zigbee states are from {clock_time(made)} on December 22 unless the device has reported since."]


async def test_an_open_page_follows_the_record_of_the_copy(scene: Scene, browser: Browser, world: World) -> None:
    await scene.outage()
    told = Mock()
    scene.watcher.async_listen_zigbee(told)
    for number, made in enumerate((world.wall - 2 * HOUR, world.wall - HOUR), 1):
        await scene.watcher.async_set_zigbee(replace(scene.watcher.zigbee, made=made))
        # At once, not only with the next look at the radio.
        assert told.call_count == number
        assert (await browser.wait()).notes == [f"Zigbee states are from {clock_time(made)} unless the device has reported since."]
    await scene.clock.advance(made + DAY - world.wall + 5)
    assert "on December 23" in browser.notes[0]


async def test_a_copy_that_was_never_finished_has_no_age(scene: Scene, browser: Browser) -> None:
    await scene.watcher.async_set_zigbee(replace(scene.watcher.zigbee, made=0))
    await scene.outage()
    assert (await browser.wait()).notes == []


async def test_without_zigbee_the_page_does_not_mention_it(stage: Scene) -> None:
    assert await stage.hass.config_entries.async_setup(stage.lifeboat.entry_id)
    stage.primary.boot()
    await stage.clock.advance(60)
    stage.primary.crash()
    await stage.clock.advance(HOUR)
    browser = Browser(stage)
    await browser.load()
    assert browser.notes == []


async def test_a_page_that_fails_does_not_keep_the_radio(scene: Scene, world: World, caplog: pytest.LogCaptureFixture) -> None:
    def fail() -> None:
        raise ValueError("broken page")

    await scene.outage()
    unsubscribe = scene.watcher.async_listen_zigbee(fail)
    world.open_hosts.add("primary.test")
    await scene.clock.advance(7)
    unsubscribe()
    assert scene.is_off
    assert "broken page" in caplog.text


# The sensor for the primary, which the takeover must not touch.


@pytest.fixture(params=[True, False], ids=["zigbee", "no zigbee"])
def has_zigbee(request: pytest.FixtureRequest) -> bool:
    return request.param


@pytest.fixture
def speaks_after() -> float:
    """When the primary sends its first heartbeat, which decides how far the heartbeats are from the standby's looks at the network."""
    return 20


@pytest.fixture
async def house(stage: Scene, tmp_path: Path, has_zigbee: bool, speaks_after: float) -> Scene:
    """Everything is fine, and the primary has just sent a heartbeat."""
    assert await stage.hass.config_entries.async_setup(stage.lifeboat.entry_id)
    stage.primary.speaks_after = speaks_after
    stage.primary.boot()
    await stage.clock.advance(speaks_after + 15)
    if has_zigbee:
        await async_prepare(stage.hass, stage.watcher, network(tmp_path, made=5.0))
    await stage.clock.advance(15)
    assert stage.hass.states.get(PRIMARY_SENSOR).state == "on"
    return stage


@pytest.fixture
def shown(house: Scene) -> Iterator[list[str]]:
    """The states of the sensor from now on."""
    states: list[str] = []

    @callback
    def note(event: Event) -> None:
        if event.data["entity_id"] == PRIMARY_SENSOR:
            states.append(event.data["new_state"].state)

    unsubscribe = house.hass.bus.async_listen(EVENT_STATE_CHANGED, note)
    yield states
    unsubscribe()


@pytest.mark.parametrize("speaks_after", [16, 18.5, 20, 22, 24.5, 27, 30])
async def test_a_crash_only_turns_the_sensor_off(house: Scene, shown: list[str]) -> None:
    """Heartbeats are overdue some seconds before the outage is declared."""
    house.primary.crash()
    await house.clock.until(lambda: house.watcher.status is Status.DOWN, 200)
    await house.clock.advance(60)
    assert shown == ["off"]


@pytest.mark.parametrize("late", [180, 181, 186, 189])
async def test_a_late_heartbeat_does_not_change_the_sensor(house: Scene, shown: list[str], late: float) -> None:
    """Before the watch has looked again, nobody has noticed that it is late."""
    house.primary.seen = False
    await house.clock.advance(late)
    house.primary.seen = True
    await house.primary.beat()
    await house.clock.advance(60)
    assert shown == []


@pytest.mark.parametrize("has_zigbee", [True])
async def test_what_changes_about_zigbee_while_heartbeats_are_overdue(house: Scene, shown: list[str]) -> None:
    told = Mock()
    house.watcher.async_listen_zigbee(told)
    house.primary.crash()
    await house.clock.advance(182)
    assert (house.watcher.status, house.watcher.visible_status) == (Status.UP, Status.UNKNOWN)
    await house.watcher.async_set_zigbee(replace(house.watcher.zigbee, made=6.0))
    await house.clock.advance(1)
    assert told.call_count == 1 and shown == []
    await house.clock.until(lambda: house.watcher.status is Status.DOWN, 15)
    await house.clock.settle()
    assert shown == ["off"]


# The action.


async def test_try_again_on_a_primary(hass: HomeAssistant, primary_entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(primary_entry.entry_id)
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(DOMAIN, "retry_zigbee_takeover", {}, blocking=True)
    assert str(error.value) == "Lifeboat is not running as the standby on this Home Assistant instance"
    assert await hass.config_entries.async_unload(primary_entry.entry_id)


@pytest.mark.parametrize(("has_zigbee", "why"), [(True, "the primary is up"), (True, "the router is away"), (False, "there is no copy"), (True, None)])
async def test_try_again_says_if_it_does_nothing(house: Scene, world: World, why: str | None) -> None:
    async def press() -> None:
        await house.hass.services.async_call(DOMAIN, "retry_zigbee_takeover", {}, blocking=True)

    if why != "the primary is up":
        house.radio.probed = 1.0
        house.primary.crash()
        await house.clock.advance(HOUR)
        house.radio.probed = None
    if why == "the router is away":
        world.open_hosts.discard("router.test")
    given_up = house.runner.given_up
    assert given_up is (why in ("the router is away", None))
    if why is None:
        await house.clock.run(press())
        await house.clock.until(lambda: house.runner.holding, 15)
        return
    with pytest.raises(ServiceValidationError) as error:
        await house.clock.run(press())
    assert error.value.translation_key == "takeover_not_due"
    assert all(reason in str(error.value) for reason in ("main server", "router", "copy"))
    assert house.runner.given_up is given_up


async def test_try_again_without_the_runner(stage: Scene) -> None:
    with patch.object(Radio, "async_start", side_effect=ValueError("broken")):
        assert await stage.hass.config_entries.async_setup(stage.lifeboat.entry_id)
    with pytest.raises(HomeAssistantError) as error:
        await stage.hass.services.async_call(DOMAIN, "retry_zigbee_takeover", {}, blocking=True)
    assert str(error.value) == "Lifeboat could not start what takes over the Zigbee radio. The log says why"
