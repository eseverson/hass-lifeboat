"""Tests for the alerts about Zigbee sensors, which the standby only hears while it has the radio. The house is that of test_radio.py."""

# The fixtures are imported, and then named again as parameters.
# ruff: noqa: F401, F811

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any, override
from unittest.mock import patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, async_capture_events

from custom_components.lifeboat.naming import async_apply
from custom_components.lifeboat.outage import Status
from custom_components.lifeboat.watch import Watcher
from custom_components.lifeboat.zigbee import async_prepare, async_prepared_entry

from .conftest import World
from .test_radio import Scene, hass_config_dir, scene, second, stage, start, usb
from .test_safety import DETECTED, NO_MORE
from .test_zigbee import network

# By unique ID: the entity ID and the name.
SINK, BOILER = "aa:bb-1-1280", "cc:dd-1-1280"
SENSORS = {SINK: ("binary_sensor.kitchen_sink_water", "Kitchen Sink Water"), BOILER: ("binary_sensor.boiler", "Boiler")}
BOILER_DETECTED = "Water detected: Boiler"


class Leak(BinarySensorEntity):
    """What ZHA makes of a leak sensor."""

    _attr_device_class = BinarySensorDeviceClass.MOISTURE
    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False

    def __init__(self, unique_id: str, wet: dict[str, bool]) -> None:
        self._attr_unique_id = unique_id
        self._attr_device_info = dr.DeviceInfo(identifiers={("zha", unique_id)}, name=SENSORS[unique_id][1])
        self._wet = wet

    @property
    @override
    def is_on(self) -> bool:
        return self._wet[self.unique_id]


class Sensors:
    """The leak sensors in the primary's Zigbee network, and what ZHA on the standby knows of them."""

    def __init__(self, scene: Scene, tmp_path: Path, world: World) -> None:
        self._scene = scene
        self._tmp_path = tmp_path
        self._world = world
        self._entities: dict[str, Leak] = {}
        # What is in the standby's database, with which ZHA starts.
        self.wet = dict.fromkeys(SENSORS, False)

    async def create(self, _hass: HomeAssistant, _entry: MockConfigEntry, async_add_entities: Any) -> None:
        """Takes the place of async_setup_entry of ZHA's binary sensors."""
        self._entities = {unique_id: Leak(unique_id, self.wet) for unique_id in SENSORS}
        async_add_entities(self._entities.values())

    async def describe(self) -> None:
        """The primary describes them, which is what registers them on the standby."""
        hass, watcher = self._scene.hass, self._scene.watcher
        items = [
            {
                "kind": "zha",
                "standby_ref": [unique_id],
                "identifiers": [["zha", unique_id]],
                "name": name,
                "area": None,
                "entities": [{"key": unique_id, "entity_id": entity_id, "original_device_class": "moisture", "has_entity_name": True, "show": True}],
            }
            for unique_id, (entity_id, name) in SENSORS.items()
        ]
        shown, missing, _ = async_apply(hass, items, watcher.shown, async_prepared_entry(hass, watcher))
        assert missing == []
        await watcher.async_set_shown(shown)

    async def copy(self, *wet: str) -> None:
        """The primary sends a new copy, in whose database these are on."""
        await async_prepare(self._scene.hass, self._scene.watcher, network(self._tmp_path, made=self._world.wall))
        self.wet.update({unique_id: unique_id in wet for unique_id in SENSORS})

    async def report(self, unique_id: str, wet: bool) -> None:
        """One of them says something while ZHA runs on the standby."""
        assert self.state(unique_id).state in ("on", "off")
        self.wet[unique_id] = wet
        self._entities[unique_id].async_write_ha_state()
        await self._scene.clock.settle()

    def state(self, unique_id: str = SINK) -> State | None:
        return self._scene.hass.states.get(SENSORS[unique_id][0])


@pytest.fixture
def zha_sensors(stage: Scene, tmp_path: Path, world: World) -> Iterator[Sensors]:
    """Have ZHA create the sensors once it runs, as the real one does."""
    sensors = Sensors(stage, tmp_path, world)
    with patch("homeassistant.components.zha.binary_sensor.async_setup_entry", sensors.create):
        yield sensors


@pytest.fixture
async def sensors(scene: Scene, zha_sensors: Sensors) -> Sensors:
    """The primary shares both of them."""
    await zha_sensors.describe()
    return zha_sensors


