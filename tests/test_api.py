"""Tests for the standby's WebSocket commands."""

import asyncio
import inspect
import logging
import sys
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components import frontend
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_CALL_SERVICE, EVENT_STATE_CHANGED
from homeassistant.core import CoreState, Event, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError
from matter_server.client import MatterClient
from matter_server.client.exceptions import NotConnected
from matter_server.common.errors import NodeCommissionFailed, NodeNotExists, NodeNotResolving
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.lifeboat.homekit_entry import async_controller

from .conftest import HELLO
from .fake_matter import CODE, FakeDevice, FakeMatterClient, FakeMatterHelpers, FakeNode
from .fake_standby import HA_VERSION, LIFEBOAT_VERSION, until
from .home import Home

STORE = "lifeboat.standby"
FIND = {"type": "lifeboat/find_matter", "vendor_id": 1, "product_id": 1}


@pytest.mark.parametrize(
    "command",
    [HELLO, {"type": "lifeboat/heartbeat"}, {"type": "lifeboat/goodbye"}, {"type": "lifeboat/adopt_matter", "token": CODE}, {"type": "lifeboat/release_matter", "node_id": 7}, FIND, {"type": "lifeboat/adopt_entry", "kind": "wled", "host": "shelf.test", "unique_id": "aabbccddeeff"}, {"type": "lifeboat/adopt_homekit", "controller": "c-1", "accessory_id": "AA:BB:CC:DD:EE:FF", "accessory_key": "0a0b", "hosts": ["192.0.2.1"], "port": 51826, "title": "Thermostat"}, {"type": "lifeboat/release_entry", "entry_id": "1"}, {"type": "lifeboat/prepare_zigbee", "entry_id": "1", "title": "", "version": 5, "minor_version": 2, "data": {}, "made": 1.0, "token": {"database": "", "options": {}}}, {"type": "lifeboat/release_zigbee"}, {"type": "lifeboat/free_radio"}, {"type": "lifeboat/test_zigbee_takeover", "entities": []}, {"type": "lifeboat/describe", "devices": []}, {"type": "lifeboat/test", "kind": "mqtt", "standby_ref": []}, {"type": "lifeboat/test_alert"}],
)
async def test_commands_need_an_administrator(hass: HomeAssistant, standby: MockConfigEntry, hass_ws_client, hass_read_only_access_token: str, hass_storage: dict[str, Any], command: dict[str, Any]) -> None:
    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json_auto_id(dict(command))
    reply = await client.receive_json()
    assert not reply["success"]
    assert reply["error"]["code"] == "unauthorized"
    assert STORE not in hass_storage


async def test_a_takeover_test_is_for_whoever_said_hello_last(hass: HomeAssistant, standby: MockConfigEntry, hass_ws_client) -> None:
    """Over an old connection, it can arrive long after the primary has given up on it."""
    first, second = await hass_ws_client(hass), await hass_ws_client(hass)

    async def send(client: Any, **command: Any) -> dict[str, Any]:
        await client.send_json_auto_id(command)
        return await client.receive_json()

    async def is_accepted(client: Any) -> bool:
        reply = await send(client, type="lifeboat/test_zigbee_takeover", entities=[])
        assert reply["success"] or reply["error"] == {"code": "zigbee_failed", "message": "The main server has connected again since it asked for the test"}
        return reply["success"]

    assert not await is_accepted(first)
    await send(first, **HELLO)
    assert await is_accepted(first) and not await is_accepted(second)
    await send(second, **HELLO)
    assert await is_accepted(second) and not await is_accepted(first)


async def test_hello(hass: HomeAssistant, primary) -> None:
    reply = await primary(HELLO)
    assert reply["success"]
    controller = await async_controller(hass)
    identity = {"homekit_controller": controller.controller_id, "homekit_key": controller.public_key, "homekit_error": None}
    assert reply["result"] == {"protocol": 1, "matter_fabric": None, "matter_label": None, **identity, "ha_version": HA_VERSION, "lifeboat_version": LIFEBOAT_VERSION}


