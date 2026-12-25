"""Tests for the primary's part of sharing HomeKit accessories. The integration and its library are Home Assistant's own, and the accessories are simulated."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiohomekit.controller.ip.pairing import IpPairing
from aiohomekit.exceptions import AuthenticationError
from homeassistant.components.homekit_controller.const import KNOWN_DEVICES
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pyhap import tlv
from pyhap.hap_handler import HAP_TLV_ERRORS, HAP_TLV_STATES, HAP_TLV_TAGS, HAPServerHandler
from zeroconf.asyncio import AsyncServiceInfo

from custom_components.lifeboat.homekit import (
    REASON_CANNOT_SHARE,
    REASON_NO_ROOM,
    REASON_NOT_ADMIN,
    HomeKitFailed,
    HomeKitRefused,
    SharedAccessory,
    async_add_controller,
    async_controllers,
    async_remove_controller,
    async_shared_accessory,
)
from custom_components.lifeboat.plan import Kind, Target

from .fake_accessory import PRIVATE_KEY, FakeAccessory, is_connected, set_up_entry, without_room
from .fake_standby import until
from .home import Home

# The standby's identity, as the primary gets it.
STANDBY = "5c1f0a52-9d0e-4b7e-8a53-2f6f0f1f7d11"
STANDBY_KEY = "0b" * 32


@pytest.fixture(autouse=True)
def no_key_in_the_log(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Whatever happens, no log has the private key of a controller, at any level."""
    caplog.set_level(logging.DEBUG)
    yield
    for when in ("setup", "call"):
        assert not [record for record in caplog.get_records(when) if PRIVATE_KEY in caplog.handler.format(record)]


def device_of(hass: HomeAssistant, entry: ConfigEntry, name: str | None = None) -> str:
    """The ID of the accessory's device, or of the one with this name."""
    [device] = [device for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) if name in (None, device.name)]
    return device.id


# The simulated accessory, which the other tests rely on.


