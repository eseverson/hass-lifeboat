"""Tests for the generated essentials page."""

import logging
import sys
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components import frontend
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_capture_events, async_fire_time_changed, async_mock_service

from custom_components.lifeboat.const import DOMAIN
from custom_components.lifeboat.dashboard import LifeboatDashboard, ZigbeeView, build
from custom_components.lifeboat.outage import Status

from .conftest import HELLO, World

SENSOR = "binary_sensor.lifeboat_primary"
EMPTY = 'Nothing is set up yet. On the main server, give your devices the label chosen for Lifeboat, "critical" by default.'
FULL = {"columns": "full"}
# Without a text of its own the frontend adds "Are you sure you want to run action ..." under the question.
BLANK = "\u00a0"


def add(hass: HomeAssistant, entity_id: str, area: str | None = None) -> str:
    """Register an entity, optionally in an area of its own."""
    domain, object_id = entity_id.split(".")
    registry = er.async_get(hass)
    registry.async_get_or_create(domain, "test", object_id, object_id_base=object_id)
    if area:
        areas = ar.async_get(hass)
        area_id = (areas.async_get_area_by_name(area) or areas.async_create(area)).id
        registry.async_update_entity(entity_id, area_id=area_id)
    return entity_id


def sections(config: dict[str, Any]) -> list[list[dict[str, Any]]]:
    (view,) = config["views"]
    assert view["type"] == "sections"
    return [section["cards"] for section in view["sections"]]


class Markup(HTMLParser):
    """The elements and the text a browser would make of a piece of HTML."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.text = ""
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        self.text += data


def primary_card(config: dict[str, Any]) -> dict[str, Any]:
    (card,) = sections(config)[0]
    return card


def alert(hass: HomeAssistant, card: dict[str, Any], kind: str = "error") -> str:
    """What an alert says, rendered as the markdown card renders it."""
    assert (card["type"], card["text_only"], card["grid_options"]) == ("markdown", True, FULL)
    markup = Markup(Template(card["content"], hass).async_render(parse_result=False))
    assert markup.tags == [("ha-alert", {"alert-type": kind})]
    return markup.text


def at(local: str) -> float:
    """A wall-clock time in the standby's zone, as the watcher keeps it."""
    return datetime.fromisoformat(local).replace(tzinfo=dt_util.get_default_time_zone()).timestamp()


