"""Tests for the delivery of several messages at a time. That of a single one is tested with the alerts, in test_watch.py."""

import asyncio
import logging
import signal
import socket
from contextlib import suppress
from typing import Any
from unittest.mock import Mock, patch

import aiohttp
import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.file import WriteError
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from custom_components.lifeboat.outbox import OUTAGE, Outbox

from .conftest import World
from .fake_standby import until
from .test_watch import Push, add_phone, notify_through, titles

PLAIN = {"title": "on", "message": "text", "data": {"url": "/lifeboat"}}
URGENT = {"priority": "high"}
WITH_URGENT = {**PLAIN, "data": {"url": "/lifeboat", "priority": "high"}}


@pytest.fixture
def outbox(standby: MockConfigEntry) -> Outbox:
    return standby.runtime_data.outbox


def message(title: str) -> dict[str, Any]:
    return {"title": title, "message": "text"}


class Slow:
    """A notify action that takes its time: a call lasts until the test lets it go. If it is canceled, it can raise another error instead."""

    def __init__(self, hass: HomeAssistant, name: str, error: Exception | None = None) -> None:
        self.error = error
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
            if self.error:
                raise self.error from None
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


async def test_a_disk_that_cannot_be_written_holds_up_no_message(hass: HomeAssistant, outbox: Outbox, caplog: pytest.LogCaptureFixture) -> None:
    """Home Assistant 2027.1 raises that, and earlier versions only log it."""
    slow = Slow(hass, "phone")
    outbox.send("sink", message("sink on"))
    outbox.send("sink", message("sink off"))
    with patch("homeassistant.helpers.storage.Store.async_save", side_effect=WriteError("No space left on device")):
        slow.go.set()
        await until(lambda: slow.accepted == ["sink on", "sink off"])
    assert "No space left on device" in caplog.text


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


async def test_an_alarm_whose_delivery_has_ended_goes_out_with_the_next_one(hass: HomeAssistant, outbox: Outbox) -> None:
    push = Push(hass, "phone")
    outbox.send("sink", message("on"), unless_pending=True)
    outbox.stop()
    await asyncio.sleep(0)
    push.reachable = True
    outbox.send("sink", message("on"), unless_pending=True)
    await hass.async_block_till_done()
    assert push.delivered == ["on"]
    assert outbox.stored()["pending_by_slot"] == {}


async def test_an_action_that_cancels_its_own_call_is_tried_again_like_any_other(hass: HomeAssistant, outbox: Outbox, world: World, caplog: pytest.LogCaptureFixture) -> None:
    calls: list[dict[str, Any]] = []

    async def cancels(call: ServiceCall) -> None:
        calls.append(dict(call.data))
        if len(calls) < 4:
            raise asyncio.CancelledError

    hass.services.async_register("notify", "phone", cancels)
    outbox.send("sink", PLAIN, urgent=URGENT)
    for count in (1, 2, 3, 4, 4):
        await hass.async_block_till_done()
        assert calls == [WITH_URGENT] * count
        await world.advance(hass, 60)
    assert outbox.stored()["pending_by_slot"] == {}
    assert len(warnings(caplog)) == 1 and "CancelledError" in warnings(caplog)[0]


# What a notify action makes of being canceled from outside.
AS_IT_IS_OR_AS_AN_ERROR = pytest.mark.parametrize("error", [None, HomeAssistantError("canceled")], ids=["as it is", "as another error"])


@AS_IT_IS_OR_AS_AN_ERROR
async def test_unloading_ends_a_call_and_its_delivery(hass: HomeAssistant, standby: MockConfigEntry, outbox: Outbox, world: World, error: Exception | None) -> None:
    phone = Slow(hass, "phone", error)
    outbox.send(OUTAGE, message("down"), replace=True)
    outbox.send("sink", PLAIN, urgent=URGENT)
    assert await hass.config_entries.async_unload(standby.entry_id)
    assert (phone.calls, phone.canceled) == (2, 2)
    assert not [task for task in asyncio.all_tasks() if task.get_name().startswith("lifeboat notify.")]
    phone.go.set()
    await world.advance(hass, 60)
    assert (phone.calls, phone.accepted) == (2, [])


