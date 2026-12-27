"""Tests for the Zigbee takeover test on the standby, and for what counts as proof that a takeover works. The house is that of test_radio.py."""

# The fixtures are imported, and then named again as parameters.
# ruff: noqa: F401, F811

import asyncio
import gc
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.outage import Status
from custom_components.lifeboat.zigbee import REASON_OWN_ZHA, async_prepare

from .conftest import World
from .fake_zigbee import SECONDS, Second
from .test_radio import HOUR, Line, MainServer, Scene, database, hass_config_dir, main_server, scene, second, stage, usb
from .test_zigbee import DATA, ENTRY_ID, db, network
from .test_zigbee_sharing import failed

DAY = 86400
NO_COPY = "The standby has no usable copy of the Zigbee network"
NOT_PROVEN = "Run the Zigbee takeover test"
NO_ANSWER = "The standby got no answer from the device"
LOST = "The connection to the Zigbee radio was lost"
ENDED = "The standby has ended the test early, because the main server connected again or shut down, or because Lifeboat stops there"


@dataclass(eq=False)
class Device:
    """A device in the Zigbee network, with one entity."""

    name: str
    ieee: str
    mains: bool = True
    device_class: str | None = None
    # Whether it answers when it is asked for something. One with a battery sleeps.
    answers: bool = True
    # As ZHA has it: when the device last said something, on the wall clock of the server that heard it.
    last_seen: float | None = None
    # Whether it is in the copy, so that ZHA creates its entity.
    known: bool = True
    # How often Lifeboat has asked it for something.
    reads: int = 0
    # Whether it is the radio itself, which can be in a group too. It never hears from itself.
    is_radio: bool = False
    # Whether ZHA's gateway still knows its entity.
    linked: bool = True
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
        self._attr_device_class = device.device_class
        self._attr_available = bool(device.members) or (device.last_seen is not None and now - device.last_seen < 2 * HOUR)

    def heard(self) -> None:
        self._attr_available = True
        # Home Assistant does not add one that is disabled.
        if self.hass is not None:
            self.async_write_ha_state()

    def report(self, is_on: bool) -> None:
        self._attr_is_on = is_on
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
        # The devices that are being asked at the moment, and the most that were at the same time.
        self.asked: list[Device] = []
        self.most_asked = 0
        # How long after its start ZHA asks what has mains power for its state, or None if the user has turned that off.
        self.polls_after: float | None = 5
        for device in self.devices:
            # The primary has just heard from all of them.
            device.last_seen = world.wall

    async def create(self, hass: HomeAssistant, entry: MockConfigEntry, async_add_entities: Any) -> None:
        """Takes the place of async_setup_entry of ZHA's binary sensors."""
        from homeassistant.components.zha.helpers import get_zha_data  # noqa: PLC0415

        if hass is not self._scene.hass:
            return
        known = [device for device in self.devices if device.known]
        for device in known:
            device.entity = Presence(device, self._world.wall)
        async_add_entities([device.entity for device in known])
        references = {device.entity_id: SimpleNamespace(entity_data=self._data_of(device)) for device in known if device.linked}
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
            async def read_attributes(self, attributes: list[str], allow_cache: bool = False, only_cache: bool = False, **_: Any) -> tuple[dict[str, str], dict[str, Any]]:
                assert attributes == ["manufacturer"]
                if allow_cache or only_cache:
                    # The database has it, so nobody is asked.
                    return {"manufacturer": "Acme"}, {}
                device.reads += 1
                network.asked.append(device)
                network.most_asked = max(network.most_asked, len(network.asked))
                try:
                    if not (device.answers and device.mains):
                        # With all of its retries.
                        await asyncio.sleep(25)
                        raise TimeoutError
                    network.hear(device)
                finally:
                    network.asked.remove(device)
                return {"manufacturer": "Acme"}, {}

        class ZHADevice:
            ieee = device.ieee
            is_mains_powered = device.mains
            is_active_coordinator = device.is_radio
            basic_cluster = Basic()

            @property
            def last_seen(self) -> float | None:
                return device.last_seen

        network = self
        return ZHADevice()

    async def describe(self, *devices: Device) -> None:
        """The primary describes what is to be on the page, which registers it on the standby."""
        items = [
            {"kind": "zha", "standby_ref": [device.unique_id], "identifiers": [["zha", device.ieee]], "name": device.name, "area": None, "entities": [{**device.wanted, "original_device_class": device.device_class, "has_entity_name": True, "show": True}]}
            for device in devices
        ]
        assert await self._scene.clock.run(self._scene.ask("lifeboat/describe", devices=items)) == {"missing": [], "unchecked": []}

    async def verdict(self, device: Device) -> tuple[bool, str | None]:
        """What the daily test finds."""
        reply = await self._scene.clock.run(self._scene.ask("lifeboat/test", kind="zha", standby_ref=[device.unique_id], entities=[device.wanted]))
        assert reply["evidence"] == "prepared"
        assert not reply["ok"] or reply["confirmed"] == [device.entity_id]
        return reply["ok"], reply.get("reason")

    def begin(self, *devices: Device, **fields: Any) -> asyncio.Task[dict[str, Any]]:
        """The primary has unloaded its ZHA, and asks for the test of these."""
        self._scene.primary.release()
        return asyncio.create_task(self._scene.ask("lifeboat/test_zigbee_takeover", entities=[device.wanted for device in devices or self.devices], **fields))

    async def test(self, *devices: Device) -> dict[str, str | None]:
        """The whole test, after which the primary takes its radio back."""
        reply = await self._scene.clock.run(self.begin(*devices), 300)
        # It is free by the time of the answer.
        assert self._scene.is_off and self._scene.radio.open == [] and self.asked == []
        self._scene.primary.resume()
        await self._scene.clock.advance(10)
        assert self._scene.primary.has_radio and self._scene.primary.losses == 0
        return reply["results"]

    async def prove(self, *devices: Device, at: float | None = None) -> None:
        """As if a takeover had worked for these at that time, or now."""
        watcher = self._scene.watcher
        await watcher.async_set_zigbee(replace(watcher.zigbee, proven=dict.fromkeys((device.ieee for device in devices), at or self._world.wall)))


