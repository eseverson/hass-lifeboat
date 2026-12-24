"""Tests for the standby's WebSocket commands."""

import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__
from homeassistant.core import HomeAssistant
from matter_server.client.exceptions import NotConnected
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from .conftest import HELLO

STORE = "lifeboat.standby"


@pytest.mark.parametrize("command", [HELLO, {"type": "lifeboat/heartbeat"}, {"type": "lifeboat/goodbye"}])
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
    [(AsyncMock(return_value="Lifeboat"), "Lifeboat"), (AsyncMock(side_effect=NotConnected), None)],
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