@AS_IT_IS_OR_AS_AN_ERROR
async def test_a_replaced_call_is_not_tried_again(hass: HomeAssistant, outbox: Outbox, world: World, error: Exception | None) -> None:
    phone = Slow(hass, "phone", error)
    outbox.send(OUTAGE, message("down"), replace=True)
    outbox.send(OUTAGE, message("back"), replace=True)
    await asyncio.sleep(0)
    phone.go.set()
    await until(lambda: phone.accepted)
    await world.advance(hass, 60)
    assert (phone.calls, phone.accepted) == (2, ["back"])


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


async def test_a_push_service_that_cannot_be_reached_is_no_rejection(hass: HomeAssistant, standby: MockConfigEntry, outbox: Outbox, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    add_phone(hass, "https://push.test/secret-path")
    calls = async_mock_service(hass, "notify", "mobile_app_pixel_9")
    notify_through(hass, standby, "notify.mobile_app_pixel_9")
    # As when the first lookup has to do without the DNS server that ran on the primary.
    answers = [False, True, True]

    async def tcp_open(host: str, port: int) -> bool:
        return answers.pop(0)

    monkeypatch.setattr("custom_components.lifeboat.outbox.tcp_open", tcp_open)
    outbox.send("sink", PLAIN, urgent=URGENT)
    await hass.async_block_till_done()
    assert not calls
    await world.advance(hass, 60)
    assert [call.data for call in calls] == [WITH_URGENT]
    # One check for each attempt.
    assert answers == [True]


def caused_by(cause: Exception) -> HomeAssistantError:
    """What an integration makes of the error of its library, which has an error of its own for that of the connection."""
    library = RuntimeError("could not send")
    library.__cause__ = cause
    error = HomeAssistantError("could not notify")
    error.__cause__ = library
    return error


def in_a_loop(*errors: Exception) -> Exception:
    """The first of these errors, each caused by the next and the last by the first."""
    for error, cause in zip(errors, (*errors[1:], errors[0]), strict=True):
        error.__cause__ = cause
    return errors[0]


@pytest.fixture
def within_seconds():
    """Interrupt a loop without an await, which no timeout of asyncio could end."""

    def interrupt(*_: Any) -> None:
        raise AssertionError("This would have gone on forever")

    previous = signal.signal(signal.SIGALRM, interrupt)
    signal.setitimer(signal.ITIMER_REAL, 5)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, previous)


NOT_CONNECTED = aiohttp.ClientConnectorError(Mock(), OSError("no route to host"))
REJECTED = aiohttp.ClientResponseError(Mock(), (), status=400)


@pytest.mark.parametrize(
    ("error", "rejection"),
    [
        (NOT_CONNECTED, False),
        (caused_by(NOT_CONNECTED), False),
        (caused_by(ConnectionRefusedError()), False),
        (caused_by(socket.gaierror()), False),
        (TimeoutError(), False),
        (caused_by(TimeoutError()), False),
        (REJECTED, True),
        (caused_by(REJECTED), True),
        # It may have been the data that made the other side hang up.
        (caused_by(aiohttp.ServerDisconnectedError()), True),
        (in_a_loop(HomeAssistantError("itself")), True),
        (in_a_loop(HomeAssistantError("a"), RuntimeError("b")), True),
        (in_a_loop(HomeAssistantError("a"), RuntimeError("b"), ConnectionRefusedError()), False),
    ],
)
@pytest.mark.usefixtures("within_seconds")
async def test_the_message_goes_without_the_urgent_data_only_if_that_may_be_the_reason(hass: HomeAssistant, outbox: Outbox, world: World, error: Exception, rejection: bool) -> None:
    calls: list[dict[str, Any]] = []

    async def failing(call: ServiceCall) -> None:
        calls.append(dict(call.data))
        if len(calls) == 1:
            raise error

    hass.services.async_register("notify", "phone", failing)
    outbox.send("sink", PLAIN, urgent=URGENT)
    await hass.async_block_till_done()
    assert calls == ([WITH_URGENT, PLAIN] if rejection else [WITH_URGENT])
    await world.advance(hass, 60)
    assert calls == [WITH_URGENT, PLAIN if rejection else WITH_URGENT]


@AS_IT_IS_OR_AS_AN_ERROR
async def test_after_a_timeout_there_is_no_second_try_right_away(hass: HomeAssistant, outbox: Outbox, world: World, error: Exception | None) -> None:
    phone = Slow(hass, "phone", error)
    outbox.send("sink", PLAIN, urgent=URGENT)
    # Past the limit on the call.
    await world.advance(hass, 60)
    assert (phone.calls, phone.canceled) == (1, 1)
    # Past the pause.
    await world.advance(hass, 60)
    assert phone.calls == 2