@pytest.fixture
def zha_devices(stage: Scene, world: World) -> Iterator[Network]:
    """Have ZHA create the entities once it runs, as the real one does."""
    network = Network(stage, world)
    with patch("homeassistant.components.zha.binary_sensor.async_setup_entry", network.create), patch("custom_components.lifeboat.radio.wall_time", lambda: world.wall), patch("custom_components.lifeboat.device_api.wall_time", lambda: world.wall):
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
    scene.primary.boot()
    await scene.clock.advance(120)
    # A test sees it the same way, whichever of the two comes first.
    for entities in ([zigbee.hall.wanted, other], [other, zigbee.hall.wanted]):
        await zigbee.prove(zigbee.hall)
        scene.primary.release()
        reply = await scene.clock.run(scene.ask("lifeboat/test_zigbee_takeover", entities=entities), 300)
        assert reply["results"] == {"binary_sensor.hall": None, "sensor.hall_power": "The standby does not have sensor.hall_power"}
        assert scene.watcher.zigbee.proven == {}
        scene.primary.resume()
        await scene.clock.advance(10)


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
            changes = {"options": {}, "title": "Radio", "minor_version": 3}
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


# The test on the standby. The primary is up all the time, only its ZHA is not running.


async def test_the_standby_sees_who_answers(scene: Scene, zigbee: Network, world: World) -> None:
    began, probes = scene.clock.now, len(scene.radio.probes)
    assert await zigbee.test() == {"binary_sensor.sink": None, "binary_sensor.hall": None, "binary_sensor.stove": None}
    # As soon as all have answered: 3 s for the probe, about 8 for ZHA, and 5 until it asks what has mains power. The rest is the primary's.
    assert scene.clock.now - began < 30
    assert (scene.zha.starts, len(scene.radio.probes) - probes) == (1, 1)
    # ZHA has asked by itself.
    assert [device.reads for device in zigbee.devices] == [0, 0, 0]
    # A test is no outage.
    assert (scene.titles, scene.runner.warning, scene.runner.given_up, scene.watcher.zigbee.losses) == ([], None, False, 0)
    assert set(scene.watcher.zigbee.proven) == {device.ieee for device in zigbee.devices}
    for device in zigbee.devices:
        assert await zigbee.verdict(device) == (True, None)
    # And once more.
    await scene.clock.advance(DAY)
    zigbee.hear(zigbee.sink)
    assert set((await zigbee.test()).values()) == {None}
    assert min(scene.watcher.zigbee.proven.values()) > world.wall - 60


