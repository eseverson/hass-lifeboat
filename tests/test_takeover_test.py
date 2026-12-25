"""Tests for the Zigbee takeover test on the standby, and for what counts as proof that a takeover works. The house is that of test_radio.py."""

# The fixtures are imported, and then named again as parameters.
# ruff: noqa: F401, F811

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.zigbee import REASON_OWN_ZHA, async_prepare

from .conftest import World
from .test_radio import HOUR, Scene, database, hass_config_dir, scene, second, stage, usb
from .test_zigbee import DATA, ENTRY_ID, network

DAY = 86400
NO_COPY = "The standby has no usable copy of the Zigbee network"
NOT_PROVEN = "Run the Zigbee takeover test"
NO_ANSWER = "The standby got no answer from the device"


@dataclass(eq=False)
class Device:
    """A device in the Zigbee network, with one entity."""

    name: str
    ieee: str
    mains: bool = True
    # Whether it answers when it is asked for something. One with a battery sleeps.
    answers: bool = True
    # As ZHA has it: when the device last said something, on the wall clock of the server that heard it.
    last_seen: float | None = None
    # Whether it is in the copy, so that ZHA creates its entity.
    known: bool = True
    # What Lifeboat has asked it for.
    reads: int = 0
    # If it is a group.
    members: list[Device] = field(default_factory=list)
    # Its entity while ZHA runs.
    entity: Presence | None = None

    @property
    def unique_id(self) -> str:
        return f"{self.ieee}-1"

    @property
    def entity_id(self) -> str:
        return f"binary_sensor.{self.name.lower()}"

    @property
    def wanted(self) -> dict[str, str]:
        """As the primary names its entity."""
        return {"key": self.unique_id, "entity_id": self.entity_id}


class Presence(BinarySensorEntity):
    """What ZHA makes of a device. It is available unless ZHA has not heard from it for hours."""

    _attr_should_poll = False
    _attr_is_on = False

    def __init__(self, device: Device, now: float) -> None:
        self._attr_unique_id = device.unique_id
        self._attr_device_info = dr.DeviceInfo(identifiers={("zha", device.ieee)}, name=device.name)
        self._attr_available = bool(device.members) or (device.last_seen is not None and now - device.last_seen < 2 * HOUR)

    def heard(self) -> None:
        self._attr_available = True
        self.async_write_ha_state()


