"""Tests for setting up WLED and ESPHome devices on the standby. The flows are Home Assistant's own; only the devices are fake."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import Mock, patch

import pytest
from homeassistant.components.esphome.encryption_key_storage import async_get_encryption_key_storage
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_USER, ConfigEntry, ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.const import REASON_UPDATE
from custom_components.lifeboat.entries import _lock as entries_lock
from custom_components.lifeboat.entries import async_shared_entry
from custom_components.lifeboat.homekit_entry import _ENTRY_LOCK
from custom_components.lifeboat.homekit_entry import _lock as homekit_lock

from .conftest import HELLO
from .fake_devices import NEW_PSK, NOISE_PSK, ESPHomeNetwork, FakeESPHome, WLEDNetwork, set_up_by_user

STORE = "lifeboat.standby"
SHELF = {"type": "lifeboat/adopt_entry", "kind": "wled", "host": "shelf.test", "unique_id": "aabbccddeeff"}
DESK = {"type": "lifeboat/adopt_entry", "kind": "esphome", "host": "desk.test", "port": 6053, "unique_id": "11:22:33:44:55:aa", "token": NOISE_PSK}
DESK_MAC = "11:22:33:44:55:aa"
OTHER_MAC = "11:22:33:44:55:BB"


@pytest.fixture(autouse=True)
def no_key_in_the_log(caplog: pytest.LogCaptureFixture):
    """Whatever happens, no log has the key of a device, at any level."""
    caplog.set_level(logging.DEBUG)
    yield
    for when in ("setup", "call"):
        assert not [record for record in caplog.get_records(when) if any(psk in caplog.handler.format(record) for psk in (NOISE_PSK, NEW_PSK))]


@pytest.fixture(autouse=True)
def no_flow_left_open(hass: HomeAssistant):
    """Whatever happens, the user of the standby is not left with a flow to finish."""
    yield
    assert hass.config_entries.flow.async_progress(include_uninitialized=True) == []


@pytest.fixture
def hang() -> Iterator[Callable[..., Awaitable[None]]]:
    """Never ends. The time for a setup is up as soon as this begins: a short limit would end it earlier than that on a busy machine."""
    limits: list[asyncio.Timeout] = []

    def timeout(delay: float) -> asyncio.Timeout:
        limits.append(asyncio.timeout(delay))
        return limits[-1]

    async def hang(*_: Any) -> None:
        limits[-1].reschedule(0)
        await asyncio.Event().wait()

    with patch("custom_components.lifeboat.entries.asyncio", Mock(wraps=asyncio, timeout=timeout)):
        yield hang


def created(hass_storage: dict[str, Any]) -> list[str]:
    """The entries the standby remembers as Lifeboat's."""
    return hass_storage[STORE]["data"]["created"]


async def stored_key(hass: HomeAssistant, mac: str = DESK_MAC) -> str | None:
    """The key of a device that Home Assistant believes to have set itself."""
    return await (await async_get_encryption_key_storage(hass)).async_get_key(mac)


async def store_key(hass: HomeAssistant, key: str, mac: str = DESK_MAC) -> None:
    await (await async_get_encryption_key_storage(hass)).async_store_key(mac, key)


async def settle(hass: HomeAssistant) -> None:
    """Wait for what the standby does after it has answered."""
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize(
    ("command", "entity_id", "data"),
    [
        (SHELF, "light.shelf", {"host": "shelf.test"}),
        (DESK, "switch.desk_relay", {"host": "desk.test", "port": 6053, "password": "", "noise_psk": NOISE_PSK, "device_name": "desk"}),
    ],
    ids=["WLED", "ESPHome"],
)
async def test_a_device_is_set_up_once(
    hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork, hass_storage: dict[str, Any], command: dict[str, Any], entity_id: str, data: dict[str, Any]
) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    esphome.add()
    reply = await primary(command)
    [entry] = hass.config_entries.async_entries(command["kind"])
    assert reply["result"] == {"entry_id": entry.entry_id, "unique_id": command["unique_id"]}
    assert (entry.state, entry.source, dict(entry.data)) == (ConfigEntryState.LOADED, SOURCE_USER, data)
    assert hass.states.get(entity_id) is not None
    assert created(hass_storage) == [entry.entry_id]

    # Asked again, it does not even bother the device.
    wled.devices.clear()
    esphome.devices.clear()
    assert (await primary(command))["result"] == reply["result"]
    assert hass.config_entries.async_entries(command["kind"]) == [entry]
    assert created(hass_storage) == [entry.entry_id]


async def test_the_standby_connects_as_the_primary_does(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork) -> None:
    """One instance plays both roles here, one after the other."""
    wled.devices["shelf.test"] = "aabbccddeeff"
    esphome.add()
    for theirs in (await set_up_by_user(hass, "wled", host="shelf.test"), await set_up_by_user(hass, "esphome", host="desk.test", port=6053)):
        [device] = dr.async_entries_for_config_entry(dr.async_get(hass), theirs.entry_id)
        fields = async_shared_entry(hass, device.id).as_fields()
        await hass.config_entries.async_remove(theirs.entry_id)
        reply = await primary("lifeboat/adopt_entry", **fields)
        ours = hass.config_entries.async_get_entry(reply["result"]["entry_id"])
        assert ours is not theirs
        assert (ours.unique_id, ours.data) == (theirs.unique_id, theirs.data)


