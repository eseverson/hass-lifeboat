"""Tests for the generated essentials page."""

import logging
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.components import frontend
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_capture_events, async_fire_time_changed

from custom_components.lifeboat.const import DOMAIN
from custom_components.lifeboat.dashboard import LifeboatDashboard, build

from .conftest import HELLO

SENSOR = "binary_sensor.lifeboat_primary"
EMPTY = 'Nothing is set up yet. Label a device "critical" on the main server.'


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
    assert "name" not in sections(build(hass, [], ""))[0][0]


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
    assert tile == {"type": "tile", "entity": entity_id, "tap_action": {"action": action}, "icon_tap_action": {"action": action}}


@pytest.mark.parametrize("domain", ["button", "input_button"])
async def test_buttons_ask_first(hass: HomeAssistant, standby: MockConfigEntry, domain: str) -> None:
    (tile,) = tiles(build(hass, [add(hass, f"{domain}.gate")], "noir"))
    press = {"action": "perform-action", "perform_action": f"{domain}.press", "target": {"entity_id": f"{domain}.gate"}, "confirmation": True}
    assert tile["tap_action"] == tile["icon_tap_action"] == press


async def test_locks_ask_only_to_unlock(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    unlock, lock = tiles(build(hass, [add(hass, "lock.door")], "noir"))
    target = {"entity_id": "lock.door"}
    assert unlock["visibility"] == [{"condition": "state", "entity": "lock.door", "state": "locked"}]
    assert unlock["tap_action"] == {"action": "perform-action", "perform_action": "lock.unlock", "target": target, "confirmation": True}
    assert lock["visibility"] == [{"condition": "state", "entity": "lock.door", "state_not": "locked"}]
    assert lock["tap_action"] == {"action": "perform-action", "perform_action": "lock.lock", "target": target}
    for tile in (unlock, lock):
        assert tile["icon_tap_action"] == tile["tap_action"]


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