async def test_hello_says_why_there_is_no_identity(hass: HomeAssistant, primary) -> None:
    """The user looks at the primary. To update Lifeboat, which is what an older version needs, would not help."""
    with patch("homeassistant.helpers.storage._FileStoreIO.async_write", side_effect=WriteError("No space left on device")):
        result = (await primary(HELLO))["result"]
    assert (result["homekit_controller"], result["homekit_key"], result["homekit_error"]) == (None, None, "The standby has no key for HomeKit accessories: it could not be stored")
    assert (await primary(HELLO))["result"]["homekit_error"] is None


async def test_a_disk_that_cannot_be_written_does_not_turn_the_primary_away(hass: HomeAssistant, primary) -> None:
    """Home Assistant 2027.1 raises that, and earlier versions only log it."""
    with patch("homeassistant.helpers.storage.Store.async_save", side_effect=WriteError("No space left on device")):
        assert (await primary(HELLO))["success"]
        assert (await primary("lifeboat/heartbeat"))["success"]


@pytest.mark.parametrize(
    ("label", "expected"),
    # Having no name is not the same as not being able to say it.
    [(AsyncMock(return_value="Lifeboat"), "Lifeboat"), (AsyncMock(return_value=None), ""), (AsyncMock(side_effect=NotConnected), None), (AsyncMock(side_effect=asyncio.CancelledError), None)],
)
async def test_hello_names_the_matter_controller(hass: HomeAssistant, primary, label: AsyncMock, expected: str | None) -> None:
    matter = MockConfigEntry(domain="matter")
    matter.add_to_hass(hass)
    matter.mock_state(hass, ConfigEntryState.LOADED)
    # Importing the real helpers needs the whole camera and stream stack.
    helpers = MagicMock()
    client = helpers.get_matter.return_value.matter_client
    client.server_info.compressed_fabric_id = 0xABC
    client.get_fabric_label = label
    with patch.dict(sys.modules, {"homeassistant.components.matter.helpers": helpers}):
        result = (await primary(HELLO))["result"]
    matter.mock_state(hass, ConfigEntryState.NOT_LOADED)
    assert (result["matter_fabric"], result["matter_label"]) == ("0000000000000ABC", expected)


async def test_unknown_fields_are_ignored(primary) -> None:
    assert (await primary(HELLO, added_later=1))["success"]
    assert (await primary("lifeboat/heartbeat", added_later=1))["result"] == {}
    assert (await primary("lifeboat/goodbye", added_later=1))["result"] == {}


async def test_hello_persists_across_a_reload(hass: HomeAssistant, standby: MockConfigEntry, primary, hass_storage: dict[str, Any], world) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    await primary(HELLO)
    await primary("lifeboat/heartbeat")
    assert hass_storage[STORE]["data"]["primary"] == {"name": "noir", "host": "primary.test", "port": 8123, "router_host": "router.test", "instance_id": None}
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()
    world.open_hosts.remove("primary.test")
    await world.advance(hass, 600)
    assert [call.data["title"] for call in calls] == ["noir is down"]


async def test_a_standby_without_zigbee_does_not_have_the_radio(primary) -> None:
    """The primary asks each time it connects, whether or not anything of Zigbee is shared."""
    assert (await primary("lifeboat/free_radio", added_later=1))["result"] == {"held": False}


async def test_heartbeat_before_hello_is_refused(primary) -> None:
    reply = await primary("lifeboat/heartbeat")
    assert reply["error"]["code"] == "not_paired"


async def test_commands_after_unload(hass: HomeAssistant, standby: MockConfigEntry, primary) -> None:
    await hass.config_entries.async_unload(standby.entry_id)
    reply = await primary("lifeboat/heartbeat")
    assert reply["error"]["code"] == "not_standby"


async def test_removing_the_entry_forgets_the_primary(hass: HomeAssistant, standby: MockConfigEntry, primary, hass_storage: dict[str, Any]) -> None:
    await primary(HELLO)
    await hass.config_entries.async_remove(standby.entry_id)
    assert STORE not in hass_storage