async def test_a_device_cannot_call_actions_on_the_standby(hass: HomeAssistant, primary, esphome: ESPHomeNetwork) -> None:
    esphome.add()
    await primary(DESK)
    [entry] = hass.config_entries.async_entries("esphome")
    # Its automations already run on the primary.
    assert entry.options == {"allow_service_calls": False}


async def test_a_device_the_user_already_had_stays_the_users(hass: HomeAssistant, primary, wled: WLEDNetwork, hass_storage: dict[str, Any]) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    entry = await set_up_by_user(hass, "wled", host="shelf.test")
    reply = await primary(SHELF, options={"keep_main_light": True})
    assert reply["result"] == {"entry_id": entry.entry_id, "unique_id": "aabbccddeeff"}
    assert hass.config_entries.async_entries("wled") == [entry]
    assert entry.options == {}
    assert (await primary("lifeboat/release_entry", entry_id=entry.entry_id))["result"] == {}
    assert hass.config_entries.async_entries("wled") == [entry]
    assert STORE not in hass_storage or created(hass_storage) == []


@pytest.mark.parametrize("command", [SHELF, DESK], ids=["WLED", "ESPHome"])
async def test_release_deletes_what_lifeboat_created(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork, hass_storage: dict[str, Any], command: dict[str, Any]) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    esphome.add()
    entry_id = (await primary(command))["result"]["entry_id"]
    assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert hass.config_entries.async_entries(command["kind"]) == []
    assert created(hass_storage) == []
    # It may be asked again after a lost reply.
    assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert esphome.keys_set == []