async def test_it_names_what_did_not_answer(scene: Scene, zigbee: Network, database: Path) -> None:
    """A sensor that sleeps is fine, a lamp that says nothing is not, although ZHA has both for available: the primary has just heard from them."""
    zigbee.stove.answers = False
    lost, unknown, disabled = Device("Lost", "00:aa"), Device("Unknown", "00:bb"), Device("Disabled", "00:cc", last_seen=zigbee.sink.last_seen)
    lost.known = False
    zigbee.devices += [lost, disabled]
    await zigbee.describe(*zigbee.devices)
    er.async_get(scene.hass).async_update_entity(disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    await zigbee.prove(*zigbee.devices)
    began = scene.clock.now
    assert await zigbee.test(zigbee.sink, zigbee.hall, zigbee.stove, lost, unknown, disabled) == {
        "binary_sensor.sink": None,
        "binary_sensor.hall": None,
        "binary_sensor.stove": NO_ANSWER,
        "binary_sensor.lost": "The standby does not have binary_sensor.lost",
        "binary_sensor.unknown": "The standby does not have binary_sensor.unknown",
        "binary_sensor.disabled": "Disabled on the standby: binary_sensor.disabled",
    }
    assert 240 <= scene.clock.now - began < 260
    # It was asked again and again, but nobody else was.
    assert zigbee.stove.reads > 5 and zigbee.hall.reads == zigbee.sink.reads == 0
    # Whatever has worked before, a failed test is newer.
    assert set(scene.watcher.zigbee.proven) == {zigbee.sink.ieee, zigbee.hall.ieee}
    assert await zigbee.verdict(zigbee.stove) == (False, NOT_PROVEN)


@pytest.mark.parametrize("polls_after", [None, 100])
async def test_the_standby_asks_what_zha_does_not(scene: Scene, zigbee: Network, polls_after: float | None) -> None:
    """The user can have turned off that ZHA asks after its start, and it takes long with many devices."""
    zigbee.polls_after = polls_after
    began = scene.clock.now
    assert set((await zigbee.test()).values()) == {None}
    assert scene.clock.now - began < 45
    # A sensor that sleeps would not answer.
    assert (zigbee.sink.reads, zigbee.hall.reads, zigbee.stove.reads) == (0, 1, 1)


async def test_the_devices_of_a_group_are_asked(scene: Scene, zigbee: Network) -> None:
    zigbee.polls_after = None
    lamps = Device("Lamps", f"{ENTRY_ID}_group_0x0002", members=[zigbee.hall, zigbee.stove, zigbee.sink, Device("Radio", "00:00", is_radio=True, answers=False)])
    zigbee.devices.append(lamps)
    await zigbee.describe(lamps)
    assert await zigbee.test(lamps) == {"binary_sensor.lamps": None}
    assert (zigbee.sink.reads, zigbee.hall.reads, zigbee.stove.reads) == (0, 1, 1)
    zigbee.stove.answers = False
    assert await zigbee.test(lamps) == {"binary_sensor.lamps": NO_ANSWER}
    # The other one had answered.
    assert zigbee.hall.reads == 2 and zigbee.stove.reads > 5


async def test_a_zha_that_has_the_reads_elsewhere(scene: Scene, zigbee: Network, caplog: pytest.LogCaptureFixture) -> None:
    """A later version can. That is said once, and does not keep the others from being tested."""
    zigbee.stove.answers = False
    with patch("custom_components.lifeboat.radio.async_ask_silent", side_effect=AttributeError("moved")):
        assert await zigbee.test() == {"binary_sensor.sink": None, "binary_sensor.hall": None, "binary_sensor.stove": NO_ANSWER}
        await zigbee.test()
    gc.collect()
    [record] = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert record.getMessage() == "Could not ask the Zigbee devices that have not answered yet"


async def test_many_silent_devices_are_asked_one_after_the_other(scene: Scene, zigbee: Network) -> None:
    """The network is slow, and it is also there for the answers."""
    lamps = [Device(f"Lamp{number}", f"00:{number}", answers=False, last_seen=zigbee.hall.last_seen) for number in range(10)]
    zigbee.devices += lamps
    await zigbee.describe(*lamps)
    assert set((await zigbee.test(*lamps)).values()) == {NO_ANSWER}
    assert zigbee.most_asked == 4
    # In turn, so nobody is asked again before everybody has been.
    assert all(1 <= lamp.reads <= 4 for lamp in lamps)


@pytest.mark.parametrize("trouble", ["silent for a day", "unknown to ZHA"])
async def test_an_entity_that_does_not_work(scene: Scene, zigbee: Network, world: World, trouble: str) -> None:
    if trouble == "silent for a day":
        zigbee.sink.last_seen = world.wall - DAY
    else:
        zigbee.sink.linked = False
    assert await zigbee.test() == {"binary_sensor.sink": NO_ANSWER, "binary_sensor.hall": None, "binary_sensor.stove": None}
    assert set(scene.watcher.zigbee.proven) == {zigbee.hall.ieee, zigbee.stove.ieee}


async def test_nothing_is_taken_over_for_nothing(scene: Scene, zigbee: Network) -> None:
    """The radio is only needed if there is something to find out with it."""
    assert await zigbee.test(Device("Unknown", "00:bb")) == {"binary_sensor.unknown": "The standby does not have binary_sensor.unknown"}
    assert scene.zha.starts == 0 and scene.radio.probes == []


@pytest.mark.parametrize("trouble", ["a device is silent", "ZHA hangs", "ZHA is slow to load"])
async def test_the_standby_ends_a_test_by_itself(scene: Scene, zigbee: Network, trouble: str) -> None:
    """Without any message: the primary has crashed, or cannot say anything. Its port still answers."""
    scene.primary.release()
    scene.primary.seen = False
    match trouble:
        case "a device is silent":
            zigbee.stove.answers = False
            reasons, limit = {None, NO_ANSWER}, 240
        case "ZHA hangs":
            scene.zha.hangs = True
            reasons, limit = {"ZHA did not start on the standby within 2 minutes"}, 123
        case "ZHA is slow to load":

            async def load(*_: Any, **__: Any) -> None:
                await asyncio.sleep(1000)

            reasons, limit = {"The standby was not ready to take over the Zigbee radio in time"}, 240
    began = scene.clock.now
    with patch("custom_components.lifeboat.radio.async_load_zha", load) if trouble == "ZHA is slow to load" else nullcontext():
        test = zigbee.begin()
        await scene.clock.advance(limit - 2)
        assert not test.done()
        await scene.clock.until(test.done, 5)
    assert scene.clock.now - began == pytest.approx(limit, abs=2)
    assert scene.is_off and scene.radio.open == []
    assert set(test.result()["results"].values()) == reasons
    await scene.clock.advance(1000)


@pytest.mark.parametrize(("limit", "lasts"), [(150, 150), (1000, 240), (0, 0)])
async def test_the_primary_says_how_long_a_test_may_take(scene: Scene, zigbee: Network, limit: int, lasts: int) -> None:
    """Its own time has begun earlier, with the stop of ZHA there. But the standby has the last word."""
    zigbee.stove.answers = False
    began = scene.clock.now
    test = zigbee.begin(limit=limit)
    await scene.clock.until(test.done, 300)
    assert scene.clock.now - began == pytest.approx(lasts, abs=2)
    assert scene.is_off and scene.radio.open == []
    assert (test.result()["results"]["binary_sensor.hall"] is None) is (limit > 0)


async def test_a_command_from_an_old_connection_is_too_late(scene: Scene, zigbee: Network) -> None:
    """A connection that is given up can still deliver what was sent over it. By then, the primary has been told that the radio is free, and uses it."""
    old = scene.line
    await scene.connect()
    reply = await scene.clock.run(scene.ask("lifeboat/test_zigbee_takeover", line=old, entities=[zigbee.hall.wanted]))
    assert reply == {"code": "zigbee_failed", "message": "The main server has connected again since it asked for the test"}
    await scene.clock.advance(60)
    assert scene.zha.starts == 0 and scene.radio.probes == [] and scene.primary.has_radio
    # Lifeboat was reloaded on the standby, which the primary does not notice.
    await scene.reload()
    assert set((await zigbee.test()).values()) == {None}


@pytest.mark.parametrize("while_", ["probing", "starting", "waiting"])
@pytest.mark.parametrize("ending", ["hello", "goodbye", "free_radio", "unload", "shutdown"])
async def test_what_ends_a_test(scene: Scene, zigbee: Network, ending: str, while_: str) -> None:
    """The primary has restarted, or wants its radio, or the standby stops. Nobody waits for the result any more, and it says nothing about the devices."""
    await zigbee.prove(zigbee.hall)
    proven = scene.watcher.zigbee.proven
    zigbee.stove.answers = False
    hass, watcher = scene.hass, scene.watcher
    test = zigbee.begin()
    await scene.clock.until(lambda: {"probing": scene.radio.probes, "starting": scene.radio.users, "waiting": scene.entry.state is ConfigEntryState.LOADED}[while_])
    match ending:
        case "hello":
            await scene.primary.greet()
        case "goodbye":
            assert await scene.ask("lifeboat/goodbye") == {}
        case "free_radio":
            assert await scene.clock.run(scene.ask()) == {"held": True}
        case "unload":
            assert await scene.clock.run(hass.config_entries.async_unload(scene.lifeboat.entry_id))
        case "shutdown":
            await scene.clock.run(scene.runner.async_stop())
    await scene.clock.advance(2)
    assert scene.is_off and scene.radio.open == []
    assert test.result() == {"code": "zigbee_failed", "message": ENDED}
    assert watcher.zigbee.proven == proven
    await scene.clock.advance(600)
    assert scene.zha.starts <= 1 and scene.radio.users == []


async def test_a_heartbeat_does_not_end_a_test(scene: Scene, zigbee: Network) -> None:
    """The primary is up and says so every 30 s. In an outage, the first one ends the takeover."""
    zigbee.stove.answers = False
    test = zigbee.begin()
    for _ in range(12):
        await scene.clock.advance(15)
        await scene.primary.beat()
        assert not test.done()
    zigbee.hear(zigbee.stove)
    assert set((await scene.clock.run(test))["results"].values()) == {None}


@pytest.mark.parametrize("unloads", [0, 0.5])
async def test_a_loss_ends_the_test(scene: Scene, zigbee: Network, unloads: float) -> None:
    """There is no second attempt. A sensor that is on would be announced once more, and it says enough about the takeover."""
    scene.zha.unloads = unloads
    zigbee.stove.answers = False
    await zigbee.prove(zigbee.stove)
    test = zigbee.begin()
    await scene.clock.advance(60)
    [connection] = scene.radio.open
    connection.drop()
    await scene.clock.advance(2)
    assert test.result()["results"] == {"binary_sensor.sink": None, "binary_sensor.hall": None, "binary_sensor.stove": LOST}
    assert scene.is_off and scene.radio.open == []
    await scene.clock.advance(HOUR)
    assert scene.zha.starts == 1
    assert (scene.runner.warning, scene.runner.given_up, scene.watcher.zigbee.losses, scene.titles) == (None, False, 0, [])
    assert set(scene.watcher.zigbee.proven) == {zigbee.sink.ieee, zigbee.hall.ieee}


@pytest.mark.parametrize("trouble", ["the radio refuses", "the radio hangs up", "ZHA does not start", "no copy", "no entry", "ZHA of the user's", "unexpected"])
async def test_why_the_standby_does_not_get_the_radio(scene: Scene, zigbee: Network, database: Path, trouble: str, caplog: pytest.LogCaptureFixture) -> None:
    """In an outage it would be the same, so each device has the reason. An outage that follows starts with a clean slate all the same."""
    await zigbee.prove(*zigbee.devices)
    works = False
    broken = nullcontext()
    match trouble:
        case "the radio refuses":
            scene.radio.probed = ConnectionRefusedError()
            reason = "The Zigbee radio at 192.0.2.9 does not accept a connection from the standby"
        case "the radio hangs up":
            scene.radio.probed = 1.5
            reason = "The Zigbee radio at 192.0.2.9 has closed the connection: something else may be using it"
        case "ZHA does not start":
            scene.zha.error = ConfigEntryNotReady("The chip does not answer")
            reason = "ZHA could not start with the Zigbee radio: The chip does not answer"
        case "no copy":
            content = database.read_bytes()
            database.unlink()
            reason = "There is no copy of the Zigbee network"
        case "no entry":
            await scene.hass.config_entries.async_remove(ENTRY_ID)
            reason, works = "The standby does not have", True
        case "ZHA of the user's":
            theirs = MockConfigEntry(domain="zha", data=DATA, disabled_by=ConfigEntryDisabler.USER)
            theirs.add_to_hass(scene.hass)
            reason = REASON_OWN_ZHA
        case "unexpected":
            broken = patch("custom_components.lifeboat.radio.async_answered", side_effect=AttributeError("moved"))
            reason = "The standby could not take over the Zigbee radio: see the log there"
    with broken:
        for _ in range(4):
            scene.primary.release()
            reply = await scene.clock.run(scene.ask("lifeboat/test_zigbee_takeover", entities=[zigbee.hall.wanted, zigbee.stove.wanted]), 300)
            assert len(reply["results"]) == 2 and all(text.startswith(reason) for text in reply["results"].values())
            assert scene.entry is None or scene.is_off
            assert scene.radio.open == []
            scene.primary.resume()
            await scene.clock.advance(10)
    if works:
        return
    # What was not asked about keeps its proof.
    assert set(scene.watcher.zigbee.proven) == {zigbee.sink.ieee}
    assert (scene.runner.warning, scene.runner.given_up, scene.watcher.zigbee.losses, scene.titles) == (None, False, 0, [])
    scene.radio.probed = scene.zha.error = None
    match trouble:
        case "no copy":
            database.write_bytes(content)
        case "ZHA of the user's":
            await scene.hass.config_entries.async_remove(theirs.entry_id)
    began = scene.clock.now
    await scene.outage()
    assert scene.clock.now - began < 220


async def test_the_primary_has_only_just_left_the_radio(scene: Scene, zigbee: Network) -> None:
    """Whatever keeps its place may do that for a moment longer. The standby tries again until it is let in."""
    scene.radio.probed = 0.0
    test = zigbee.begin()
    await scene.clock.advance(4.5)
    scene.radio.probed = None
    assert set((await scene.clock.run(test))["results"].values()) == {None}
    assert (len(scene.radio.probes), scene.zha.starts) == (6, 1)


@pytest.mark.parametrize(
    ("probed", "reason", "probes", "lasts"),
    [
        (0.0, "closes a connection from the standby at once: it may be in use, or not allow the standby's address", 6, 5),
        (0.4, "closes a connection from the standby at once: it may be in use, or not allow the standby's address", 5, 6),
        (1.5, "has closed the connection: something else may be using it", 1, 1.5),
        (ConnectionRefusedError(), "does not accept a connection from the standby", 1, 0),
    ],
    ids=["closed at once", "closed by a gate", "closed later", "refused"],
)
async def test_how_long_a_test_waits_for_the_radio(scene: Scene, zigbee: Network, probed: float | OSError, reason: str, probes: int, lasts: float) -> None:
    """If it still closes the connection after 5 seconds, that is not because of the primary."""
    scene.radio.probed = probed
    began = scene.clock.now
    test = zigbee.begin()
    await scene.clock.until(test.done)
    assert set(test.result()["results"].values()) == {f"The Zigbee radio at 192.0.2.9 {reason}"}
    assert len(scene.radio.probes) == probes and scene.zha.starts == 0
    assert scene.clock.now - began == pytest.approx(lasts, abs=0.3)


async def test_a_zha_enabled_by_hand_is_not_probed(scene: Scene, zigbee: Network) -> None:
    """A radio could drop it for the next probe."""
    scene.radio.probed = 0.0
    test = zigbee.begin()
    await scene.clock.advance(0.5)
    await scene.enable()
    assert set((await scene.clock.run(test))["results"].values()) == {None}
    assert (len(scene.radio.probes), scene.zha.starts) == (1, 1)


async def test_a_zha_that_cannot_be_stopped_after_a_test(scene: Scene, zigbee: Network) -> None:
    """The primary may not get its radio back until the standby has restarted, so that is what the user has to know."""
    test = zigbee.begin()
    with patch.object(scene.hass.config_entries, "async_unload_platforms_or_raise", side_effect=ValueError):
        reply = await scene.clock.run(test)
    assert scene.entry.state is ConfigEntryState.FAILED_UNLOAD
    assert reply["code"] == "radio_in_use" and "restart Home Assistant there" in reply["message"]


async def test_a_zha_that_stops_slowly_after_a_test(scene: Scene, zigbee: Network) -> None:
    """The primary does not wait for longer than 5 minutes in all."""
    zigbee.stove.answers = False
    scene.zha.unloads = 200
    test = zigbee.begin()
    began = scene.clock.now
    await scene.clock.until(test.done, 400)
    assert scene.clock.now - began <= 301
    assert test.result() == {"code": "radio_in_use", "message": "ZHA, Home Assistant's Zigbee integration, has not stopped on the standby within 60 seconds"}
    await scene.clock.advance(200)
    assert scene.is_off


@pytest.mark.parametrize("trouble", ["outage", "holding", "another test", "enabled by hand", "starting", "stopping", "no runner"])
async def test_no_test_at_the_wrong_time(scene: Scene, zigbee: Network, trouble: str) -> None:
    reason = "The standby is using the Zigbee radio already, or is about to: try again in a few minutes"
    code, other = "zigbee_failed", None
    match trouble:
        case "outage":
            scene.primary.crash()
            await scene.clock.until(lambda: scene.watcher.status is Status.DOWN, 300)
        case "holding":
            await scene.outage()
        case "another test":
            zigbee.stove.answers = False
            other = zigbee.begin()
            # It has not enabled ZHA yet.
            await scene.clock.advance(1)
        case "enabled by hand":
            await scene.enable()
        case "starting":
            scene.hass.set_state(CoreState.starting)
            code, reason = "not_ready", "Home Assistant is still starting on the standby"
        case "stopping":
            # Home Assistant shuts down, and what lets go of the radio then is over.
            await scene.clock.run(scene.runner.async_stop())
        case "no runner":
            runner, scene.watcher.radio = scene.watcher.radio, None
            reason = "Lifeboat could not start what takes over the Zigbee radio on the standby: see the log there"
    starts = scene.zha.starts
    async with asyncio.timeout(0):
        assert await scene.ask("lifeboat/test_zigbee_takeover", entities=[zigbee.hall.wanted]) == {"code": code, "message": reason}
    assert scene.zha.starts == starts
    scene.hass.set_state(CoreState.running)
    match trouble:
        case "holding":
            await scene.clock.advance(600)
            assert scene.runner.holding
        case "another test":
            assert (await scene.clock.run(other, 300))["results"]["binary_sensor.hall"] is None
        case "no runner":
            scene.watcher.radio = runner


@pytest.mark.parametrize("after", [2, 30])
async def test_an_outage_that_begins_during_a_test(scene: Scene, zigbee: Network, after: float) -> None:
    """The primary dies in the middle of it. That is an outage like any other, once it is one."""
    zigbee.stove.answers = False
    test = zigbee.begin()
    await scene.clock.advance(after)
    scene.primary.crash()
    crashed = scene.clock.now
    await scene.clock.until(lambda: scene.watcher.status is Status.DOWN, 200)
    assert not test.done() and scene.titles == ["noir is down"]
    await scene.clock.until(lambda: scene.runner.holding, 60)
    assert scene.clock.now - crashed < 220
    assert test.result() == {"code": "zigbee_failed", "message": ENDED}
    assert (scene.runner.warning, scene.watcher.zigbee.losses, scene.zha.starts) == (None, 0, 2)
    await scene.clock.advance(HOUR)
    assert scene.runner.holding and scene.zha.starts == 2


async def test_a_test_does_not_hold_up_a_later_outage(scene: Scene, zigbee: Network) -> None:
    await zigbee.test()
    scene.primary.crash()
    crashed = scene.clock.now
    await scene.clock.until(lambda: scene.runner.holding, 300)
    assert scene.clock.now - crashed < 220


async def test_a_sensor_that_is_on_is_announced_during_a_test(scene: Scene, zigbee: Network) -> None:
    """While the standby has the radio, nobody else would hear a leak."""
    zigbee.sink.device_class = "moisture"
    await zigbee.describe(*zigbee.devices)
    zigbee.stove.answers = False
    test = zigbee.begin()
    await scene.clock.advance(60)
    assert scene.titles == []
    zigbee.sink.entity.report(True)
    await scene.clock.settle()
    assert scene.titles == ["Water detected: Sink"]
    zigbee.hear(zigbee.stove)
    await scene.clock.run(test)


# Both servers.


@asynccontextmanager
async def both_servers(scene: Scene, zigbee: Network, world: World, folder: Path) -> AsyncIterator[MainServer]:
    """The primary as it really is, with these devices, and with the radio."""
    db(folder, mark="zigbee")
    with patch("custom_components.lifeboat.zigbee.wall_time", lambda: world.wall):
        async with main_server(scene, str(folder)) as main:
            label = lr.async_get(main.hass).async_create("critical").label_id
            devices, entities = dr.async_get(main.hass), er.async_get(main.hass)
            for device in zigbee.devices:
                added = devices.async_get_or_create(config_entry_id=ENTRY_ID, identifiers={("zha", device.ieee)}, name=device.name)
                entry = entities.async_get_or_create("binary_sensor", "zha", device.unique_id, suggested_object_id=device.name.lower(), device_id=added.id, config_entry=main.zha, has_entity_name=True)
                entities.async_update_entity(entry.entity_id, labels={label})
            main.keeper.targets = main.keeper._find_labeled()
            scene.primary.release()
            assert await scene.clock.run(main.hass.config_entries.async_setup(ENTRY_ID))
            yield main


@pytest.mark.parametrize("second", SECONDS)
async def test_the_radio_is_never_shared_during_a_test(scene: Scene, zigbee: Network, world: World, tmp_path: Path, database: Path, second: Second) -> None:
    """Whatever the radio does with a second controller, there is none: each server lets go before the other one connects."""
    copied = database.stat().st_mtime_ns
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        # It has run before, so it connects without having to load anything first.
        main.fake.loads = 0
        began, clashes = scene.clock.now, scene.radio.clashes
        assert await scene.clock.run(main.keeper.async_test_takeover(), 120) == {"devices": [{"name": name, "ok": True, "reason": None} for name in ("Hall", "Sink", "Stove")]}
        assert main.zha.state is ConfigEntryState.LOADED and scene.is_off and scene.radio.users == ["primary"]
        assert (scene.radio.since(began), scene.radio.since(began, "primary")) == (1, 1)
        assert database.stat().st_mtime_ns != copied
        await scene.clock.advance(600)
        assert (scene.radio.since(began), scene.radio.since(began, "primary"), scene.radio.clashes) == (1, 1, clashes)
        assert scene.titles == [] and scene.watcher.status is Status.UP
        for device in zigbee.devices:
            assert await zigbee.verdict(device) == (True, None)


async def test_a_standby_that_does_not_let_go_costs_5_minutes(scene: Scene, zigbee: Network, world: World, tmp_path: Path) -> None:
    """Then the primary takes the radio, whatever the standby says or does not say."""
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        scene.zha.unloads = 1000
        test = asyncio.create_task(main.keeper.async_test_takeover())
        await scene.clock.until(lambda: main.zha.state is ConfigEntryState.NOT_LOADED)
        stopped = scene.clock.now
        await scene.clock.until(lambda: main.zha.state is ConfigEntryState.LOADED, 400)
        assert 295 < scene.clock.now - stopped < 315
        with pytest.raises(HomeAssistantError):
            await scene.clock.run(test)
        # The standby, which has lost the radio, does not take it again.
        began = scene.clock.now
        await scene.clock.advance(1200)
        assert scene.radio.since(began) == 0 and main.zha.state is ConfigEntryState.LOADED


async def test_the_standby_can_say_that_it_does_not_let_go(scene: Scene, zigbee: Network, world: World, tmp_path: Path) -> None:
    """Its last word arrives while the primary still waits for it, also if the test has taken all of its time."""
    zigbee.stove.answers = False
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        scene.zha.unloads = 1000
        with failed("ZHA, Home Assistant's Zigbee integration, has not stopped on the standby within 60 seconds"):
            await scene.clock.run(main.keeper.async_test_takeover(), 400)
        assert main.zha.state is ConfigEntryState.LOADED
        await scene.clock.advance(1000)


async def test_servers_that_stop_slowly_do_not_meet(scene: Scene, zigbee: Network, world: World, tmp_path: Path) -> None:
    """The time for the test is what is left after the stop here, less what the stop there can take."""
    zigbee.stove.answers = False
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        main.fake.unloads, scene.zha.unloads = 50, 55
        began, clashes = scene.clock.now, scene.radio.clashes
        report = await scene.clock.run(main.keeper.async_test_takeover(), 400)
        assert [device["name"] for device in report["devices"] if not device["ok"]] == ["Stove"] and "warning" not in report
        assert scene.clock.now - began < 320
        assert main.zha.state is ConfigEntryState.LOADED and scene.is_off
        assert scene.radio.clashes == clashes and scene.radio.since(began, "primary") == 1


async def test_a_hello_from_another_connection_costs_no_test(scene: Scene, zigbee: Network, world: World, tmp_path: Path) -> None:
    """The form in which the user enters the standby has a connection of its own. If the answer to that is lost, only the standby knows of it."""
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        await scene.greet(Line())
        report = await scene.clock.run(main.keeper.async_test_takeover(), 120)
        assert [device["ok"] for device in report["devices"]] == [True, True, True]


async def test_a_primary_that_has_no_time_left_for_a_test(scene: Scene, zigbee: Network, world: World, tmp_path: Path) -> None:
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        main.fake.unloads = 125
        began = scene.clock.now
        with failed("Stopping ZHA on this server has left too little time for the test"):
            await scene.clock.run(main.keeper.async_test_takeover(), 400)
        assert main.zha.state is ConfigEntryState.LOADED and scene.clock.now - began < 140
        assert scene.zha.starts == 0


@pytest.mark.parametrize("second", SECONDS)
async def test_a_zha_that_the_user_starts_during_a_test(scene: Scene, zigbee: Network, world: World, tmp_path: Path, second: Second) -> None:
    """The radio may refuse it, or let it in and drop the standby. In any case, it has the radio when the test is over, without the long waits between Home Assistant's attempts."""
    zigbee.stove.answers = False
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        test = asyncio.create_task(main.keeper.async_test_takeover())
        await scene.clock.until(lambda: scene.entry.state is ConfigEntryState.LOADED)
        await scene.clock.run(main.hass.config_entries.async_setup(ENTRY_ID))
        assert (main.zha.state is ConfigEntryState.SETUP_RETRY) is (second not in ("drop_first", "accept_both"))
        report = await scene.clock.run(test, 300)
        assert "warning" not in report
        assert main.zha.state is ConfigEntryState.LOADED and scene.is_off and scene.radio.users == ["primary"]


@pytest.mark.parametrize("event", ["canceled", "stopping", "deleted", "disabled", "started by the user"])
async def test_what_happens_right_before_zha_starts_again(scene: Scene, zigbee: Network, world: World, tmp_path: Path, event: str) -> None:
    """The primary waits for a moment after the standby has let go. ZHA comes back all the same, once, unless the user or a stopping Home Assistant is against it."""
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        test = asyncio.create_task(main.keeper.async_test_takeover())
        await scene.clock.until(lambda: scene.radio.users == ["standby"])
        await scene.clock.until(lambda: scene.is_off)
        await scene.clock.settle()
        starts = main.fake.starts
        [starting] = [task for task in asyncio.all_tasks() if task.get_name() == "lifeboat start ZHA"]
        assert main.zha.state is ConfigEntryState.NOT_LOADED
        entries, expected = main.hass.config_entries, 1
        match event:
            case "canceled":
                starting.cancel()
            case "stopping":
                await scene.clock.run(main.hass.async_stop(force=True))
                expected = 0
            case "deleted":
                await entries.async_remove(ENTRY_ID)
                expected = 0
            case "disabled":
                await entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)
                expected = 0
            case "started by the user":
                main.hass.async_create_task(entries.async_setup(ENTRY_ID))
        await scene.clock.advance(15)
        assert main.fake.starts - starts == expected
        assert main.zha.state is (ConfigEntryState.LOADED if expected else ConfigEntryState.NOT_LOADED)
        # Home Assistant starts it after a restart.
        assert (main.zha.disabled_by is None) is (event != "disabled")
        if event != "stopping":
            assert ("warning" in test.result()) is (expected == 0)
        else:
            with pytest.raises(HomeAssistantError):
                test.result()


