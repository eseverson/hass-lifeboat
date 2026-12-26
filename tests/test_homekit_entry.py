"""Tests for the standby's own connection to HomeKit accessories. The integration and its library are Home Assistant's own, and the accessories are simulated. The test does the primary's part: it adds the standby to an accessory."""

import asyncio
import gc
import json
import logging
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohomekit.controller.ip.connection import HomeKitConnection
from aiohomekit.controller.ip.pairing import IpPairing
from aiohomekit.exceptions import AuthenticationError
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from homeassistant.components.homekit_controller.connection import HKDevice
from homeassistant.components.homekit_controller.const import CONTROLLER, ENTITY_MAP, KNOWN_DEVICES
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, SOURCE_IGNORE, ConfigEntry, ConfigEntryChange, ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import storage
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.setup import async_setup_component
from homeassistant.util.file import WriteError
from pyhap.hap_handler import HAPServerHandler
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.const import DOMAIN, REASON_NO_ANSWER
from custom_components.lifeboat.entries import REASON_IGNORED
from custom_components.lifeboat.entries import _lock as entries_lock
from custom_components.lifeboat.homekit import REASON_OWN_ENTRY, HomeKitFailed, SharedAccessory
from custom_components.lifeboat.homekit_entry import _CONTROLLER, _ENTRY_LOCK, Controller, _lock, async_answers, async_controller, async_is_ours, async_release_accessory, async_release_other_accessories, async_set_up_accessory

from .conftest import HELLO
from .fake_accessory import PRIVATE_KEY, FakeAccessory, is_connected, set_up_entry
from .fake_standby import until

STORE = "lifeboat.homekit"
THERMOSTAT = "climate.thermostat"
FAILED = "The standby could not set up the accessory"


@pytest.fixture(autouse=True)
def no_key_in_the_log(caplog: pytest.LogCaptureFixture):
    """Whatever happens, no log has a private key, at any level, not even that of the library."""
    caplog.set_level(logging.DEBUG)
    secrets = [PRIVATE_KEY]

    def generate() -> Ed25519PrivateKey:
        key = Ed25519PrivateKey.generate()
        secrets.append(key.private_bytes_raw().hex())
        return key

    with patch("custom_components.lifeboat.homekit_entry.Ed25519PrivateKey") as keys:
        keys.generate = generate
        yield
    for when in ("setup", "call"):
        assert not [record for record in caplog.get_records(when) if any(secret in caplog.handler.format(record) for secret in secrets)]


async def authorize(hass: HomeAssistant, accessory: FakeAccessory) -> Controller:
    """Add the standby to an accessory as the primary does."""
    controller = await async_controller(hass)
    accessory.driver.state.add_paired_client(controller.controller_id.encode(), bytes.fromhex(controller.public_key), b"\x00")
    return controller


def shared(accessory: FakeAccessory, **changes: Any) -> SharedAccessory:
    """What the primary says about an accessory."""
    state = accessory.driver.state
    return SharedAccessory(**{"accessory_id": state.mac, "accessory_key": state.public_key.public_bytes_raw().hex(), "hosts": ["127.0.0.1"], "port": accessory.port, "title": "Hallway"} | changes)


@pytest.fixture
def adopt(hass: HomeAssistant, primary):
    """Has the standby connect to an accessory: an async function that returns the entry."""

    async def adopt(accessory: FakeAccessory, **changes: Any) -> ConfigEntry:
        reply = await primary("lifeboat/adopt_homekit", controller=(await async_controller(hass)).controller_id, **shared(accessory, **changes).as_fields())
        assert reply["success"], reply
        assert set(reply["result"]) == {"entry_id"}
        return hass.config_entries.async_get_entry(reply["result"]["entry_id"])

    return adopt


async def refused(hass: HomeAssistant, primary, accessory: FakeAccessory, **changes: Any) -> str:
    """Why the standby does not connect to an accessory."""
    fields = {"controller": (await async_controller(hass)).controller_id, **shared(accessory).as_fields()}
    reply = await primary("lifeboat/adopt_homekit", **fields | changes)
    assert not reply["success"]
    assert reply["error"]["code"] == "homekit_failed"
    return reply["error"]["message"]


def pairing(hass: HomeAssistant, entry: ConfigEntry) -> Any:
    """The library's connection to an accessory. Each setup of the entry makes a new one."""
    return hass.data[KNOWN_DEVICES][entry.data["AccessoryPairingID"]].pairing


@pytest.fixture(params=[False, True], ids=["keeps the connection", "hangs up"])
def strict(request: pytest.FixtureRequest, accessory: FakeAccessory) -> FakeAccessory:
    """A thermostat of either kind: what it does after it has rejected a key makes a difference to the library."""
    accessory.hangs_up = request.param
    return accessory


