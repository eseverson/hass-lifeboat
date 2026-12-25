"""Tests for the standby's loop, alerts and sensor."""

import asyncio
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import Mock, patch

import pytest
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CoreState, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_capture_events, async_fire_time_changed, async_mock_service

from custom_components.lifeboat.outage import Status
from custom_components.lifeboat.watch import async_get_watcher, tcp_open

from .conftest import HELLO, World
from .fake_standby import until

SENSOR = "binary_sensor.lifeboat_primary"
LINK = {"url": "/lifeboat", "clickAction": "/lifeboat"}


@pytest.fixture
def phone(hass: HomeAssistant) -> list[ServiceCall]:
    return async_mock_service(hass, "notify", "phone")


@pytest.fixture
async def paired(primary) -> Any:
    """A primary that has said hello and sent one heartbeat, at 16:05 local time."""
    await primary(HELLO)
    await primary("lifeboat/heartbeat")
    return primary


def titles(calls: list[ServiceCall]) -> list[str]:
    return [call.data["title"] for call in calls]


async def go_down(hass: HomeAssistant, world: World, seconds: float = 180) -> None:
    world.open_hosts.discard("primary.test")
    await world.advance(hass, seconds)


async def test_sensor_is_unknown_until_the_first_heartbeat(hass: HomeAssistant, primary, world: World, phone) -> None:
    await primary(HELLO)
    assert hass.states.get(SENSOR).state == "unknown"
    await go_down(hass, world, 99999)
    assert not phone


async def test_the_first_heartbeat_changes_the_sensor_once(hass: HomeAssistant, primary) -> None:
    """Never on without since when, although the takeover hears of the heartbeat first."""
    await primary(HELLO)
    changes = async_capture_events(hass, EVENT_STATE_CHANGED)
    await primary("lifeboat/heartbeat")
    assert [set(event.data["new_state"].attributes) >= {"since"} for event in changes if event.data["entity_id"] == SENSOR] == [True]


async def test_the_standby_is_only_found_once_it_is_ready(hass: HomeAssistant, world: World) -> None:
    """Unless the caller asks for one that is starting: then the primary must not get an answer yet, but the takeover may have begun."""
    entry = MockConfigEntry(domain="lifeboat", data={"role": "standby"}, options={"notify_actions": ["notify.phone"]})
    entry.add_to_hass(hass)
    found = []

    async def add_page(*_: object) -> None:
        found.append((async_get_watcher(hass), async_get_watcher(hass, starting=True)))

    with patch("custom_components.lifeboat._async_add_page", add_page):
        assert await hass.config_entries.async_setup(entry.entry_id)
    watcher = entry.runtime_data
    assert found == [(None, watcher)]
    assert async_get_watcher(hass) is async_get_watcher(hass, starting=True) is watcher
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert async_get_watcher(hass, starting=True) is None


async def test_down_and_back(hass: HomeAssistant, paired, world: World, phone) -> None:
    state = hass.states.get(SENSOR)
    assert state.state == "on"
    assert state.attributes["device_class"] == "connectivity"
    assert state.attributes["since"].isoformat() == "2026-12-23T14:05:00+00:00"

    await go_down(hass, world, 179)
    assert not phone
    await world.advance(hass, 1)
    await world.advance(hass, 15)
    assert [call.data for call in phone] == [{"title": "noir is down", "message": "No contact since 16:05. Tap to control the essentials. Turn on Tailscale.", "data": LINK}]
    state = hass.states.get(SENSOR)
    assert state.state == "off"
    assert state.attributes["since"].isoformat() == "2026-12-23T14:05:00+00:00"

    await world.advance(hass, 3705)
    await paired("lifeboat/heartbeat")
    assert phone[1].data == {"title": "noir is back", "message": "It was down for 1 hour 5 minutes.", "data": LINK}
    assert len(phone) == 2
    state = hass.states.get(SENSOR)
    assert state.state == "on"
    assert state.attributes["since"].isoformat() == "2026-12-23T15:10:00+00:00"


async def test_message_without_an_away_hint(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone) -> None:
    hass.config_entries.async_update_entry(standby, options={"notify_actions": ["notify.phone"], "away_hint": ""})
    await go_down(hass, world)
    assert phone[0].data["message"] == "No contact since 16:05. Tap to control the essentials."