def tiles(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The device tiles, without the sensor that comes first."""
    return [card for cards in sections(config)[1:] for card in cards if card["type"] == "tile"]


async def settle(hass: HomeAssistant) -> None:
    """Let the delayed rebuild of the page run."""
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done()


def updates(events: list[Event]) -> int:
    return len([event for event in events if event.data["url_path"] == "lifeboat"])


async def test_primary_comes_first(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    add(hass, "light.hall")
    first = sections(build(hass, ["light.hall"], "noir"))[0][0]
    assert (first["type"], first["entity"], first["name"]) == ("tile", SENSOR, "noir")
    assert first["tap_action"] == first["icon_tap_action"] == {"action": "more-info"}
    assert first["grid_options"] == FULL
    assert "name" not in sections(build(hass, [], ""))[0][0]


async def test_primary_is_green_while_heartbeats_arrive(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    card = primary_card(build(hass, [], "noir", status=Status.UP, since=at("2026-12-23 14:32")))
    assert (card["type"], card["entity"], card["color"]) == ("tile", SENSOR, "green")


async def test_primary_is_a_plain_tile_without_a_recent_heartbeat(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    card = primary_card(build(hass, [], "noir", status=Status.UNKNOWN))
    assert card["type"] == "tile" and "color" not in card


@pytest.mark.parametrize(("name", "said"), [("noir", "noir"), ("", "The main server"), ("<b>{{ 1 }}</b> [x](y)", "<b>{{ 1 }}</b> [x](y)")])
async def test_broken_link_is_a_warning(hass: HomeAssistant, standby: MockConfigEntry, name: str, said: str) -> None:
    config = build(hass, [add(hass, "light.hall")], name, status=Status.LINK_BROKEN)
    assert alert(hass, primary_card(config), "warning") == f"{said} still answers, but has stopped reporting to Lifeboat. Outage alerts may not work."
    assert config["views"][0]["sections"][0]["column_span"] == 4


@pytest.mark.parametrize(
    ("now", "since"),
    [
        ("2026-12-23 23:59", "since 14:32."),
        ("2026-12-24 00:00", "since 14:32 on December 23."),
    ],
)
async def test_down_alert_says_since_when(hass: HomeAssistant, standby: MockConfigEntry, freezer, now: str, since: str) -> None:
    freezer.move_to(dt_util.utc_from_timestamp(at(now)))
    config = build(hass, [add(hass, "light.hall")], "noir", status=Status.DOWN, since=at("2026-12-23 14:32"))
    assert alert(hass, primary_card(config)) == f"noir has been down {since} These controls still work without it."
    # Across the whole page on a wide screen, not one column of it.
    assert config["views"][0]["sections"][0]["column_span"] == 4
    assert [card["entity"] for card in tiles(config)] == ["light.hall"]


async def test_down_alert_without_controls_or_a_time_or_a_name(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    assert alert(hass, primary_card(build(hass, [], "", status=Status.DOWN))) == "The main server is down."


@pytest.mark.parametrize(
    "name",
    [
        "{{ 6 * 7 }} {% for x in range(3) %}x{% endfor %} {# hidden #}",
        "{% endraw %}{{ states('light.hall') }}",
        '</ha-alert><img src=x onerror="alert(1)"><a href="//evil.test">tap</a>',
        "[tap](https://evil.test) **bold** `code` www.evil.test me@evil.test &lt; \\",
        "two\n\n# lines",
        "Küche & Co's",
    ],
)
async def test_the_primary_name_is_only_text(hass: HomeAssistant, standby: MockConfigEntry, name: str) -> None:
    card = primary_card(build(hass, [], name, status=Status.DOWN))
    # Neither markdown nor the template engine finds anything of its own in the name.
    assert not set(card["content"].removeprefix('<ha-alert alert-type="error">').removesuffix("</ha-alert>")) & set("{}<>[]()*_`\\@\n")
    assert alert(hass, card) == f"{' '.join(name.split())} is down."


class OpenPage:
    """The page as a browser left open would come to show it."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.events = async_capture_events(hass, "lovelace_updated")
        self.seen = 0

    async def card(self) -> dict[str, Any]:
        """The primary's card, once the page is up to date."""
        await settle(self.hass)
        return primary_card(await self.hass.data[LOVELACE_DATA].dashboards["lifeboat"].async_load(False))

    async def reloaded(self) -> dict[str, Any]:
        """The card, having made sure that the browser was told of one change since the last time."""
        await settle(self.hass)
        assert updates(self.events) == self.seen + 1
        self.seen += 1
        return await self.card()


def green(card: dict[str, Any]) -> bool:
    return card["type"] == "tile" and card.get("color") == "green"


def gray(card: dict[str, Any]) -> bool:
    return card["type"] == "tile" and "color" not in card


@pytest.fixture
def clock(world: World, freezer):
    """Stop the clock at the world's time before the standby is set up, so that its timers count from there."""
    freezer.move_to(dt_util.utc_from_timestamp(world.wall))


@pytest.fixture
async def page(hass: HomeAssistant, clock, standby: MockConfigEntry, primary) -> OpenPage:
    """An open page of a standby that has just heard from its primary, at 16:05 local time."""
    async_mock_service(hass, "notify", "phone")
    page = OpenPage(hass)
    await primary(HELLO)
    await primary("lifeboat/heartbeat")
    assert green(await page.card())
    page.seen = updates(page.events)
    return page


async def go_down(hass: HomeAssistant, world: World) -> None:
    world.open_hosts.discard("primary.test")
    await world.advance(hass, 180)


async def restart(hass: HomeAssistant, standby: MockConfigEntry, world: World) -> None:
    world.mono = 5.0
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()


async def test_open_page_turns_green_with_the_first_heartbeat(hass: HomeAssistant, standby: MockConfigEntry, primary) -> None:
    page = OpenPage(hass)
    await primary(HELLO)
    assert gray(await page.card())
    await primary("lifeboat/heartbeat")
    assert green(await page.card())


async def test_open_page_turns_to_the_down_alert_and_back(hass: HomeAssistant, page: OpenPage, primary, world: World) -> None:
    await go_down(hass, world)
    assert alert(hass, await page.reloaded()) == "noir has been down since 16:05."
    await primary("lifeboat/heartbeat")
    assert green(await page.reloaded())


async def test_down_alert_keeps_its_start_across_a_restart(hass: HomeAssistant, standby: MockConfigEntry, page: OpenPage, world: World) -> None:
    await go_down(hass, world)
    await restart(hass, standby, world)
    assert alert(hass, await page.card()) == "noir has been down since 16:05."


async def test_open_page_adds_the_day_at_midnight(hass: HomeAssistant, page: OpenPage, world: World, freezer) -> None:
    await go_down(hass, world)
    await page.reloaded()
    freezer.move_to(dt_util.utc_from_timestamp(at("2026-12-24 00:00:01")))
    async_fire_time_changed(hass, dt_util.utcnow())
    assert alert(hass, await page.reloaded()) == "noir has been down since 16:05 on December 23."


async def test_open_page_drops_the_green_when_heartbeats_stop(hass: HomeAssistant, page: OpenPage, world: World) -> None:
    await world.advance(hass, 180)
    assert gray(await page.reloaded())


async def test_open_page_drops_the_green_without_the_router(hass: HomeAssistant, page: OpenPage, world: World) -> None:
    world.open_hosts.clear()
    await world.advance(hass, 180)
    assert gray(await page.reloaded())


async def test_open_page_drops_the_green_at_a_goodbye(hass: HomeAssistant, page: OpenPage, primary) -> None:
    await primary("lifeboat/goodbye")
    assert gray(await page.reloaded())
    await primary("lifeboat/heartbeat")
    assert green(await page.reloaded())


async def test_restarted_standby_is_not_green_before_a_heartbeat(hass: HomeAssistant, standby: MockConfigEntry, page: OpenPage, primary, world: World) -> None:
    await restart(hass, standby, world)
    assert gray(await page.card())
    page.seen = updates(page.events)
    await primary("lifeboat/heartbeat")
    assert green(await page.reloaded())


async def test_open_page_turns_to_the_warning_which_survives_a_restart(hass: HomeAssistant, standby: MockConfigEntry, page: OpenPage, world: World) -> None:
    await world.advance(hass, 900)
    assert alert(hass, await page.card(), "warning").startswith("noir still answers")
    await restart(hass, standby, world)
    assert alert(hass, await page.card(), "warning").startswith("noir still answers")


async def test_a_question_says_where_the_device_is(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    add(hass, "lock.front", "Hallway")
    add(hass, "button.feed", "Kitchen")
    add(hass, "lock.loose")
    asked = [card["tap_action"]["confirmation"]["text"] for card in tiles(build(hass, ["lock.front", "button.feed", "lock.loose"], "noir")) if "confirmation" in card["tap_action"]]
    assert asked == ["Hallway", "Kitchen", BLANK]


async def test_every_tile_is_full_width(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    shown = [add(hass, entity_id) for entity_id in ("light.a", "lock.a", "button.a", "cover.a")]
    assert [card["grid_options"] for card in tiles(build(hass, shown, "noir"))] == [FULL] * 5


async def test_one_section_per_area(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    shown = [
        add(hass, "light.loose"),
        add(hass, "light.stove", "kitchen"),
        add(hass, "switch.pump", "Cellar"),
        add(hass, "light.sink", "kitchen"),
        add(hass, "light.desk", "Study"),
    ]
    # A device's area counts when the entity has none of its own.
    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=other.entry_id, identifiers={("test", "heater")})
    dr.async_get(hass).async_update_device(device.id, area_id=ar.async_get(hass).async_create("attic").id)
    heater = er.async_get(hass).async_get_or_create("climate", "test", "heater", device_id=device.id).entity_id
    hass.states.async_set("fan.stateonly", "off")

    result = sections(build(hass, [*shown, heater, "fan.stateonly"], "noir"))[1:]

    assert [cards[0] for cards in result] == [{"type": "heading", "heading": name} for name in ("attic", "Cellar", "kitchen", "Study", "Other")]
    assert [[card["entity"] for card in cards[1:]] for cards in result] == [
        [heater],
        ["switch.pump"],
        ["light.stove", "light.sink"],
        ["light.desk"],
        ["light.loose", "fan.stateonly"],
    ]


@pytest.mark.parametrize(
    ("entity_id", "action"),
    [
        ("light.a", "toggle"),
        ("switch.a", "toggle"),
        ("fan.a", "toggle"),
        ("cover.a", "more-info"),
        ("valve.a", "more-info"),
        ("climate.a", "more-info"),
        ("scene.a", "more-info"),
    ],
)
async def test_tap_actions(hass: HomeAssistant, standby: MockConfigEntry, entity_id: str, action: str) -> None:
    (tile,) = tiles(build(hass, [add(hass, entity_id)], "noir"))
    assert tile == {"type": "tile", "entity": entity_id, "tap_action": {"action": action}, "icon_tap_action": {"action": action}, "grid_options": FULL}


@pytest.mark.parametrize("domain", ["button", "input_button"])
async def test_buttons_ask_first(hass: HomeAssistant, standby: MockConfigEntry, domain: str) -> None:
    entity_id = add(hass, f"{domain}.gate")
    hass.states.async_set(entity_id, "unknown", {"friendly_name": "Cat feeder"})
    (tile,) = tiles(build(hass, [entity_id], "noir"))
    question = {"title": "Press Cat feeder?", "text": BLANK, "confirm_text": "Press"}
    press = {"action": "perform-action", "perform_action": f"{domain}.press", "target": {"entity_id": entity_id}, "confirmation": question}
    assert tile["tap_action"] == tile["icon_tap_action"] == press
    assert tile["name"] == "Cat feeder"


async def test_locks_ask_only_to_unlock(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    add(hass, "lock.door")
    hass.states.async_set("lock.door", "locked", {"friendly_name": "Side door"})
    unlock, lock = tiles(build(hass, ["lock.door"], "noir"))
    assert unlock["name"] == lock["name"] == "Side door"
    target = {"entity_id": "lock.door"}
    assert unlock["visibility"] == [{"condition": "state", "entity": "lock.door", "state": "locked"}]
    assert unlock["tap_action"] == {
        "action": "perform-action",
        "perform_action": "lock.unlock",
        "target": target,
        "confirmation": {"title": "Unlock Side door?", "text": BLANK, "confirm_text": "Unlock"},
    }
    assert lock["visibility"] == [{"condition": "state", "entity": "lock.door", "state_not": "locked"}]
    assert lock["tap_action"] == {"action": "perform-action", "perform_action": "lock.lock", "target": target}
    for tile in (unlock, lock):
        assert tile["icon_tap_action"] == tile["tap_action"]


async def test_a_confirmation_names_the_device_before_it_has_a_state(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=other.entry_id, identifiers={("test", "door")}, name="Side door")
    entity_id = er.async_get(hass).async_get_or_create("lock", "test", "door", device_id=device.id, has_entity_name=True).entity_id
    unlock, _ = tiles(build(hass, [entity_id], "noir"))
    assert (unlock["name"], unlock["tap_action"]["confirmation"]["title"]) == ("Side door", "Unlock Side door?")


async def test_open_page_follows_a_new_name(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    add(hass, "lock.door")
    hass.states.async_set("lock.door", "locked", {"friendly_name": "Side door"})
    await standby.runtime_data.async_set_shown(["lock.door"])
    await settle(hass)
    events = async_capture_events(hass, "lovelace_updated")

    # A name that only the state knows.
    hass.states.async_set("lock.door", "locked", {"friendly_name": "Back door"})
    await settle(hass)
    assert updates(events) == 1
    page = await hass.data[LOVELACE_DATA].dashboards["lifeboat"].async_load(False)
    assert tiles(page)[0]["tap_action"]["confirmation"]["title"] == "Unlock Back door?"

    hass.states.async_set("lock.door", "unlocked", {"friendly_name": "Back door"})
    await settle(hass)
    assert updates(events) == 1


@pytest.mark.parametrize("shown", [[], ["light.gone"]])
async def test_nothing_shown(hass: HomeAssistant, standby: MockConfigEntry, shown: list[str]) -> None:
    result = sections(build(hass, shown, "noir"))
    assert result[1:] == [[{"type": "markdown", "content": EMPTY}]]


async def test_page_over_websocket(hass: HomeAssistant, standby: MockConfigEntry, hass_ws_client, hass_read_only_access_token: str) -> None:
    await standby.runtime_data.async_set_shown([add(hass, "light.hall")])
    client = await hass_ws_client(hass, hass_read_only_access_token)

    await client.send_json_auto_id({"type": "lovelace/config", "url_path": "lifeboat"})
    reply = await client.receive_json()
    assert reply["success"]
    assert [card["entity"] for card in tiles(reply["result"])] == ["light.hall"]

    await client.send_json_auto_id({"type": "lovelace/info"})
    assert (await client.receive_json())["success"]


async def test_page_cannot_be_edited(hass: HomeAssistant, standby: MockConfigEntry, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    for message in ({"type": "lovelace/config/save", "config": {"views": []}}, {"type": "lovelace/config/delete"}):
        await client.send_json_auto_id({**message, "url_path": "lifeboat"})
        reply = await client.receive_json()
        assert reply["error"] == {"code": "error", "message": "Not supported"}
    dashboard = hass.data[LOVELACE_DATA].dashboards["lifeboat"]
    assert isinstance(dashboard, LifeboatDashboard)
    assert await dashboard.async_get_info() == {"mode": "yaml", "views": 1}
    with pytest.raises(HomeAssistantError):
        await dashboard.async_save({})


async def test_panel(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    panel = hass.data[frontend.DATA_PANELS]["lifeboat"].to_response()
    assert (panel["component_name"], panel["title"], panel["icon"], panel["config"], panel["require_admin"]) == ("lovelace", "Lifeboat", "mdi:lifebuoy", {"mode": "yaml"}, False)


async def test_open_browsers_reload_only_on_a_real_change(hass: HomeAssistant, standby: MockConfigEntry, primary) -> None:
    add(hass, "light.hall", "Hall")
    add(hass, "light.unrelated")
    await settle(hass)
    events = async_capture_events(hass, "lovelace_updated")
    watcher = standby.runtime_data

    async def changed() -> bool:
        before = updates(events)
        await settle(hass)
        return updates(events) == before + 1

    await watcher.async_set_shown(["light.hall", "fan.late"])
    assert await changed()
    # A registry change that leaves the page as it was.
    er.async_get(hass).async_update_entity("light.unrelated", name="Elsewhere")
    assert not await changed()
    await watcher.async_set_shown(["light.hall", "fan.late"])
    assert not await changed()
    # An entity known only by its state appears and disappears with it.
    hass.states.async_set("fan.late", "off")
    assert await changed()
    hass.states.async_set("fan.late", "on")
    assert not await changed()
    hass.states.async_remove("fan.late")
    assert await changed()
    ar.async_get(hass).async_update(ar.async_get(hass).async_get_area_by_name("Hall").id, name="Lobby")
    assert await changed()
    await primary(HELLO)
    assert await changed()
    er.async_get(hass).async_remove("light.hall")
    assert await changed()
    page = await hass.data[LOVELACE_DATA].dashboards["lifeboat"].async_load(False)
    assert sections(page)[1][0]["type"] == "markdown"


async def test_unload_and_set_up_again(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    watcher = standby.runtime_data
    await watcher.async_set_shown([add(hass, "light.hall")])
    assert await hass.config_entries.async_unload(standby.entry_id)
    assert "lifeboat" not in hass.data[LOVELACE_DATA].dashboards
    assert not frontend.async_panel_exists(hass, "lifeboat")

    events = async_capture_events(hass, "lovelace_updated")
    er.async_get(hass).async_remove("light.hall")
    await settle(hass)
    assert not events

    assert await hass.config_entries.async_setup(standby.entry_id)
    await hass.async_block_till_done()
    assert frontend.async_panel_exists(hass, "lifeboat")
    assert "lifeboat" in hass.data[LOVELACE_DATA].dashboards


async def test_taken_path_is_left_alone(hass: HomeAssistant, world, caplog: pytest.LogCaptureFixture) -> None:
    frontend.async_register_built_in_panel(hass, "iframe", "Mine", frontend_url_path="lifeboat")
    entry = MockConfigEntry(domain=DOMAIN, data={"role": "standby"}, options={"notify_actions": ["notify.phone"]})
    entry.add_to_hass(hass)
    with caplog.at_level(logging.WARNING):
        assert await hass.config_entries.async_setup(entry.entry_id)
    assert "/lifeboat is already in use" in caplog.text
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.data[frontend.DATA_PANELS]["lifeboat"].component_name == "iframe"
    assert "lifeboat" not in hass.data[LOVELACE_DATA].dashboards


@pytest.mark.parametrize(
    "broken",
    ["custom_components.lifeboat.dashboard.LifeboatDashboard", "homeassistant.components.frontend.async_register_built_in_panel", "custom_components.lifeboat.dashboard.async_track_time_change", "missing module"],
)
async def test_the_alert_does_not_need_the_page(hass: HomeAssistant, world: World, hass_ws_client, caplog: pytest.LogCaptureFixture, broken: str) -> None:
    # As after an update of Home Assistant that has changed what the page is built on.
    phone = async_mock_service(hass, "notify", "phone")
    entry = MockConfigEntry(domain=DOMAIN, data={"role": "standby"}, options={"notify_actions": ["notify.phone"]})
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, "frontend", {})
    with patch.dict(sys.modules, {"custom_components.lifeboat.dashboard": None}) if broken == "missing module" else patch(broken, side_effect=AttributeError("changed")):
        assert await hass.config_entries.async_setup(entry.entry_id)
        client = await hass_ws_client(hass)
        for command in (HELLO, {"type": "lifeboat/heartbeat"}):
            await client.send_json_auto_id(command)
            assert (await client.receive_json())["success"]
        # The primary gets to know why its devices are not covered.
        plug = er.async_get(hass).async_get_or_create("switch", "mqtt", "plug")
        hass.states.async_set(plug.entity_id, "on")
        await client.send_json_auto_id({"type": "lifeboat/test", "kind": "mqtt", "standby_ref": ["plug"]})
        assert (await client.receive_json())["result"] == {"ok": False, "evidence": "mirrored", "reason": "The standby could not add its page: /lifeboat is already in use there, or its log says what went wrong"}
    assert [record for record in caplog.records if record.levelno == logging.ERROR and "page" in record.getMessage() and record.exc_info]
    # Nor is half of it left behind.
    assert not frontend.async_panel_exists(hass, "lifeboat")
    assert "lifeboat" not in hass.data[LOVELACE_DATA].dashboards
    world.open_hosts.discard("primary.test")
    await world.advance(hass, 200)
    assert [call.data["title"] for call in phone] == ["noir is down"]
    assert await hass.config_entries.async_unload(entry.entry_id)


ALSO = {"type": "heading", "heading": "Also available while noir is down"}
NOT_YET = {"type": "heading", "heading": "Not available yet"}
NOT_AVAILABLE = {"type": "heading", "heading": "Not available"}
TRYING = "The standby is trying to take over the Zigbee radio. That can take a few minutes."


def zigbee(hass: HomeAssistant, entity_id: str, device: str | None = None, *, area: str | None = None, state: str | None = None) -> str:
    """Register an entity of ZHA, which has a state only while the standby has the radio."""
    domain, object_id = entity_id.split(".")
    device_id = None
    if device:
        entry = next(iter(hass.config_entries.async_entries("zha")), None)
        if entry is None:
            entry = MockConfigEntry(domain="zha")
            entry.add_to_hass(hass)
        device_id = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("zha", device)}, name=device).id
    registry = er.async_get(hass)
    created = registry.async_get_or_create(domain, "zha", object_id, original_name=object_id, device_id=device_id).entity_id
    # With a device the ID would start with the device's name.
    registry.async_update_entity(created, new_entity_id=entity_id)
    if area:
        areas = ar.async_get(hass)
        area_id = (areas.async_get_area_by_name(area) or areas.async_create(area)).id
        registry.async_update_entity(entity_id, area_id=area_id)
    if state is not None:
        hass.states.async_set(entity_id, state)
    return entity_id


def plain(hass: HomeAssistant, card: dict[str, Any]) -> str:
    """What a card says that is only text, without the frame of those that can be tapped."""
    assert (card["type"], card["text_only"], card["grid_options"]) == ("markdown", True, FULL)
    markup = Markup(Template(card["content"], hass).async_render(parse_result=False))
    assert markup.tags == []
    return markup.text


def under_the_alert(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The cards that follow the alert about the primary."""
    assert config["views"][0]["sections"][0]["column_span"] == 4
    return sections(config)[0][1:]


async def test_devices_without_a_state_are_in_one_list(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    add(hass, "light.hall", "Hall")
    shown = [
        zigbee(hass, "light.cabinet", "Kitchen Cabinet Lights", area="Kitchen"),
        "light.hall",
        zigbee(hass, "switch.dining", "Dining Switch"),
        zigbee(hass, "sensor.cabinet_power", "Kitchen Cabinet Lights"),
        zigbee(hass, "switch.loose"),
        zigbee(hass, "light.tree", "lamp 1"),
        zigbee(hass, "light.sink", "Sink"),
    ]
    dr.async_get(hass).async_update_device(er.async_get(hass).async_get("light.tree").device_id, name_by_user="<b>{{ 1 }}</b> [x](y)")
    hass.states.async_set("switch.loose", "on")
    hass.states.async_remove("switch.loose")

    result = sections(build(hass, shown, "noir"))[1:]

    assert [cards[0]["heading"] for cards in result] == ["Hall", "Also available while noir is down"]
    heading, card = result[-1]
    assert heading == ALSO
    assert plain(hass, card) == "Kitchen Cabinet Lights, Dining Switch, loose, <b>{{ 1 }}</b> [x](y), Sink"
    assert not set(card["content"]) & set("{}<>[]()*_`\\@\n")

    # A page with nothing but these is not empty, and there is nothing to control on it yet.
    (heading, card), = sections(build(hass, [shown[0]], ""))[1:]
    assert heading["heading"] == "Also available while the main server is down"
    assert plain(hass, card) == "Kitchen Cabinet Lights"
    assert alert(hass, sections(build(hass, [shown[0]], "", status=Status.DOWN))[0][0]) == "The main server is down."

    # Without such devices there is no such card.
    assert [cards[0]["heading"] for cards in sections(build(hass, ["light.hall"], "noir"))[1:]] == ["Hall"]


async def test_zigbee_devices_with_the_same_name_are_listed_with_their_areas(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    devices, entities, areas = dr.async_get(hass), er.async_get(hass), ar.async_get(hass)
    shown = [
        # The area is where the page has the device in an outage: that of the entity, or else that of the device.
        zigbee(hass, "light.one", "Lamp", area="Bed [1](x)"),
        zigbee(hass, "light.two", "Second lamp"),
        zigbee(hass, "light.three", "Third lamp"),
        zigbee(hass, "light.desk", "Desk lamp", area="Office"),
        # Not a second device.
        zigbee(hass, "sensor.one_power", "Lamp", area="Attic"),
    ]
    for entity_id, area in (("light.two", areas.async_create("Guest room").id), ("light.three", None)):
        devices.async_update_device(entities.async_get(entity_id).device_id, name_by_user="Lamp", area_id=area)
    assert plain(hass, sections(build(hass, shown, "noir"))[-1][1]) == "Lamp (Bed [1](x)), Lamp (Guest room), Lamp, Desk lamp"


async def test_zigbee_among_other_devices(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    shown = [
        zigbee(hass, "light.cabinet", "Kitchen Cabinet Lights", area="Kitchen", state="on"),
        add(hass, "lock.side_door", "Kitchen"),
        zigbee(hass, "switch.dining", "Dining Switch", area="Kitchen"),
        add(hass, "light.hall", "Hall"),
        zigbee(hass, "light.tree", "Christmas Tree"),
    ]
    result = sections(build(hass, shown, "noir"))[1:]
    assert [cards[0]["heading"] for cards in result] == ["Hall", "Kitchen", "Also available while noir is down"]
    # A lock has two cards.
    assert [card["entity"] for cards in result[:-1] for card in cards[1:]] == ["light.hall", "light.cabinet", "lock.side_door", "lock.side_door"]
    assert plain(hass, result[-1][1]) == "Dining Switch, Christmas Tree"


@pytest.mark.parametrize(
    ("disabled_by", "listed"),
    [
        (None, True),
        # As long as its ZHA is disabled, which Lifeboat takes care of.
        (er.RegistryEntryDisabler.CONFIG_ENTRY, True),
        (er.RegistryEntryDisabler.USER, False),
        (er.RegistryEntryDisabler.INTEGRATION, False),
        (er.RegistryEntryDisabler.DEVICE, False),
    ],
)
async def test_a_zigbee_entity_that_is_disabled_for_good_is_not_on_the_list(hass: HomeAssistant, standby: MockConfigEntry, disabled_by: er.RegistryEntryDisabler | None, listed: bool) -> None:
    """The takeover would not bring it back."""
    zha = MockConfigEntry(domain="zha", disabled_by=ConfigEntryDisabler.USER if disabled_by is er.RegistryEntryDisabler.CONFIG_ENTRY else None)
    zha.add_to_hass(hass)
    devices, entities = dr.async_get(hass), er.async_get(hass)
    device = devices.async_get_or_create(config_entry_id=zha.entry_id, identifiers={("zha", "sink")}, name="Sink")
    if disabled_by is er.RegistryEntryDisabler.DEVICE:
        devices.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    shown = [entities.async_get_or_create("sensor", "zha", key, config_entry=zha, device_id=device.id).entity_id for key in ("leak", "battery")]
    if disabled_by in (er.RegistryEntryDisabler.USER, er.RegistryEntryDisabler.INTEGRATION):
        entities.async_update_entity(shown[0], disabled_by=disabled_by)
    assert entities.async_get(shown[0]).disabled_by is disabled_by

    result = sections(build(hass, shown[:1], "noir"))[1:]
    assert result == ([[ALSO, result[0][1]]] if listed else [[{"type": "markdown", "content": EMPTY}]])
    # The other one is only disabled if the device is.
    result = sections(build(hass, shown, "noir"))[1:]
    assert (result[0][0] == ALSO) is (disabled_by is not er.RegistryEntryDisabler.DEVICE)


async def test_a_zigbee_device_that_the_user_disabled_is_not_on_the_list(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    """While ZHA is disabled as well, its entities do not tell."""
    entity_id = zigbee(hass, "light.sink", "Sink")
    device_id = er.async_get(hass).async_get(entity_id).device_id
    zha = hass.config_entries.async_entries("zha")[0]
    er.async_get(hass).async_update_entity(entity_id, config_entry_id=zha.entry_id)
    dr.async_get(hass).async_update_device(device_id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.config_entries.async_set_disabled_by(zha.entry_id, ConfigEntryDisabler.USER)
    assert er.async_get(hass).async_get(entity_id).disabled_by is er.RegistryEntryDisabler.CONFIG_ENTRY
    assert sections(build(hass, [entity_id], "noir"))[1:] == [[{"type": "markdown", "content": EMPTY}]]


async def test_with_a_state_they_are_in_their_areas(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    shown = [
        zigbee(hass, "light.cabinet", "Kitchen Cabinet Lights", area="Kitchen", state="off"),
        zigbee(hass, "switch.dining", "Dining Switch", state="unavailable"),
    ]
    for view in (None, ZigbeeView(holding=True, warning=None, given_up=False, made=at("2026-12-23 14:05"))):
        result = sections(build(hass, shown, "noir", zigbee=view))[1:]
        assert [cards[0]["heading"] for cards in result] == ["Kitchen", "Other"]
        assert [card["entity"] for cards in result for card in cards[1:]] == shown


@pytest.mark.parametrize("platform", ["matter", "mqtt", "esphome", "wled"])
async def test_a_restored_state_of_another_kind_of_device_is_shown_as_before(hass: HomeAssistant, standby: MockConfigEntry, platform: str) -> None:
    entity_id = er.async_get(hass).async_get_or_create("light", platform, "lamp").entity_id
    hass.states.async_set(entity_id, "unavailable", {"restored": True})
    config = build(hass, [entity_id], "noir")
    assert [card["entity"] for card in tiles(config)] == [entity_id]
    assert [cards[0]["heading"] for cards in sections(config)[1:]] == ["Other"]


async def test_open_page_follows_zha_to_its_first_state_and_back(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    """Without any help by the radio: ZHA can also add an entity later."""
    entity_id = zigbee(hass, "light.cabinet", "Lights")
    await standby.runtime_data.async_set_shown([entity_id])
    await settle(hass)
    events = async_capture_events(hass, "lovelace_updated")
    dashboard = hass.data[LOVELACE_DATA].dashboards["lifeboat"]
    shown = []
    # Enabled, running, disabled again: that unloads ZHA first, and only then disables its entities.
    for state, attributes in (("unavailable", {"restored": True}), ("on", {}), ("off", {}), ("unavailable", {"restored": True})):
        hass.states.async_set(entity_id, state, attributes)
        await settle(hass)
        shown.append((updates(events), len(tiles(await dashboard.async_load(False)))))
    hass.states.async_remove(entity_id)
    await settle(hass)
    assert shown == [(0, 0), (1, 1), (1, 1), (2, 0)]
    assert updates(events) == 2


@pytest.mark.parametrize("status", [Status.UP, Status.UNKNOWN, Status.LINK_BROKEN])
@pytest.mark.parametrize("view", [None, ZigbeeView(holding=False, warning=None, given_up=False, made=5.0), ZigbeeView(holding=False, warning="no answer", given_up=True, made=5.0)])
async def test_before_an_outage_the_list_says_what_there_will_be(hass: HomeAssistant, standby: MockConfigEntry, status: Status, view: ZigbeeView | None) -> None:
    heading, names = sections(build(hass, [zigbee(hass, "lock.back", "Back door")], "noir", status=status, zigbee=view))[-1]
    assert (heading, plain(hass, names)) == (ALSO, "Back door")


async def test_during_the_takeover_the_list_says_that_it_takes_a_while(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    view = ZigbeeView(holding=False, warning=None, given_up=False, made=5.0)
    heading, trying, names = sections(build(hass, [zigbee(hass, "lock.back", "Back door")], "noir", status=Status.DOWN, zigbee=view))[-1]
    assert (heading, plain(hass, trying), plain(hass, names)) == (NOT_YET, TRYING, "Back door")


@pytest.mark.parametrize(
    "view",
    [
        ZigbeeView(holding=False, warning="no answer", given_up=False, made=5.0),
        ZigbeeView(holding=False, warning="no answer", given_up=True, made=5.0),
        ZigbeeView(holding=False, warning=None, given_up=True, made=5.0),
        ZigbeeView(holding=False, warning="no copy", given_up=False, made=None),
        # It has the radio, but ZHA has not made anything of this device.
        ZigbeeView(holding=True, warning=None, given_up=False, made=5.0),
    ],
    ids=["warning", "given up", "given up before a restart", "no copy", "nothing from ZHA"],
)
async def test_without_a_takeover_the_list_promises_nothing(hass: HomeAssistant, standby: MockConfigEntry, view: ZigbeeView | None) -> None:
    heading, names = sections(build(hass, [zigbee(hass, "lock.back", "Back door")], "noir", status=Status.DOWN, zigbee=view))[-1]
    assert (heading, plain(hass, names)) == (NOT_AVAILABLE, "Back door")


@pytest.mark.parametrize("missing", [{"back"}, {"back", "side"}])
@pytest.mark.parametrize(("status", "holding"), [(Status.DOWN, True), (Status.DOWN, False), (Status.UP, True)])
async def test_devices_that_are_not_in_the_copy(hass: HomeAssistant, standby: MockConfigEntry, status: Status, holding: bool, missing: set[str]) -> None:
    """That is only said if it is true of all that are listed, and once ZHA runs."""
    shown = [zigbee(hass, "lock.back", "Back door"), zigbee(hass, "lock.side", "Side door"), zigbee(hass, "light.cabinet", "Cabinet", state="on")]
    view = ZigbeeView(holding=holding, warning=None, given_up=False, made=5.0)
    with patch("custom_components.lifeboat.dashboard.async_is_missing", lambda _, entry: entry.unique_id in missing):
        _, *texts, names = sections(build(hass, shown, "noir", status=status, zigbee=view))[-1]
    assert plain(hass, names) == "Back door, Side door"
    is_said = "These devices are not in the standby's copy of the Zigbee network." in [plain(hass, card) for card in texts]
    assert is_said is (status is Status.DOWN and holding and len(missing) == 2)


@pytest.mark.parametrize("entity_id", ["binary_sensor.leak", "sensor.temperature", "lock.back", "light.cabinet"])
@pytest.mark.parametrize(
    ("now", "is_old", "made"),
    [
        ("2026-12-23 16:00", False, "14:05"),
        ("2026-12-24 14:05", False, "14:05"),
        ("2026-12-24 14:06", True, "14:05 on December 23"),
    ],
)
async def test_the_age_of_zigbee_states(hass: HomeAssistant, standby: MockConfigEntry, freezer, entity_id: str, now: str, is_old: bool, made: str) -> None:
    """All of them are from the copy at first, also that of a lock."""
    freezer.move_to(dt_util.utc_from_timestamp(at(now)))
    view = ZigbeeView(holding=True, warning=None, given_up=False, made=at("2026-12-23 14:05"))
    (card,) = under_the_alert(build(hass, [zigbee(hass, entity_id, "Device", state="off")], "noir", status=Status.DOWN, zigbee=view))
    assert (alert(hass, card, "warning") if is_old else plain(hass, card)) == f"Zigbee states are from {made} unless the device has reported since."


@pytest.mark.parametrize("now", ["2026-12-23 16:00", "2026-12-24 14:06"])
async def test_no_age_without_zigbee_states(hass: HomeAssistant, standby: MockConfigEntry, freezer, now: str) -> None:
    freezer.move_to(dt_util.utc_from_timestamp(at(now)))
    shown = [add(hass, "sensor.other"), zigbee(hass, "sensor.asleep", "Asleep")]
    hass.states.async_set("sensor.other", "1")
    view = ZigbeeView(holding=True, warning=None, given_up=False, made=at("2026-12-23 14:05"))
    assert under_the_alert(build(hass, shown, "noir", status=Status.DOWN, zigbee=view)) == []


async def test_no_age_if_it_is_not_known(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    view = ZigbeeView(holding=True, warning=None, given_up=False, made=0)
    assert under_the_alert(build(hass, [zigbee(hass, "lock.back", "Back door", state="locked")], "noir", status=Status.DOWN, zigbee=view)) == []


async def test_the_warning(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    reason = "</ha-alert>{{ 1 }} [x](y): no answer"
    failing = ZigbeeView(holding=False, warning=reason, given_up=False, made=at("2026-12-23 14:05"))
    (card,) = under_the_alert(build(hass, [], "noir", status=Status.DOWN, zigbee=failing))
    assert alert(hass, card, "warning") == f"Zigbee devices cannot be controlled: {reason}."


@pytest.mark.parametrize(
    ("reason", "last"),
    [
        ("</ha-alert>{{ 1 }} [x](y): no answer", "Last reason: </ha-alert>{{ 1 }} [x](y): no answer."),
        # After a restart of the standby it is not known any more.
        (None, "Something else may be using it."),
    ],
)
async def test_the_warning_once_it_has_given_up(hass: HomeAssistant, standby: MockConfigEntry, reason: str | None, last: str) -> None:
    stopped = ZigbeeView(holding=False, warning=reason, given_up=True, made=at("2026-12-23 14:05"))
    card, button = under_the_alert(build(hass, [], "noir", status=Status.DOWN, zigbee=stopped))
    assert alert(hass, card, "warning") == (
        f"Lifeboat has failed several times to use the Zigbee radio and has stopped trying. {last} "
        'Make sure that the main server is really down, then press "Try again".'
    )
    assert button == {
        "type": "button",
        "name": "Try again",
        "icon": "mdi:refresh",
        "tap_action": {"action": "perform-action", "perform_action": "lifeboat.retry_zigbee_takeover"},
        "grid_options": FULL,
    }


async def test_without_a_copy_the_page_only_says_so_if_it_lists_zigbee_devices(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    view = ZigbeeView(holding=False, warning="no copy", given_up=False, made=None)
    assert under_the_alert(build(hass, [add(hass, "light.hall")], "noir", status=Status.DOWN, zigbee=view)) == []
    (card,) = under_the_alert(build(hass, [zigbee(hass, "lock.back", "Back door")], "noir", status=Status.DOWN, zigbee=view))
    assert alert(hass, card, "warning") == "Zigbee devices cannot be controlled: no copy."


@pytest.mark.parametrize("status", [Status.UP, Status.UNKNOWN, Status.LINK_BROKEN])
async def test_none_of_this_while_the_primary_is_up_except_the_card(hass: HomeAssistant, standby: MockConfigEntry, status: Status) -> None:
    shown = [zigbee(hass, "sensor.temperature", "Sensor", state="20"), zigbee(hass, "light.cabinet", "Lights")]
    view = ZigbeeView(holding=True, warning="no answer", given_up=True, made=0.0)
    config = build(hass, shown, "noir", status=status, zigbee=view)
    assert len(sections(config)[0]) == 1
    assert sections(config)[0] == sections(build(hass, shown, "noir", status=status))[0]
    assert sections(config)[-1][0] == ALSO
