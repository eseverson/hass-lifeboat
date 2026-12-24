"""Tests for the standby's WebSocket commands."""

import asyncio
import inspect
import logging
import sys
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from matter_server.client import MatterClient
from matter_server.client.exceptions import NotConnected
from matter_server.common.errors import NodeCommissionFailed, NodeNotResolving
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from .conftest import HELLO
from .fake_matter import CODE, FakeDevice, FakeMatterClient, FakeMatterHelpers, FakeNode
from .fake_standby import until

STORE = "lifeboat.standby"
FIND = {"type": "lifeboat/find_matter", "vendor_id": 1, "product_id": 1}


@pytest.mark.parametrize(
    "command",
    [HELLO, {"type": "lifeboat/heartbeat"}, {"type": "lifeboat/goodbye"}, {"type": "lifeboat/adopt_matter", "token": CODE}, {"type": "lifeboat/release_matter", "node_id": 7}, FIND, {"type": "lifeboat/describe", "devices": []}],
)
async def test_commands_need_an_administrator(hass: HomeAssistant, standby: MockConfigEntry, hass_ws_client, hass_read_only_access_token: str, hass_storage: dict[str, Any], command: dict[str, Any]) -> None:
    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json_auto_id(dict(command))
    reply = await client.receive_json()
    assert not reply["success"]
    assert reply["error"]["code"] == "unauthorized"
    assert STORE not in hass_storage


async def test_hello(hass: HomeAssistant, primary) -> None:
    reply = await primary(HELLO)
    assert reply["success"]
    result = reply["result"]
    assert result["protocol"] == 1
    assert result["ha_version"] == __version__
    assert "lifeboat" in result["integrations"]
    assert result["matter_fabric"] is None
    assert result["matter_label"] is None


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
    assert "matter" in result["integrations"]


async def test_unknown_fields_are_ignored(primary) -> None:
    assert (await primary(HELLO, added_later=1))["success"]
    assert (await primary("lifeboat/heartbeat", added_later=1))["result"] == {}
    assert (await primary("lifeboat/goodbye", added_later=1))["result"] == {}


async def test_hello_persists_across_a_reload(hass: HomeAssistant, standby: MockConfigEntry, primary, hass_storage: dict[str, Any], world) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    await primary(HELLO)
    await primary("lifeboat/heartbeat")
    assert hass_storage[STORE]["data"]["primary"] == {"name": "noir", "host": "primary.test", "port": 8123, "router_host": "router.test"}
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()
    world.open_hosts.remove("primary.test")
    await world.advance(hass, 600)
    assert [call.data["title"] for call in calls] == ["noir is down"]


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
        (NodeCommissionFailed(f"Commissioning with {CODE} failed"), "NodeCommissionFailed"),
        (TypeError(f"Value {CODE} of type str is invalid"), "TypeError"),
        # What the client does to its calls when it loses the Matter server.
        (asyncio.CancelledError(), "lost"),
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
    assert reason in reply["error"]["message"]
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


def test_the_fake_client_has_the_real_signatures() -> None:
    for name, fake in inspect.getmembers(FakeMatterClient, inspect.isfunction):
        if name.startswith("_") or name == "made":
            continue
        real = inspect.signature(getattr(MatterClient, name)).parameters
        for parameter in inspect.signature(fake).parameters.values():
            assert parameter.default == real[parameter.name].default, (name, parameter.name)