@pytest.mark.parametrize("command", [{"type": "lifeboat/adopt_matter", "token": CODE}, {"type": "lifeboat/release_matter", "node_id": 7}, FIND])
async def test_matter_commands_without_matter(primary, command: dict[str, Any]) -> None:
    assert (await primary(command))["error"]["code"] == "matter_failed"


async def test_adopt_matter(primary, matter: FakeMatterHelpers) -> None:
    matter.client.nodes[7] = FakeNode(7, FakeDevice({}), own=4)
    reply = await primary("lifeboat/adopt_matter", token=CODE)
    assert reply["result"] == {"node_id": 7, "fabric_index": 4}
    assert matter.client.made("commission_with_code") == [(CODE, True)]


async def test_a_device_that_does_not_name_our_pairing_is_adopted_all_the_same(primary, matter: FakeMatterHelpers) -> None:
    node = matter.client.nodes[7] = FakeNode(7, FakeDevice({}), own=4)
    matter.client.errors["read_attribute"] = NodeNotResolving("no route")
    # The primary has to learn the node ID, and that the index is unknown rather than not supported.
    assert (await primary("lifeboat/adopt_matter", token=CODE))["result"] == {"node_id": 7, "fabric_index": None}
    info = node.device_info
    assert (await primary("lifeboat/find_matter", vendor_id=info.vendorID, product_id=info.productID, unique_id=info.uniqueID))["result"] == {"node_id": 7, "fabric_index": None}


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (NodeCommissionFailed(f"Commissioning with {CODE} failed"), "The Matter server or the device answered with an error"),
        (TypeError(f"Value {CODE} of type str is invalid"), "The Matter server or the device answered with an error"),
        # What the client does to its calls when it loses the Matter server.
        (asyncio.CancelledError(), "The connection to the Matter server was lost"),
    ],
)
async def test_the_pairing_code_is_never_logged_or_sent_back(
    hass: HomeAssistant, standby: MockConfigEntry, matter: FakeMatterHelpers, hass_ws_client, caplog: pytest.LogCaptureFixture, error: BaseException, reason: str
) -> None:
    # Set before connecting, because that is when Home Assistant decides whether to log messages.
    caplog.set_level(logging.DEBUG)
    client = await hass_ws_client(hass)
    matter.client.errors["commission_with_code"] = error
    await client.send_json_auto_id({"type": "lifeboat/adopt_matter", "token": CODE})
    reply = await client.receive_json()
    assert reply["error"]["code"] == "matter_failed"
    assert reply["error"]["message"] == reason
    # The kind of error is for whoever reads the log.
    logged = [record.getMessage() for record in caplog.records if record.name == "custom_components.lifeboat.matter" and record.levelno == logging.WARNING]
    assert logged == ([] if isinstance(error, asyncio.CancelledError) else [f"The Matter server or the device answered with {type(error).__name__}"])
    # Neither may a message that is refused for its format.
    await client.send_json_auto_id({"type": "lifeboat/adopt_matter", "token": [CODE]})
    assert (await client.receive_json())["error"]["code"] == "invalid_format"
    assert "Received {'type': 'lifeboat/adopt_matter'" in caplog.text
    assert CODE not in caplog.text


async def test_adopt_matter_gives_up_before_the_primary_does(hass: HomeAssistant, standby: MockConfigEntry, matter: FakeMatterHelpers, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    searches: list[str] = []

    async def search(code: str, network_only: bool = False) -> None:
        searches.append(code)
        await asyncio.Event().wait()

    matter.client.commission_with_code = search
    await client.send_json_auto_id({"type": "lifeboat/adopt_matter", "token": CODE})
    await until(lambda: searches)
    # Until that is over, the device can be on the standby without being known yet, and a second pairing would only cost a slot.
    for command in ({"type": "lifeboat/adopt_matter", "token": CODE}, FIND):
        await client.send_json_auto_id(dict(command))
        reply = await client.receive_json()
        assert reply["error"]["code"] == "matter_failed"
        assert "already pairing" in reply["error"]["message"]

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=290))
    reply = await client.receive_json()
    assert (reply["id"], reply["error"]["code"]) == (1, "matter_failed")
    await client.send_json_auto_id(dict(FIND))
    assert (await client.receive_json())["success"]


