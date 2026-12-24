"""Tests for setting up WLED and ESPHome devices on the standby. The flows are Home Assistant's own; only the devices are fake."""

import asyncio
import logging
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.esphome.encryption_key_storage import async_get_encryption_key_storage
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_USER, ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.const import REASON_UPDATE
from custom_components.lifeboat.entries import async_shared_entry

from .fake_devices import NEW_PSK, NOISE_PSK, ESPHomeNetwork, WLEDNetwork, set_up_by_user

STORE = "lifeboat.standby"
SHELF = {"type": "lifeboat/adopt_entry", "kind": "wled", "host": "shelf.test", "unique_id": "aabbccddeeff"}
DESK = {"type": "lifeboat/adopt_entry", "kind": "esphome", "host": "desk.test", "port": 6053, "unique_id": "11:22:33:44:55:aa"}
SECURE_DESK = {**DESK, "token": NOISE_PSK}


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


def created(hass_storage: dict[str, Any]) -> list[str]:
    """The entries the standby remembers as Lifeboat's."""
    return hass_storage[STORE]["data"]["created"]


@pytest.mark.parametrize(
    ("command", "psk", "entity_id", "data"),
    [
        (SHELF, None, "light.shelf", {"host": "shelf.test"}),
        (DESK, None, "switch.desk_relay", {"host": "desk.test", "port": 6053, "password": "", "noise_psk": "", "device_name": "desk"}),
        (SECURE_DESK, NOISE_PSK, "switch.desk_relay", {"host": "desk.test", "port": 6053, "password": "", "noise_psk": NOISE_PSK, "device_name": "desk"}),
    ],
    ids=["WLED", "ESPHome", "ESPHome with a key"],
)
async def test_a_device_is_set_up_once(
    hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork, hass_storage: dict[str, Any], command: dict[str, Any], psk: str | None, entity_id: str, data: dict[str, Any]
) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    esphome.add(psk=psk)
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
    esphome.add(psk=NOISE_PSK)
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


@pytest.mark.parametrize("command", [SHELF, SECURE_DESK], ids=["WLED", "ESPHome"])
async def test_release_deletes_what_lifeboat_created(hass: HomeAssistant, primary, wled: WLEDNetwork, esphome: ESPHomeNetwork, hass_storage: dict[str, Any], command: dict[str, Any]) -> None:
    wled.devices["shelf.test"] = "aabbccddeeff"
    esphome.add(psk=NOISE_PSK)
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


async def test_the_key_on_the_device_is_never_cleared(hass: HomeAssistant, primary, esphome: ESPHomeNetwork) -> None:
    """Home Assistant clears the key of a device when it removes the entry of one whose key it thinks it has made itself. A standby restored from the primary's backup thinks so."""
    esphome.add(psk=NOISE_PSK)
    storage = await async_get_encryption_key_storage(hass)
    await storage.async_store_key("11:22:33:44:55:aa", NOISE_PSK)
    entry_id = (await primary(SECURE_DESK))["result"]["entry_id"]
    # So that the user can delete the entry too.
    assert await storage.async_get_key("11:22:33:44:55:aa") is None
    await storage.async_store_key("11:22:33:44:55:aa", NOISE_PSK)
    await primary("lifeboat/release_entry", entry_id=entry_id)
    assert hass.config_entries.async_entries("esphome") == []
    assert esphome.keys_set == []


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
        ({"psk": NOISE_PSK}, DESK, 'The standby could not set up the device: its setup asks for something else (step "encryption_key")'),
        ({"psk": NOISE_PSK}, {**DESK, "token": NEW_PSK}, 'The standby could not set up the device (step "encryption_key": invalid_psk)'),
        ({"host": "elsewhere.test"}, DESK, 'The standby could not set up the device (step "user": resolve_error)'),
    ],
    ids=["password", "no key", "wrong key", "out of reach"],
)
async def test_another_step_is_a_reason(hass: HomeAssistant, primary, esphome: ESPHomeNetwork, device: dict[str, Any], command: dict[str, Any], reason: str) -> None:
    esphome.add(**device)
    assert await refused(primary, command) == reason
    assert hass.config_entries.async_entries("esphome") == []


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

    esphome.add(psk=NOISE_PSK)
    esphome.connecting = fail
    assert await refused(primary, SECURE_DESK) == "The standby could not set up the device: see the log there"
    assert "ValueError" in caplog.text


async def test_a_device_that_hangs_is_a_reason(primary, wled: WLEDNetwork) -> None:
    wled.connecting = asyncio.Event().wait
    with patch("custom_components.lifeboat.entries.SETUP_TIMEOUT", 0.05):
        assert await refused(primary, SHELF) == "The standby could not set up the device: it took too long"


async def test_an_entry_whose_setup_took_too_long_is_still_lifeboats(hass: HomeAssistant, primary, wled: WLEDNetwork, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    calls = 0

    async def hang_during_setup() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            await asyncio.Event().wait()

    wled.devices["shelf.test"] = "aabbccddeeff"
    wled.connecting = hang_during_setup
    with patch("custom_components.lifeboat.entries.SETUP_TIMEOUT", 0.05):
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


async def test_an_unknown_kind_needs_an_update(primary) -> None:
    assert await refused(primary, {**SHELF, "kind": "shelly"}) == REASON_UPDATE


async def test_an_invalid_command_does_not_repeat_the_key(primary) -> None:
    reply = await primary({**SECURE_DESK, "port": "none"})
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
