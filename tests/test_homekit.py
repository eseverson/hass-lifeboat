"""Tests for the primary's part of sharing HomeKit accessories. The integration and its library are Home Assistant's own, and the accessories are simulated."""

import asyncio

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.lifeboat.homekit import SharedAccessory
from custom_components.lifeboat.plan import Kind, Target

from .fake_accessory import FakeAccessory, is_connected, set_up_entry
from .fake_standby import until
from .home import Home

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