async def lose_key(hass: HomeAssistant, accessory: FakeAccessory, entry: ConfigEntry) -> None:
    """Have the accessory forget the standby, and wait until the library has noticed. If the accessory keeps the connection, the library does not try again before Home Assistant's next poll, which is every minute. If it hangs up, the library tries again and again."""
    # Home Assistant does that a moment after the setup. It would be another attempt.
    await until(lambda: accessory.driver.topics)
    connection = pairing(hass, entry).connection
    before = accessory.attempts
    accessory.drop(entry.data["iOSPairingId"])
    # If it tries again and again, the rejection is only there for a moment each time.
    await until(lambda: accessory.attempts > before + 5 if accessory.hangs_up else isinstance(connection.last_connector_error, AuthenticationError))
    assert (entry.state, is_connected(hass, entry)) == (ConfigEntryState.LOADED, False)


async def check_connections(accessory: FakeAccessory, number: int) -> None:
    """Only so many are open to the accessory, and nobody tries to make another."""
    await until(lambda: accessory.connections == number)
    attempts = accessory.attempts
    await asyncio.sleep(0.1)
    assert (accessory.connections, accessory.attempts) == (number, attempts)


async def settle(hass: HomeAssistant) -> None:
    """Wait for what the standby does after it has answered."""
    await hass.async_block_till_done(wait_background_tasks=True)


# The standby's identity.