class Network:
    """The primary's Zigbee network, and what ZHA on the standby makes of it."""

    def __init__(self, scene: Scene, world: World) -> None:
        self._scene = scene
        self._world = world
        self.sink = Device("Sink", "00:15:8d:00:01:02:03:04", mains=False)
        self.hall = Device("Hall", "00:0d:6f:00:0a:90:69:e7")
        self.stove = Device("Stove", "00:12:4b:00:0a:0b:0c:0d")
        self.devices = [self.sink, self.hall, self.stove]
        # How long after its start ZHA asks what has mains power for its state, or None if the user has turned that off.
        self.polls_after: float | None = 5
        for device in self.devices:
            # The primary has just heard from all of them.
            device.last_seen = world.wall

    async def create(self, hass: HomeAssistant, entry: MockConfigEntry, async_add_entities: Any) -> None:
        """Takes the place of async_setup_entry of ZHA's binary sensors."""
        from homeassistant.components.zha.helpers import get_zha_data  # noqa: PLC0415

        known = [device for device in self.devices if device.known]
        for device in known:
            device.entity = Presence(device, self._world.wall)
        async_add_entities([device.entity for device in known])
        references = {device.entity_id: SimpleNamespace(entity_data=self._data_of(device)) for device in known}
        data = get_zha_data(hass)
        data.gateway_proxy = SimpleNamespace(get_entity_reference=references.get)

        def leave() -> None:
            data.gateway_proxy = None
            for device in known:
                device.entity = None

        entry.async_on_unload(leave)
        if self.polls_after is not None:
            timer = hass.loop.call_later(self.polls_after, self._poll)
            entry.async_on_unload(timer.cancel)

    def _data_of(self, device: Device) -> Any:
        if not device.members:
            return SimpleNamespace(is_group_entity=False, group_proxy=None, device_proxy=SimpleNamespace(device=self._as_zha_has_it(device)))
        # ZHA has the coordinator as the device of a group.
        group = SimpleNamespace(members=[SimpleNamespace(device=self._as_zha_has_it(member)) for member in device.members])
        return SimpleNamespace(is_group_entity=True, group_proxy=SimpleNamespace(group=group), device_proxy=SimpleNamespace(device=SimpleNamespace(is_mains_powered=True, is_active_coordinator=True)))

    def _poll(self) -> None:
        for device in self.devices:
            if device.mains and device.answers:
                self.hear(device)

    def hear(self, device: Device) -> None:
        """The device says something to whoever has the radio."""
        device.last_seen = self._world.wall
        if device.entity is not None:
            device.entity.heard()

    def _as_zha_has_it(self, device: Device) -> Any:
        """The device with only what may be used of it: whatever else is called, as to switch something, is an error."""

        class Basic:
            async def read_attributes(self, attributes: list[str], **_: Any) -> tuple[dict[str, str], dict[str, Any]]:
                assert attributes == ["manufacturer"]
                device.reads += 1
                if not (device.answers and device.mains):
                    await asyncio.sleep(9)
                    raise TimeoutError
                network.hear(device)
                return {"manufacturer": "Acme"}, {}

        class ZHADevice:
            is_mains_powered = device.mains
            is_active_coordinator = False
            basic_cluster = Basic()

            @property
            def last_seen(self) -> float | None:
                return device.last_seen

        network = self
        return ZHADevice()

    async def describe(self, *devices: Device) -> None:
        """The primary describes what is to be on the page, which registers it on the standby."""
        items = [
            {"kind": "zha", "standby_ref": [device.unique_id], "identifiers": [["zha", device.ieee]], "name": device.name, "area": None, "entities": [{**device.wanted, "has_entity_name": True, "show": True}]}
            for device in devices
        ]
        assert await self._scene.clock.run(self._scene.ask("lifeboat/describe", devices=items)) == {"missing": [], "unchecked": []}

    async def verdict(self, device: Device) -> tuple[bool, str | None]:
        """What the daily test finds."""
        reply = await self._scene.clock.run(self._scene.ask("lifeboat/test", kind="zha", standby_ref=[device.unique_id], entities=[device.wanted]))
        assert reply["evidence"] == "prepared"
        assert not reply["ok"] or reply["confirmed"] == [device.entity_id]
        return reply["ok"], reply.get("reason")

    async def prove(self, *devices: Device, at: float | None = None) -> None:
        """As if a takeover had worked for these at that time, or now."""
        watcher = self._scene.watcher
        await watcher.async_set_zigbee(replace(watcher.zigbee, proven=dict.fromkeys((device.ieee for device in devices), at or self._world.wall)))


@pytest.fixture
def zha_devices(stage: Scene, world: World) -> Iterator[Network]:
    """Have ZHA create the entities once it runs, as the real one does."""
    network = Network(stage, world)
    with patch("homeassistant.components.zha.binary_sensor.async_setup_entry", network.create), patch("custom_components.lifeboat.radio.wall_time", lambda: world.wall), patch("custom_components.lifeboat.api.wall_time", lambda: world.wall):
        yield network


@pytest.fixture
async def zigbee(scene: Scene, zha_devices: Network) -> Network:
    """The primary shares all of the devices."""
    await zha_devices.describe(*zha_devices.devices)
    return zha_devices


# What the daily test takes for coverage.


async def test_covered_takes_copy_page_and_proof(scene: Scene, zigbee: Network, world: World, database: Path) -> None:
    """Nothing is switched on or contacted for it, so the test is about everything that a takeover needs."""
    hall, stove = zigbee.hall, zigbee.stove
    assert await zigbee.verdict(hall) == (False, NOT_PROVEN)
    await zigbee.prove(hall)
    assert await zigbee.verdict(hall) == (True, None)
    # That says nothing about another device.
    assert await zigbee.verdict(stove) == (False, NOT_PROVEN)

    await zigbee.prove(hall, at=world.wall - 89 * DAY)
    assert await zigbee.verdict(hall) == (True, None)
    await zigbee.prove(hall, at=world.wall - 90 * DAY)
    assert await zigbee.verdict(hall) == (False, NOT_PROVEN)
    await zigbee.prove(hall)

    await zigbee.describe(stove)
    assert await zigbee.verdict(hall) == (False, "Not on the standby's page: binary_sensor.hall")
    await zigbee.describe(hall)

    content = database.read_bytes()
    database.unlink()
    assert await zigbee.verdict(hall) == (False, NO_COPY)
    database.write_bytes(b"This is a text. " * 1000)
    assert await zigbee.verdict(hall) == (False, NO_COPY)
    database.write_bytes(content)
    assert await zigbee.verdict(hall) == (True, None)
    assert scene.zha.starts == 0 and scene.radio.probes == []