async def test_a_wall_clock_step_is_not_an_outage(hass: HomeAssistant, paired, world: World, phone) -> None:
    world.open_hosts.discard("primary.test")
    # A time sync after boot.
    world.wall += 86400
    await world.advance(hass, 30)
    assert not phone


async def test_no_router_means_no_alert(hass: HomeAssistant, paired, world: World, phone) -> None:
    world.open_hosts.clear()
    await world.advance(hass, 1000)
    assert not phone
    assert hass.states.get(SENSOR).state == "unknown"


async def test_without_a_router_host(hass: HomeAssistant, primary, world: World, phone) -> None:
    await primary({key: value for key, value in HELLO.items() if key != "router_host"})
    await primary("lifeboat/heartbeat")
    world.open_hosts.clear()
    await world.advance(hass, 180)
    assert titles(phone) == ["noir is down"]


async def test_goodbye_allows_600s(hass: HomeAssistant, paired, world: World, phone) -> None:
    await paired("lifeboat/goodbye")
    await go_down(hass, world, 599)
    assert not phone
    await world.advance(hass, 1)
    assert titles(phone) == ["noir is down"]


async def test_link_broken_and_restored(hass: HomeAssistant, paired, world: World, phone) -> None:
    await world.advance(hass, 900)
    assert hass.states.get(SENSOR).state == "on"
    await paired("lifeboat/heartbeat")
    assert [(call.data["title"], call.data["message"]) for call in phone] == [
        ("Lifeboat lost contact with noir", "noir still answers, but Lifeboat has stopped reporting. Outage alerts may not work."),
        ("Lifeboat is working again", "Contact with noir is restored."),
    ]


async def test_back_without_heartbeats(hass: HomeAssistant, paired, world: World, phone) -> None:
    await go_down(hass, world)
    world.open_hosts.add("primary.test")
    await world.advance(hass, 100)
    await world.advance(hass, 900)
    assert titles(phone) == ["noir is down", "Lifeboat lost contact with noir"]
    assert hass.states.get(SENSOR).state == "on"