async def test_home_assistant_connects_to_the_accessory(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    data = accessory.pair()
    assert accessory.controllers() == {data["iOSPairingId"]: "admin"}
    entry = await set_up_entry(hass, data)
    assert (entry.state, entry.source) == (ConfigEntryState.LOADED, "user")
    assert is_connected(hass, entry)
    assert hass.states.get("climate.thermostat").state == "off"


async def test_a_regular_controller_can_use_the_accessory(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    admin, regular = accessory.pair(), accessory.pair(admin=False)
    assert accessory.controllers() == {admin["iOSPairingId"]: "admin", regular["iOSPairingId"]: "regular"}
    entry = await set_up_entry(hass, regular, source="lifeboat")
    assert (entry.state, entry.source) == (ConfigEntryState.LOADED, "lifeboat")
    assert hass.states.get("climate.thermostat").state == "off"


async def test_a_dropped_controller_is_locked_out(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    admin, regular = accessory.pair(), accessory.pair(admin=False)
    entry = await set_up_entry(hass, regular)
    accessory.drop(regular["iOSPairingId"])
    assert accessory.controllers() == {admin["iOSPairingId"]: "admin"}
    assert not accessory.driver.http_server.connections
    # Before Home Assistant can try to connect again: once its key has been rejected, unloading the entry fails with that same error.
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    # Nobody can be left without an admin.
    accessory.pair(admin=False)
    accessory.drop(admin["iOSPairingId"])
    assert accessory.controllers() == {}


async def test_the_accessory_can_be_off_for_a_while(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    entry = await set_up_entry(hass, accessory.pair())
    await accessory.stop()
    await until(lambda: not is_connected(hass, entry))
    with pytest.raises(ConnectionRefusedError):
        await asyncio.open_connection("127.0.0.1", accessory.port)
    await accessory.restart()
    assert accessory.port == entry.data["AccessoryPort"]
    await until(lambda: is_connected(hass, entry))


async def test_the_accessory_can_move_to_another_port(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    entry = await set_up_entry(hass, accessory.pair())
    await accessory.stop()
    await accessory.restart(port=0)
    assert accessory.port != entry.data["AccessoryPort"]
    # Nobody has told Home Assistant.
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    hass.config_entries.async_update_entry(entry, data={**entry.data, "AccessoryPort": accessory.port})
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED


async def test_there_can_be_two_accessories(hass: HomeAssistant, home: Home, accessories) -> None:
    thermostat, bridge = await accessories(), await accessories(bridge=True)
    entries = [await set_up_entry(hass, thermostat.pair()), await set_up_entry(hass, bridge.pair(), title="Bridge")]
    assert [entry.state for entry in entries] == [ConfigEntryState.LOADED] * 2
    assert {entity_id: hass.states.get(entity_id).state for entity_id in ("climate.thermostat", "lock.lock", "binary_sensor.leak")} == {"climate.thermostat": "off", "lock.lock": "unlocked", "binary_sensor.leak": "off"}


# Which device stands for an accessory.


async def test_a_bridge_stands_for_what_is_behind_it(hass: HomeAssistant, home: Home, accessories) -> None:
    bridge = await accessories(bridge=True)
    entry = await set_up_entry(hass, bridge.pair(), title="Bridge")
    devices = {device.name: device.id for device in dr.async_entries_for_config_entry(home.devices, entry.entry_id)}
    assert set(devices) == {"Bridge", "Lock", "Leak"}
    home.devices.async_update_device(devices["Lock"], labels={home.label})
    assert home.targets() == [Target(devices["Bridge"], Kind.HOMEKIT, ("lock.lock",), None)]
    home.devices.async_update_device(devices["Leak"], labels={home.label})
    assert home.targets() == [Target(devices["Bridge"], Kind.HOMEKIT, ("binary_sensor.leak", "lock.lock"), None)]


# What the standby is told.


def test_an_accessory_as_the_command_takes_it() -> None:
    """The names are part of what both versions of Lifeboat have to agree on."""
    shared = SharedAccessory("AA:BB:CC:DD:EE:FF", "0a0b", ["192.0.2.1", "192.0.2.2"], 51826, "Thermostat")
    assert shared.as_fields() == {"accessory_id": "AA:BB:CC:DD:EE:FF", "accessory_key": "0a0b", "hosts": ["192.0.2.1", "192.0.2.2"], "port": 51826, "title": "Thermostat"}


async def test_what_the_standby_needs(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    data = accessory.pair()
    entry = await set_up_entry(hass, data, title="Hallway")
    device_id = device_of(hass, entry)
    one = {key: value for key, value in data.items() if key != "AccessoryIPs"}
    # Old entries have only the one address, and a discovery can leave the list empty.
    for stored, hosts in (({**one, "AccessoryIPs": ["127.0.0.2", "127.0.0.1"]}, ["127.0.0.2", "127.0.0.1"]), (one, ["127.0.0.1"]), ({**one, "AccessoryIPs": []}, ["127.0.0.1"])):
        hass.config_entries.async_update_entry(entry, data=stored)
        assert async_shared_accessory(hass, device_id) == SharedAccessory(data["AccessoryPairingID"], data["AccessoryLTPK"], hosts, accessory.port, "Hallway")


async def test_the_address_is_where_the_accessory_is_now(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    """The accessory has moved since it was paired, and is discovered there."""
    entry = await set_up_entry(hass, accessory.pair())
    paired_at = accessory.port
    await accessory.stop()
    await until(lambda: not is_connected(hass, entry))
    await accessory.restart(port=0)
    await discover(hass, entry, accessory.port)
    assert is_connected(hass, entry)
    shared = async_shared_accessory(hass, device_of(hass, entry))
    assert (shared.hosts, shared.port) == (["127.0.0.1"], accessory.port)
    assert shared.port != paired_at


async def discover(hass: HomeAssistant, entry: ConfigEntry, port: int) -> None:
    """Announce an accessory at this port to both who listen for that: the integration, which keeps the entry up to date, and its library, which has the connection."""
    kind, name = "_hap._tcp.local.", "Thermostat._hap._tcp.local."
    properties = {"id": entry.data["AccessoryPairingID"], "md": "Thermostat", "c#": "1", "s#": "1", "ff": "0", "ci": "9", "sf": "0"}
    address = ip_address("127.0.0.1")
    info = ZeroconfServiceInfo(ip_address=address, ip_addresses=[address], port=port, hostname="thermostat.local.", type=kind, name=name, properties=properties)
    result = await hass.config_entries.flow.async_init("homekit_controller", context={"source": "zeroconf"}, data=info)
    assert result["reason"] == "already_configured"
    pairing = hass.data[KNOWN_DEVICES][entry.data["AccessoryPairingID"]].pairing
    pairing.controller._async_handle_loaded_service_info(AsyncServiceInfo(kind, name, addresses=[address.packed], port=port, properties=properties))
    # The first time, the library also reads everything from the accessory again.
    await until(lambda: pairing.config_num == 1)
    await hass.async_block_till_done()


# The controllers of an accessory.


@dataclass
class Paired:
    """An accessory that this server is an admin of."""

    entry: ConfigEntry
    device_id: str
    # This server's own controller ID.
    own: str


@pytest.fixture
async def paired(hass: HomeAssistant, accessory: FakeAccessory) -> Paired:
    entry = await set_up_entry(hass, accessory.pair())
    return Paired(entry, device_of(hass, entry), entry.data["iOSPairingId"])


async def failure(call: Awaitable[Any]) -> tuple[type[Exception], str]:
    """How a call fails that has to."""
    with pytest.raises(HomeKitFailed) as failed:
        await call
    return failed.type, str(failed.value)


async def test_nothing_while_the_accessory_is_off(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired) -> None:
    entry, device_id, before = paired.entry, paired.device_id, accessory.controllers()
    await accessory.stop()
    await until(lambda: not is_connected(hass, entry))
    assert async_shared_accessory(hass, device_id) is None
    # It can be on again the next time, so this is no refusal.
    calls = (async_controllers(hass, device_id), async_add_controller(hass, device_id, STANDBY, STANDBY_KEY), async_remove_controller(hass, device_id, STANDBY))
    assert {(await failure(call))[0] for call in calls} == {HomeKitFailed}
    assert accessory.controllers() == before

    await accessory.restart()
    await until(lambda: is_connected(hass, entry))
    assert async_shared_accessory(hass, device_id) is not None
    assert await async_controllers(hass, device_id) == set(before)


async def test_nothing_without_a_running_entry(hass: HomeAssistant, home: Home, paired: Paired) -> None:
    async def assert_nothing(device_id: str) -> None:
        assert async_shared_accessory(hass, device_id) is None
        # It can run the next time, so this is no refusal.
        assert (await failure(async_controllers(hass, device_id)))[0] is HomeKitFailed

    await hass.config_entries.async_unload(paired.entry.entry_id)
    await assert_nothing(paired.device_id)
    for domain in ("homekit_controller", "wled"):
        await assert_nothing(home.device(domain, "Never set up"))
    await assert_nothing("gone")


async def test_adding_a_regular_controller(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired) -> None:
    # Home Assistant asks for updates a moment after the setup.
    await until(lambda: accessory.driver.topics)
    connections = set(accessory.driver.http_server.connections)
    assert await async_controllers(hass, paired.device_id) == {paired.own}
    await async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)
    assert accessory.controllers() == {paired.own: "admin", STANDBY: "regular"}
    assert accessory.driver.state.paired_clients[UUID(STANDBY)].hex() == STANDBY_KEY
    assert await async_controllers(hass, paired.device_id) == {paired.own, STANDBY}

    # This server is still connected, and has been all along.
    accessory.driver.accessory.get_service("Thermostat").get_characteristic("CurrentTemperature").set_value(23.5)
    await until(lambda: hass.states.get("climate.thermostat").attributes["current_temperature"] == 23.5)
    assert set(accessory.driver.http_server.connections) == connections


async def test_adding_twice_is_harmless(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired) -> None:
    for _ in range(2):
        await async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)
        assert accessory.controllers() == {paired.own: "admin", STANDBY: "regular"}


async def test_a_full_accessory(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired) -> None:
    with without_room():
        assert await failure(async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)) == (HomeKitRefused, REASON_NO_ROOM)
    assert accessory.controllers() == {paired.own: "admin"}


async def test_without_admin_rights(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    accessory.pair()
    entry = await set_up_entry(hass, accessory.pair(admin=False))
    device_id, before = device_of(hass, entry), accessory.controllers()
    calls = (async_controllers(hass, device_id), async_add_controller(hass, device_id, STANDBY, STANDBY_KEY), async_remove_controller(hass, device_id, STANDBY))
    assert [await failure(call) for call in calls] == [(HomeKitRefused, REASON_NOT_ADMIN)] * 3
    assert accessory.controllers() == before


async def test_removing(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired) -> None:
    connections = set(accessory.driver.http_server.connections)
    await async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)
    for _ in range(2):
        await async_remove_controller(hass, paired.device_id, STANDBY)
        assert accessory.controllers() == {paired.own: "admin"}
    assert set(accessory.driver.http_server.connections) == connections


async def test_the_letter_case_does_not_matter(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, monkeypatch: pytest.MonkeyPatch) -> None:
    """Accessories can list a controller in capitals, whatever it has called itself. This one also wants to hear it like that."""
    remove = HAPServerHandler._handle_remove_pairing

    def remove_exactly(handler: HAPServerHandler, request: dict[bytes, bytes]) -> None:
        if request[HAP_TLV_TAGS.USERNAME] in accessory.driver.state.uuid_to_bytes.values():
            remove(handler, request)
        else:
            handler._send_tlv_pairing_response(tlv.encode(HAP_TLV_TAGS.SEQUENCE_NUM, HAP_TLV_STATES.M2))

    monkeypatch.setattr(HAPServerHandler, "_handle_remove_pairing", remove_exactly)
    await async_add_controller(hass, paired.device_id, STANDBY.upper(), STANDBY_KEY)
    assert accessory.controllers() == {paired.own: "admin", STANDBY.upper(): "regular"}
    assert await async_controllers(hass, paired.device_id) == {paired.own, STANDBY}
    await async_remove_controller(hass, paired.device_id, STANDBY)
    assert accessory.controllers() == {paired.own: "admin"}


# The simulated accessory takes all of these for the same ID.
own_spellings = pytest.mark.parametrize(
    "spelled",
    [
        pytest.param(str, id="as it is"),
        pytest.param(str.upper, id="in capitals"),
        pytest.param(lambda own: own.replace("-", ""), id="without dashes"),
        pytest.param(lambda own: f"{{{own}}}", id="in braces"),
        pytest.param(lambda own: f"urn:uuid:{own}", id="as a URN"),
    ],
)


@own_spellings
async def test_never_removes_its_own(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, spelled: Callable[[str], str]) -> None:
    await async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)
    before = accessory.controllers()
    assert (await failure(async_remove_controller(hass, paired.device_id, spelled(paired.own))))[0] is HomeKitFailed
    assert accessory.controllers() == before
    assert is_connected(hass, paired.entry)


@own_spellings
async def test_never_adds_its_own(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, spelled: Callable[[str], str]) -> None:
    """That would make this server a regular controller, with a key it does not have."""
    assert (await failure(async_add_controller(hass, paired.device_id, spelled(paired.own), STANDBY_KEY)))[0] is HomeKitFailed
    assert accessory.controllers() == {paired.own: "admin"}
    assert accessory.driver.state.paired_clients[UUID(paired.own)].hex() == paired.entry.data["iOSDeviceLTPK"]


async def test_an_accessory_that_keeps_the_key(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, monkeypatch: pytest.MonkeyPatch) -> None:
    """It says that it has removed the controller, and has not."""
    await async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)
    monkeypatch.setattr(accessory.driver, "unpair", lambda _: None)
    assert await failure(async_remove_controller(hass, paired.device_id, STANDBY)) == (HomeKitFailed, "The accessory still lists the standby after removing it")


async def test_an_accessory_that_does_not_take_the_key(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, monkeypatch: pytest.MonkeyPatch) -> None:
    """It says that it has added the controller, and has not."""
    monkeypatch.setattr(accessory.driver, "pair", lambda *_: True)
    assert await failure(async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)) == (HomeKitFailed, "The accessory does not list the standby after adding it")


async def test_the_list_is_denied_after_adding(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, monkeypatch: pytest.MonkeyPatch) -> None:
    """The key is on the accessory then. A refusal would say that it is not, and nobody would remember it."""
    monkeypatch.setattr(HAPServerHandler, "_handle_list_pairings", lambda handler: handler._send_authentication_error_tlv_response(HAP_TLV_STATES.M2))
    assert await failure(async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)) == (HomeKitFailed, "The accessory did not say which controllers it has")
    assert accessory.controllers()[STANDBY] == "regular"


