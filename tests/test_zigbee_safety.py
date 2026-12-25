"""Tests for the alerts about Zigbee sensors, which the standby only hears while it has the radio. What they were before that it knows from the copy of the network. The house is that of test_radio.py."""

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
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.naming import async_apply
from custom_components.lifeboat.outage import Status
from custom_components.lifeboat.safety import SafetyWatch
from custom_components.lifeboat.watch import Watcher
from custom_components.lifeboat.zigbee import async_prepare, async_prepared_entry

from .conftest import World
from .test_radio import Scene, hass_config_dir, scene, second, stage, start, usb
from .test_safety import DETECTED, NO_MORE
from .test_zigbee import network

# By unique ID: the entity ID and the name. The first one is on in the copy that the house begins with.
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
        # What is in ZHA's database, with which it starts.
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

    async def copy(self, *alarms: str, **changes: Any) -> None:
        """The primary sends a new copy, in which these are on."""
        await async_prepare(self._scene.hass, self._scene.watcher, network(self._tmp_path, made=self._world.wall, alarms=list(alarms), **changes))

    async def report(self, unique_id: str, wet: bool) -> None:
        """One of them says something while the standby has the radio."""
        assert self._scene.runner.holding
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


async def primary_returns(scene: Scene) -> None:
    """The primary is up again and has the radio. It sends no copy by itself here."""
    scene.primary.boot()
    await scene.clock.advance(60)
    assert scene.primary.has_radio


async def test_a_zigbee_sensor_that_was_on_in_the_copy(scene: Scene, sensors: Sensors) -> None:
    """The primary has told the user about one of them. The other one has turned on since."""
    await sensors.copy(SINK)
    sensors.wet |= {SINK: True, BOILER: True}
    await scene.outage()
    assert sensors.state().state == sensors.state(BOILER).state == "on"
    assert scene.titles == ["noir is down", BOILER_DETECTED]
    # That it is dry again is of no interest, because nobody was told here that it was wet.
    await sensors.report(SINK, False)
    await scene.clock.advance(60)
    assert len(scene.titles) == 2
    # From then on it is like any other.
    await sensors.report(SINK, True)
    await sensors.report(SINK, False)
    await scene.clock.advance(60)
    assert scene.titles[2:] == [DETECTED, NO_MORE]


async def test_the_copy_arrives_before_its_sensors_are_registered(scene: Scene, zha_sensors: Sensors) -> None:
    """The primary can only describe them to a standby that has the network."""
    assert scene.watcher.zigbee.alarms == [SINK]
    assert not [entry for entry in er.async_get(scene.hass).entities.values() if entry.platform == "zha"]
    await zha_sensors.describe()
    zha_sensors.wet[SINK] = True
    await scene.outage()
    assert scene.titles == ["noir is down"]


@pytest.mark.parametrize("on", [True, False])
async def test_a_new_copy_replaces_what_was_known_from_an_earlier_outage(scene: Scene, sensors: Sensors, on: bool) -> None:
    """Whatever ZHA said here then, the primary has heard the sensor since."""
    await sensors.copy()
    sensors.wet[SINK] = not on
    await scene.outage()
    await primary_returns(scene)
    await sensors.copy(*([SINK] if on else []))
    scene.phone.clear()
    sensors.wet[SINK] = True
    await scene.outage()
    assert scene.titles == (["noir is down"] if on else ["noir is down", DETECTED])


async def test_a_zha_that_was_set_up_anew_on_the_primary(scene: Scene, sensors: Sensors) -> None:
    """Its sensors are deleted here and registered again, under the same names."""
    await sensors.copy()
    sensors.wet[SINK] = True
    await scene.outage()
    await primary_returns(scene)
    await sensors.copy(entry_id="01ANOTHERZHAENTRY")
    assert er.async_get(scene.hass).async_get(SENSORS[SINK][0]) is None
    await sensors.describe()
    scene.phone.clear()
    await scene.outage()
    assert scene.titles == ["noir is down", DETECTED]