async def test_the_identity_is_made_once(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    controller = await async_controller(hass)
    assert await async_controller(hass) == controller
    assert hass_storage[STORE]["data"] == {"controller_id": controller.controller_id, "public_key": controller.public_key, "private_key": controller.private_key}
    # As after a restart.
    del hass.data[_CONTROLLER]
    assert await async_controller(hass) == controller
    assert Ed25519PrivateKey.from_private_bytes(bytes.fromhex(controller.private_key)).public_key().public_bytes_raw().hex() == controller.public_key
    assert controller.private_key not in repr(controller)


async def test_two_greetings_at_once_make_one_identity(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    write = storage._FileStoreIO.async_write

    async def write_slowly(self: Any, *args: Any) -> None:
        await asyncio.sleep(0.01)
        await write(self, *args)

    with patch("homeassistant.helpers.storage._FileStoreIO.async_write", write_slowly):
        first, second = await asyncio.gather(async_controller(hass), async_controller(hass))
    assert first == second
    assert first.controller_id == hass_storage[STORE]["data"]["controller_id"]


async def test_hello_names_the_controller(hass: HomeAssistant, primary) -> None:
    reply = await primary(HELLO)
    controller = await async_controller(hass)
    assert (reply["result"]["homekit_controller"], reply["result"]["homekit_key"]) == (controller.controller_id, controller.public_key)
    assert controller.private_key not in json.dumps(reply)
    assert (await primary(HELLO))["result"] == reply["result"]


async def test_an_identity_that_cannot_be_stored_is_not_used(hass: HomeAssistant, primary, hass_storage: dict[str, Any]) -> None:
    """The next restart would lose it, and nobody could remove it from the accessories any more. The rest of Lifeboat has to work all the same."""
    with patch("homeassistant.helpers.storage._FileStoreIO.async_write", side_effect=WriteError("No space left on device")):
        with pytest.raises(HomeKitFailed):
            await async_controller(hass)
        result = (await primary(HELLO))["result"]
        assert (result["protocol"], result["homekit_controller"], result["homekit_key"], result["homekit_error"]) == (1, None, None, "The standby has no key for HomeKit accessories: it could not be stored")
    assert (await primary(HELLO))["result"]["homekit_controller"] == hass_storage[STORE]["data"]["controller_id"]


async def test_an_identity_that_cannot_be_read_is_kept(hass: HomeAssistant, primary, hass_storage: dict[str, Any]) -> None:
    """It may be from a later version. The accessories know it, so it must not be replaced by a new one."""
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": {"controller_id": "c-1", "private_key": PRIVATE_KEY}}
    assert (await primary(HELLO))["result"]["homekit_controller"] is None
    assert hass_storage[STORE]["data"] == {"controller_id": "c-1", "private_key": PRIVATE_KEY}


async def test_removing_lifeboat_deletes_the_identity(hass: HomeAssistant, primary, standby: MockConfigEntry, hass_storage: dict[str, Any]) -> None:
    before = (await primary(HELLO))["result"]["homekit_controller"]
    assert STORE in hass_storage
    await hass.config_entries.async_remove(standby.entry_id)
    assert STORE not in hass_storage

    # Added again without a restart, it must not go on with an identity that is no longer stored.
    again = MockConfigEntry(domain=DOMAIN, data={"role": "standby"})
    again.add_to_hass(hass)
    assert await hass.config_entries.async_setup(again.entry_id)
    after = (await primary(HELLO))["result"]["homekit_controller"]
    assert after == hass_storage[STORE]["data"]["controller_id"] != before


# Connecting to an accessory.


async def test_adopting_creates_a_running_entry(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    accessory.pair()
    controller = await authorize(hass, accessory)
    entry = await adopt(accessory)
    accessory_id = accessory.driver.state.mac
    assert accessory_id != accessory_id.lower()
    assert (entry.state, entry.source, entry.unique_id, entry.title) == (ConfigEntryState.LOADED, "lifeboat", accessory_id.lower(), "Hallway")
    assert entry.data == {
        "AccessoryPairingID": accessory_id,
        "AccessoryLTPK": accessory.driver.state.public_key.public_bytes_raw().hex(),
        "iOSPairingId": controller.controller_id,
        "iOSDeviceLTSK": controller.private_key,
        "iOSDeviceLTPK": controller.public_key,
        "AccessoryIP": "127.0.0.1",
        "AccessoryIPs": ["127.0.0.1"],
        "AccessoryPort": accessory.port,
        "Connection": "IP",
    }
    assert async_is_ours(entry)
    assert hass.states.get(THERMOSTAT).state == "off"
    # The primary has the same, because it spells the ID in the same way.
    assert er.async_get(hass).async_get(THERMOSTAT).unique_id.startswith(f"{accessory_id}_")


async def test_adopting_again_changes_nothing(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    before = pairing(hass, entry)
    assert await adopt(accessory) is entry
    assert pairing(hass, entry) is before
    assert hass.config_entries.async_entries("homekit_controller") == [entry]


async def test_two_requests_at_once_make_one_entry(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    controller = await authorize(hass, accessory)
    first, second = await asyncio.gather(*(async_set_up_accessory(hass, shared(accessory), controller.controller_id) for _ in range(2)))
    assert first is second
    assert hass.config_entries.async_entries("homekit_controller") == [first]
    assert is_connected(hass, first)


async def test_a_new_address_is_taken_over(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    await accessory.stop()
    await until(lambda: not is_connected(hass, entry))
    await accessory.restart(port=0)
    assert accessory.port != entry.data["AccessoryPort"]
    assert await adopt(accessory) is entry
    assert entry.data["AccessoryPort"] == accessory.port
    assert is_connected(hass, entry)


async def test_a_working_connection_keeps_its_address(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    """Discovery here may know a better one than the primary."""
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    data, before = dict(entry.data), pairing(hass, entry)
    assert await adopt(accessory, hosts=["192.0.2.1"], port=1) is entry
    assert entry.data == data
    assert pairing(hass, entry) is before


async def test_a_key_that_was_rejected_at_start_works_after_adopting_again(hass: HomeAssistant, strict: FakeAccessory, adopt) -> None:
    strict.pair()
    entry = await adopt(strict)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    await authorize(hass, strict)
    assert await adopt(strict) is entry
    assert entry.state is ConfigEntryState.LOADED
    assert is_connected(hass, entry)
    await check_connections(strict, 1)


async def test_a_key_that_was_lost_works_after_adopting_again(hass: HomeAssistant, strict: FakeAccessory, adopt) -> None:
    strict.pair()
    await authorize(hass, strict)
    entry = await adopt(strict)
    await lose_key(hass, strict, entry)
    await authorize(hass, strict)
    assert await adopt(strict) is entry
    assert entry.state is ConfigEntryState.LOADED
    assert is_connected(hass, entry)
    await check_connections(strict, 1)


async def test_a_second_connection_is_ended_too(hass: HomeAssistant, strict: FakeAccessory, adopt) -> None:
    """Home Assistant makes one if an accessory announces that it is not paired although it is."""
    strict.pair()
    await authorize(hass, strict)
    entry = await adopt(strict)
    await hass.data[CONTROLLER].load_pairing(entry.data["AccessoryPairingID"], dict(entry.data)).list_accessories_and_characteristics()
    assert strict.connections == 2
    await lose_key(hass, strict, entry)
    await authorize(hass, strict)
    assert await adopt(strict) is entry
    assert entry.state is ConfigEntryState.LOADED
    assert is_connected(hass, entry)
    await check_connections(strict, 1)


@pytest.mark.parametrize("removed", [True, False])
async def test_an_entry_with_an_earlier_identity_is_replaced(hass: HomeAssistant, accessory: FakeAccessory, adopt, removed: bool) -> None:
    """Lifeboat was removed here and added again. The primary removes the earlier key from the accessory, unless it has lost its record."""
    accessory.pair()
    entry = await set_up_entry(hass, accessory.pair(admin=False), source="lifeboat")
    if removed:
        await lose_key(hass, accessory, entry)
    controller = await authorize(hass, accessory)
    assert await adopt(accessory) is entry
    assert (entry.data["iOSPairingId"], entry.data["iOSDeviceLTPK"], entry.data["iOSDeviceLTSK"]) == (controller.controller_id, controller.public_key, controller.private_key)
    assert entry.state is ConfigEntryState.LOADED
    assert is_connected(hass, entry)


async def test_an_entry_of_the_users_is_refused_and_left_alone(hass: HomeAssistant, primary, accessory: FakeAccessory) -> None:
    """If this standby was made from a backup of the primary, to delete the entry would unpair the accessory from the primary."""
    entry = await set_up_entry(hass, accessory.pair())
    await authorize(hass, accessory)
    data, before, controllers = dict(entry.data), pairing(hass, entry), accessory.controllers()
    assert await refused(hass, primary, accessory) == REASON_OWN_ENTRY
    assert hass.config_entries.async_entries("homekit_controller") == [entry]
    assert (entry.state, entry.source, entry.data) == (ConfigEntryState.LOADED, "user", data)
    assert pairing(hass, entry) is before
    assert accessory.controllers() == controllers


async def test_an_ignored_accessory_is_refused(hass: HomeAssistant, primary, accessory: FakeAccessory) -> None:
    ignored = MockConfigEntry(domain="homekit_controller", source=SOURCE_IGNORE, unique_id=accessory.driver.state.mac.lower())
    ignored.add_to_hass(hass)
    assert await refused(hass, primary, accessory) == REASON_IGNORED
    assert hass.config_entries.async_entries("homekit_controller") == [ignored]


async def test_an_entry_disabled_by_the_user_stays_disabled(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await accessory.stop()
    await accessory.restart(port=0)
    assert await adopt(accessory) is entry
    assert (entry.state, entry.disabled_by) == (ConfigEntryState.NOT_LOADED, ConfigEntryDisabler.USER)
    # So that it works once it is enabled.
    assert entry.data["AccessoryPort"] == accessory.port


async def test_another_controller_id_is_refused(hass: HomeAssistant, primary, accessory: FakeAccessory) -> None:
    """The primary has added a key to the accessory that this standby does not have, or no longer has."""
    assert await refused(hass, primary, accessory, controller="c-1") == "The standby now has another HomeKit key than the main server knows"
    assert hass.config_entries.async_entries("homekit_controller") == []


async def test_an_accessory_that_is_off_is_still_adopted(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    """The primary can finish its record, and Home Assistant goes on trying."""
    await authorize(hass, accessory)
    await accessory.stop()
    entry = await adopt(accessory)
    assert (entry.state, entry.source) == (ConfigEntryState.SETUP_RETRY, "lifeboat")
    before = entry.modified_at
    assert await adopt(accessory) is entry
    assert (entry.state, entry.modified_at) == (ConfigEntryState.SETUP_RETRY, before)
    # It is back at another address, which the primary knows first.
    await accessory.restart(port=0)
    assert await adopt(accessory) is entry
    assert is_connected(hass, entry)


async def test_an_unexpected_error_does_not_show_the_key(hass: HomeAssistant, primary, accessory: FakeAccessory, caplog: pytest.LogCaptureFixture) -> None:
    async def fail(entry: ConfigEntry) -> None:
        raise ValueError(f"{entry.data['iOSDeviceLTSK']} is wrong")

    with patch.object(hass.config_entries, "async_add", fail):
        assert await refused(hass, primary, accessory) == f"{FAILED}: see the log there"
    assert f"{FAILED}: ValueError" in caplog.text


async def test_a_setup_that_takes_too_long_is_a_reason(hass: HomeAssistant, primary, accessory: FakeAccessory, adopt) -> None:
    await authorize(hass, accessory)
    # To load the integration is not what takes too long here.
    assert await async_setup_component(hass, "homekit_controller", {})
    # Home Assistant waits for it longer than that.
    await accessory.stop()
    with patch("custom_components.lifeboat.homekit_entry.SETUP_TIMEOUT", 0.5):
        assert await refused(hass, primary, accessory) == f"{FAILED}: it took too long"
    await accessory.restart()
    entry = await adopt(accessory)
    assert is_connected(hass, entry)


async def test_a_greeting_does_not_wait_for_an_accessory(hass: HomeAssistant, primary, accessory: FakeAccessory) -> None:
    """The primary would give up on the connection."""
    controller = await authorize(hass, accessory)
    await accessory.stop()
    adopting = hass.async_create_background_task(async_set_up_accessory(hass, shared(accessory), controller.controller_id), "adopting")
    assert (await primary(HELLO))["result"]["homekit_controller"] == controller.controller_id
    assert not adopting.done()
    await adopting


# Letting go of accessories.


@pytest.mark.parametrize("spelled", [str.upper, str.lower], ids=["upper case", "lower case"])
@pytest.mark.parametrize("state", ["running", "disabled", "rejected later", "rejected at start", "trying again"])
async def test_releasing_leaves_nothing_behind(hass: HomeAssistant, primary, strict: FakeAccessory, adopt, caplog: pytest.LogCaptureFixture, state: str, spelled: Callable[[str], str]) -> None:
    """The primary removes the key from the accessory afterward, or has already done it if the standby was away. The library does not treat all IDs the same."""
    strict.driver.state.mac = spelled(strict.driver.state.mac)
    strict.pair()
    controller = await authorize(hass, strict)
    entry = await adopt(strict)
    if state == "disabled":
        await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
        assert entry.state is ConfigEntryState.NOT_LOADED
    elif state == "rejected later":
        await lose_key(hass, strict, entry)
    elif state == "rejected at start":
        await hass.config_entries.async_unload(entry.entry_id)
        strict.drop(controller.controller_id)
        await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_ERROR
    elif state == "trying again":
        await hass.config_entries.async_unload(entry.entry_id)
        strict.drop(controller.controller_id)
        await strict.stop()
        await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        await strict.restart()
        # So does the library when the accessory announces itself. Home Assistant only tries again later, and with a new connection.
        hass.data[CONTROLLER].pairings[entry.unique_id].connection.reconnect_soon()
        await until(lambda: strict.connections or strict.attempts > 2)
    controllers = strict.controllers()
    with patch.object(HAPServerHandler, "handle_pairings") as asked:
        assert (await primary("lifeboat/release_entry", entry_id=entry.entry_id))["result"] == {}
        assert hass.config_entries.async_entries("homekit_controller") == []
        assert (hass.states.get(THERMOSTAT), er.async_get(hass).async_get(THERMOSTAT)) == (None, None)
        assert hass.data[ENTITY_MAP].storage_data == {}
        # Home Assistant has stopped asking the accessory, and the library does not connect again.
        assert "Error unloading entry" not in caplog.text
        await check_connections(strict, 0)
        # To remove the key is up to the primary.
        assert not asked.called
    assert strict.controllers() == controllers
    if controller.controller_id in controllers:
        strict.drop(controller.controller_id)
        await check_connections(strict, 0)


async def test_releasing_does_not_connect_to_the_accessory(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    """Not even if Home Assistant has to load the integration for it, because it has not needed it before."""
    entry = MockConfigEntry(domain="homekit_controller", source="lifeboat", unique_id=accessory.driver.state.mac.lower(), data=accessory.pair(admin=False), disabled_by=ConfigEntryDisabler.USER)
    entry.add_to_hass(hass)
    await async_release_accessory(hass, entry.entry_id)
    assert hass.config_entries.async_entries("homekit_controller") == []
    assert accessory.attempts == 0


async def test_releasing_does_not_wait_for_an_accessory_that_is_off(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    await accessory.stop()
    async with asyncio.timeout(1):
        await async_release_accessory(hass, entry.entry_id)
    assert hass.config_entries.async_entries("homekit_controller") == []


async def test_releasing_ends_a_setup(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    """Home Assistant tries again by itself, and after a restart. The library must not go on with it afterward."""
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    await hass.config_entries.async_unload(entry.entry_id)
    await accessory.stop()
    setting_up = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
    await asyncio.sleep(0.1)
    assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    async with asyncio.timeout(1):
        await async_release_accessory(hass, entry.entry_id)
    assert await setting_up is False
    assert hass.config_entries.async_entries("homekit_controller") == []
    await accessory.restart()
    # Longer than its first pauses.
    await asyncio.sleep(1)
    await check_connections(accessory, 0)


@pytest.mark.parametrize("restarted", [False, True])
async def test_adopting_repairs_what_a_failed_deletion_has_left(hass: HomeAssistant, accessory: FakeAccessory, adopt, restarted: bool) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    data = dict(entry.data)
    with patch.object(hass.config_entries, "async_remove", side_effect=ValueError), pytest.raises(HomeKitFailed):
        await async_release_accessory(hass, entry.entry_id)
    if restarted:
        await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_ERROR
    assert await adopt(accessory) is entry
    assert (entry.state, entry.data) == (ConfigEntryState.LOADED, data)
    assert is_connected(hass, entry)
    await check_connections(accessory, 1)


async def test_a_deletion_that_fails_after_the_time_limit_is_logged_once(hass: HomeAssistant, accessory: FakeAccessory, adopt, caplog: pytest.LogCaptureFixture) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)

    async def fail(entry_id: str) -> None:
        await asyncio.sleep(0.2)
        raise ValueError

    with patch.object(hass.config_entries, "async_remove", fail), patch("custom_components.lifeboat.homekit_entry.SETUP_TIMEOUT", 0.1), pytest.raises(HomeKitFailed, match="it took too long"):
        await async_release_accessory(hass, entry.entry_id)
    await settle(hass)
    # Python complains about an error that nobody has looked at when it cleans up.
    gc.collect()
    assert "never retrieved" not in caplog.text
    assert caplog.text.count("The standby could not delete the accessory: ValueError") == 1


async def test_releasing_twice_is_no_error(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    """The primary asks again if the first reply was lost, and that may still be under way."""
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    await asyncio.gather(*(async_release_accessory(hass, entry.entry_id) for _ in range(2)))
    assert hass.config_entries.async_entries("homekit_controller") == []


async def test_releasing_something_else_does_not_wait_for_an_accessory(hass: HomeAssistant, primary, accessory: FakeAccessory) -> None:
    """The primary would give up on it."""
    controller = await authorize(hass, accessory)
    await accessory.stop()
    other = MockConfigEntry(domain="wled")
    other.add_to_hass(hass)
    adopting = hass.async_create_background_task(async_set_up_accessory(hass, shared(accessory), controller.controller_id), "adopting")
    for entry_id in (other.entry_id, "gone"):
        assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert not adopting.done()
    await adopting


async def test_releasing_deletes_only_ours(hass: HomeAssistant, primary, accessories, adopt) -> None:
    ours, theirs = await accessories(), await accessories(bridge=True)
    users = await set_up_entry(hass, theirs.pair(), title="Bridge")
    ours.pair()
    await authorize(hass, ours)
    entry = await adopt(ours)
    controllers = theirs.controllers()
    for entry_id in (users.entry_id, entry.entry_id, entry.entry_id):
        assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert hass.config_entries.async_entries("homekit_controller") == [users]
    assert er.async_get(hass).async_get(THERMOSTAT) is None
    assert is_connected(hass, users)
    assert theirs.controllers() == controllers


async def test_an_ignored_accessory_stays_ignored(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    ignored = MockConfigEntry(domain="homekit_controller", source=SOURCE_IGNORE, unique_id=accessory.driver.state.mac.lower())
    ignored.add_to_hass(hass)
    await async_release_accessory(hass, ignored.entry_id)
    await async_release_other_accessories(hass, (), ())
    assert hass.config_entries.async_entries("homekit_controller") == [ignored]


async def test_describing_deletes_what_is_neither_held_nor_wanted(hass: HomeAssistant, primary, accessories, adopt) -> None:
    theirs, held, wanted = await accessories(bridge=True), await accessories(), await accessories()
    users = (await set_up_entry(hass, theirs.pair(), title="Bridge")).entry_id
    for accessory in (held, wanted):
        accessory.pair()
        await authorize(hass, accessory)
    first, second = (await adopt(held)).entry_id, (await adopt(wanted)).entry_id

    async def left(**fields: Any) -> set[str]:
        """The entries that a description leaves."""
        assert (await primary("lifeboat/describe", **{"devices": [], **fields}))["success"]
        await settle(hass)
        return {entry.entry_id for entry in hass.config_entries.async_entries("homekit_controller")}

    record = {"kind": "homekit_controller", "standby_ref": [first]}
    unique_id = wanted.driver.state.mac.lower()
    assert await left(devices=[record | {"entities": []}], wanted=[unique_id]) == {users, first, second}
    # What cannot be read could be about any of them.
    assert await left(held=["unreadable"]) == {users, first, second}
    assert await left(held=[record]) == {users, first}
    assert await left() == {users}
    assert list(theirs.controllers().values()) == ["admin"]


async def test_an_accessory_shared_after_a_description_stays(hass: HomeAssistant, primary, accessories, adopt) -> None:
    """The standby answers before it cleans up, and the primary goes on. What it shares after that is not in the description."""
    old, new = await accessories(), await accessories()
    for accessory in (old, new):
        accessory.pair()
        await authorize(hass, accessory)
    await adopt(old)
    # As while a WLED device is being set up.
    async with entries_lock(hass):
        assert (await primary("lifeboat/describe", devices=[]))["success"]
        entry = await adopt(new)
    await settle(hass)
    assert hass.config_entries.async_entries("homekit_controller") == [entry]


async def test_an_accessory_asked_for_before_a_description_is_judged_by_it(hass: HomeAssistant, primary, accessory: FakeAccessory) -> None:
    """The primary has given up on it, and has the label taken off meanwhile. The standby creates the entry only now, because it was busy with another accessory."""
    controller = await authorize(hass, accessory)
    async with _lock(hass, _ENTRY_LOCK):
        adopting = hass.async_create_background_task(async_set_up_accessory(hass, shared(accessory), controller.controller_id), "adopting")
        assert (await primary("lifeboat/describe", devices=[]))["success"]
        assert hass.config_entries.async_entries("homekit_controller") == []
    entry = await adopting
    await settle(hass)
    assert entry.unique_id == accessory.driver.state.mac.lower()
    assert hass.config_entries.async_entries("homekit_controller") == []


async def test_a_deletion_that_fails_does_not_keep_the_others(hass: HomeAssistant, accessories, adopt, caplog: pytest.LogCaptureFixture) -> None:
    for _ in range(3):
        accessory = await accessories()
        await authorize(hass, accessory)
        await adopt(accessory, title=f"Room {accessory.port}")
    first, second, third = hass.config_entries.async_entries("homekit_controller")
    remove = hass.config_entries.async_remove

    async def fail(entry_id: str) -> Any:
        if entry_id == second.entry_id:
            raise ValueError(f"{second.data['iOSDeviceLTSK']} is wrong")
        return await remove(entry_id)

    with patch.object(hass.config_entries, "async_remove", fail):
        await async_release_other_accessories(hass, (), ())
    assert hass.config_entries.async_entries("homekit_controller") == [second]
    assert f"{second.title}: The standby could not delete the accessory: see the log there" in caplog.text
    await async_release_other_accessories(hass, (), ())
    assert hass.config_entries.async_entries("homekit_controller") == []


async def test_what_is_being_set_up_is_let_go_of_afterwards(hass: HomeAssistant, accessory: FakeAccessory) -> None:
    """The primary has given up on it, and has the label taken off meanwhile."""
    controller = await authorize(hass, accessory)
    await accessory.stop()
    adopting = hass.async_create_background_task(async_set_up_accessory(hass, shared(accessory), controller.controller_id), "adopting")
    await async_release_other_accessories(hass, (), ())
    assert adopting.done()
    assert hass.config_entries.async_entries("homekit_controller") == []


@pytest.mark.parametrize("limit", [30, 0.5])
async def test_an_accessory_that_is_shared_again_waits_for_its_deletion(hass: HomeAssistant, accessory: FakeAccessory, adopt, limit: float) -> None:
    """The integration would otherwise clean up after the old entry while it sets up the new one, and it tells them apart by the accessory. That also goes for a deletion that takes too long: Home Assistant has to finish it, or it would keep the entities of an entry that is gone."""
    controller = await authorize(hass, accessory)
    old = await adopt(accessory)
    changes: list[tuple[ConfigEntryChange, str]] = []

    @callback
    def note(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if change is not ConfigEntryChange.UPDATED:
            changes.append((change, entry.entry_id))

    async def clean_up_slowly(*args: Any) -> None:
        await asyncio.sleep(1)

    stop = async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, note)
    await accessory.stop()
    with patch("homeassistant.components.homekit_controller.async_remove_entry", clean_up_slowly):
        with patch("custom_components.lifeboat.homekit_entry.SETUP_TIMEOUT", limit):
            releasing = asyncio.create_task(async_release_accessory(hass, old.entry_id))
            await asyncio.sleep(0)
        new, _ = await asyncio.gather(async_set_up_accessory(hass, shared(accessory), controller.controller_id), asyncio.wait([releasing]))
    stop()
    assert str(releasing.exception()) == ("None" if limit == 30 else "The standby could not delete the accessory: it took too long")
    assert changes == [(ConfigEntryChange.REMOVED, old.entry_id), (ConfigEntryChange.ADDED, new.entry_id)]
    assert hass.config_entries.async_entries("homekit_controller") == [new]
    assert er.async_get(hass).async_get(THERMOSTAT) is None


# Whether it would work in an outage.


@pytest.fixture
def ask(hass: HomeAssistant, primary):
    """Has the standby test a thermostat that is on its page: an async function that returns the result."""

    async def ask(entry: ConfigEntry) -> dict[str, Any]:
        entity = {"key": er.async_get(hass).async_get(THERMOSTAT).unique_id, "entity_id": THERMOSTAT}
        described = {"kind": "homekit_controller", "standby_ref": [entry.entry_id], "entities": [entity | {"platform": "homekit_controller", "show": True}]}
        assert (await primary("lifeboat/describe", devices=[described]))["result"] == {"missing": [], "unchecked": []}
        return (await primary("lifeboat/test", kind="homekit_controller", standby_ref=[entry.entry_id], entities=[entity]))["result"]

    return ask


NO_ANSWER = {"ok": False, "evidence": "live", "reason": REASON_NO_ANSWER}


async def test_the_test_asks_the_accessory(hass: HomeAssistant, primary, accessory: FakeAccessory, adopt, ask) -> None:
    accessory.pair()
    controller = await authorize(hass, accessory)
    entry = await adopt(accessory)
    assert await ask(entry) == {"ok": True, "evidence": "live", "confirmed": [THERMOSTAT]}
    accessory.drop(controller.controller_id)
    # Home Assistant goes on showing what it last knew.
    assert await ask(entry) == NO_ANSWER
    assert hass.states.get(THERMOSTAT).state == "off"
    await primary("lifeboat/release_entry", entry_id=entry.entry_id)


async def test_an_accessory_that_is_off_does_not_answer(hass: HomeAssistant, accessory: FakeAccessory, adopt, ask) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    await accessory.stop()
    assert await ask(entry) == NO_ANSWER
    # It does not take longer than it may.
    with patch("custom_components.lifeboat.homekit_entry.TEST_TIMEOUT", 0.1):
        async with asyncio.timeout(1):
            assert not await async_answers(hass, entry)


async def test_an_entry_that_does_not_run_is_not_asked(hass: HomeAssistant, accessory: FakeAccessory, adopt, ask) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    await hass.config_entries.async_unload(entry.entry_id)
    assert not await async_answers(hass, entry)
    assert (await ask(entry))["reason"] == "The device is set up on the standby but not running there: see Settings > Devices & services there"


@pytest.mark.parametrize("body", [b"nonsense", b'{"characteristics":[{"aid":1,"iid":3,"status":-70402}]}', b"{}"], ids=["not JSON", "an error", "nothing"])
async def test_an_answer_without_a_value_is_no_evidence(hass: HomeAssistant, accessory: FakeAccessory, adopt, ask, body: bytes) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    with patch("pyhap.hap_handler.to_hap_json", return_value=body):
        assert await ask(entry) == NO_ANSWER
    assert (await ask(entry))["ok"]


async def test_an_unexpected_answer_is_no_evidence(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    with patch.object(IpPairing, "get_characteristics", AsyncMock(return_value=None)):
        assert await async_answers(hass, entry) is False


async def test_a_reload_ends_the_test(hass: HomeAssistant, accessory: FakeAccessory, adopt) -> None:
    """The library then cancels its own task, for which the test is waiting. The primary has to get an answer."""
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    await accessory.stop()
    await until(lambda: not is_connected(hass, entry))
    asking = asyncio.create_task(async_answers(hass, entry))
    await asyncio.sleep(0.1)
    assert not asking.done()
    await hass.config_entries.async_unload(entry.entry_id)
    assert await asking is False


@pytest.fixture(params=["moved", "changed"])
def later_versions(request: pytest.FixtureRequest):
    """A later version of Home Assistant or of the library: a context in which what Lifeboat uses of them is no longer there, or fails."""

    @contextmanager
    def later_versions():
        with pytest.MonkeyPatch.context() as patched:
            if request.param == "moved":
                patched.setattr("custom_components.lifeboat.homekit_entry._DEVICES", "elsewhere")
                patched.setattr("custom_components.lifeboat.homekit_entry._LIBRARY", "elsewhere")
                patched.setattr("custom_components.lifeboat.homekit_entry._STRUCTURES", "elsewhere")
            else:
                patched.setattr(IpPairing, "is_connected", property(Mock(side_effect=RuntimeError)))
                patched.setattr(HomeKitConnection, "reconnect_soon", Mock(side_effect=RuntimeError))
                patched.setattr(HKDevice, "get_all_pollable_characteristics", Mock(side_effect=RuntimeError))
            yield

    return later_versions


async def test_later_versions_do_not_keep_an_entry(hass: HomeAssistant, primary, accessory: FakeAccessory, adopt, ask, later_versions) -> None:
    """Whatever else no longer works then, the user must be able to get rid of it."""
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    with later_versions():
        assert await ask(entry) == NO_ANSWER
        assert (await primary("lifeboat/release_entry", entry_id=entry.entry_id))["result"] == {}
    assert hass.config_entries.async_entries("homekit_controller") == []


async def test_later_versions_do_not_end_a_working_connection(hass: HomeAssistant, accessory: FakeAccessory, adopt, later_versions) -> None:
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    data, before = dict(entry.data), pairing(hass, entry)
    with later_versions():
        assert await adopt(accessory, hosts=["192.0.2.1"], port=1) is entry
    assert (entry.state, entry.data) == (ConfigEntryState.LOADED, data)
    assert pairing(hass, entry) is before


async def test_the_test_changes_nothing(hass: HomeAssistant, accessory: FakeAccessory, adopt, ask) -> None:
    accessory.pair()
    await authorize(hass, accessory)
    entry = await adopt(accessory)
    written: list[Any] = []
    # HAP-python 6 answers a controller through the first of these, and version 5 through the second.
    name = next(name for name in ("_set_characteristics_for_controller", "set_characteristics") if hasattr(accessory.driver, name))
    set_characteristics = getattr(accessory.driver, name)

    def note(query: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        # To subscribe to changes looks the same, but has no value.
        written.extend(item for item in query["characteristics"] if "value" in item)
        return set_characteristics(query, *args, **kwargs)

    with patch.object(accessory.driver, name, note):
        before = dict(entry.data), pairing(hass, entry), accessory.controllers(), hass.states.async_all()
        assert (await ask(entry))["ok"]
        assert (dict(entry.data), pairing(hass, entry), accessory.controllers(), hass.states.async_all()) == before
        assert written == []
        # It would have shown.
        await hass.services.async_call("climate", "set_temperature", {"entity_id": THERMOSTAT, "temperature": 21}, blocking=True)
        assert written