@pytest.mark.parametrize("listed", [AsyncMock(side_effect=AuthenticationError("M4")), AsyncMock(return_value=[{"id": STANDBY}])], ids=["rejected when connecting again", "a later library"])
async def test_no_refusal_after_adding(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, monkeypatch: pytest.MonkeyPatch, listed: AsyncMock) -> None:
    """What else would be a refusal, if it came before the key is on the accessory."""
    monkeypatch.setattr(IpPairing, "list_pairings", listed)
    assert (await failure(async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)))[0] is HomeKitFailed
    assert accessory.controllers()[STANDBY] == "regular"


async def test_an_accessory_that_does_not_list_its_controllers(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, monkeypatch: pytest.MonkeyPatch) -> None:
    """The library makes an empty list of the answer "busy". That must not pass for "the standby is gone"."""
    await async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)
    busy = tlv.encode(HAP_TLV_TAGS.SEQUENCE_NUM, HAP_TLV_STATES.M2, HAP_TLV_TAGS.ERROR_CODE, HAP_TLV_ERRORS.BUSY)
    monkeypatch.setattr(HAPServerHandler, "_handle_list_pairings", lambda handler: handler._send_tlv_pairing_response(busy))
    calls = (async_controllers(hass, paired.device_id), async_remove_controller(hass, paired.device_id, STANDBY))
    assert [await failure(call) for call in calls] == [(HomeKitFailed, "The accessory did not say which controllers it has")] * 2