async def lose_the_radio(scene: Scene) -> None:
    [connection] = scene.radio.open
    connection.drop()
    await scene.clock.advance(1)
    assert scene.is_off


async def be_gone_for_a_moment(scene: Scene) -> None:
    """The sensor cannot be reached, and then says the same as before. That must not start the minute over in which it has to be off."""
    entity_id, name = SENSORS[SINK]
    for state in ("unavailable", "off"):
        scene.hass.states.async_set(entity_id, state, {"friendly_name": name})
        await scene.clock.settle()


async def primary_returns(scene: Scene) -> None:
    """The primary is up again and has the radio. It sends no copy by itself here."""
    scene.primary.boot()
    await scene.clock.advance(60)
    assert scene.primary.has_radio


async def test_a_zigbee_sensor_that_was_on_before_the_outage(scene: Scene, sensors: Sensors) -> None:
    """The primary may have told the user about it, but the standby cannot tell an old leak from a new one."""
    await sensors.copy(SINK)
    await scene.outage()
    assert scene.titles == ["noir is down", DETECTED]
    await sensors.report(BOILER, True)
    assert scene.titles == ["noir is down", DETECTED, BOILER_DETECTED]
    await sensors.report(SINK, False)
    await scene.clock.advance(60)
    assert scene.titles == ["noir is down", DETECTED, BOILER_DETECTED, NO_MORE]


# What the primary has in its database can be out of date. In each of these, that must not hide a new leak.


@pytest.mark.parametrize("restarts", [False, True])
async def test_the_primary_comes_back_with_an_on_that_is_out_of_date(scene: Scene, sensors: Sensors, restarts: bool) -> None:
    """A battery sensor that dried during the outage does not tell the primary so until it reports again."""
    await sensors.copy(SINK)
    await scene.outage()
    await sensors.report(SINK, False)
    await primary_returns(scene)
    await sensors.copy(SINK)
    if restarts:
        await scene.reload()
        await scene.primary.beat()
    scene.phone.clear()
    await scene.outage()
    assert scene.titles == ["noir is down", DETECTED]
    # One takeover later, still without a word from the sensor.
    await primary_returns(scene)
    await sensors.copy(SINK)
    scene.phone.clear()
    await scene.outage()
    assert scene.titles == ["noir is down", DETECTED]


async def test_an_on_that_is_out_of_date_after_a_long_outage(scene: Scene, sensors: Sensors) -> None:
    """After 6 hours, the primary takes a battery sensor for unavailable at first, and has the old "on" again later."""
    await sensors.copy(SINK)
    await scene.outage()
    await sensors.report(SINK, False)
    await primary_returns(scene)
    await sensors.copy()
    await sensors.copy(SINK)
    scene.phone.clear()
    await scene.outage()
    assert scene.titles == ["noir is down", DETECTED]


async def test_a_sensor_that_dried_right_before_the_crash(scene: Scene, sensors: Sensors) -> None:
    """The primary could not send another copy. When the sensor is wet again, that is no change for ZHA here."""
    await sensors.copy(SINK)
    await scene.outage()
    await sensors.report(SINK, True)
    assert scene.titles == ["noir is down", DETECTED]


@pytest.mark.parametrize("copied", [True, False], ids=["with a new copy", "without a new copy"])
async def test_the_next_outage(scene: Scene, sensors: Sensors, copied: bool) -> None:
    """The primary had the radio in between, so the sensor may have been dry."""
    await sensors.copy(SINK)
    await scene.outage()
    await primary_returns(scene)
    if copied:
        await sensors.copy(SINK)
    await scene.outage()
    assert scene.titles == ["noir is down", DETECTED, "noir is back", "noir is down", DETECTED]


async def test_other_sensors_are_not_forgotten(scene: Scene, sensors: Sensors) -> None:
    """They reach the standby all the time, so what they said last still counts when the primary is back."""
    er.async_get(scene.hass).async_get_or_create("binary_sensor", "mqtt", "bath", suggested_object_id="bath", original_device_class="moisture")
    await scene.watcher.async_set_shown([*scene.watcher.shown, "binary_sensor.bath"])
    for state in ("off", "on"):
        scene.hass.states.async_set("binary_sensor.bath", state)
        await scene.clock.settle()
    await scene.primary.beat()
    await scene.outage()
    for state in ("unavailable", "on"):
        scene.hass.states.async_set("binary_sensor.bath", state)
        await scene.clock.settle()
    assert scene.titles == ["noir is down"]