async def test_release_matter(primary, matter: FakeMatterHelpers) -> None:
    matter.client.nodes[7] = FakeNode(7, FakeDevice({}), own=2)
    assert (await primary("lifeboat/release_matter", node_id=7))["result"] == {}
    assert matter.client.nodes == {}
    # Not known, so there is nothing left to release.
    assert (await primary("lifeboat/release_matter", node_id=7))["result"] == {}
    matter.client.errors["remove_node"] = NodeNotResolving("no route")
    assert (await primary("lifeboat/release_matter", node_id=7))["error"]["code"] == "matter_failed"


@pytest.mark.parametrize(
    ("ours", "asked", "released"),
    [
        ({}, {}, True),
        ({}, {"unique_id": "other"}, False),
        ({}, {"serial_number": "other"}, True),
        ({}, {"unique_id": None, "serial_number": "other"}, False),
        ({}, {"vendor_id": 2}, False),
        ({}, {"product_id": 2}, False),
        ({"uniqueID": None, "serialNumber": None}, {}, True),
        ({}, {"unique_id": None, "serial_number": None}, True),
        ({}, {"unique_id": None, "serial_number": None, "vendor_id": None, "product_id": None}, True),
        (None, {}, True),
    ],
    ids=[
        "same",
        "other unique ID",
        "unique ID outranks serial number",
        "other serial number",
        "other vendor",
        "other product",
        "only vendor and product here",
        "only vendor and product sent",
        "nothing sent",
        "nothing known here",
    ],
)
async def test_release_matter_spares_another_device(primary, matter: FakeMatterHelpers, ours: dict[str, Any] | None, asked: dict[str, Any], released: bool) -> None:
    device = FakeDevice({})
    message = {"vendor_id": device.info.vendorID, "product_id": device.info.productID, "serial_number": device.info.serialNumber, "unique_id": device.info.uniqueID, **asked}
    if ours is None:
        device.info = None
    else:
        vars(device.info).update(ours)
    matter.client.nodes[7] = FakeNode(7, device, own=2)
    reply = await primary("lifeboat/release_matter", node_id=7, **{key: value for key, value in message.items() if value is not None})
    if released:
        assert reply["result"] == {}
        assert matter.client.nodes == {}
    else:
        assert reply["error"]["code"] == "other_device"
        assert matter.client.made("remove_node") == []


@pytest.mark.parametrize(
    ("ours", "asked", "found"),
    [
        ({}, {}, True),
        ({}, {"serial_number": "other"}, True),
        ({}, {"unique_id": "other"}, False),
        ({}, {"unique_id": None}, True),
        ({"uniqueID": None}, {}, True),
        ({"uniqueID": ""}, {"serial_number": "other"}, False),
        ({"uniqueID": None, "serialNumber": None}, {"serial_number": None}, False),
        ({"uniqueID": None, "serialNumber": ""}, {"serial_number": ""}, False),
        ({"uniqueID": None}, {"product_id": 2}, False),
        ({}, {"vendor_id": 2}, False),
    ],
    ids=[
        "same",
        "unique ID outranks serial number",
        "other unique ID",
        "unique ID not sent",
        "unique ID not known here",
        "other serial number",
        "only vendor and product",
        "empty serial number",
        "other product",
        "other vendor",
    ],
)
async def test_find_matter(primary, matter: FakeMatterHelpers, ours: dict[str, Any], asked: dict[str, Any], found: bool) -> None:
    device = FakeDevice({})
    message = {"vendor_id": device.info.vendorID, "product_id": device.info.productID, "serial_number": device.info.serialNumber, "unique_id": device.info.uniqueID, **asked}
    vars(device.info).update(ours)
    matter.client.nodes = {5: FakeNode(5, FakeDevice({}), own=2), 7: FakeNode(7, device, own=2)}
    assert (await primary("lifeboat/find_matter", **message))["result"] == {"node_id": 7 if found else None, "fabric_index": 2 if found else None}