async def test_reload_while_down(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    await go_down(hass, world)
    assert hass_storage["lifeboat.standby"]["data"]["status"] == "down"
    # Stored as wall-clock time: the monotonic clock means nothing after a reboot.
    assert hass_storage["lifeboat.standby"]["data"]["down_since"] == world.wall - 180

    world.mono = 5.0
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "off"
    await world.advance(hass, 700)
    assert titles(phone) == ["noir is down"]

    await paired("lifeboat/heartbeat")
    assert titles(phone) == ["noir is down", "noir is back"]
    assert phone[1].data["message"] == "It was down for 15 minutes."
    assert hass_storage["lifeboat.standby"]["data"]["down_since"] is None


async def test_restart_while_up_waits_600s(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone) -> None:
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()
    await go_down(hass, world, 599)
    assert not phone
    await world.advance(hass, 1)
    assert titles(phone) == ["noir is down"]


async def restart(hass: HomeAssistant, standby: MockConfigEntry, world: World) -> None:
    world.mono = 5.0
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()


async def test_a_stored_up_is_not_shown_as_connected(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    await restart(hass, standby, world)
    state = hass.states.get(SENSOR)
    assert state.state == "unknown" and "since" not in state.attributes
    # Only what is shown: what is stored and what is announced stay as they were.
    assert hass_storage["lifeboat.standby"]["data"]["status"] == "up"
    await paired("lifeboat/heartbeat")
    state = hass.states.get(SENSOR)
    assert state.state == "on" and state.attributes["since"].isoformat() == "2026-12-23T14:05:00+00:00"
    assert not phone


async def test_an_answering_port_is_no_heartbeat_after_a_restart(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    await restart(hass, standby, world)
    await world.advance(hass, 600)
    assert hass_storage["lifeboat.standby"]["data"]["status"] == "up"
    assert hass.states.get(SENSOR).state == "unknown"
    # The standby has now found out for itself that something is wrong, and says so.
    await world.advance(hass, 300)
    assert titles(phone) == ["Lifeboat lost contact with noir"]
    assert hass.states.get(SENSOR).state == "on"


async def test_a_primary_that_died_while_the_standby_was_off_is_shown_down(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone) -> None:
    await restart(hass, standby, world)
    await go_down(hass, world, 600)
    assert titles(phone) == ["noir is down"]
    assert hass.states.get(SENSOR).state == "off"


async def test_a_stored_broken_link_is_still_reported(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone) -> None:
    await world.advance(hass, 900)
    await restart(hass, standby, world)
    # The detector raises no second event, so what was stored has to be shown.
    assert hass.states.get(SENSOR).state == "on"
    assert standby.runtime_data.visible_status is Status.LINK_BROKEN
    assert titles(phone) == ["Lifeboat lost contact with noir"]


async def test_connected_only_while_heartbeats_arrive(hass: HomeAssistant, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    await world.advance(hass, 179)
    assert hass.states.get(SENSOR).state == "on"
    await world.advance(hass, 1)
    assert hass_storage["lifeboat.standby"]["data"]["status"] == "up"
    state = hass.states.get(SENSOR)
    assert state.state == "unknown" and "since" not in state.attributes
    await paired("lifeboat/heartbeat")
    assert hass.states.get(SENSOR).state == "on"
    assert not phone


async def test_a_dead_primary_is_not_connected_while_the_router_does_not_answer(hass: HomeAssistant, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    world.open_hosts.clear()
    await world.advance(hass, 180)
    # The detector concludes nothing without the router, and what is stored stays.
    assert hass_storage["lifeboat.standby"]["data"]["status"] == "up"
    assert hass.states.get(SENSOR).state == "unknown"
    assert not phone


async def test_a_goodbye_ends_connected_until_the_next_heartbeat(hass: HomeAssistant, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    await paired("lifeboat/goodbye")
    state = hass.states.get(SENSOR)
    assert state.state == "unknown" and "since" not in state.attributes
    assert hass_storage["lifeboat.standby"]["data"]["status"] == "up"
    await world.advance(hass, 30)
    assert hass.states.get(SENSOR).state == "unknown"
    await paired("lifeboat/heartbeat")
    assert hass.states.get(SENSOR).state == "on"
    assert not phone


async def test_state_is_saved_only_on_change(hass: HomeAssistant, paired, world: World, hass_storage: dict[str, Any]) -> None:
    del hass_storage["lifeboat.standby"]
    await paired(HELLO)
    await paired("lifeboat/heartbeat")
    await world.advance(hass, 30)
    assert "lifeboat.standby" not in hass_storage


async def test_a_failing_action_is_retried_without_stopping_the_others(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, caplog: pytest.LogCaptureFixture) -> None:
    attempts: list[ServiceCall] = []

    async def flaky(call: ServiceCall) -> None:
        attempts.append(call)
        if len(attempts) < 3:
            raise HomeAssistantError("push service unreachable")

    hass.services.async_register("notify", "flaky", flaky)
    hass.config_entries.async_update_entry(standby, options={"notify_actions": ["notify.flaky", "notify.phone"], "away_hint": ""})
    await go_down(hass, world)
    assert len(attempts) == 1
    assert titles(phone) == ["noir is down"]
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING and "notify.flaky" in record.getMessage()]
    assert len(warnings) == 1 and "push service unreachable" in warnings[0]

    for count in (2, 3, 3):
        await world.advance(hass, 60)
        assert len(attempts) == count
    assert titles(phone) == ["noir is down"]


async def test_a_pending_down_alert_is_dropped_once_back(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World) -> None:
    delivered: list[str] = []
    reachable = False

    async def push(call: ServiceCall) -> None:
        if not reachable:
            raise HomeAssistantError("no internet")
        delivered.append(call.data["title"])

    hass.services.async_register("notify", "phone", push)
    await go_down(hass, world)
    await paired("lifeboat/heartbeat")
    reachable = True
    await world.advance(hass, 60)
    await world.advance(hass, 60)
    assert delivered == ["noir is back"]


async def test_unload_stops_the_loop_and_retries(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World) -> None:
    attempts: list[ServiceCall] = []

    async def broken(call: ServiceCall) -> None:
        attempts.append(call)
        raise HomeAssistantError("broken")

    hass.services.async_register("notify", "phone", broken)
    await go_down(hass, world)
    assert await hass.config_entries.async_unload(standby.entry_id)
    await world.advance(hass, 60)
    await world.advance(hass, 9999)
    assert len(attempts) == 1


async def test_a_probe_still_running_at_unload_is_ignored(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()

    async def slow(host: str, port: int) -> bool:
        await release.wait()
        return host == "router.test"

    monkeypatch.setattr("custom_components.lifeboat.watch.tcp_open", slow)
    world.mono += 180
    tick = hass.async_create_task(standby.runtime_data._async_tick(None))
    await asyncio.sleep(0)
    assert await hass.config_entries.async_unload(standby.entry_id)
    release.set()
    await tick
    assert not phone


class Push:
    """A notify action that fails until told otherwise."""

    def __init__(self, hass: HomeAssistant, name: str) -> None:
        self.reachable = False
        self.delivered: list[str] = []
        hass.services.async_register("notify", name, self._call)

    async def _call(self, call: ServiceCall) -> None:
        if not self.reachable:
            raise HomeAssistantError("no internet")
        self.delivered.append(call.data["title"])


def notify_through(hass: HomeAssistant, standby: MockConfigEntry, *actions: str) -> None:
    hass.config_entries.async_update_entry(standby, options={"notify_actions": list(actions), "away_hint": ""})


async def test_an_undelivered_alert_survives_a_restart(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    push = Push(hass, "tablet")
    notify_through(hass, standby, "notify.phone", "notify.tablet")
    await go_down(hass, world)
    assert hass_storage["lifeboat.standby"]["data"]["pending"]["actions"] == ["notify.tablet"]

    assert await hass.config_entries.async_unload(standby.entry_id)
    push.reachable = True
    assert await hass.config_entries.async_setup(standby.entry_id)
    await hass.async_block_till_done()
    await world.advance(hass, 60)
    await world.advance(hass, 60)
    assert push.delivered == ["noir is down"]
    assert titles(phone) == ["noir is down"]
    assert hass_storage["lifeboat.standby"]["data"]["pending"] is None


async def test_a_restored_alert_is_dropped_once_back(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, hass_storage: dict[str, Any]) -> None:
    push = Push(hass, "phone")
    await go_down(hass, world)
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()
    await paired("lifeboat/heartbeat")
    assert hass_storage["lifeboat.standby"]["data"]["pending"]["payload"]["title"] == "noir is back"
    push.reachable = True
    await world.advance(hass, 60)
    await world.advance(hass, 60)
    assert push.delivered == ["noir is back"]
    assert hass_storage["lifeboat.standby"]["data"]["pending"] is None


def add_phone(hass: HomeAssistant, push_url: str) -> None:
    MockConfigEntry(domain="mobile_app", data={"device_name": "Pixel 9", "webhook_id": "phone-hook", "app_data": {"push_url": push_url, "push_token": "secret-token"}}).add_to_hass(hass)


@pytest.mark.parametrize(("push_url", "port"), [("https://push.test/secret-path", 443), ("http://push.test:8080/secret-path", 8080)])
async def test_a_mobile_app_alert_waits_for_the_push_service(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, caplog: pytest.LogCaptureFixture, push_url: str, port: int) -> None:
    add_phone(hass, push_url)
    calls = async_mock_service(hass, "notify", "mobile_app_pixel_9")
    notify_through(hass, standby, "notify.mobile_app_pixel_9")
    await go_down(hass, world)
    assert not calls
    assert ("push.test", port) in world.probed
    assert "Could not notify through notify.mobile_app_pixel_9" in caplog.text

    world.open_hosts.add("push.test")
    await world.advance(hass, 60)
    await world.advance(hass, 60)
    assert titles(calls) == ["noir is down"]
    lifeboat_log = " ".join(record.getMessage() for record in caplog.records if record.name.startswith("custom_components.lifeboat"))
    assert "secret" not in lifeboat_log and "push.test" not in lifeboat_log


async def test_an_unknown_mobile_app_action_is_called_directly(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World) -> None:
    add_phone(hass, "https://push.test/secret-path")
    calls = async_mock_service(hass, "notify", "mobile_app_someone_else")
    notify_through(hass, standby, "notify.mobile_app_someone_else")
    await go_down(hass, world)
    assert titles(calls) == ["noir is down"]


@pytest.mark.parametrize(("channels", "sent"), [({"phone-hook": object()}, ["noir is down"]), ({"another-hook": object()}, [])])
async def test_a_phone_connected_by_local_push_needs_no_push_service(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, channels: dict[str, object], sent: list[str]) -> None:
    add_phone(hass, "https://push.test/secret-path")
    hass.data["mobile_app"] = {"push_channel": channels}
    calls = async_mock_service(hass, "notify", "mobile_app_pixel_9")
    notify_through(hass, standby, "notify.mobile_app_pixel_9")
    await go_down(hass, world)
    assert titles(calls) == sent


@pytest.mark.parametrize("restart", [False, True])
async def test_a_removed_action_is_no_longer_retried(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, hass_storage: dict[str, Any], restart: bool) -> None:
    push = Push(hass, "tablet")
    notify_through(hass, standby, "notify.tablet")
    await go_down(hass, world)
    if restart:
        assert await hass.config_entries.async_unload(standby.entry_id)
    notify_through(hass, standby, "notify.phone")
    push.reachable = True
    if restart:
        assert await hass.config_entries.async_setup(standby.entry_id)
        await hass.async_block_till_done()
    await world.advance(hass, 60)
    assert push.delivered == []
    assert hass_storage["lifeboat.standby"]["data"]["pending"] is None


async def test_tcp_open(socket_enabled: None) -> None:
    server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    assert await tcp_open("127.0.0.1", port)
    server.close()
    await server.wait_closed()
    assert not await tcp_open("127.0.0.1", port)


async def test_tcp_open_with_a_malformed_hostname() -> None:
    # What asyncio raises for a name like "primary..test"; the harness blocks DNS, so it cannot be provoked here.
    with patch("asyncio.open_connection", side_effect=UnicodeError("label empty or too long")):
        assert not await tcp_open("primary..test", 8123)


async def test_the_router_is_probed_on_its_dns_port(hass: HomeAssistant, paired, world: World, phone) -> None:
    await world.advance(hass, 15)
    assert ("router.test", 53) in world.probed


async def test_a_hanging_action_is_given_up_and_retried(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, caplog: pytest.LogCaptureFixture) -> None:
    attempts: list[ServiceCall] = []
    cancelled: list[bool] = []

    async def hanging(call: ServiceCall) -> None:
        attempts.append(call)
        if len(attempts) == 1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

    hass.services.async_register("notify", "phone", hanging)
    world.open_hosts.discard("primary.test")
    world.mono += 180
    world.wall += 180
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=16))
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(attempts) == 1
    # Past the 60 s limit on the call, then past the retry pause.
    await world.advance(hass, 60)
    assert cancelled == [True]
    await world.advance(hass, 60)
    assert len(attempts) == 2
    await world.advance(hass, 60)
    assert len(attempts) == 2
    assert any("notify.phone" in record.getMessage() and "TimeoutError" in record.getMessage() for record in caplog.records)


async def test_a_push_url_without_a_hostname_is_not_probed(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World) -> None:
    MockConfigEntry(domain="mobile_app", data={"device_name": "Pixel 9", "webhook_id": "abc", "app_data": {"push_url": "not a url"}}).add_to_hass(hass)
    calls = async_mock_service(hass, "notify", "mobile_app_pixel_9")
    notify_through(hass, standby, "notify.mobile_app_pixel_9")
    await go_down(hass, world)
    assert titles(calls) == ["noir is down"]
    assert {host for host, _ in world.probed} == {"primary.test", "router.test"}


async def test_shown_entities_survive_a_restart(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    await standby.runtime_data.async_set_shown(["light.b", "light.a"])
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()
    assert standby.runtime_data.shown == ["light.b", "light.a"]


async def test_data_stored_without_shown_entities_loads(hass: HomeAssistant, world: World, hass_storage: dict[str, Any]) -> None:
    primary = {"name": "noir", "host": "primary.test", "port": 8123, "router_host": None}
    data = {"status": "up", "down_since": None, "since": 1.0, "primary": primary, "pending": None}
    hass_storage["lifeboat.standby"] = {"version": 1, "minor_version": 1, "key": "lifeboat.standby", "data": data}
    entry = MockConfigEntry(domain="lifeboat", data={"role": "standby"}, options={"notify_actions": ["notify.phone"]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.runtime_data.shown == []
    assert entry.runtime_data.primary.name == "noir"


@pytest.mark.parametrize("status", ["waiting", "added_later"])
async def test_a_stored_status_that_does_not_exist_any_more_keeps_the_watch_going(hass: HomeAssistant, world: World, phone, hass_storage: dict[str, Any], status: str) -> None:
    primary = {"name": "noir", "host": "primary.test", "port": 8123, "router_host": None}
    data = {"status": status, "down_since": None, "since": 1.0, "primary": primary, "pending": None}
    hass_storage["lifeboat.standby"] = {"version": 1, "minor_version": 1, "key": "lifeboat.standby", "data": data}
    entry = MockConfigEntry(domain="lifeboat", data={"role": "standby"}, options={"notify_actions": ["notify.phone"]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await go_down(hass, world, 599)
    assert not phone
    await world.advance(hass, 1)
    assert titles(phone) == ["noir is down"]


@pytest.mark.parametrize("changes", [{"added_later": 1}, {"router_host": ...}], ids=["unknown field", "missing optional field"])
async def test_a_primary_stored_by_another_version_is_still_watched(hass: HomeAssistant, world: World, phone, hass_storage: dict[str, Any], changes: dict[str, Any]) -> None:
    await start_with_primary(hass, hass_storage, {"name": "noir", "host": "primary.test", "port": 8123, "router_host": None, **changes})
    await go_down(hass, world, 600)
    assert titles(phone) == ["noir is down"]


@pytest.mark.parametrize("primary", [{"name": "noir", "host": "primary.test"}, {"name": "noir", "host": ["primary.test"], "port": 8123}, "noir"], ids=["missing field", "another type", "another form"])
async def test_a_stored_primary_that_cannot_be_read_is_asked_to_say_hello_again(hass: HomeAssistant, world: World, phone, hass_storage: dict[str, Any], hass_ws_client, caplog: pytest.LogCaptureFixture, primary: Any) -> None:
    entry = await start_with_primary(hass, hass_storage, primary)
    assert entry.runtime_data.primary is None
    assert [record for record in caplog.records if record.levelno == logging.WARNING and "main server" in record.getMessage()]
    client = await hass_ws_client(hass)
    for message, code in (({"type": "lifeboat/heartbeat"}, "not_paired"), (HELLO, None), ({"type": "lifeboat/heartbeat"}, None)):
        await client.send_json_auto_id(message)
        assert ((await client.receive_json()).get("error") or {}).get("code") == code
    await go_down(hass, world)
    assert titles(phone) == ["noir is down"]


async def start_with_primary(hass: HomeAssistant, hass_storage: dict[str, Any], primary: Any) -> MockConfigEntry:
    """A standby that starts with this stored about the primary, leaving out what is given as an ellipsis."""
    if isinstance(primary, dict):
        primary = {key: value for key, value in primary.items() if value is not ...}
    data = {"status": "up", "down_since": None, "since": 1.0, "primary": primary, "pending": None}
    hass_storage["lifeboat.standby"] = {"version": 1, "minor_version": 1, "key": "lifeboat.standby", "data": data}
    entry = MockConfigEntry(domain="lifeboat", data={"role": "standby"}, options={"notify_actions": ["notify.phone"]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry


async def test_listeners_hear_only_of_real_changes(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone) -> None:
    watcher = standby.runtime_data
    listener = Mock()
    watcher.async_listen(listener)

    await paired("lifeboat/heartbeat")
    await world.advance(hass, 30)
    await paired(HELLO)
    await watcher.async_set_shown([])
    listener.assert_not_called()

    await watcher.async_set_shown(["light.a"])
    assert listener.call_count == 1
    await paired(HELLO, primary_name="attic")
    assert listener.call_count == 2
    await go_down(hass, world)
    assert listener.call_count == 3
    assert hass.states.get(SENSOR).state == "off"
    await world.advance(hass, 30)
    assert listener.call_count == 3

    world.open_hosts.add("primary.test")
    await paired("lifeboat/heartbeat")
    assert listener.call_count == 4
    assert hass.states.get(SENSOR).state == "on"


# What the primary is told about the alerts.

NO_ACTION = "No notify action is chosen on the standby: choose one there in the Lifeboat options"
NO_ROUTER = "The router address router.test does not answer the standby on port 53, and without that answer the standby takes no silence for an outage: correct it, or leave it empty, by reconfiguring Lifeboat on the main server"
NO_PRIMARY = "The main server does not answer the standby at primary.test on port 8123, so any longer silence would pass for an outage: correct its address by reconfiguring Lifeboat there"


def missing(action: str) -> str:
    return f"The action {action} does not exist on the standby: choose another one there in the Lifeboat options"


async def alert_problems(primary) -> list[str] | None:
    return (await primary("lifeboat/heartbeat"))["result"].get("alert_problems")


async def test_a_heartbeat_is_answered_with_what_is_wrong_with_the_alerts(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone) -> None:
    await world.advance(hass, 15)
    assert await alert_problems(paired) == []

    # Heartbeats arrive, so the network is fine and the setting is wrong.
    world.open_hosts.discard("router.test")
    await world.advance(hass, 15)
    assert await alert_problems(paired) == [NO_ROUTER]
    world.open_hosts = {"router.test"}
    await world.advance(hass, 15)
    assert await alert_problems(paired) == [NO_PRIMARY]
    world.open_hosts.add("primary.test")
    await world.advance(hass, 15)

    notify_through(hass, standby, "notify.phone", "notify.old_phone", "notify.lost")
    assert await alert_problems(paired) == [missing("notify.old_phone"), missing("notify.lost")]
    notify_through(hass, standby)
    assert await alert_problems(paired) == [NO_ACTION]
    notify_through(hass, standby, "notify.phone")
    assert await alert_problems(paired) == []


async def test_a_primary_without_a_router_address_has_no_problem_with_that(hass: HomeAssistant, primary, world: World, phone) -> None:
    await primary({key: value for key, value in HELLO.items() if key != "router_host"})
    world.open_hosts.discard("router.test")
    await world.advance(hass, 15)
    assert await alert_problems(primary) == []


async def test_a_standby_that_cannot_tell_yet_says_nothing_about_its_alerts(hass: HomeAssistant, primary, world: World) -> None:
    await primary(HELLO)
    # It has not looked yet.
    assert await alert_problems(primary) is None
    # Its phone is not loaded yet.
    hass.set_state(CoreState.starting)
    await world.advance(hass, 15)
    assert await alert_problems(primary) is None
    hass.set_state(CoreState.running)
    assert await alert_problems(primary) == [missing("notify.phone")]


async def test_what_was_found_out_about_an_old_address_does_not_count_for_a_new_one(hass: HomeAssistant, paired, world: World, phone) -> None:
    world.open_hosts.discard("router.test")
    await world.advance(hass, 15)
    assert await alert_problems(paired) == [NO_ROUTER]
    await paired(HELLO)
    assert await alert_problems(paired) == [NO_ROUTER]
    world.open_hosts.add("192.0.2.1")
    await paired(HELLO, router_host="192.0.2.1")
    assert await alert_problems(paired) is None
    await world.advance(hass, 15)
    assert await alert_problems(paired) == []


TEST_ALERT = {"title": "Lifeboat test alert", "message": "This is only a test. In an outage, tap a message like this one to control the essentials. Turn on Tailscale.", "data": LINK}


async def test_a_test_alert_goes_the_way_of_a_real_one(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    tablet = async_mock_service(hass, "notify", "tablet")
    hass.config_entries.async_update_entry(standby, options={**standby.options, "notify_actions": ["notify.phone", "notify.tablet"]})
    before = hass_storage["lifeboat.standby"]["data"]
    reply = await paired("lifeboat/test_alert", added_later=1)
    assert (reply["success"], reply["result"]) == (True, {})
    assert [[call.data for call in calls] for calls in (phone, tablet)] == [[TEST_ALERT], [TEST_ALERT]]
    # Nothing has happened to the primary.
    assert hass.states.get(SENSOR).state == "on"
    assert hass_storage["lifeboat.standby"]["data"] == before
    await go_down(hass, world)
    assert titles(phone) == titles(tablet) == ["Lifeboat test alert", "noir is down"]


async def test_a_test_alert_says_what_did_not_accept_it(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, caplog: pytest.LogCaptureFixture) -> None:
    push = Push(hass, "tablet")
    add_phone(hass, "https://push.test/secret-path")
    calls = async_mock_service(hass, "notify", "mobile_app_pixel_9")

    async def broken(call: ServiceCall) -> None:
        raise ValueError("https://api.test/secret-key")

    hass.services.async_register("notify", "broken", broken)
    notify_through(hass, standby, "notify.tablet", "notify.phone", "notify.mobile_app_pixel_9", "notify.gone", "notify.broken")
    reply = await paired("lifeboat/test_alert")
    assert reply["error"] == {
        "code": "test_alert_failed",
        "message": "notify.tablet: no internet; notify.mobile_app_pixel_9: The push service cannot be reached; notify.gone: Action notify.gone not found; notify.broken: ValueError, see the log of the standby",
    }
    assert "notify.broken" in caplog.text
    assert titles(phone) == ["Lifeboat test alert"]
    # The user is looking, so it is not sent again behind their back.
    push.reachable = True
    world.open_hosts.add("push.test")
    await world.advance(hass, 60)
    await world.advance(hass, 60)
    assert (push.delivered, calls) == ([], [])


async def test_a_test_alert_that_nobody_would_get_fails(hass: HomeAssistant, standby: MockConfigEntry, paired, phone) -> None:
    notify_through(hass, standby)
    reply = await paired("lifeboat/test_alert")
    assert reply["error"] == {"code": "test_alert_failed", "message": "No notify action is chosen on the standby: choose one there in the Lifeboat options"}
    notify_through(hass, standby, "notify.phone")
    hass.set_state(CoreState.starting)
    # A phone's action may not be there yet.
    assert (await paired("lifeboat/test_alert"))["error"] == {"code": "not_ready", "message": "Home Assistant is still starting on the standby"}
    hass.set_state(CoreState.running)
    assert not phone


async def test_a_test_alert_leaves_a_pending_alert_alone(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World, phone, hass_storage: dict[str, Any]) -> None:
    push = Push(hass, "tablet")
    notify_through(hass, standby, "notify.phone", "notify.tablet")
    await go_down(hass, world)
    pending = hass_storage["lifeboat.standby"]["data"]["pending"]
    assert (pending["payload"]["title"], pending["actions"]) == ("noir is down", ["notify.tablet"])
    push.reachable = True
    assert (await paired("lifeboat/test_alert"))["success"]
    assert push.delivered == ["Lifeboat test alert"]
    assert hass_storage["lifeboat.standby"]["data"]["pending"] == pending
    await world.advance(hass, 60)
    assert push.delivered == ["Lifeboat test alert", "noir is down"]
    assert titles(phone) == ["noir is down", "Lifeboat test alert"]


async def test_a_hanging_test_alert_does_not_hold_up_a_real_one(hass: HomeAssistant, standby: MockConfigEntry, paired, world: World) -> None:
    received: list[str] = []

    async def slow_at_first(call: ServiceCall) -> None:
        received.append(call.data["title"])
        if len(received) == 1:
            await asyncio.Event().wait()

    hass.services.async_register("notify", "phone", slow_at_first)
    test = asyncio.create_task(paired("lifeboat/test_alert"))
    await until(lambda: received)
    world.open_hosts.discard("primary.test")
    world.mono += 180
    world.wall += 180
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=16))
    await until(lambda: len(received) == 2)
    assert received == ["Lifeboat test alert", "noir is down"]
    assert not test.done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    assert (await test)["error"]["message"] == "notify.phone: no answer in time"