async def test_an_entity_that_only_waits_for_the_radio_is_no_failure(scene: Scene, zigbee: Network) -> None:
    """ZHA is disabled, and all of its devices and entities with it. That is over as soon as the standby takes the radio, unlike what the user has disabled."""
    entities, devices = er.async_get(scene.hass), dr.async_get(scene.hass)
    hall = zigbee.hall
    await zigbee.prove(hall)
    entry = entities.async_get(hall.entity_id)
    assert entry.disabled_by is er.RegistryEntryDisabler.CONFIG_ENTRY and scene.hass.states.get(hall.entity_id) is None
    assert await zigbee.verdict(hall) == (True, None)
    entities.async_update_entity(hall.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    assert await zigbee.verdict(hall) == (False, "Disabled on the standby: binary_sensor.hall")
    entities.async_update_entity(hall.entity_id, disabled_by=er.RegistryEntryDisabler.CONFIG_ENTRY)
    devices.async_update_device(entry.device_id, disabled_by=dr.DeviceEntryDisabler.USER)
    assert await zigbee.verdict(hall) == (False, "Disabled on the standby: binary_sensor.hall")
    devices.async_update_device(entry.device_id, disabled_by=dr.DeviceEntryDisabler.CONFIG_ENTRY)
    entities.async_remove(hall.entity_id)
    assert await zigbee.verdict(hall) == (False, "The standby does not have binary_sensor.hall")


@pytest.mark.parametrize("trouble", ["entry deleted", "ZHA of the user's", "network released", "no runner"])
async def test_what_a_takeover_could_not_do_without(scene: Scene, zigbee: Network, trouble: str) -> None:
    await zigbee.prove(zigbee.hall)
    match trouble:
        case "entry deleted":
            # The entities go with it.
            await scene.hass.config_entries.async_remove(ENTRY_ID)
            reason = NO_COPY
        case "ZHA of the user's":
            MockConfigEntry(domain="zha", data=DATA, disabled_by=ConfigEntryDisabler.USER).add_to_hass(scene.hass)
            reason = REASON_OWN_ZHA
        case "network released":
            assert await scene.clock.run(scene.ask("lifeboat/release_zigbee")) == {}
            reason = NO_COPY
        case "no runner":
            scene.watcher.radio, runner = None, scene.watcher.radio
            reason = "Lifeboat could not start what takes over the Zigbee radio on the standby: see the log there"
    assert await zigbee.verdict(zigbee.hall) == (False, reason)
    if trouble == "no runner":
        scene.watcher.radio = runner


async def test_a_standby_that_is_starting_says_nothing_about_zigbee(scene: Scene, zigbee: Network) -> None:
    scene.hass.set_state(CoreState.starting)
    reply = await scene.ask("lifeboat/test", kind="zha", standby_ref=[zigbee.hall.unique_id], entities=[zigbee.hall.wanted])
    assert reply["code"] == "not_ready"
    scene.hass.set_state(CoreState.running)


# What an outage proves.


async def test_a_real_outage_counts_as_proof(scene: Scene, zigbee: Network, world: World) -> None:
    """It is noted while the standby has the radio, for each device that has answered. A sensor with a battery says nothing for hours, which is normal."""
    zigbee.stove.answers = False
    await scene.outage()
    await scene.clock.advance(20)
    first = scene.watcher.zigbee.proven
    assert set(first) == {zigbee.sink.ieee, zigbee.hall.ieee}
    assert all(world.wall - 30 < at <= world.wall for at in first.values())

    zigbee.hear(zigbee.stove)
    await scene.clock.advance(10)
    noted = scene.watcher.zigbee.proven
    assert set(noted) == {zigbee.sink.ieee, zigbee.hall.ieee, zigbee.stove.ieee}
    # Once in each takeover, because the storage of the standby may be a memory card.
    await scene.clock.advance(HOUR)
    assert scene.watcher.zigbee.proven is noted

    scene.primary.boot()
    await scene.clock.advance(120)
    assert scene.is_off
    for device in zigbee.devices:
        assert await zigbee.verdict(device) == (True, None)
    # Another takeover is new proof, also after the standby has restarted.
    await scene.reload()
    assert scene.watcher.zigbee.proven == noted
    await scene.clock.advance(DAY)
    zigbee.hear(zigbee.sink)
    zigbee.stove.answers = True
    await scene.outage()
    await scene.clock.advance(20)
    assert all(at > noted[ieee] + DAY - HOUR for ieee, at in scene.watcher.zigbee.proven.items())


async def test_what_the_copy_says_is_no_answer(scene: Scene, zigbee: Network, world: World) -> None:
    """The database has when the primary last heard from a device, by its own clock, which may be ahead."""
    for device in (zigbee.hall, zigbee.stove):
        device.answers, device.last_seen = False, world.wall + 1000
    await scene.watcher.async_set_zigbee(replace(scene.watcher.zigbee, made=world.wall + 1000))
    await scene.outage()
    await scene.clock.advance(600)
    assert set(scene.watcher.zigbee.proven) == {zigbee.sink.ieee}


async def test_a_device_counts_as_a_whole(scene: Scene, zigbee: Network) -> None:
    """One of its entities is not there after a takeover, as when the standby has an older ZHA."""
    other = {"key": f"{zigbee.hall.unique_id}-power", "entity_id": "sensor.hall_power"}
    item = {"kind": "zha", "standby_ref": [zigbee.hall.unique_id, other["key"]], "identifiers": [["zha", zigbee.hall.ieee]], "name": "Hall", "area": None, "entities": [{**zigbee.hall.wanted, "show": True}, {**other, "show": True}]}
    await scene.clock.run(scene.ask("lifeboat/describe", devices=[item]))
    await scene.outage()
    await scene.clock.advance(600)
    assert scene.watcher.zigbee.proven == {}


async def test_a_group_answers_once_all_of_its_members_have(scene: Scene, zigbee: Network) -> None:
    """It has no radio of its own, so ZHA takes it for available whatever happens."""
    lamps = Device("Lamps", f"{ENTRY_ID}_group_0x0002")
    lamps.members = [zigbee.hall, zigbee.stove, zigbee.sink]
    zigbee.devices.append(lamps)
    zigbee.stove.answers = False
    await zigbee.describe(lamps)
    await scene.outage()
    await scene.clock.advance(60)
    assert scene.watcher.zigbee.proven == {}
    zigbee.hear(zigbee.stove)
    await scene.clock.advance(5)
    assert set(scene.watcher.zigbee.proven) == {lamps.ieee}


async def test_an_error_while_noting_the_proof_does_not_cost_the_radio(scene: Scene, zigbee: Network, caplog: pytest.LogCaptureFixture) -> None:
    """All of this comes from ZHA, and a later one may have it elsewhere."""
    with patch("custom_components.lifeboat.radio.async_answered", side_effect=AttributeError("moved")):
        await scene.outage()
        await scene.clock.advance(600)
    assert scene.runner.holding and scene.zha.starts == 1
    assert caplog.text.count("Could not note which Zigbee devices work with the standby") == 1


@pytest.mark.parametrize("change", [None, "radio", "network", "entry"])
async def test_proof_is_about_one_network_and_one_radio(scene: Scene, zigbee: Network, tmp_path: Path, change: str | None) -> None:
    """A gate or an allow list belongs to the radio, and with another network, the devices have been paired anew."""
    await zigbee.prove(zigbee.hall)
    match change:
        case None:
            changes = {"options": {}, "title": "Radio", "version": 6}
        case "radio":
            changes = {"data": {**DATA, "device": {**DATA["device"], "path": "socket://192.0.2.10:6638"}}}
        case "network":
            changes = {"unique_id": "epid=other"}
        case "entry":
            changes = {}
            await scene.hass.config_entries.async_remove(ENTRY_ID)
    before = scene.watcher.zigbee.proven
    (tmp_path / "again").mkdir()
    await async_prepare(scene.hass, scene.watcher, network(tmp_path / "again", **changes))
    assert scene.watcher.zigbee.proven == ({} if change else before)