async def test_taking_the_radio_again(scene: Scene, sensors: Sensors) -> None:
    """One alarm gives one alert."""
    await sensors.copy(SINK)
    await scene.outage()
    await lose_the_radio(scene)
    # While ZHA starts, Home Assistant has a state for the sensor that says nothing.
    await scene.clock.until(lambda: scene.zha.starts == 2, 90)
    assert (sensors.state().state, sensors.state().attributes["restored"]) == ("unavailable", True)
    await scene.clock.until(lambda: scene.runner.holding)
    assert sensors.state().state == "on"
    assert scene.titles == ["noir is down", DETECTED]


@pytest.mark.parametrize("had_radio", [False, True])
async def test_a_restart_in_an_outage(scene: Scene, sensors: Sensors, had_radio: bool) -> None:
    """One alarm gives one alert, whether that was sent before the restart or not, and still gets its all-clear."""
    await sensors.copy(SINK)
    if had_radio:
        await scene.outage()
    else:
        scene.primary.crash()
        await scene.clock.until(lambda: scene.watcher.status is Status.DOWN, 300)
    assert scene.zha.starts == had_radio
    await scene.reload()
    await scene.clock.until(lambda: scene.runner.holding, 300)
    assert scene.titles == ["noir is down", DETECTED]
    await sensors.report(SINK, False)
    await scene.clock.advance(60)
    assert scene.titles == ["noir is down", DETECTED, NO_MORE]


async def until_off(scene: Scene, sensors: Sensors) -> None:
    """Wait until ZHA has started and says what is in its database."""
    await scene.clock.until(lambda: (state := sensors.state()) is not None and state.state == "off", 300)


async def lose_power_after_an_alarm(scene: Scene, sensors: Sensors) -> None:
    """The alarm has been announced, but ZHA's database does not have it yet: ZHA starts again with the old "off"."""
    await scene.outage()
    await sensors.report(SINK, True)
    assert scene.titles == ["noir is down", DETECTED]
    sensors.wet[SINK] = False
    await scene.reload()
    await until_off(scene, sensors)


@pytest.mark.parametrize(("seconds", "is_new"), [(59, False), (61, True)])
async def test_an_alarm_that_a_power_cut_kept_out_of_zhas_database(scene: Scene, sensors: Sensors, seconds: int, is_new: bool) -> None:
    """A false "No more water" would be worse than none. But the sensor may really be dry, so later on it is announced again."""
    await lose_power_after_an_alarm(scene, sensors)
    await scene.clock.advance(30)
    await be_gone_for_a_moment(scene)
    await scene.clock.advance(seconds - 30)
    assert scene.titles == ["noir is down", DETECTED]
    await sensors.report(SINK, True)
    told = ["noir is down", DETECTED, *([DETECTED] if is_new else [])]
    assert scene.titles == told
    # From then on it is like any other.
    await sensors.report(SINK, False)
    await scene.clock.advance(59)
    assert scene.titles == told
    await scene.clock.advance(1)
    assert scene.titles == [*told, NO_MORE]


async def test_taking_the_radio_again_after_a_power_cut(scene: Scene, sensors: Sensors) -> None:
    """That takes more than a minute, and brings the same "off" from the same database. It is neither a proof nor the start of another minute."""
    await lose_power_after_an_alarm(scene, sensors)
    await scene.clock.until(lambda: scene.runner.holding)
    await lose_the_radio(scene)
    await until_off(scene, sensors)
    await scene.clock.until(lambda: scene.runner.holding)
    assert scene.titles == ["noir is down", DETECTED]
    await sensors.report(SINK, True)
    assert scene.titles == ["noir is down", DETECTED, DETECTED]


async def test_a_second_power_cut(scene: Scene, sensors: Sensors) -> None:
    """The sensor may have been dry between the two."""
    await lose_power_after_an_alarm(scene, sensors)
    await scene.clock.advance(61)
    sensors.wet[SINK] = True
    await scene.reload()
    await scene.clock.until(lambda: scene.runner.holding, 300)
    assert scene.titles == ["noir is down", DETECTED, DETECTED]