async def test_find_matter_does_not_choose_between_two(primary, matter: FakeMatterHelpers) -> None:
    device = FakeDevice({})
    matter.client.nodes = {5: FakeNode(5, device, own=2), 7: FakeNode(7, device, own=2)}
    message = {"vendor_id": device.info.vendorID, "product_id": device.info.productID, "unique_id": device.info.uniqueID}
    assert (await primary("lifeboat/find_matter", **message))["result"] == {"node_id": None, "fabric_index": None}


async def test_find_matter_skips_a_node_without_information(primary, matter: FakeMatterHelpers) -> None:
    device = FakeDevice({})
    message = {"vendor_id": device.info.vendorID, "product_id": device.info.productID, "unique_id": device.info.uniqueID}
    device.info = None
    matter.client.nodes = {5: FakeNode(5, device, own=2)}
    assert (await primary("lifeboat/find_matter", **message))["result"] == {"node_id": None, "fabric_index": None}


GONE = "The standby no longer has this device: take the label off, wait until it is released, and label it again"
NO_ANSWER = "The standby got no answer from the device"


def async_capture_changes(hass: HomeAssistant) -> list[Event]:
    """What a test must not cause."""
    changes: list[Event] = []
    for event_type in (EVENT_CALL_SERVICE, EVENT_STATE_CHANGED, er.EVENT_ENTITY_REGISTRY_UPDATED, dr.EVENT_DEVICE_REGISTRY_UPDATED):
        hass.bus.async_listen(event_type, changes.append)
    return changes


def matter_test(node: FakeNode, **changes: Any) -> dict[str, Any]:
    info = node.device.info
    identity = {"vendor_id": info.vendorID, "product_id": info.productID, "serial_number": info.serialNumber, "unique_id": info.uniqueID}
    return {"type": "lifeboat/test", "kind": "matter", "standby_ref": [str(node.node_id)], "entities": [{"key": "lock", "entity_id": "lock.front_door"}], **identity, **changes}


def matter_entity(home: Home, entity_id: str, key: str, node_id: int = 7, fabric: int = 0xAA) -> None:
    domain, object_id = entity_id.split(".")
    entry = home.entities.async_get_or_create(domain, "matter", f"{fabric:016X}-{node_id:016X}-{key}", suggested_object_id=object_id, config_entry=home.entry("matter"))
    assert entry.entity_id == entity_id


async def show(standby: MockConfigEntry, *entity_ids: str) -> None:
    """Put more on the standby's page."""
    await standby.runtime_data.async_set_shown([*standby.runtime_data.shown, *entity_ids])


@pytest.fixture
async def lock(hass: HomeAssistant, standby: MockConfigEntry, home: Home, matter: FakeMatterHelpers) -> FakeNode:
    """A device paired with the standby, whose lock is on the page."""
    node = matter.client.nodes[7] = FakeNode(7, FakeDevice({1: "noir", 2: "Lifeboat"}), own=2)
    matter_entity(home, "lock.front_door", "lock")
    hass.states.async_set("lock.front_door", "locked")
    await show(standby, "lock.front_door")
    return node


@pytest.mark.parametrize("available", [True, False])
async def test_a_matter_device_is_read_and_nothing_else_happens(hass: HomeAssistant, primary, matter: FakeMatterHelpers, lock: FakeNode, available: bool) -> None:
    changes = async_capture_changes(hass)
    # What the Matter server believes about the node is no evidence either way.
    lock.available = available
    assert (await primary(matter_test(lock), added_later=1))["result"] == {"ok": True, "evidence": "live", "confirmed": ["lock.front_door"]}
    assert matter.client.calls == [("read_attribute", 7, "0/62/3")]
    assert changes == []