async def test_without_a_new_copy_what_was_known_stays(scene: Scene, sensors: Sensors) -> None:
    """The primary has crashed again before it could send one."""
    await sensors.copy()
    sensors.wet[SINK] = True
    await scene.outage()
    # That it has lost the radio is in the same record as the copy.
    await lose_the_radio(scene)
    await primary_returns(scene)
    await scene.outage()
    assert scene.titles == ["noir is down", DETECTED, "noir is back", "noir is down"]


async def test_a_new_copy_says_nothing_about_other_sensors(scene: Scene, sensors: Sensors) -> None:
    """They reach the standby all the time, so what they said last is still the best there is."""
    er.async_get(scene.hass).async_get_or_create("binary_sensor", "mqtt", "bath", suggested_object_id="bath", original_device_class="moisture")
    await scene.watcher.async_set_shown([*scene.watcher.shown, "binary_sensor.bath"])
    for state in ("off", "on"):
        scene.hass.states.async_set("binary_sensor.bath", state)
        await scene.clock.settle()
    await scene.primary.beat()
    await sensors.copy()
    await scene.outage()
    for state in ("unavailable", "on"):
        scene.hass.states.async_set("binary_sensor.bath", state)
        await scene.clock.settle()
    assert scene.titles == ["noir is down"]


@pytest.mark.parametrize("dries", [True, False])
async def test_in_one_outage_what_zha_has_said_counts_more_than_the_copy(scene: Scene, sensors: Sensors, dries: bool) -> None:
    await sensors.copy(SINK)
    sensors.wet[SINK] = True
    await scene.outage()
    if dries:
        await sensors.report(SINK, False)
    await lose_the_radio(scene)
    # While ZHA starts, Home Assistant has a state for the sensor that says nothing.
    await scene.clock.until(lambda: scene.zha.starts == 2, 90)
    assert (sensors.state().state, sensors.state().attributes["restored"]) == ("unavailable", True)
    await scene.clock.until(lambda: scene.runner.holding)
    assert scene.titles == ["noir is down"]
    await sensors.report(SINK, True)
    assert scene.titles == (["noir is down", DETECTED] if dries else ["noir is down"])


@pytest.mark.parametrize("had_radio", [False, True])
async def test_a_restart_alone_announces_nothing(scene: Scene, sensors: Sensors, had_radio: bool) -> None:
    await sensors.copy(SINK)
    sensors.wet[SINK] = True
    if had_radio:
        await scene.outage()
    else:
        scene.primary.crash()
        await scene.clock.until(lambda: scene.watcher.status is Status.DOWN, 300)
    assert scene.zha.starts == had_radio
    await scene.reload()
    await scene.clock.until(lambda: scene.runner.holding, 300)
    assert sensors.state().state == "on"
    assert scene.titles == ["noir is down"]


@pytest.mark.parametrize("starts_with", [False, True])
async def test_a_restart_does_not_bring_back_what_the_copy_said(scene: Scene, sensors: Sensors, starts_with: bool) -> None:
    """One of two that were on in the copy has turned off since. If the standby loses power, that may not be in ZHA's database yet: an alert too many is better than one too few."""
    await sensors.copy(SINK, BOILER)
    sensors.wet |= {SINK: True, BOILER: True}
    await scene.outage()
    await sensors.report(SINK, False)
    await scene.reload()
    sensors.wet[SINK] = starts_with
    await scene.clock.until(lambda: scene.runner.holding, 300)
    assert scene.titles == (["noir is down", DETECTED] if starts_with else ["noir is down"])
    await sensors.report(SINK, True)
    assert sensors.state(BOILER).state == "on"
    assert scene.titles == ["noir is down", DETECTED]