async def test_the_outage_after_an_alarm_that_a_power_cut_kept_out_of_zhas_database(scene: Scene, sensors: Sensors) -> None:
    """The alarm is over with the outage it belongs to, so the sensor is like any other in the next one, also without a new copy."""
    await lose_power_after_an_alarm(scene, sensors)
    await scene.clock.until(lambda: scene.runner.holding)
    await lose_the_radio(scene)
    await primary_returns(scene)
    scene.phone.clear()
    await scene.outage()
    await sensors.report(SINK, True)
    await sensors.report(SINK, False)
    await scene.clock.advance(60)
    assert scene.titles == ["noir is down", DETECTED, NO_MORE]


async def test_another_sensor_that_is_off_after_a_power_cut(scene: Scene, sensors: Sensors) -> None:
    """Its integration has asked the device or the broker, so it is off."""
    er.async_get(scene.hass).async_get_or_create("binary_sensor", "mqtt", "bath", suggested_object_id="bath", original_device_class="moisture")
    await scene.watcher.async_set_shown([*scene.watcher.shown, "binary_sensor.bath"])
    await scene.outage()
    scene.hass.states.async_set("binary_sensor.bath", "on", {"friendly_name": "Bath"})
    await scene.clock.settle()
    scene.hass.states.async_remove("binary_sensor.bath")
    await scene.reload()
    scene.hass.states.async_set("binary_sensor.bath", "off", {"friendly_name": "Bath"})
    await scene.clock.settle()
    await scene.clock.advance(59)
    assert scene.titles == ["noir is down", "Water detected: Bath"]
    await scene.clock.advance(1)
    assert scene.titles == ["noir is down", "Water detected: Bath", "No more water: Bath"]


async def start_after_crash(stage: Scene, sensors: Sensors, hass_storage: dict[str, Any], tmp_path: Path, lifeboat_takes: float, **disk: Any) -> None:
    """Start a standby that crashed with the radio. ZHA is still enabled then, and does not wait for Lifeboat."""
    entity_id, name = SENSORS[SINK]
    er.async_get(stage.hass).async_get_or_create("binary_sensor", "zha", SINK, suggested_object_id=entity_id.partition(".")[2], original_name=name, original_device_class="moisture")
    stage.zha.loads = stage.radio.takes = 0
    load, before = Watcher.async_load, []

    async def slow(watcher: Watcher) -> Any:
        await asyncio.sleep(lifeboat_takes)
        before.append(sensors.state())
        return await load(watcher)

    with patch.object(Watcher, "async_load", slow):
        await start(stage, hass_storage, tmp_path, shown=[entity_id], **disk)
    assert (before[0] and before[0].state) == (("on" if sensors.wet[SINK] else "off") if lifeboat_takes else None)


who_is_first = pytest.mark.parametrize("lifeboat_takes", [0, 4], ids=["Lifeboat first", "ZHA first"])


@who_is_first
async def test_a_standby_that_crashed_with_the_radio(stage: Scene, zha_sensors: Sensors, hass_storage: dict[str, Any], tmp_path: Path, lifeboat_takes: float) -> None:
    zha_sensors.wet[SINK] = True
    await start_after_crash(stage, zha_sensors, hass_storage, tmp_path, lifeboat_takes)
    await stage.clock.until(lambda: stage.runner.holding, 15)
    # The outage was announced before the crash.
    assert stage.titles == [DETECTED]


@who_is_first
async def test_a_crash_while_the_primary_was_coming_back(stage: Scene, zha_sensors: Sensors, hass_storage: dict[str, Any], tmp_path: Path, lifeboat_takes: float) -> None:
    """If ZHA says something here before Lifeboat stops it, nobody else has heard it."""
    zha_sensors.wet[SINK] = True
    await start_after_crash(stage, zha_sensors, hass_storage, tmp_path, lifeboat_takes, status="up")
    assert stage.titles == ([DETECTED] if lifeboat_takes else [])
    # The primary is down after all. Until that is clear, it could just be starting as well.
    await stage.clock.until(lambda: stage.runner.holding, 900)
    assert stage.titles == ([DETECTED, "noir is down"] if lifeboat_takes else ["noir is down", DETECTED])


async def test_a_zigbee_sensor_that_is_on_when_it_is_labeled(scene: Scene, sensors: Sensors) -> None:
    """The primary is there then, but does not hear it while ZHA runs here."""
    shown = scene.watcher.shown
    await scene.watcher.async_set_shown([SENSORS[BOILER][0]])
    await sensors.copy(SINK)
    await scene.outage()
    assert scene.titles == ["noir is down"]
    await scene.watcher.async_set_shown(shown)
    assert scene.titles == ["noir is down", DETECTED]
    await scene.watcher.async_set_shown(shown[::-1])
    assert scene.titles == ["noir is down", DETECTED]