# Accessories and versions of Home Assistant that behave in other ways.

NO_ANSWER = "The accessory did not answer"


@pytest.fixture
def silent(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Accessories never say which controllers they have. Set as soon as one was asked."""
    asked = asyncio.Event()

    def ignore(handler: HAPServerHandler) -> None:
        handler.response.task = asyncio.get_running_loop().create_future()
        asked.set()

    monkeypatch.setattr(HAPServerHandler, "_handle_list_pairings", ignore)
    return asked


async def test_an_accessory_that_does_not_answer(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, silent: asyncio.Event, monkeypatch: pytest.MonkeyPatch) -> None:
    connections = accessory.driver.http_server.connections
    before = set(connections)
    monkeypatch.setattr("custom_components.lifeboat.homekit.CALL_TIMEOUT", 0.2)
    assert await failure(async_controllers(hass, paired.device_id)) == (HomeKitFailed, NO_ANSWER)
    # The library gives up the connection, because the answer could still come, and makes a new one.
    await until(lambda: is_connected(hass, paired.entry) and connections and before.isdisjoint(connections))


async def test_the_accessory_is_turned_off_during_a_call(hass: HomeAssistant, accessory: FakeAccessory, paired: Paired, silent: asyncio.Event, caplog: pytest.LogCaptureFixture) -> None:
    task = asyncio.create_task(failure(async_controllers(hass, paired.device_id)))
    await silent.wait()
    await accessory.stop()
    assert await task == (HomeKitFailed, NO_ANSWER)
    assert "The call to the accessory ended with AccessoryDisconnectedError" in caplog.messages


async def test_a_cancelled_call_ends(hass: HomeAssistant, paired: Paired, silent: asyncio.Event) -> None:
    task = asyncio.create_task(async_controllers(hass, paired.device_id))
    await silent.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_cancellation_by_the_library_is_a_failure(hass: HomeAssistant, paired: Paired, monkeypatch: pytest.MonkeyPatch) -> None:
    """The library cancels its attempt to connect again if the entry is unloaded, and a call can be waiting for that. It must not end whoever has called."""

    async def cancelled(_: IpPairing) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(IpPairing, "list_pairings", cancelled)
    assert await failure(async_controllers(hass, paired.device_id)) == (HomeKitFailed, NO_ANSWER)


async def test_a_later_home_assistant(hass: HomeAssistant, paired: Paired, monkeypatch: pytest.MonkeyPatch) -> None:
    """It can keep the connection elsewhere, or its library can have other calls."""
    for elsewhere in ({}, {paired.entry.data["AccessoryPairingID"]: object()}):
        with monkeypatch.context() as patched:
            patched.setitem(hass.data, KNOWN_DEVICES, elsewhere)
            with pytest.raises(HomeKitRefused, match=REASON_CANNOT_SHARE):
                async_shared_accessory(hass, paired.device_id)
            assert await failure(async_controllers(hass, paired.device_id)) == (HomeKitRefused, REASON_CANNOT_SHARE)
    monkeypatch.delattr(IpPairing, "add_pairing")
    assert await failure(async_add_controller(hass, paired.device_id, STANDBY, STANDBY_KEY)) == (HomeKitRefused, REASON_CANNOT_SHARE)


async def test_any_device_of_an_accessory_stands_for_it(hass: HomeAssistant, home: Home, accessories) -> None:
    bridge = await accessories(bridge=True)
    entry = await set_up_entry(hass, bridge.pair(), title="Bridge")
    top, bridged = device_of(hass, entry, "Bridge"), device_of(hass, entry, "Lock")
    part = home.devices.async_get_or_create_child(config_entry_id=entry.entry_id, identifiers={("homekit_controller", "outlet")}, parent_device_id=bridged).id
    assert async_shared_accessory(hass, top).title == "Bridge"
    assert async_shared_accessory(hass, top) == async_shared_accessory(hass, bridged) == async_shared_accessory(hass, part)
    await async_add_controller(hass, part, STANDBY, STANDBY_KEY)
    assert bridge.controllers()[STANDBY] == "regular"
    await async_remove_controller(hass, bridged, STANDBY)
    assert STANDBY not in bridge.controllers()
