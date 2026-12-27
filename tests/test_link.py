"""Tests for the primary's link to the standby."""

import asyncio
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import instance_id
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, MockUser, async_fire_time_changed

from custom_components.lifeboat.const import DOMAIN
from custom_components.lifeboat.link import HelloInfo, StandbyError, StandbyLink, StandbyUnavailable

from .fake_standby import HA_VERSION, LIFEBOAT_VERSION, TOKEN, FakeStandby, Pauses, until


async def set_up(hass: HomeAssistant, entry: MockConfigEntry) -> StandbyLink:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data.link


@pytest.fixture
async def link(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby) -> StandbyLink:
    """A primary that is connected and has sent its first heartbeat."""
    link = await set_up(hass, primary_entry)
    await until(lambda: "heartbeat" in server.types())
    return link


async def later(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def reconnect(server: FakeStandby, pauses: Pauses) -> None:
    """Drop the connection, and end the delay before the next attempt once the link has noticed."""
    await server.drop()
    await until(lambda: pauses.lengths[-1:] == [5])
    await pauses.end()


def issue(hass: HomeAssistant, issue_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def reauth_flows(hass: HomeAssistant) -> list[dict[str, Any]]:
    return [flow for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN) if flow["context"]["source"] == "reauth"]


async def test_hello_then_a_heartbeat_every_30_s(hass: HomeAssistant, link: StandbyLink, server: FakeStandby, pauses: Pauses) -> None:
    hello = server.received[0]
    del hello["id"]
    assert hello.pop("primary_id") == await instance_id.async_get(hass)
    assert hello == {"type": "lifeboat/hello", "protocol": 1, "primary_name": "noir", "primary_host": "primary.test", "primary_port": 8123, "router_host": "router.test"}
    assert link.connected
    assert link.info == HelloInfo(protocol=1, matter_fabric="0000000000000ABC", matter_label="Lifeboat", ha_version=HA_VERSION, lifeboat_version=LIFEBOAT_VERSION)
    for count in (2, 3):
        await pauses.end()
        await until(lambda: server.types().count("heartbeat") == count)
    # The link pauses once it has the reply, which is later than when the standby has the heartbeat.
    await until(lambda: len(pauses.lengths) == 3)
    assert pauses.lengths == [30, 30, 30]


async def test_optional_fields_of_hello_have_defaults(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby) -> None:
    server.replies["lifeboat/hello"] = {"protocol": 1}
    hass.config_entries.async_update_entry(primary_entry, data={**primary_entry.data, "router_host": ""})
    link = await set_up(hass, primary_entry)
    await until(lambda: link.connected)
    assert link.info == HelloInfo(protocol=1, matter_fabric=None, matter_label=None, homekit_controller=None, homekit_key=None, homekit_error=None, ha_version=None, lifeboat_version=None)
    assert "router_host" not in server.received[0]


async def test_hello_has_what_homekit_accessories_know_the_standby_by(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby) -> None:
    server.replies["lifeboat/hello"] = {"protocol": 1, "homekit_controller": "c-1", "homekit_key": "0a0b"}
    link = await set_up(hass, primary_entry)
    await until(lambda: link.connected)
    assert (link.info.homekit_controller, link.info.homekit_key, link.info.homekit_error) == ("c-1", "0a0b", None)


async def test_hello_can_say_why_there_is_no_identity(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby) -> None:
    server.replies["lifeboat/hello"] = {"protocol": 1, "homekit_controller": None, "homekit_key": None, "homekit_error": "The disk is full"}
    link = await set_up(hass, primary_entry)
    await until(lambda: link.connected)
    assert (link.info.homekit_controller, link.info.homekit_error) == (None, "The disk is full")


async def test_reconnect_delays(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/hello"] = "not_standby"
    link = await set_up(hass, primary_entry)
    for _ in range(6):
        await pauses.end()
    await until(lambda: len(pauses.lengths) == 7)
    assert pauses.lengths == [5, 10, 20, 40, 60, 60, 60]
    assert not link.connected

    server.replies["lifeboat/hello"] = {"protocol": 1}
    await pauses.end()
    await until(lambda: link.connected)
    # The delay starts over after a successful hello.
    pauses.lengths.clear()
    await server.drop()
    await until(lambda: pauses.lengths[-1:] == [5])
    assert not link.connected


@pytest.mark.parametrize("code", ["not_standby", "unknown_command"])
async def test_a_standby_without_the_role_is_retried(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses, code: str) -> None:
    server.replies["lifeboat/hello"] = code
    await set_up(hass, primary_entry)
    await pauses.end()
    await until(lambda: server.connections == 2)
    assert not reauth_flows(hass)


@pytest.mark.parametrize("hangs", [False, True])
async def test_setup_does_not_wait_for_the_standby(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, hangs: bool) -> None:
    if hangs:
        server.silent_auth = True
    else:
        await server.close()
    async with asyncio.timeout(1):
        link = await set_up(hass, primary_entry)
    assert primary_entry.state is ConfigEntryState.LOADED
    assert not link.connected and link.info is None
    with pytest.raises(StandbyUnavailable):
        await link.call("lifeboat/test")
    async with asyncio.timeout(1):
        assert await hass.config_entries.async_unload(primary_entry.entry_id)


async def test_unreachable_for_10_minutes_is_an_issue(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/hello"] = "not_standby"
    link = await set_up(hass, primary_entry)
    await later(hass, 590)
    assert issue(hass, "standby_unreachable") is None
    await later(hass, 601)
    assert issue(hass, "standby_unreachable").severity is ir.IssueSeverity.WARNING

    server.replies["lifeboat/hello"] = {"protocol": 1}
    await pauses.end()
    await until(lambda: link.connected)
    assert issue(hass, "standby_unreachable") is None
    # Connected, so no amount of waiting raises it; the count starts when the connection is lost.
    await later(hass, 601)
    assert issue(hass, "standby_unreachable") is None
    await server.drop()
    await until(lambda: not link.connected)
    await later(hass, 601)
    assert issue(hass, "standby_unreachable") is not None


async def test_a_standby_that_watches_another_server_is_an_issue(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    """It can be reached, so that is not what the user is told."""
    server.replies["lifeboat/hello"] = "other_primary"
    link = await set_up(hass, primary_entry)
    await until(lambda: issue(hass, "other_primary"))
    assert issue(hass, "other_primary").severity is ir.IssueSeverity.ERROR
    await later(hass, 601)
    assert issue(hass, "standby_unreachable") is None
    assert not link.connected and "heartbeat" not in server.types()

    # Then it cannot be reached any more.
    server.replies["lifeboat/hello"] = "not_standby"
    await pauses.end()
    await until(lambda: len(pauses.lengths) == 2)
    await later(hass, 601)
    assert (issue(hass, "other_primary"), issue(hass, "standby_unreachable") is None) == (None, False)

    server.replies["lifeboat/hello"] = "other_primary"
    await pauses.end()
    await until(lambda: issue(hass, "other_primary"))
    assert issue(hass, "standby_unreachable") is None
    server.replies["lifeboat/hello"] = {"protocol": 1}
    await pauses.end()
    await until(lambda: link.connected)
    assert issue(hass, "other_primary") is None


async def test_a_replaced_primary_learns_of_it(hass: HomeAssistant, link: StandbyLink, server: FakeStandby, pauses: Pauses) -> None:
    server.replies |= {"lifeboat/heartbeat": "other_primary", "lifeboat/hello": "other_primary"}
    await pauses.end()
    await until(lambda: issue(hass, "other_primary"))
    assert not link.connected


async def test_without_an_id_the_standby_is_told_the_rest(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby) -> None:
    with patch("custom_components.lifeboat.link.instance_id.async_get", side_effect=OSError):
        link = await set_up(hass, primary_entry)
        await until(lambda: link.connected)
    assert "primary_id" not in server.received[0]


async def test_stopping_home_assistant_says_goodbye(hass: HomeAssistant, link: StandbyLink, server: FakeStandby) -> None:
    async with asyncio.timeout(2):
        await hass.async_stop()
    assert server.types() == ["hello", "free_radio", "heartbeat", "goodbye"]
    assert not link.connected


async def test_unload_says_goodbye_and_clears_up(hass: HomeAssistant, primary_entry: MockConfigEntry, link: StandbyLink, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/hello"] = {"protocol": 2}
    await reconnect(server, pauses)
    await until(lambda: issue(hass, "protocol_mismatch") and server.types().count("heartbeat") == 2)
    assert await hass.config_entries.async_unload(primary_entry.entry_id)
    assert server.types()[-1] == "goodbye"
    assert issue(hass, "protocol_mismatch") is None
    connections = server.connections
    await later(hass, 3600)
    await asyncio.sleep(0.05)
    assert server.connections == connections
    assert server.types()[-1] == "goodbye"
    assert issue(hass, "standby_unreachable") is None


async def test_removing_the_entry_clears_the_issues(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby) -> None:
    server.replies["lifeboat/hello"] = "not_standby"
    await set_up(hass, primary_entry)
    await later(hass, 601)
    assert issue(hass, "standby_unreachable") is not None
    await hass.config_entries.async_remove(primary_entry.entry_id)
    assert issue(hass, "standby_unreachable") is None


async def test_no_heartbeat_follows_the_goodbye(hass: HomeAssistant, link: StandbyLink, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/goodbye"] = None
    await until(lambda: pauses.waiting)
    stopping = hass.async_create_task(link.stop())
    await until(lambda: server.types()[-1] == "goodbye")
    # The next one is due while the goodbye is still on its way.
    if pauses.waiting:
        await pauses.end()
    await asyncio.sleep(0.05)
    assert server.types()[-1] == "goodbye"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    await stopping


async def test_goodbye_is_given_up_after_5_s(hass: HomeAssistant, link: StandbyLink, server: FakeStandby) -> None:
    server.replies["lifeboat/goodbye"] = None
    stopping = hass.async_create_task(link.stop())
    await until(lambda: server.types()[-1] == "goodbye")
    assert not stopping.done()
    # Less than the limit, because closing the socket has to fit in it too.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    async with asyncio.timeout(2):
        await stopping


async def test_call(link: StandbyLink, server: FakeStandby) -> None:
    server.replies["lifeboat/adopt_matter"] = {"node_id": 7}
    assert await link.call("lifeboat/adopt_matter", timeout=300, token="123") == {"node_id": 7}
    sent = server.received[-1]
    del sent["id"]
    assert sent == {"type": "lifeboat/adopt_matter", "token": "123"}

    server.replies["lifeboat/test"] = "boom"
    with pytest.raises(StandbyError) as error:
        await link.call("lifeboat/test")
    assert (error.value.code, error.value.message) == ("boom", "refused: boom")
    assert link.connected


async def test_a_call_times_out(hass: HomeAssistant, link: StandbyLink, server: FakeStandby) -> None:
    server.replies["lifeboat/test"] = None
    call = hass.async_create_task(link.call("lifeboat/test"))
    await until(lambda: server.types()[-1] == "test")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    with pytest.raises(StandbyUnavailable):
        await call


async def test_heartbeats_continue_during_a_long_call(hass: HomeAssistant, link: StandbyLink, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/adopt_matter"] = None
    call = hass.async_create_task(link.call("lifeboat/adopt_matter", timeout=300))
    await until(lambda: server.types()[-1] == "adopt_matter")
    await pauses.end()
    await until(lambda: server.types()[-1] == "heartbeat")
    assert not call.done()
    await server.drop()
    async with asyncio.timeout(1):
        with pytest.raises(StandbyUnavailable):
            await call


async def test_stopping_fails_calls_in_flight(hass: HomeAssistant, link: StandbyLink, server: FakeStandby) -> None:
    server.replies["lifeboat/test"] = None
    call = hass.async_create_task(link.call("lifeboat/test", timeout=300))
    await until(lambda: server.types()[-1] == "test")
    async with asyncio.timeout(1):
        await link.stop()
        with pytest.raises(StandbyUnavailable):
            await call
    with pytest.raises(StandbyUnavailable):
        await link.call("lifeboat/test")
    assert server.types()[-1] == "goodbye"


async def test_not_paired_sends_hello_again(link: StandbyLink, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/heartbeat"] = "not_paired"
    await pauses.end()
    await until(lambda: server.types() == ["hello", "free_radio", "heartbeat", "heartbeat", "hello", "free_radio"])
    server.replies["lifeboat/heartbeat"] = {}
    await pauses.end()
    await until(lambda: len(server.types()) == 7)
    assert server.types()[-1] == "heartbeat"
    assert server.connections == 1
    assert pauses.lengths[:2] == [30, 30]


@pytest.mark.parametrize("reply", ["not_standby", None])
async def test_a_failed_heartbeat_reconnects(hass: HomeAssistant, link: StandbyLink, server: FakeStandby, pauses: Pauses, reply: str | None) -> None:
    server.replies["lifeboat/heartbeat"] = reply
    await pauses.end()
    await until(lambda: server.types().count("heartbeat") == 2)
    if reply is None:
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await until(lambda: pauses.lengths[-1] == 5)
    assert not link.connected
    server.replies["lifeboat/heartbeat"] = {}
    await pauses.end()
    await until(lambda: link.connected)
    assert server.connections == 2


async def test_a_rejected_token_starts_reauth_and_waits_an_hour(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    server.token = "another"
    link = await set_up(hass, primary_entry)
    await until(lambda: reauth_flows(hass) and pauses.lengths)
    await later(hass, 60)
    await asyncio.sleep(0.05)
    assert server.connections == 1
    assert pauses.lengths == [3600]
    assert not link.connected

    # Still rejected an hour later: one more attempt, and no second flow beside the open one.
    await pauses.end()
    await until(lambda: len(pauses.lengths) == 2)
    assert server.connections == 2
    assert pauses.lengths == [3600, 3600]
    assert len(reauth_flows(hass)) == 1

    server.token = TOKEN
    result = await hass.config_entries.flow.async_configure(reauth_flows(hass)[0]["flow_id"], {"token": TOKEN})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    await until(lambda: primary_entry.runtime_data.link.connected)


async def test_reauth_is_asked_again_after_an_abandoned_reconfigure(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    server.token = "another"
    # An open reconfigure form keeps Home Assistant from starting a reauth flow.
    form = await primary_entry.start_reconfigure_flow(hass)
    await set_up(hass, primary_entry)
    await until(lambda: pauses.lengths)
    assert not reauth_flows(hass)
    hass.config_entries.flow.async_abort(form["flow_id"])
    await pauses.end()
    await until(lambda: reauth_flows(hass))


async def test_a_token_that_becomes_valid_again_reconnects(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    server.token = "another"
    link = await set_up(hass, primary_entry)
    await until(lambda: pauses.lengths)
    await until(lambda: reauth_flows(hass))
    server.token = TOKEN
    await pauses.end()
    await until(lambda: link.connected and "heartbeat" in server.types())
    # Nothing is left to sign in to, so neither the flow nor its repair issue stays.
    assert not reauth_flows(hass)
    assert ir.async_get(hass).async_get_issue("homeassistant", f"config_entry_reauth_{DOMAIN}_{primary_entry.entry_id}") is None


async def test_a_protocol_mismatch_keeps_only_heartbeats(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/hello"] = {"protocol": 2}
    link = await set_up(hass, primary_entry)
    await until(lambda: "heartbeat" in server.types())
    assert link.connected
    assert issue(hass, "protocol_mismatch").severity is ir.IssueSeverity.ERROR
    with pytest.raises(StandbyError) as error:
        await link.call("lifeboat/test")
    assert error.value.code == "protocol"
    await pauses.end()
    await until(lambda: server.types().count("heartbeat") == 2)
    assert "test" not in server.types()

    server.replies["lifeboat/hello"] = {"protocol": 1}
    await reconnect(server, pauses)
    await until(lambda: link.info.protocol == 1)
    assert issue(hass, "protocol_mismatch") is None
    await link.call("lifeboat/test")


async def test_on_connected(hass: HomeAssistant, link: StandbyLink, server: FakeStandby, pauses: Pauses, caplog: pytest.LogCaptureFixture) -> None:
    connected: list[bool] = []
    removed: list[bool] = []

    def broken() -> None:
        raise ValueError("broken callback")

    link.on_connected(broken)
    link.on_connected(lambda: connected.append(link.connected))
    link.on_connected(lambda: removed.append(True))()
    await reconnect(server, pauses)
    await until(lambda: server.types().count("heartbeat") == 2)
    assert connected == [True]
    assert not removed
    assert link.connected
    assert [record for record in caplog.records if record.levelno == logging.ERROR and record.exc_info and "broken callback" in str(record.exc_info[1])]


async def test_refresh_asks_again_who_the_standby_is(link: StandbyLink, server: FakeStandby) -> None:
    connected: list[bool] = []
    link.on_connected(lambda: connected.append(True))
    server.replies["lifeboat/hello"] = {"protocol": 1, "matter_label": "Cabin"}
    assert (await link.refresh()).matter_label == "Cabin"
    assert link.info.matter_label == "Cabin"
    first, second = [{key: value for key, value in message.items() if key != "id"} for message in server.received if message["type"] == "lifeboat/hello"]
    assert first == second
    assert connected == []


# What the standby says about its alerts.

ROUTER = "The router address does not answer"
PHONE = "The action notify.phone does not exist"
MINUTES = 60


class Heartbeats:
    """Lets the primary's clock run, and has it send a heartbeat whenever the test wants one."""

    def __init__(self, hass: HomeAssistant, server: FakeStandby, pauses: Pauses) -> None:
        self.hass = hass
        self.server = server
        self.pauses = pauses
        self.now = 1000.0

    async def after(self, seconds: float, *problems: Any) -> list[str] | None:
        """Let time pass, then have the standby answer a heartbeat with these problems. Returns those the user is told about."""
        self.now += seconds
        return await self.answered({"alert_problems": list(problems)})

    async def answered(self, reply: dict[str, Any]) -> list[str] | None:
        self.server.replies["lifeboat/heartbeat"] = reply
        await until(lambda: self.pauses.waiting)
        paused = len(self.pauses.lengths)
        await self.pauses.end()
        # The link pauses again once it has dealt with the reply.
        await until(lambda: len(self.pauses.lengths) > paused)
        found = issue(self.hass, "alert_not_ready")
        return found and [line.removeprefix("- ") for line in found.translation_placeholders["problems"].splitlines()]


@pytest.fixture
def heartbeats(hass: HomeAssistant, server: FakeStandby, pauses: Pauses):
    heartbeats = Heartbeats(hass, server, pauses)
    with patch("custom_components.lifeboat.link.monotonic", lambda: heartbeats.now):
        yield heartbeats


async def test_a_problem_with_the_alerts_is_reported_once_it_has_lasted(hass: HomeAssistant, heartbeats: Heartbeats, link: StandbyLink) -> None:
    assert await heartbeats.after(30, ROUTER) is None
    for _ in range(14):
        assert await heartbeats.after(1 * MINUTES, ROUTER) is None
    assert await heartbeats.after(1 * MINUTES, ROUTER) == [ROUTER]
    found = issue(hass, "alert_not_ready")
    assert (found.severity, found.is_fixable) == (ir.IssueSeverity.WARNING, False)
    # One that has only just come up is not listed yet.
    assert await heartbeats.after(1 * MINUTES, ROUTER, PHONE) == [ROUTER]
    for _ in range(14):
        await heartbeats.after(1 * MINUTES, ROUTER, PHONE)
    assert await heartbeats.after(1 * MINUTES, ROUTER, PHONE) == [ROUTER, PHONE]
    assert await heartbeats.after(30, PHONE) == [PHONE]
    # It goes at once.
    assert await heartbeats.after(30) is None


async def test_a_problem_with_the_alerts_that_comes_and_goes_is_not_reported(heartbeats: Heartbeats, link: StandbyLink) -> None:
    for _ in range(5):
        assert await heartbeats.after(10 * MINUTES, ROUTER) is None
        assert await heartbeats.after(4 * MINUTES, PHONE) is None
        assert await heartbeats.after(30) is None


async def test_an_older_standby_says_nothing_about_its_alerts(heartbeats: Heartbeats, link: StandbyLink) -> None:
    for _ in range(5):
        heartbeats.now += 5 * MINUTES
        assert await heartbeats.answered({}) is None


async def test_a_standby_that_cannot_tell_for_a_while_neither_raises_nor_hides_a_problem(heartbeats: Heartbeats, link: StandbyLink, server: FakeStandby, pauses: Pauses) -> None:
    await heartbeats.after(30, ROUTER)
    await heartbeats.after(10 * MINUTES, ROUTER)
    # As while it is starting.
    heartbeats.now += 6 * MINUTES
    assert await heartbeats.answered({}) is None
    assert await heartbeats.after(1 * MINUTES, ROUTER) == [ROUTER]
    await reconnect(server, pauses)
    heartbeats.now += 2 * MINUTES
    assert await heartbeats.answered({}) == [ROUTER]
    assert await heartbeats.after(30, ROUTER) == [ROUTER]
    # One that has not said anything for long, as after going back to an older version, is not taken at its last word.
    heartbeats.now += 15 * MINUTES
    assert await heartbeats.answered({}) is None


async def test_after_a_long_silence_a_problem_with_the_alerts_counts_anew(heartbeats: Heartbeats, link: StandbyLink) -> None:
    await heartbeats.after(30, PHONE)
    assert await heartbeats.after(3600, PHONE) is None
    assert await heartbeats.after(14 * MINUTES, PHONE) is None
    assert await heartbeats.after(1 * MINUTES, PHONE) == [PHONE]


@pytest.mark.parametrize("problems", ["text", {"a": 1}, 7, None])
async def test_problems_with_the_alerts_in_an_unknown_form_are_ignored(heartbeats: Heartbeats, link: StandbyLink, server: FakeStandby, problems: Any) -> None:
    for _ in range(4):
        heartbeats.now += 10 * MINUTES
        assert await heartbeats.answered({"alert_problems": problems}) is None
    await heartbeats.after(30, ROUTER, 7, None)
    await heartbeats.after(14 * MINUTES, ROUTER, 7, None)
    assert await heartbeats.after(1 * MINUTES, ROUTER, 7, None) == [ROUTER]
    assert server.connections == 1


async def test_unloading_clears_the_issue_about_the_alerts(hass: HomeAssistant, heartbeats: Heartbeats, link: StandbyLink, primary_entry: MockConfigEntry) -> None:
    await heartbeats.after(30, ROUTER)
    await heartbeats.after(14 * MINUTES, ROUTER)
    assert await heartbeats.after(1 * MINUTES, ROUTER) == [ROUTER]
    assert await hass.config_entries.async_unload(primary_entry.entry_id)
    assert issue(hass, "alert_not_ready") is None


async def test_an_incompatible_standby_still_reports_problems_with_its_alerts(hass: HomeAssistant, heartbeats: Heartbeats, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/hello"] = {"protocol": 2}
    await set_up(hass, primary_entry)
    await until(lambda: pauses.lengths)
    await heartbeats.after(30, ROUTER)
    await heartbeats.after(14 * MINUTES, ROUTER)
    assert await heartbeats.after(1 * MINUTES, ROUTER) == [ROUTER]


async def send_test_alert(hass: HomeAssistant, context: Context | None = None) -> None:
    await hass.services.async_call(DOMAIN, "send_test_alert", {}, blocking=True, context=context)


async def test_send_test_alert(hass: HomeAssistant, link: StandbyLink, server: FakeStandby, hass_read_only_user: MockUser) -> None:
    with pytest.raises(Unauthorized):
        await send_test_alert(hass, Context(user_id=hass_read_only_user.id))
    assert "test_alert" not in server.types()
    await send_test_alert(hass)
    assert server.types().count("test_alert") == 1


@pytest.mark.parametrize(
    ("reply", "reason"),
    [("test_alert_failed", "refused: test_alert_failed"), ("unknown_command", "Update Lifeboat on the standby"), (None, "The standby did not answer in time")],
    ids=["not accepted", "older standby", "no answer"],
)
async def test_send_test_alert_fails_with_the_reason(hass: HomeAssistant, link: StandbyLink, server: FakeStandby, reply: str | None, reason: str) -> None:
    server.replies["lifeboat/test_alert"] = reply
    sending = asyncio.create_task(send_test_alert(hass))
    await until(lambda: "test_alert" in server.types())
    if reply is None:
        # The standby itself allows each action 60 s.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=65))
        await asyncio.sleep(0.05)
        assert not sending.done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=76))
    with pytest.raises(HomeAssistantError) as error:
        await sending
    assert (error.value.translation_key, error.value.translation_placeholders) == ("test_alert_failed", {"reason": reason})


async def test_send_test_alert_without_a_connection(hass: HomeAssistant, link: StandbyLink, server: FakeStandby) -> None:
    await server.drop()
    await until(lambda: not link.connected)
    with pytest.raises(HomeAssistantError) as error:
        await send_test_alert(hass)
    assert error.value.translation_placeholders == {"reason": "Not connected to the standby"}


async def test_send_test_alert_on_a_standby(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    with pytest.raises(HomeAssistantError) as error:
        await send_test_alert(hass)
    assert error.value.translation_key == "not_primary"