@pytest.mark.parametrize("second", SECONDS)
async def test_a_primary_that_restarts_during_the_test(scene: Scene, zigbee: Network, world: World, tmp_path: Path, second: Second) -> None:
    """Its ZHA was only unloaded, so it starts as usual, and the hello ends the test."""
    zigbee.stove.answers = False
    async with both_servers(scene, zigbee, world, tmp_path / "main") as main:
        test = asyncio.create_task(main.keeper.async_test_takeover())
        await scene.clock.until(lambda: scene.radio.users == ["standby"])
        assert main.zha.state is ConfigEntryState.NOT_LOADED and main.zha.disabled_by is None
        await scene.clock.run(main.hass.async_stop(force=True))
        # Whoever ran the action is not kept waiting, and nothing starts ZHA while everything stops.
        with pytest.raises(HomeAssistantError):
            test.result()
        assert main.zha.state is ConfigEntryState.NOT_LOADED
    scene.primary.stop()
    scene.primary.boot()
    booted = scene.clock.now
    await scene.clock.until(lambda: scene.is_off, 40)
    await scene.clock.until(lambda: scene.primary.has_radio, 60)
    assert scene.clock.now - booted < 60
    began = scene.clock.now
    await scene.clock.advance(HOUR)
    assert scene.primary.has_radio and scene.radio.since(began) == 0 and scene.is_off
    assert scene.titles == []