async def test_a_matter_device_is_tested_without_an_identity(primary, lock: FakeNode) -> None:
    assert (await primary("lifeboat/test", kind="matter", standby_ref=["7"]))["result"]["ok"]


@pytest.mark.parametrize("changes", [{"standby_ref": ["8"]}, {"standby_ref": []}, {"standby_ref": ["seven"]}, {"unique_id": "another"}], ids=["unknown", "none", "no node ID", "another device"])
async def test_a_node_that_is_not_the_device_is_not_read(primary, matter: FakeMatterHelpers, lock: FakeNode, changes: dict[str, Any]) -> None:
    assert (await primary(matter_test(lock, **changes)))["result"] == {"ok": False, "evidence": "live", "reason": GONE}
    assert matter.client.calls == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [(NodeNotResolving("no route"), NO_ANSWER), (TypeError("Value of type str is invalid"), NO_ANSWER), (asyncio.CancelledError(), NO_ANSWER), (NodeNotExists("Node 7 does not exist"), GONE)],
    ids=["unreachable", "parsing", "connection lost", "gone from the server"],
)
async def test_a_matter_device_that_cannot_be_read(primary, matter: FakeMatterHelpers, lock: FakeNode, error: BaseException, reason: str) -> None:
    matter.client.errors["read_attribute"] = error
    assert (await primary(matter_test(lock)))["result"] == {"ok": False, "evidence": "live", "reason": reason}


@pytest.mark.parametrize("answer", [{}, {"0/62/3": None}])
async def test_a_read_without_a_value_is_no_evidence(primary, matter: FakeMatterHelpers, lock: FakeNode, answer: dict[str, Any]) -> None:
    matter.client.read_attribute = AsyncMock(return_value=answer)
    assert (await primary(matter_test(lock)))["result"] == {"ok": False, "evidence": "live", "reason": NO_ANSWER}