async def test_what_was_announced_before_a_restart(scene: Scene, sensors: Sensors) -> None:
    await sensors.copy()
    await scene.outage()
    await sensors.report(SINK, True)
    await scene.reload()
    await scene.clock.until(lambda: scene.runner.holding, 300)
    assert scene.titles == ["noir is down", DETECTED]
    await sensors.report(SINK, False)
    await scene.clock.advance(60)
    assert scene.titles == ["noir is down", DETECTED, NO_MORE]


@pytest.mark.parametrize("lifeboat_takes", [0, 4], ids=["Lifeboat first", "ZHA first"])
@pytest.mark.parametrize("alarms", [[SINK], []])
async def test_a_standby_that_crashed_with_the_radio(stage: Scene, zha_sensors: Sensors, hass_storage: dict[str, Any], tmp_path: Path, alarms: list[str], lifeboat_takes: float) -> None:
    """ZHA is still enabled then, and does not wait for Lifeboat."""
    entity_id = SENSORS[SINK][0]
    er.async_get(stage.hass).async_get_or_create("binary_sensor", "zha", SINK, suggested_object_id=entity_id.partition(".")[2])
    zha_sensors.wet[SINK] = True
    stage.zha.loads = stage.radio.takes = 0
    load, before = Watcher.async_load, []

    async def slow(watcher: Watcher) -> Any:
        await asyncio.sleep(lifeboat_takes)
        before.append(zha_sensors.state())
        return await load(watcher)

    with patch.object(Watcher, "async_load", slow):
        await start(stage, hass_storage, tmp_path, shown=[entity_id], alarms=alarms)
    assert bool(before[0] and before[0].state == "on") is bool(lifeboat_takes)
    await stage.clock.until(lambda: stage.runner.holding, 15)
    # The outage was announced before the crash.
    assert stage.titles == ([] if alarms else [DETECTED])


async def test_a_zigbee_sensor_that_turned_off_while_it_was_not_labeled(scene: Scene, sensors: Sensors) -> None:
    """Nothing here has followed it, but its state counts more than the copy."""
    await sensors.copy(SINK)
    sensors.wet[SINK] = True
    await scene.outage()
    shown = scene.watcher.shown
    await scene.watcher.async_set_shown([SENSORS[BOILER][0]])
    await sensors.report(SINK, False)
    await scene.watcher.async_set_shown(shown)
    await sensors.report(SINK, True)
    assert scene.titles == ["noir is down", DETECTED]


async def test_only_zhas_binary_sensors_are_in_the_copy(scene: Scene, sensors: Sensors) -> None:
    """Another integration, or ZHA for something else than a binary sensor, can use the same unique ID."""
    entities = er.async_get(scene.hass)
    others = [entities.async_get_or_create(domain, platform, SINK, suggested_object_id="other", original_device_class="moisture").entity_id for domain, platform in (("binary_sensor", "mqtt"), ("switch", "zha"))]
    await scene.watcher.async_set_shown([*scene.watcher.shown, *others])
    await sensors.copy(SINK)
    sensors.wet[SINK] = True
    scene.primary.crash()
    await scene.clock.until(lambda: scene.watcher.status is Status.DOWN, 300)
    scene.hass.states.async_set(others[0], "on", {"friendly_name": "Other"})
    await scene.clock.settle()
    assert scene.titles == ["noir is down", "Water detected: Other"]
    # Nor does it mean anything for the sensor in the copy when they turn off.
    for entity_id in others:
        scene.hass.states.async_set(entity_id, "off")
    await scene.clock.settle()
    await scene.clock.until(lambda: scene.runner.holding, 90)
    assert sensors.state().state == "on"
    assert scene.titles == ["noir is down", "Water detected: Other"]


async def test_the_copy_does_not_depend_on_the_safety_alerts(scene: Scene, sensors: Sensors, caplog: pytest.LogCaptureFixture) -> None:
    with patch.object(SafetyWatch, "new_copy", side_effect=RuntimeError("broken")):
        await sensors.copy(BOILER)
    assert scene.watcher.zigbee.alarms == [BOILER]
    assert "RuntimeError: broken" in caplog.text