@pytest.mark.parametrize("lost", [True, False], ids=["radio lost", "primary's port open"])
async def test_no_all_clear_for_a_sensor_that_cannot_be_heard_any_more(scene: Scene, sensors: Sensors, lost: bool) -> None:
    """A sensor in a puddle flutters, so its "off" from a few seconds before is no proof."""
    await scene.outage()
    await sensors.report(SINK, True)
    await sensors.report(SINK, False)
    await scene.clock.advance(5)
    if lost:
        await lose_the_radio(scene)
    else:
        scene.primary.speaks_after = None
        scene.primary.boot()
    await scene.clock.advance(57)
    assert sensors.state() is None
    assert scene.titles == ["noir is down", DETECTED]
    if not lost:
        scene.primary.crash()
    await scene.clock.until(lambda: scene.runner.holding, 600)
    await scene.clock.advance(120)
    assert scene.titles == ["noir is down", DETECTED]
    await sensors.report(SINK, True)
    assert scene.titles == ["noir is down", DETECTED, DETECTED]


async def test_an_alarm_after_the_primary_was_heard_while_zha_still_runs_here(scene: Scene, sensors: Sensors) -> None:
    """Only the standby hears the sensor then, and heartbeats go on."""
    calls = async_capture_events(scene.hass, "call_service")
    await scene.outage()
    scene.zha.unloads = 200
    scene.primary.boot()
    await scene.clock.until(lambda: scene.watcher.status is Status.UP)
    assert scene.titles == ["noir is down", "noir is back"]
    await sensors.report(SINK, True)
    assert scene.titles[2:] == [DETECTED]
    assert calls[-1].data["service_data"]["message"] == "Noticed by the standby while it has the Zigbee radio."
    await scene.clock.advance(65)
    # It flutters, with a heartbeat in each pause.
    for _ in range(2):
        await sensors.report(SINK, False)
        await scene.clock.advance(35)
        await sensors.report(SINK, True)
    assert scene.watcher.status is Status.UP
    assert scene.titles[2:] == [DETECTED]
    # Once ZHA has stopped here, it is up to the primary to say that it is over.
    await sensors.report(SINK, False)
    await scene.clock.until(lambda: scene.is_off, 200)
    await scene.clock.advance(60)
    assert scene.watcher.announced == []


async def test_an_all_clear_after_the_primary_was_heard_while_zha_still_runs_here(scene: Scene, sensors: Sensors) -> None:
    await scene.outage()
    await sensors.report(SINK, True)
    scene.zha.unloads = 200
    scene.primary.boot()
    await scene.clock.until(lambda: scene.watcher.status is Status.UP)
    await sensors.report(SINK, False)
    await scene.clock.advance(35)
    await be_gone_for_a_moment(scene)
    await scene.clock.advance(24)
    assert scene.titles == ["noir is down", DETECTED, "noir is back"]
    await scene.clock.advance(1)
    assert scene.titles == ["noir is down", DETECTED, "noir is back", NO_MORE]
    await scene.clock.until(lambda: scene.is_off, 300)


async def test_another_sensor_waits_for_the_declaration_all_the_same(scene: Scene, sensors: Sensors) -> None:
    """The primary may hear that one, also while ZHA still runs here."""
    er.async_get(scene.hass).async_get_or_create("binary_sensor", "mqtt", "bath", suggested_object_id="bath", original_device_class="moisture")
    await scene.watcher.async_set_shown([*scene.watcher.shown, "binary_sensor.bath"])
    await scene.outage()
    scene.zha.unloads = 200
    scene.primary.boot()
    await scene.clock.until(lambda: scene.watcher.status is Status.UP)
    scene.phone.clear()
    scene.primary.crash()
    scene.hass.states.async_set("binary_sensor.bath", "on", {"friendly_name": "Bath"})
    await scene.clock.settle()
    assert scene.titles == []
    await sensors.report(SINK, True)
    assert scene.titles == [DETECTED]
    await scene.clock.until(lambda: scene.runner.holding, 600)
    scene.zha.unloads = 0.5
    assert scene.titles == [DETECTED, "noir is down", "Water detected: Bath"]
