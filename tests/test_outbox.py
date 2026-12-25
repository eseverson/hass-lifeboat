"""Tests for the delivery of several messages at a time. That of a single one is tested with the alerts, in test_watch.py."""

import asyncio
from contextlib import suppress
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from custom_components.lifeboat.outbox import OUTAGE, Outbox

from .conftest import World
from .test_watch import Push, notify_through, titles


@pytest.fixture
def outbox(standby: MockConfigEntry) -> Outbox:
    return standby.runtime_data.outbox


def message(title: str) -> dict[str, Any]:
    return {"title": title, "message": "text"}


async def restart(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()


async def test_the_messages_of_different_slots_do_not_replace_each_other(hass: HomeAssistant, outbox: Outbox, world: World) -> None:
    push = Push(hass, "phone")
    outbox.send(OUTAGE, message("down"), replace=True)
    outbox.send("sink", message("sink on"), replace=True)
    outbox.send("boiler", message("boiler on"))
    push.reachable = True
    await world.advance(hass, 60)
    assert sorted(push.delivered) == ["boiler on", "down", "sink on"]


async def test_the_messages_of_a_slot_arrive_in_order(hass: HomeAssistant, standby: MockConfigEntry, outbox: Outbox, world: World) -> None:
    push, tablet = Push(hass, "phone"), async_mock_service(hass, "notify", "tablet")
    notify_through(hass, standby, "notify.phone", "notify.tablet")
    outbox.send("sink", message("on"))
    push.reachable = True
    # The first is waiting for its next try, and is not overtaken.
    outbox.send("sink", message("off"))
    await hass.async_block_till_done()
    assert push.delivered == []
    # What one action has not accepted holds up no other.
    assert titles(tablet) == ["on", "off"]
    await world.advance(hass, 60)
    assert push.delivered == ["on", "off"]
    outbox.send("sink", message("on again"))
    assert push.delivered == ["on", "off", "on again"]


async def test_replacing_drops_all_that_is_pending_in_the_slot(hass: HomeAssistant, outbox: Outbox, world: World) -> None:
    push = Push(hass, "phone")
    outbox.send("sink", message("on"))
    outbox.send("sink", message("off"))
    outbox.send("sink", message("on again"), replace=True)
    push.reachable = True
    await world.advance(hass, 60)
    await world.advance(hass, 60)
    assert push.delivered == ["on again"]


async def test_a_replaced_call_that_cannot_be_cancelled_sends_nothing_more(hass: HomeAssistant, outbox: Outbox, world: World) -> None:
    received: list[str] = []

    async def stubborn(call: ServiceCall) -> None:
        received.append(call.data["title"])
        if len(received) == 1:
            with suppress(asyncio.CancelledError):
                await asyncio.Event().wait()

    hass.services.async_register("notify", "phone", stubborn)
    outbox.send(OUTAGE, message("down"), replace=True)
    outbox.send(OUTAGE, message("back"), replace=True)
    await world.advance(hass, 60)
    assert received == ["down", "back"]
    assert outbox.stored()["pending"] is None


async def test_everything_pending_survives_a_restart(hass: HomeAssistant, standby: MockConfigEntry, world: World) -> None:
    push, tablet = Push(hass, "phone"), async_mock_service(hass, "notify", "tablet")
    notify_through(hass, standby, "notify.phone", "notify.tablet")
    outbox = standby.runtime_data.outbox
    outbox.send(OUTAGE, message("down"), replace=True)
    outbox.send("sink", message("on"))
    outbox.send("sink", message("off"))
    await hass.async_block_till_done()

    await restart(hass, standby)
    assert push.delivered == []
    push.reachable = True
    await world.advance(hass, 60)
    assert sorted(push.delivered) == ["down", "off", "on"]
    assert push.delivered.index("on") < push.delivered.index("off")
    assert sorted(titles(tablet)) == ["down", "off", "on"]

    await restart(hass, standby)
    await world.advance(hass, 60)
    assert len(push.delivered) == len(tablet) == 3


async def test_what_an_earlier_version_stored_is_still_sent(hass: HomeAssistant, world: World, hass_storage: dict[str, Any]) -> None:
    calls = async_mock_service(hass, "notify", "phone")
    data = {"status": "down", "down_since": 1.0, "since": 1.0, "primary": None, "pending": {"payload": message("down"), "actions": ["notify.phone"]}}
    hass_storage["lifeboat.standby"] = {"version": 1, "minor_version": 1, "key": "lifeboat.standby", "data": data}
    entry = MockConfigEntry(domain="lifeboat", data={"role": "standby"}, options={"notify_actions": ["notify.phone", "notify.tablet"]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [call.data for call in calls] == [message("down")]
    assert hass_storage["lifeboat.standby"]["data"]["pending"] is None