async def test_a_matter_device_has_twenty_seconds_to_answer(hass: HomeAssistant, standby: MockConfigEntry, matter: FakeMatterHelpers, lock: FakeNode, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    answer: asyncio.Future[dict[str, Any]] = hass.loop.create_future()

    async def read(node_id: int, attribute_path: str) -> dict[str, Any]:
        matter.client.calls.append((node_id, attribute_path))
        return await answer

    matter.client.read_attribute = read
    await client.send_json_auto_id(matter_test(lock))
    await until(lambda: matter.client.calls)
    # A sleepy lock can take several.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=19))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not answer.done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=21))
    # Not after a longer limit that really runs out.
    async with asyncio.timeout(3):
        assert (await client.receive_json())["result"] == {"ok": False, "evidence": "live", "reason": NO_ANSWER}


async def test_testing_a_matter_device_without_matter(primary) -> None:
    result = (await primary("lifeboat/test", kind="matter", standby_ref=["7"]))["result"]
    assert result == {"ok": False, "evidence": "live", "reason": "Matter is not running on the standby"}


@pytest.fixture
async def plug(hass: HomeAssistant, standby: MockConfigEntry, home: Home) -> dict[str, Any]:
    """An MQTT device with two entities that have a state and one of them on the page, as the command to test it."""
    device_id = home.device("mqtt", "plug")
    hass.states.async_set(home.entity("switch.plug", "mqtt", device_id), "on")
    hass.states.async_set(home.entity("sensor.power", "mqtt", device_id), "unknown")
    hass.states.async_set(home.entity("switch.other", "mqtt"), "unavailable")
    await show(standby, "switch.plug")
    return {"type": "lifeboat/test", "kind": "mqtt", "standby_ref": ["plug", "power"], "entities": [{"key": "plug", "entity_id": "switch.plug"}]}


async def test_an_mqtt_device_is_judged_by_its_entities(hass: HomeAssistant, primary, home: Home, plug: dict[str, Any]) -> None:
    changes = async_capture_changes(hass)
    assert (await primary(plug))["result"] == {"ok": True, "evidence": "mirrored", "confirmed": ["switch.plug"]}
    assert changes == []
    # Not created there yet, which only matters for what is to be shown.
    assert (await primary(plug, standby_ref=["plug", "energy"]))["result"]["ok"]
    # Another integration's entity of that name is none of it.
    hass.states.async_set(home.entity("switch.lamp", "demo"), "on")
    for refs in ([], ["lamp"]):
        assert (await primary(plug, standby_ref=refs))["result"] == {"ok": False, "evidence": "mirrored", "reason": "The standby has no entity of this device"}
    hass.states.async_set("sensor.power", "unavailable")
    assert (await primary(plug))["result"] == {"ok": False, "evidence": "mirrored", "reason": "Unavailable on the standby: sensor.power"}


async def test_a_standby_that_is_starting_does_not_judge_a_device(hass: HomeAssistant, primary, plug: dict[str, Any]) -> None:
    # What is restored is unavailable until its integration has caught up.
    hass.states.async_set("switch.plug", "unavailable")
    hass.set_state(CoreState.starting)
    assert (await primary(plug))["error"]["code"] == "not_ready"
    hass.set_state(CoreState.running)
    assert not (await primary(plug))["result"]["ok"]


async def test_what_the_page_does_not_show_does_not_matter(hass: HomeAssistant, primary, home: Home, lock: FakeNode, plug: dict[str, Any]) -> None:
    matter_entity(home, "sensor.battery", "battery")
    hass.states.async_set("sensor.battery", "unavailable")
    home.entities.async_update_entity("sensor.power", disabled_by=er.RegistryEntryDisabler.USER)
    hass.states.async_remove("sensor.power")
    for command in (matter_test(lock), plug):
        assert (await primary(command))["result"]["ok"]


@pytest.mark.parametrize("kind", ["matter", "mqtt"])
@pytest.mark.parametrize(
    ("trouble", "reason"),
    [
        ("removed", "The standby does not have {}"),
        ("not shown", "Not on the standby's page: {}"),
        ("disabled", "Disabled on the standby: {}"),
        ("unavailable", "Unavailable on the standby: {}"),
        # Still registered, but no longer provided by the integration.
        ("without a state", "Unavailable on the standby: {}"),
    ],
)
async def test_a_device_whose_entity_cannot_be_used_from_the_page(
    hass: HomeAssistant, standby: MockConfigEntry, primary, home: Home, lock: FakeNode, plug: dict[str, Any], kind: str, trouble: str, reason: str
) -> None:
    command, entity_id = (matter_test(lock), "lock.front_door") if kind == "matter" else (plug, "switch.plug")
    assert (await primary(command))["result"]["ok"]
    match trouble:
        case "removed":
            home.entities.async_remove(entity_id)
        case "not shown":
            await standby.runtime_data.async_set_shown([])
        case "disabled":
            home.entities.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
            hass.states.async_remove(entity_id)
        case "unavailable":
            hass.states.async_set(entity_id, "unavailable")
        case "without a state":
            hass.states.async_remove(entity_id)
    # The device itself answers all the same.
    assert (await primary(command))["result"] == {"ok": False, "evidence": "live" if kind == "matter" else "mirrored", "reason": reason.format(entity_id)}


async def test_every_shown_entity_counts(hass: HomeAssistant, standby: MockConfigEntry, primary, home: Home, lock: FakeNode) -> None:
    """A bridge answers for a lock whose battery is dead."""
    both = [{"key": "lock", "entity_id": "lock.front_door"}, {"key": "second", "entity_id": "lock.back_door", "added_later": 1}]
    # The same node ID in an earlier fabric is another device's.
    matter_entity(home, "lock.old", "second", fabric=0xBB)
    assert (await primary(matter_test(lock, entities=both)))["result"]["reason"] == "The standby does not have lock.back_door"
    # Nor is a sensor of the lock the lock.
    matter_entity(home, "sensor.back_door", "second")
    assert (await primary(matter_test(lock, entities=both)))["result"]["reason"] == "The standby does not have lock.back_door"
    # It can have another ID here, if that one was taken.
    matter_entity(home, "lock.back_door_2", "second")
    hass.states.async_set("lock.back_door_2", "unavailable")
    await show(standby, "lock.back_door_2")
    assert (await primary(matter_test(lock, entities=both)))["result"]["reason"] == "Unavailable on the standby: lock.back_door_2"
    hass.states.async_set("lock.back_door_2", "locked")
    assert (await primary(matter_test(lock, entities=both)))["result"]["confirmed"] == ["lock.front_door", "lock.back_door"]


async def test_an_alarm_panel_asks_for_its_code(hass: HomeAssistant, standby: MockConfigEntry, primary, home: Home) -> None:
    hass.states.async_set(home.entity("alarm_control_panel.house", "mqtt"), "armed_away", {"code_format": "number"})
    await show(standby, "alarm_control_panel.house")
    reply = await primary("lifeboat/test", kind="mqtt", standby_ref=["house"], entities=[{"key": "house", "entity_id": "alarm_control_panel.house"}])
    assert reply["result"]["ok"]


async def test_a_lock_that_needs_a_code_needs_a_default_one(hass: HomeAssistant, primary, home: Home, lock: FakeNode) -> None:
    """The page cannot ask for it, so Home Assistant would refuse to unlock."""
    reason = "Needs a code, which the page cannot ask for: set a default code on the standby for lock.front_door"
    hass.states.async_set("lock.front_door", "locked", {"code_format": r"^\d{4,8}$"})
    assert (await primary(matter_test(lock)))["result"] == {"ok": False, "evidence": "live", "reason": reason}
    # Home Assistant ignores one that does not fit.
    home.entities.async_update_entity_options("lock.front_door", "lock", {"default_code": "12"})
    assert (await primary(matter_test(lock)))["result"]["reason"] == reason
    home.entities.async_update_entity_options("lock.front_door", "lock", {"default_code": "1234"})
    assert (await primary(matter_test(lock)))["result"]["ok"]
    hass.states.async_set("lock.front_door", "locked", {"code_format": None})
    home.entities.async_update_entity_options("lock.front_door", "lock", None)
    assert (await primary(matter_test(lock)))["result"]["ok"]


async def test_without_a_word_about_the_entities_those_on_the_page_count(hass: HomeAssistant, standby: MockConfigEntry, primary, lock: FakeNode) -> None:
    command = matter_test(lock)
    del command["entities"]
    assert (await primary(command))["result"] == {"ok": True, "evidence": "live", "confirmed": []}
    hass.states.async_set("lock.front_door", "unavailable")
    assert (await primary(command))["result"]["reason"] == "Unavailable on the standby: lock.front_door"
    await standby.runtime_data.async_set_shown([])
    assert (await primary(command))["result"]["reason"] == "The standby's page does not show this device"


async def test_without_the_page_nothing_is_covered(hass: HomeAssistant, standby: MockConfigEntry, primary, lock: FakeNode, plug: dict[str, Any]) -> None:
    assert await hass.config_entries.async_unload(standby.entry_id)
    frontend.async_register_built_in_panel(hass, "iframe", "Mine", frontend_url_path="lifeboat")
    assert await hass.config_entries.async_setup(standby.entry_id)
    for command in (matter_test(lock), plug):
        assert (await primary(command))["result"]["reason"] == "The standby could not add its page: /lifeboat is already in use there, or its log says what went wrong"


async def test_a_kind_of_device_from_a_newer_primary_is_not_covered(primary) -> None:
    assert (await primary("lifeboat/test", kind="added_later", standby_ref=["x"]))["result"] == {"ok": False, "reason": "Update Lifeboat on the standby"}


def test_the_fake_client_has_the_real_signatures() -> None:
    for name, fake in inspect.getmembers(FakeMatterClient, inspect.isfunction):
        if name.startswith("_") or name == "made":
            continue
        real = inspect.signature(getattr(MatterClient, name)).parameters
        for parameter in inspect.signature(fake).parameters.values():
            assert parameter.default == real[parameter.name].default, (name, parameter.name)
