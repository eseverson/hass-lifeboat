"""Tests for a second main server that turns to the standby, and for a running copy of the first one."""

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from .conftest import HELLO, World

STORE = "lifeboat.standby"
CABIN = {**HELLO, "primary_name": "cabin", "primary_host": "cabin.test", "primary_id": "id-cabin"}
NOIR = {**HELLO, "primary_id": "id-noir"}

type Send = Callable[..., Awaitable[dict[str, Any]]]


@pytest.fixture
def connect(hass: HomeAssistant, standby: MockConfigEntry, hass_ws_client) -> Callable[[], Awaitable[Send]]:
    """Open one more connection to the standby."""

    async def connect() -> Send:
        client = await hass_ws_client(hass)

        async def send(command: str | dict[str, Any], **fields: Any) -> dict[str, Any]:
            await client.send_json_auto_id({**({"type": command} if isinstance(command, str) else command), **fields})
            reply = await client.receive_json()
            await hass.async_block_till_done()
            return reply

        send.close = client.close
        return send

    return connect


def stored(hass_storage: dict[str, Any]) -> dict[str, Any]:
    return hass_storage[STORE]["data"]["primary"]


async def test_another_server_is_refused(hass: HomeAssistant, standby: MockConfigEntry, connect, world: World, hass_storage: dict[str, Any]) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    noir, cabin = await connect(), await connect()
    assert (await noir(NOIR))["success"]
    await noir("lifeboat/heartbeat")
    await standby.runtime_data.async_set_shown(["light.porch"])
    assert (await cabin(CABIN))["error"] == {"code": "other_primary", "message": "The standby already watches another main server, noir"}
    # Nor may it go on without having been accepted.
    for command in ({"type": "lifeboat/heartbeat"}, {"type": "lifeboat/goodbye"}, {"type": "lifeboat/release_zigbee"}, {"type": "lifeboat/describe", "devices": [], "held": [], "wanted": []}):
        assert (await cabin(command))["error"]["code"] == "other_primary"
    assert stored(hass_storage)["instance_id"] == "id-noir"
    assert standby.runtime_data.shown == ["light.porch"]

    world.open_hosts.remove("primary.test")
    await world.advance(hass, 90)
    await cabin("lifeboat/heartbeat")
    await world.advance(hass, 90)
    assert [call.data["title"] for call in calls] == ["noir is down"]


async def test_the_refusal_survives_a_restart(hass: HomeAssistant, standby: MockConfigEntry, connect) -> None:
    await (await connect())(NOIR)
    assert await hass.config_entries.async_reload(standby.entry_id)
    assert (await (await connect())(CABIN))["error"]["code"] == "other_primary"


async def test_a_confirmed_replacement(hass: HomeAssistant, standby: MockConfigEntry, connect, world: World, hass_storage: dict[str, Any]) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    noir, cabin = await connect(), await connect()
    await noir(NOIR)
    await noir("lifeboat/heartbeat")
    with patch("custom_components.lifeboat.device_api.async_release_network") as release:
        assert (await cabin(CABIN, replace=True))["success"]
        await hass.async_block_till_done(wait_background_tasks=True)
        release.assert_awaited_once()
        # Only once: the next hello is from the same server.
        assert (await cabin(CABIN, replace=True))["success"]
        await hass.async_block_till_done(wait_background_tasks=True)
        release.assert_awaited_once()
    assert (await cabin("lifeboat/heartbeat"))["success"]
    assert stored(hass_storage)["name"] == "cabin"
    # The connection of the previous one is still open.
    assert (await noir("lifeboat/heartbeat"))["error"]["code"] == "other_primary"
    assert (await noir(NOIR))["error"]["message"] == "The standby already watches another main server, cabin"
    world.open_hosts.add("cabin.test")
    world.open_hosts.remove("primary.test")
    await cabin("lifeboat/heartbeat")
    await world.advance(hass, 100)
    assert not calls


async def test_replacing_a_server_that_is_down_does_not_say_that_it_is_back(hass: HomeAssistant, standby: MockConfigEntry, connect, world: World) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    noir, cabin = await connect(), await connect()
    await noir(NOIR)
    await noir("lifeboat/heartbeat")
    world.open_hosts.remove("primary.test")
    await world.advance(hass, 180)
    assert [call.data["title"] for call in calls] == ["noir is down"]
    await cabin(CABIN, replace=True)
    await cabin("lifeboat/heartbeat")
    assert [call.data["title"] for call in calls] == ["noir is down"]
    assert hass.states.get("binary_sensor.lifeboat_primary").state == "on"


async def test_a_version_that_does_not_say_its_id_is_accepted(hass: HomeAssistant, connect, hass_storage: dict[str, Any]) -> None:
    """The primary may be older than the standby, or have been downgraded."""
    noir, cabin = await connect(), await connect()
    assert (await noir(HELLO))["success"]
    assert stored(hass_storage)["instance_id"] is None
    assert (await noir(NOIR))["success"]
    assert (await noir(HELLO))["success"]
    assert stored(hass_storage)["instance_id"] == "id-noir"
    assert (await cabin(CABIN))["error"]["code"] == "other_primary"


async def test_a_running_copy_of_the_primary_is_a_problem(hass: HomeAssistant, standby: MockConfigEntry, connect, world: World) -> None:
    """A restored backup has the same ID, so all that tells them apart is that both go on sending."""
    hass.services.async_register("notify", "phone", lambda call: None)
    noir, copy = await connect(), await connect()

    async def problems(send: Send) -> list[str]:
        await world.advance(hass, 15)
        return (await send("lifeboat/heartbeat"))["result"]["alert_problems"]

    await noir(NOIR)
    assert await problems(noir) == []
    assert (await copy(NOIR))["success"]
    # So far, this could be the primary with a new connection.
    assert await problems(copy) == []
    assert [problem.partition(",")[0] for problem in await problems(noir)] == ["Two servers report to the standby as noir"]
    assert len(await problems(copy)) == 1
    # Once the copy is off, it is over.
    for _ in range(12):
        await problems(copy)
    assert await problems(copy) == []


async def test_a_primary_that_connects_again_is_no_copy(hass: HomeAssistant, connect, world: World) -> None:
    hass.services.async_register("notify", "phone", lambda call: None)
    first, check = await connect(), await connect()
    await first(NOIR)
    # As from the form, which only says hello.
    await check(NOIR)
    for _ in range(3):
        await world.advance(hass, 15)
        assert (await first("lifeboat/heartbeat"))["result"]["alert_problems"] == []
    await first.close()
    second = await connect()
    await second(NOIR)
    for _ in range(3):
        await world.advance(hass, 15)
        # It says hello again now and then, over the same connection.
        await second(NOIR)
        await world.advance(hass, 15)
        assert (await second("lifeboat/heartbeat"))["result"]["alert_problems"] == []


async def test_closed_connections_are_forgotten(hass: HomeAssistant, connect) -> None:
    send = await connect()
    await send(NOIR)
    assert len(hass.data["lifeboat_callers"]) == 1
    await send.close()
    await hass.async_block_till_done()
    assert not hass.data["lifeboat_callers"]