async def test_what_lifeboat_created_is_known_after_a_restart(hass: HomeAssistant, primary, standby: MockConfigEntry, wled: WLEDNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    entry_id = (await primary(SHELF))["result"]["entry_id"]
    assert await hass.config_entries.async_reload(standby.entry_id)
    assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert hass.config_entries.async_entries("wled") == []


async def test_an_entry_deleted_by_hand_is_forgotten(hass: HomeAssistant, primary, wled: WLEDNetwork, hass_storage: dict[str, Any]) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    first = (await primary(SHELF))["result"]["entry_id"]
    await hass.config_entries.async_remove(first)
    second = (await primary(SHELF))["result"]["entry_id"]
    assert second != first
    assert created(hass_storage) == [second]


# The key of a device.


@pytest.mark.parametrize("by_user", [False, True])
@pytest.mark.parametrize("restored", [NOISE_PSK, NEW_PSK], ids=["its key", "an old key"])
async def test_the_primarys_key_stays_on_the_device(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, by_user: bool, restored: str) -> None:
    """Home Assistant clears the key of a device when it deletes the entry of one whose key it thinks it has set itself. A standby restored from the primary's backup thinks so, and there it even has the entry."""
    esphome.add()
    if by_user:
        await set_up_by_user(hass, "esphome", host="desk.test", port=6053)
    else:
        await primary(DESK)
    await store_key(hass, restored)
    entry_id = (await primary(DESK))["result"]["entry_id"]
    assert await stored_key(hass) is None
    # By hand, which Lifeboat has no part in.
    await hass.config_entries.async_remove(entry_id)
    assert esphome.keys_set == []


@pytest.mark.parametrize("restored", [NOISE_PSK, NEW_PSK], ids=["its key", "an old key"])
async def test_the_primarys_key_stays_after_a_cut_off(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, hang, hass_storage: dict[str, Any], restored: str) -> None:
    """Such a standby can also have the key without the entry. It must not take that for a key of its own, whenever its set-up ends."""
    desk = esphome.add()
    await store_key(hass, restored)

    async def hang_for_esphome(hass: HomeAssistant, domain: str, config: dict[str, Any]) -> bool:
        return await (hang() if domain == "esphome" else async_setup_component(hass, domain, config))

    # The first entry of an integration waits for what that needs.
    with patch("homeassistant.config_entries.async_setup_component", hang_for_esphome):
        assert await refused(primary, DESK) == "The standby could not set up the device: it took too long"
    [entry_id] = created(hass_storage)

    # As after a restart: the standby connects, and the primary has not sent anything yet.
    await hass.config_entries.async_setup(entry_id)
    assert hass.config_entries.async_get_entry(entry_id).runtime_data.available
    assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert hass.config_entries.async_entries("esphome") == []
    assert (esphome.keys_set, desk.psk) == ([], NOISE_PSK)


async def flash_anew(hass: HomeAssistant, esphome: ESPHomeNetwork, entry_id: str, *, takes_key: bool) -> FakeESPHome:
    """A shared device has no key any more, and somebody confirms that on the standby."""
    [desk] = esphome.devices
    desk.psk, desk.takes_key = None, takes_key
    await answer(hass, entry_id, "reauth_encryption_removed_confirm")
    return desk


async def answer(hass: HomeAssistant, entry_id: str, step_id: str, **data: Any) -> None:
    """The entry cannot connect with the key it has, and somebody answers what Home Assistant then asks."""
    await hass.config_entries.async_reload(entry_id)
    await hass.async_block_till_done()
    [question] = hass.config_entries.flow.async_progress()
    assert question["step_id"] == step_id
    await hass.config_entries.flow.async_configure(question["flow_id"], data)
    await hass.async_block_till_done()


async def lock_out(hass: HomeAssistant, primary, esphome: ESPHomeNetwork) -> tuple[FakeESPHome, str]:
    """The standby's Home Assistant sets a key on such a device if it takes one, and the primary cannot connect any more. Returns the device and the standby's entry."""
    esphome.add()
    entry_id = (await primary(DESK))["result"]["entry_id"]
    desk = await flash_anew(hass, esphome, entry_id, takes_key=True)
    assert desk.psk not in (None, NOISE_PSK)
    assert await stored_key(hass) == desk.psk
    return desk, entry_id


OWN_KEY = "The standby has set its own encryption key on the device, which the main server does not know. While the device is on, delete it on the standby under Settings > Devices & services, which clears that key. Then reload it on the main server, and confirm there that encryption was removed. If the device no longer exists, deleting it on the standby is enough"


@pytest.mark.parametrize("on", [False, True])
async def test_a_key_the_standby_has_set_is_left_to_the_user(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, hass_storage: dict[str, Any], on: bool) -> None:
    """Only the standby has that key, and Lifeboat clears none by itself."""
    desk, entry_id = await lock_out(hass, primary, esphome)
    key = desk.psk
    await show(hass, primary, "esphome", entry_id, "switch.desk_relay")
    if not on:
        esphome.devices.clear()
        await hass.config_entries.async_reload(entry_id)
    await primary(HELLO)
    await primary("lifeboat/heartbeat")
    assert await refused(primary, DESK) == OWN_KEY
    assert await refused(primary, {"type": "lifeboat/release_entry", "entry_id": entry_id}) == OWN_KEY
    assert (await primary("lifeboat/describe", devices=[]))["success"]
    await settle(hass)
    test = {"type": "lifeboat/test", "kind": "esphome", "standby_ref": [entry_id]}
    assert (await primary(test))["result"] == {"ok": False, "evidence": "live", "reason": OWN_KEY}
    assert (desk.psk, await stored_key(hass), len(esphome.keys_set)) == (key, key, 1)
    assert created(hass_storage) == [entry_id]


async def test_a_deletion_by_hand_clears_the_key_the_standby_has_set(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, hass_storage: dict[str, Any]) -> None:
    """As the reason says. Home Assistant does that, and the device can then be shared again."""
    desk, entry_id = await lock_out(hass, primary, esphome)
    await hass.config_entries.async_remove(entry_id)
    assert esphome.keys_set[1:] == [("11:22:33:44:55:AA", b"")]
    assert (desk.psk, await stored_key(hass)) == (None, None)
    desk.psk = NEW_PSK
    reply = await primary({**DESK, "token": NEW_PSK})
    assert created(hass_storage) == [reply["result"]["entry_id"]]


@pytest.mark.parametrize("typed", [False, True])
async def test_the_primarys_new_key_takes_the_place_of_the_standbys(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, typed: bool) -> None:
    """The device was erased meanwhile, and the primary has set a key. If somebody types that into the standby's dialog, Home Assistant stores it in the place of its own."""
    desk, entry_id = await lock_out(hass, primary, esphome)
    desk.psk = NEW_PSK
    if typed:
        await answer(hass, entry_id, "reauth_confirm", noise_psk=NEW_PSK)
        assert await stored_key(hass) == NEW_PSK
        await primary(HELLO)
        await primary("lifeboat/heartbeat")
        await settle(hass)
        # It has to be the same whether or not the standby reaches the address that the primary has.
        assert 'step "user": resolve_error' in await refused(primary, {**DESK, "host": "nowhere.test", "token": NEW_PSK})
    assert (await primary({**DESK, "token": NEW_PSK}))["result"]["entry_id"] == entry_id
    assert hass.config_entries.async_get_entry(entry_id).runtime_data.available
    assert await stored_key(hass) is None
    assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert (desk.psk, len(esphome.keys_set)) == (NEW_PSK, 1)


@pytest.mark.parametrize("had_own", [False, True])
async def test_an_entry_without_a_key_is_released(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, had_own: bool) -> None:
    """The device takes no key any more, so whatever Home Assistant has stored means nothing."""
    if had_own:
        desk, entry_id = await lock_out(hass, primary, esphome)
    else:
        desk, entry_id = esphome.add(), (await primary(DESK))["result"]["entry_id"]
    keys_set = list(esphome.keys_set)
    await flash_anew(hass, esphome, entry_id, takes_key=False)
    assert hass.config_entries.async_get_entry(entry_id).runtime_data.available
    assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert hass.config_entries.async_entries("esphome") == []
    assert (desk.psk, esphome.keys_set) == (None, keys_set)


@pytest.mark.parametrize("by_user", [False, True])
@pytest.mark.parametrize("takes_key", [False, True])
async def test_a_device_without_a_key_is_refused(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, by_user: bool, takes_key: bool) -> None:
    """The primary does not share one, and the standby does not rely on that."""
    esphome.add(psk=None)
    entries = [await set_up_by_user(hass, "esphome", host="desk.test", port=6053)] if by_user else []
    esphome.devices[0].takes_key = takes_key
    esphome.sessions.clear()
    for token in ({}, {"token": ""}):
        command = {name: value for name, value in DESK.items() if name != "token"} | token
        assert (await refused(primary, command)).startswith("Give the device an encryption key")
    assert hass.config_entries.async_entries("esphome") == entries
    assert (esphome.keys_set, esphome.sessions) == ([], [])


async def test_a_device_that_lost_its_key_gets_no_other(hass: HomeAssistant, primary, esphome: ESPHomeNetwork) -> None:
    esphome.add(psk=None, takes_key=True)
    assert await refused(primary, DESK) == "The device and the primary do not agree on the encryption key"
    assert hass.config_entries.async_entries("esphome") == []
    assert (esphome.keys_set, esphome.sessions) == ([], [])


# What can go wrong.


async def refused(primary, command: dict[str, Any]) -> str:
    """The reason the standby gives."""
    reply = await primary(command)
    assert not reply["success"]
    assert reply["error"]["code"] == "entry_failed"
    return reply["error"]["message"]


@pytest.mark.parametrize(
    ("device", "command", "reason"),
    [
        ({"info": {"uses_password": True}}, DESK, 'The standby could not set up the device: its setup asks for something else (step "authenticate")'),
        ({}, {**DESK, "token": NEW_PSK}, 'The standby could not set up the device (step "encryption_key": invalid_psk)'),
        ({"host": "elsewhere.test"}, DESK, 'The standby could not set up the device (step "user": resolve_error)'),
    ],
    ids=["password", "wrong key", "out of reach"],
)
async def test_another_step_is_a_reason(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, device: dict[str, Any], command: dict[str, Any], reason: str) -> None:
    esphome.add(**device)
    assert await refused(primary, command) == reason
    assert hass.config_entries.async_entries("esphome") == []


@pytest.mark.parametrize("psk", [NOISE_PSK, None])
async def test_an_entry_that_the_user_adds_meanwhile_is_the_users(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, psk: str | None) -> None:
    """One without the key does not count: the device was flashed anew, and the primary cannot connect to it."""
    esphome.add(psk=psk)

    async def add() -> ConfigEntry:
        flows = hass.config_entries.flow
        result = await flows.async_init("esphome", context={"source": SOURCE_USER}, data={"host": "desk.test", "port": 6053})
        if psk is not None:
            result = await flows.async_configure(result["flow_id"], {"noise_psk": psk})
        return result["result"]

    async def add_first() -> None:
        esphome.connecting = None
        added.append(await hass.async_create_task(add()))

    added: list[ConfigEntry] = []
    esphome.connecting = add_first
    if psk is None:
        assert await refused(primary, DESK) == "The device and the primary do not agree on the encryption key"
    else:
        entry_id = (await primary(DESK))["result"]["entry_id"]
        assert (await primary("lifeboat/release_entry", entry_id=entry_id))["result"] == {}
    assert hass.config_entries.async_entries("esphome") == added


async def test_a_question_of_the_flow_is_a_reason(hass: HomeAssistant, primary, esphome: ESPHomeNetwork) -> None:
    """The flow asks what to do about another device with the same name, and one of the answers would delete that."""
    esphome.add("old.test", mac="11:22:33:44:55:BB")
    entry = await set_up_by_user(hass, "esphome", host="old.test", port=6053)
    esphome.add()
    assert 'step "name_conflict"' in await refused(primary, DESK)
    assert hass.config_entries.async_entries("esphome") == [entry]


async def test_an_unreachable_wled_is_a_reason(primary, wled: WLEDNetwork) -> None:
    assert await refused(primary, SHELF) == 'The standby could not set up the device (step "user": cannot_connect)'


async def test_an_error_in_the_flow_is_a_reason(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, caplog: pytest.LogCaptureFixture) -> None:
    async def fail() -> None:
        raise ValueError(f"{NOISE_PSK} is wrong")

    esphome.add()
    esphome.connecting = fail
    assert await refused(primary, DESK) == "The standby could not set up the device: see the log there"
    assert "ValueError" in caplog.text


async def test_a_device_that_hangs_is_a_reason(primary, wled: WLEDNetwork, hang) -> None:
    wled.connecting = hang
    assert await refused(primary, SHELF) == "The standby could not set up the device: it took too long"


async def test_an_entry_whose_setup_took_too_long_is_still_lifeboats(hass: HomeAssistant, primary, wled: WLEDNetwork, hang, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    calls = 0

    async def hang_during_setup() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            await hang()

    wled.devices["shelf.test"] = "aabbccddeeff"
    wled.connecting = hang_during_setup
    assert await refused(primary, SHELF) == "The standby could not set up the device: it took too long"
    [entry] = hass.config_entries.async_entries("wled")
    assert entry.state is not ConfigEntryState.LOADED
    assert created(hass_storage) == [entry.entry_id]
    # Home Assistant reports the setup that was cut off.
    caplog.clear()

    assert (await primary(SHELF))["result"]["entry_id"] == entry.entry_id
    assert entry.state is ConfigEntryState.LOADED


async def test_an_ignored_device_is_a_reason(hass: HomeAssistant, primary, wled: WLEDNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    MockConfigEntry(domain="wled", source=SOURCE_IGNORE, unique_id="aabbccddeeff").add_to_hass(hass)
    assert await refused(primary, SHELF) == "The device is ignored on the standby: stop ignoring it there under Settings > Devices & services"
    assert [entry.source for entry in hass.config_entries.async_entries("wled")] == [SOURCE_IGNORE]


@pytest.mark.parametrize("known", [False, True])
async def test_another_device_at_the_address_is_a_reason(hass: HomeAssistant, primary, wled: WLEDNetwork, hass_storage: dict[str, Any], known: bool) -> None:
    wled.devices["shelf.test"] = "010203040506"
    entries = [await set_up_by_user(hass, "wled", host="shelf.test")] if known else []
    assert await refused(primary, SHELF) == "The standby found another device at shelf.test"
    assert hass.config_entries.async_entries("wled") == entries
    assert STORE not in hass_storage or created(hass_storage) == []


@pytest.mark.parametrize(
    "other",
    [{"psk": None, "info": {"voice_assistant_feature_flags": 1}}, {"psk": None, "takes_key": True}, {}, {"psk": NEW_PSK}],
    ids=["voice assistant", "no key yet", "same key", "key known here"],
)
async def test_the_standby_never_connects_to_another_device(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, other: dict[str, Any]) -> None:
    """Its integration would subscribe to all it offers and set a key on it, and nobody has judged whether that does harm."""
    esphome.add(mac=OTHER_MAC, name="other", **other)
    await store_key(hass, NEW_PSK, OTHER_MAC)
    assert await refused(primary, DESK) == "The standby found another device at desk.test"
    assert hass.config_entries.async_entries("esphome") == []
    assert (esphome.keys_set, esphome.sessions) == ([], [])
    assert await stored_key(hass, OTHER_MAC) is not None


@pytest.mark.parametrize("name", ["other", "desk"])
async def test_another_device_at_a_new_address_is_a_reason(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork, hass_storage: dict[str, Any], name: str) -> None:
    wled.devices |= {"shelf.test": "aabbccddeeff", "new.test": "010203040506"}
    esphome.add()
    esphome.add("new.test", mac=OTHER_MAC, name=name, info={"voice_assistant_feature_flags": 1})
    ours = [(await primary(command))["result"]["entry_id"] for command in (SHELF, DESK)]
    data = [hass.config_entries.async_get_entry(entry_id).data for entry_id in ours]
    assert await refused(primary, {**SHELF, "host": "new.test"}) == "The standby found another device at new.test"
    reason = await refused(primary, {**DESK, "host": "new.test"})
    # ESPHome asks whether a device with the same name replaces the known one.
    assert reason == "The standby found another device at new.test" if name == "other" else 'step "name_conflict"' in reason
    assert [entry.entry_id for domain in ("wled", "esphome") for entry in hass.config_entries.async_entries(domain)] == ours
    assert [hass.config_entries.async_get_entry(entry_id).data for entry_id in ours] == data
    assert "new.test" not in esphome.sessions
    assert created(hass_storage) == ours


async def test_another_device_does_not_stay_after_a_cut_off(hass: HomeAssistant, primary, wled: WLEDNetwork, hang, hass_storage: dict[str, Any]) -> None:
    wled.devices["shelf.test"] = "010203040506"
    # The first entry of an integration waits for what that needs.
    with patch("homeassistant.config_entries.async_setup_component", hang):
        assert await refused(primary, SHELF) == "The standby could not set up the device: it took too long"
    assert hass.config_entries.async_entries("wled") == []
    assert STORE not in hass_storage or created(hass_storage) == []


@pytest.mark.parametrize("command", [SHELF, DESK], ids=["WLED", "ESPHome"])
async def test_an_entry_that_is_not_announced_is_judged_too(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork, hass_storage: dict[str, Any], command: dict[str, Any]) -> None:
    """A later Home Assistant may tell about new entries in another way. This one then has connected already."""
    with patch("custom_components.lifeboat.entries.async_dispatcher_connect", return_value=lambda: None):
        wled.devices["shelf.test"] = "010203040506"
        esphome.add(mac=OTHER_MAC, name="other")
        assert await refused(primary, command) == f"The standby found another device at {command['host']}"
        assert hass.config_entries.async_entries(command["kind"]) == []

        wled.devices["shelf.test"] = "aabbccddeeff"
        esphome.devices.clear()
        esphome.add()
        entry_id = (await primary(command))["result"]["entry_id"]
        assert created(hass_storage) == [entry_id]


async def test_a_key_set_by_an_entry_that_is_not_announced_is_not_lost(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, hass_storage: dict[str, Any]) -> None:
    desk = esphome.add(psk=None, takes_key=True)
    with patch("custom_components.lifeboat.entries.async_dispatcher_connect", return_value=lambda: None):
        assert await refused(primary, DESK) == OWN_KEY
    [entry] = hass.config_entries.async_entries("esphome")
    assert created(hass_storage) == [entry.entry_id]
    assert await stored_key(hass) == desk.psk is not None


@pytest.mark.parametrize("kind", ["shelly", "homekit_controller"])
async def test_a_kind_without_a_known_flow_needs_an_update(primary, kind: str) -> None:
    assert await refused(primary, {**SHELF, "kind": kind}) == REASON_UPDATE


async def test_an_invalid_command_does_not_repeat_the_key(primary) -> None:
    reply = await primary({**DESK, "port": "none"})
    assert reply["error"]["code"] == "invalid_format"
    assert NOISE_PSK not in reply["error"]["message"]


# What changes on the primary.


@pytest.mark.parametrize("by_user", [False, True])
async def test_a_new_address_and_key_are_taken_over(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, by_user: bool) -> None:
    desk = esphome.add()
    entry_id = (await set_up_by_user(hass, "esphome", host="desk.test", port=6053)).entry_id if by_user else (await primary(DESK))["result"]["entry_id"]
    desk.host, desk.port, desk.psk = "new.test", 6054, NEW_PSK
    reply = await primary({**DESK, "host": "new.test", "port": 6054, "token": NEW_PSK})
    assert reply["result"]["entry_id"] == entry_id
    entry = hass.config_entries.async_get_entry(entry_id)
    assert (entry.data["host"], entry.data["port"], entry.data["noise_psk"]) == ("new.test", 6054, NEW_PSK)
    assert entry.runtime_data.available

    # Only the key.
    desk.psk = NOISE_PSK
    await primary({**DESK, "host": "new.test", "port": 6054, "token": NOISE_PSK})
    assert entry.data["noise_psk"] == NOISE_PSK
    assert entry.runtime_data.available


async def test_a_new_address_of_a_wled_is_taken_over(hass: HomeAssistant, primary, wled: WLEDNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    entry_id = (await primary(SHELF))["result"]["entry_id"]
    wled.devices = {"new.test": "aabbccddeeff"}
    assert (await primary({**SHELF, "host": "new.test"}))["result"]["entry_id"] == entry_id
    entry = hass.config_entries.async_get_entry(entry_id)
    assert (entry.data, entry.state) == ({"host": "new.test"}, ConfigEntryState.LOADED)


@pytest.mark.parametrize("by_user", [False, True])
async def test_an_address_that_works_is_kept(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork, by_user: bool) -> None:
    """The primary may use a name where discovery gave the standby an address, or a name that the standby cannot resolve."""
    wled.devices["192.0.2.7"] = "aabbccddeeff"
    esphome.add("192.0.2.8")
    for command, host, name in ((SHELF, "192.0.2.7", "shelf.local"), (DESK, "192.0.2.8", "desk.local")):
        if by_user:
            await set_up_by_user(hass, command["kind"], **{"host": host, "port": 6053} if command is DESK else {"host": host})
        else:
            await primary({**command, "host": host})
            [entry] = hass.config_entries.async_entries(command["kind"])
            # As after a restart: what the primary sent before is not known any more.
            hass.data.pop("lifeboat_sent", None)
        [entry] = hass.config_entries.async_entries(command["kind"])
        for _ in range(2):
            assert (await primary({**command, "host": name}))["result"]["entry_id"] == entry.entry_id
            assert (entry.data["host"], entry.state) == (host, ConfigEntryState.LOADED)


async def test_an_address_without_a_connection_is_replaced(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    desk = esphome.add()
    await primary(SHELF)
    await primary(DESK)
    [shelf_entry], [desk_entry] = (hass.config_entries.async_entries(domain) for domain in ("wled", "esphome"))
    # Discovery here had it wrong, and the primary keeps sending what it always did.
    for entry in (shelf_entry, desk_entry):
        hass.config_entries.async_update_entry(entry, data={**entry.data, "host": "192.0.2.9"})
        await hass.config_entries.async_reload(entry.entry_id)
    assert (await primary(SHELF))["result"]["entry_id"] == shelf_entry.entry_id
    assert (await primary(DESK))["result"]["entry_id"] == desk_entry.entry_id
    assert (shelf_entry.data["host"], desk_entry.data["host"]) == ("shelf.test", desk.host)
    assert shelf_entry.runtime_data.last_update_success
    assert desk_entry.runtime_data.available


async def test_a_change_that_does_not_work_changes_nothing(hass: HomeAssistant, primary, esphome: ESPHomeNetwork) -> None:
    esphome.add()
    await primary(DESK)
    [entry] = hass.config_entries.async_entries("esphome")
    data = entry.data
    assert await refused(primary, {**DESK, "token": NEW_PSK}) == 'The standby could not set up the device (step "user": invalid_psk)'
    assert await refused(primary, {**DESK, "host": "nowhere.test"}) == 'The standby could not set up the device (step "user": resolve_error)'
    # It has been tried, and the entry still works.
    assert (await primary({**DESK, "host": "nowhere.test"}))["success"]
    assert entry.data == data
    assert entry.runtime_data.available


async def test_a_replaced_board_replaces_the_entry(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, hass_storage: dict[str, Any]) -> None:
    """The primary has moved its entry to new hardware with the same name. The old board can still be there."""
    esphome.add()
    first = (await primary(DESK))["result"]["entry_id"]
    esphome.add("new.test", mac=OTHER_MAC)
    command = {**DESK, "host": "new.test", "unique_id": OTHER_MAC.lower(), "entry_id": first}
    second = (await primary(command))["result"]["entry_id"]
    assert second != first
    assert [entry.unique_id for entry in hass.config_entries.async_entries("esphome")] == [OTHER_MAC.lower()]
    assert created(hass_storage) == [second]


async def test_a_replaced_board_does_not_replace_the_users_entry(hass: HomeAssistant, primary, esphome: ESPHomeNetwork) -> None:
    esphome.add()
    entry = await set_up_by_user(hass, "esphome", host="desk.test", port=6053)
    esphome.add("new.test", mac=OTHER_MAC)
    assert 'step "name_conflict"' in await refused(primary, {**DESK, "host": "new.test", "unique_id": OTHER_MAC.lower(), "entry_id": entry.entry_id})
    assert hass.config_entries.async_entries("esphome") == [entry]


async def test_the_main_light_is_kept_as_on_the_primary(hass: HomeAssistant, primary, wled: WLEDNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    await primary(SHELF, options={"keep_main_light": True, "added_later": 1})
    [entry] = hass.config_entries.async_entries("wled")
    assert entry.options == {"keep_master_light": True}
    entities = er.async_get(hass)
    assert (main := entities.async_get_entity_id("light", "wled", "aabbccddeeff")) is not None
    assert hass.states.get(main).state == "on"

    await primary(SHELF, options={"keep_main_light": False})
    assert entry.options == {"keep_master_light": False}
    assert hass.states.get(main).state == "unavailable"


async def test_an_entry_the_user_disabled_stays_disabled(hass: HomeAssistant, primary, wled: WLEDNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    entry_id = (await primary(SHELF))["result"]["entry_id"]
    await hass.config_entries.async_set_disabled_by(entry_id, ConfigEntryDisabler.USER)
    assert (await primary(SHELF, options={"keep_main_light": True}))["result"]["entry_id"] == entry_id
    assert hass.config_entries.async_get_entry(entry_id).state is ConfigEntryState.NOT_LOADED


# What the primary has no record of: the reply was lost, or the standby was restored from an older backup.


async def test_an_entry_the_primary_does_not_know_is_deleted(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork, hass_storage: dict[str, Any]) -> None:
    wled.devices |= {"shelf.test": "aabbccddeeff", "users.test": "010203040506"}
    esphome.add()
    users = await set_up_by_user(hass, "wled", host="users.test")
    shelf, desk = [(await primary(command))["result"]["entry_id"] for command in (SHELF, DESK)]

    async def left(**fields: Any) -> set[str]:
        """The entries that a description leaves."""
        assert (await primary("lifeboat/describe", **{"devices": [], **fields}))["success"]
        await settle(hass)
        entries = {entry.entry_id for domain in ("wled", "esphome") for entry in hass.config_entries.async_entries(domain)}
        assert entries - {users.entry_id} == set(created(hass_storage))
        return entries

    everything = {users.entry_id, shelf, desk}
    held = {"held": [{"kind": "esphome", "standby_ref": [desk]}]}
    assert await left(devices=[{"kind": "wled", "standby_ref": [shelf], "entities": []}], **held) == everything
    # Still to be shared, and only the reply was lost.
    assert await left(wanted=["aabbccddeeff"], **held) == everything
    # Whatever cannot be read could be about any of them.
    for unreadable in ("shelf", {"kind": "wled"}, *({"kind": "wled", "standby_ref": refs} for refs in (None, shelf, [1]))):
        assert await left(devices=[unreadable]) == everything
        assert await left(held=[unreadable]) == everything
    assert await left(wanted=[None]) == everything
    assert await left(**held) == {users.entry_id, desk}
    assert await left() == {users.entry_id}


@pytest.mark.parametrize("held_up_by", [entries_lock, lambda hass: homekit_lock(hass, _ENTRY_LOCK)], ids=["another device", "a HomeKit accessory"])
@pytest.mark.parametrize("was_there", [True, False])
async def test_a_device_shared_after_a_description_stays(hass: HomeAssistant, primary, wled: WLEDNetwork, held_up_by: Callable[[HomeAssistant], asyncio.Lock], was_there: bool, hass_storage: dict[str, Any]) -> None:
    """The standby answers before it cleans up, and the primary goes on. What it shares after that is not in the description."""
    wled.devices["shelf.test"] = "aabbccddeeff"
    if was_there:
        await primary(SHELF)
    async with held_up_by(hass):
        assert (await primary("lifeboat/describe", devices=[]))["success"]
        adopting = asyncio.ensure_future(primary(SHELF))
        await asyncio.sleep(0.05)
    entry_id = (await adopting)["result"]["entry_id"]
    await settle(hass)
    assert [entry.entry_id for entry in hass.config_entries.async_entries("wled")] == created(hass_storage) == [entry_id]


# Whether it would work in an outage.


async def show(hass: HomeAssistant, primary, kind: str, entry_id: str, entity_id: str) -> None:
    """Have the entity shown on the standby's page."""
    key = er.async_get(hass).async_get(entity_id).unique_id
    reply = await primary("lifeboat/describe", devices=[{"kind": kind, "standby_ref": [entry_id], "entities": [{"key": key, "entity_id": entity_id, "platform": kind, "show": True}]}])
    assert reply["result"] == {"missing": [], "unchecked": []}


async def test_a_loaded_entry_with_available_entities_works(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    esphome.add()
    for command, entity_id in ((SHELF, "light.shelf"), (DESK, "switch.desk_relay")):
        entry_id = (await primary(command))["result"]["entry_id"]
        test = {"type": "lifeboat/test", "kind": command["kind"], "standby_ref": [entry_id]}
        assert (await primary(test))["result"] == {"ok": False, "evidence": "live", "reason": "The standby's page does not show this device"}
        await show(hass, primary, command["kind"], entry_id, entity_id)
        assert (await primary(test))["result"] == {"ok": True, "evidence": "live", "confirmed": []}

        hass.states.async_set(entity_id, "unavailable")
        assert (await primary(test))["result"] == {"ok": False, "evidence": "live", "reason": f"Unavailable on the standby: {entity_id}"}

        await hass.config_entries.async_unload(entry_id)
        assert (await primary(test))["result"] == {"ok": False, "evidence": "live", "reason": "The device is set up on the standby but not running there: see Settings > Devices & services there"}

        await hass.config_entries.async_remove(entry_id)
        reply = (await primary(test))["result"]
        assert not reply["ok"]
        assert reply["reason"].startswith("The standby no longer has this device")


async def test_a_device_out_of_reach_does_not_work(hass: HomeAssistant, primary, esphome: ESPHomeNetwork) -> None:
    """Its entry is loaded all the same."""
    esphome.add()
    entry_id = (await primary(DESK))["result"]["entry_id"]
    esphome.devices.clear()
    await hass.config_entries.async_reload(entry_id)
    test = {"type": "lifeboat/test", "kind": "esphome", "standby_ref": [entry_id]}
    assert not (await primary(test))["result"]["ok"]
    await show(hass, primary, "esphome", entry_id, "switch.desk_relay")
    assert (await primary(test))["result"] == {"ok": False, "evidence": "live", "reason": "Unavailable on the standby: switch.desk_relay"}


async def test_only_what_is_shown_has_to_be_available(hass: HomeAssistant, primary, wled: WLEDNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    entry_id = (await primary(SHELF))["result"]["entry_id"]
    await show(hass, primary, "wled", entry_id, "light.shelf")
    hass.states.async_set("switch.shelf_nightlight", "unavailable")
    test = {"type": "lifeboat/test", "kind": "wled", "standby_ref": [entry_id], "entities": [{"key": "aabbccddeeff_0", "entity_id": "light.shelf"}]}
    assert (await primary(test))["result"] == {"ok": True, "evidence": "live", "confirmed": ["light.shelf"]}


async def test_a_device_without_entities_does_not_work(hass: HomeAssistant, primary, wled: WLEDNetwork) -> None:
    entry = MockConfigEntry(domain="wled", unique_id="aabbccddeeff")
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    reply = await primary({"type": "lifeboat/test", "kind": "wled", "standby_ref": [entry.entry_id]})
    assert reply["result"] == {"ok": False, "evidence": "live", "reason": "The standby has no entity of this device"}
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_a_device_that_is_held_back_stays_on_the_page(hass: HomeAssistant, primary, standby: MockConfigEntry, wled: WLEDNetwork) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    entry_id = (await primary(SHELF))["result"]["entry_id"]
    await show(hass, primary, "wled", entry_id, "light.shelf")
    await primary("lifeboat/describe", devices=[], held=[{"kind": "wled", "standby_ref": [entry_id]}])
    assert standby.runtime_data.shown == ["light.shelf"]
    await primary("lifeboat/describe", devices=[])
    assert standby.runtime_data.shown == []
