"""Tests for the delivery of several messages at a time. That of a single one is tested with the alerts, in test_watch.py."""

import asyncio
import logging
from contextlib import suppress
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from custom_components.lifeboat.outbox import OUTAGE, Outbox

from .conftest import World
from .fake_standby import until
from .test_watch import Push, notify_through, titles


@pytest.fixture
def outbox(standby: MockConfigEntry) -> Outbox:
    return standby.runtime_data.outbox


def message(title: str) -> dict[str, Any]:
    return {"title": title, "message": "text"}


class Slow:
    """A notify action that takes its time: a call lasts until the test lets it go."""

    def __init__(self, hass: HomeAssistant, name: str) -> None:
        self.calls = 0
        self.canceled = 0
        self.accepted: list[str] = []
        self.go = asyncio.Event()
        hass.services.async_register("notify", name, self._call)

    async def _call(self, call: ServiceCall) -> None:
        self.calls += 1
        try:
            await self.go.wait()
        except asyncio.CancelledError:
            self.canceled += 1
            raise
        self.accepted.append(call.data["title"])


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


async def test_an_action_gets_no_second_alarm_before_it_has_accepted_the_first(hass: HomeAssistant, standby: MockConfigEntry, outbox: Outbox, world: World) -> None:
    phone, tablet = Slow(hass, "phone"), async_mock_service(hass, "notify", "tablet")
    notify_through(hass, standby, "notify.phone", "notify.tablet")
    for _ in range(3):
        outbox.send("sink", message("on"), unless_pending=True)
        outbox.send("sink", message("off"))
    outbox.send("sink", message("on"), unless_pending=True)
    await until(lambda: len(tablet) == 7)
    # This one has accepted each before the next, so nothing is kept from it.
    assert titles(tablet) == ["on", "off"] * 3 + ["on"]
    assert (phone.calls, phone.canceled) == (1, 0)
    phone.go.set()
    await until(lambda: not outbox.stored()["pending_by_slot"])
    assert phone.accepted == ["on"]
    # From now on it is news again.
    outbox.send("sink", message("off"))
    outbox.send("sink", message("on"), unless_pending=True)
    await until(lambda: len(phone.accepted) == 3)
    assert phone.accepted == ["on", "off", "on"]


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


async def test_what_is_resumed_first_does_not_cost_the_rest_its_record(hass: HomeAssistant, standby: MockConfigEntry, world: World, hass_storage: dict[str, Any]) -> None:
    push, tablet = Push(hass, "phone"), async_mock_service(hass, "notify", "tablet")
    notify_through(hass, standby, "notify.phone", "notify.tablet")
    assert await hass.config_entries.async_unload(standby.entry_id)
    sink, down = {"payload": message("on"), "actions": ["notify.tablet"]}, {"payload": message("down"), "actions": ["notify.phone"]}
    data = {"status": "up", "down_since": None, "since": 1.0, "primary": None, "pending": down, "pending_by_slot": {"sink": [sink]}}
    hass_storage["lifeboat.standby"] = {"version": 1, "minor_version": 1, "key": "lifeboat.standby", "data": data}
    assert await hass.config_entries.async_setup(standby.entry_id)
    await hass.async_block_till_done()
    assert titles(tablet) == ["on"]
    # The delivery to the tablet was the last thing to be saved, and the standby can lose power any time.
    stored = hass_storage["lifeboat.standby"]["data"]
    assert (stored["pending"]["payload"], stored["pending_by_slot"]) == (message("down"), {})
    push.reachable = True
    await world.advance(hass, 60)
    assert push.delivered == ["down"]


PLAIN = {"title": "on", "message": "text", "data": {"url": "/lifeboat"}}
URGENT = {"priority": "high"}
WITH_URGENT = {**PLAIN, "data": {"url": "/lifeboat", "priority": "high"}}


class Picky:
    """A notify action that keeps what it is called with, and can fail."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.calls: list[dict[str, Any]] = []
        # What it cannot make sense of, as LaMetric and Pushover, which have other priorities.
        self.rejects: dict[str, Any] | None = URGENT
        self.online = True
        hass.services.async_register("notify", "phone", self._call)

    async def _call(self, call: ServiceCall) -> None:
        self.calls.append(dict(call.data))
        if not self.online:
            raise HomeAssistantError("no internet")
        if self.rejects and self.rejects.items() <= call.data["data"].items():
            raise ValueError("'high' is not a valid priority")


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING and record.name.startswith("custom_components.lifeboat")]


async def test_an_action_that_rejects_the_urgent_data_gets_the_message_without(hass: HomeAssistant, outbox: Outbox, world: World, caplog: pytest.LogCaptureFixture) -> None:
    phone = Picky(hass)
    outbox.send("sink", PLAIN, urgent=URGENT)
    await hass.async_block_till_done()
    assert phone.calls == [WITH_URGENT, PLAIN]
    assert outbox.stored()["pending_by_slot"] == {}
    assert warnings(caplog) == []


async def test_a_failure_that_was_not_about_the_urgent_data(hass: HomeAssistant, standby: MockConfigEntry, outbox: Outbox, world: World, caplog: pytest.LogCaptureFixture) -> None:
    phone = Picky(hass)
    phone.online, phone.rejects = False, None
    outbox.send("sink", PLAIN, urgent=URGENT)
    await hass.async_block_till_done()
    await world.advance(hass, 60)
    assert phone.calls == [WITH_URGENT, PLAIN] * 2
    assert len(warnings(caplog)) == 1 and "no internet" in warnings(caplog)[0]
    # The urgent data is not given up on, not even by a restart.
    outbox.send(OUTAGE, message("down"), replace=True)
    await standby.runtime_data.async_heartbeat()
    await restart(hass, standby)
    phone.calls.clear()
    phone.online = True
    await world.advance(hass, 60)
    assert sorted(phone.calls, key=lambda call: call["title"]) == [message("down"), WITH_URGENT]


async def test_after_a_timeout_there_is_no_second_try_right_away(hass: HomeAssistant, outbox: Outbox, world: World) -> None:
    phone = Slow(hass, "phone")
    outbox.send("sink", PLAIN, urgent=URGENT)
    # Past the limit on the call.
    await world.advance(hass, 60)
    assert (phone.calls, phone.canceled) == (1, 1)
    # Past the pause.
    await world.advance(hass, 60)
    assert phone.calls == 2
