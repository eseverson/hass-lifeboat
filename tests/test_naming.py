"""Tests for the keys both sides share and for the standby taking over the primary's names."""

import logging
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.naming import entity_key

from .home import Home

# The standby's own fabric and the primary's differ, so only the part after the node is shared.
FABRIC = "E230B0A000000000"
PRIMARY_KEY = "MatterNodeDevice-1-MatterLock-257-0"


@pytest.mark.parametrize("unique_id", [f"CF73B217C14F34A3-000000000000000F-{PRIMARY_KEY}", f"E230B0A000000000-0000000000000002-{PRIMARY_KEY}"])
def test_the_matter_key_is_the_same_on_both_sides(unique_id: str) -> None:
    assert entity_key("matter", unique_id) == PRIMARY_KEY


def test_other_keys_are_the_unique_id() -> None:
    unique_id = f"{FABRIC}-0000000000000002-x"
    assert entity_key("mqtt", unique_id) == unique_id


class Copy:
    """What the standby holds, under the names its integrations gave it."""

    def __init__(self, hass: HomeAssistant, home: Home) -> None:
        self.hass = hass
        self.home = home
        self.entities = er.async_get(hass)
        self.devices = dr.async_get(hass)
        self.areas = ar.async_get(hass)

    def matter(self, entity_id: str, node: int, key: str = PRIMARY_KEY, device_id: str | None = None) -> str:
        if device_id is None:
            device_id = self.home.device("matter", f"node {node}", identifier=f"deviceid_{FABRIC}-{node:016X}-MatterNodeDevice")
        domain, object_id = entity_id.split(".")
        unique_id = f"{FABRIC}-{node:016X}-{key}"
        entry = self.entities.async_get_or_create(domain, "matter", unique_id, suggested_object_id=object_id, device_id=device_id, config_entry=self.home.entry("matter"))
        assert entry.entity_id == entity_id
        return device_id

    def entry(self, entity_id: str) -> er.RegistryEntry:
        return self.entities.async_get(entity_id)

    def area_name(self, area_id: str | None) -> str | None:
        return self.areas.async_get_area(area_id).name if area_id else None


@pytest.fixture
def copy(hass: HomeAssistant, home: Home) -> Copy:
    return Copy(hass, home)


def lock_item(node: int = 7, **entity: Any) -> dict[str, Any]:
    fields = {"key": PRIMARY_KEY, "platform": "matter", "entity_id": "lock.front_door", "name": "Bolt", "icon": "mdi:door", "show": True, **entity}
    return {"kind": "matter", "standby_ref": [str(node)], "name": "Front door", "area": "Entry Hall", "entities": [fields]}


async def describe(primary, *items: dict[str, Any]) -> list[str]:
    reply = await primary("lifeboat/describe", devices=list(items))
    assert reply["success"], reply
    return reply["result"]["missing"]


async def test_names_and_areas_are_applied(standby: MockConfigEntry, primary, copy: Copy) -> None:
    device_id = copy.matter("lock.matter_lock", 7)
    assert await describe(primary, lock_item()) == []

    entry = copy.entry("lock.front_door")
    assert (entry.name, entry.icon, entry.area_id) == ("Bolt", "mdi:door", None)
    device = copy.devices.async_get(device_id)
    assert (device.name_by_user, copy.area_name(device.area_id)) == ("Front door", "Entry Hall")
    assert standby.runtime_data.shown == ["lock.front_door"]


async def test_the_node_and_the_key_pick_the_entity(standby: MockConfigEntry, primary, copy: Copy) -> None:
    copy.matter("lock.other_node", 8)
    device_id = copy.matter("lock.matter_lock", 7)
    copy.matter("lock.second", 7, "MatterNodeDevice-2-MatterLock-257-0", device_id)
    assert await describe(primary, lock_item()) == []
    assert copy.entry("lock.front_door").unique_id == f"{FABRIC}-{7:016X}-{PRIMARY_KEY}"
    assert copy.entry("lock.other_node").name is None
    assert copy.entry("lock.second").name is None


async def test_an_area_of_the_entity_and_an_area_that_exists(standby: MockConfigEntry, primary, copy: Copy) -> None:
    device_id = copy.matter("lock.matter_lock", 7)
    existing = copy.areas.async_create("entry hall").id
    porch = lock_item(area="Porch")
    assert await describe(primary, porch) == []
    # Names are matched as the area registry normalizes them.
    assert copy.devices.async_get(device_id).area_id == existing
    assert copy.area_name(copy.entry("lock.front_door").area_id) == "Porch"

    assert await describe(primary, {**lock_item(), "area": None}) == []
    assert copy.devices.async_get(device_id).area_id is None
    assert copy.entry("lock.front_door").area_id is None


async def test_a_taken_entity_id_is_left_alone_and_logged_once(standby: MockConfigEntry, primary, copy: Copy, home: Home, caplog: pytest.LogCaptureFixture) -> None:
    home.entity("lock.front_door", "demo")
    copy.matter("lock.matter_lock", 7)
    for _ in range(2):
        assert await describe(primary, lock_item()) == []
    assert copy.entry("lock.front_door").platform == "demo"
    assert copy.entry("lock.matter_lock").name == "Bolt"
    assert standby.runtime_data.shown == ["lock.matter_lock"]
    messages = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING and "lock.front_door" in record.getMessage()]
    assert len(messages) == 1


async def test_an_id_freed_in_the_same_description_is_taken(standby: MockConfigEntry, primary, copy: Copy) -> None:
    copy.matter("lock.front_door", 7)
    copy.matter("lock.matter_lock", 8)
    moved = lock_item(7, entity_id="lock.back_door")
    assert await describe(primary, lock_item(8), moved) == []
    assert copy.entry("lock.back_door").unique_id.startswith(f"{FABRIC}-{7:016X}-")
    assert copy.entry("lock.front_door").unique_id.startswith(f"{FABRIC}-{8:016X}-")
    assert standby.runtime_data.shown == ["lock.front_door", "lock.back_door"]


async def test_applying_twice_changes_nothing(hass: HomeAssistant, standby: MockConfigEntry, primary, copy: Copy) -> None:
    copy.matter("lock.matter_lock", 7)
    await describe(primary, lock_item(area="Porch"))
    changes: list[str] = []

    @callback
    def changed(event: Any) -> None:
        changes.append(event.event_type)

    for event_type in (er.EVENT_ENTITY_REGISTRY_UPDATED, dr.EVENT_DEVICE_REGISTRY_UPDATED, ar.EVENT_AREA_REGISTRY_UPDATED):
        hass.bus.async_listen(event_type, changed)
    await describe(primary, lock_item(area="Porch"))
    assert changes == []


async def test_entities_not_created_yet_are_missing_until_they_are(standby: MockConfigEntry, primary, copy: Copy) -> None:
    assert await describe(primary, lock_item()) == ["lock.front_door"]
    assert standby.runtime_data.shown == []
    copy.matter("lock.matter_lock", 7)
    assert await describe(primary, lock_item()) == []
    assert standby.runtime_data.shown == ["lock.front_door"]


async def test_the_description_replaces_what_is_shown(standby: MockConfigEntry, primary, copy: Copy) -> None:
    copy.matter("lock.matter_lock", 7)
    copy.matter("lock.other", 8)
    hidden = lock_item(8, entity_id="lock.back_door", show=False)
    assert await describe(primary, lock_item(), hidden) == []
    assert standby.runtime_data.shown == ["lock.front_door"]
    assert await describe(primary) == []
    assert standby.runtime_data.shown == []
    assert copy.entry("lock.front_door").name == "Bolt"


async def test_mqtt_entities_are_found_by_unique_id(standby: MockConfigEntry, primary, copy: Copy, home: Home) -> None:
    device_id = home.device("mqtt", "plug")
    home.entity("switch.plug", "mqtt", device_id)
    home.entity("switch.lone", "mqtt")
    plug = {"kind": "mqtt", "standby_ref": ["plug"], "name": "Kettle", "area": "Kitchen", "entities": [{"key": "plug", "platform": "mqtt", "entity_id": "switch.kettle", "show": True}]}
    lone = {"kind": "mqtt", "standby_ref": ["lone"], "name": None, "area": None, "entities": [{"key": "lone", "platform": "mqtt", "entity_id": "switch.pump", "name": "Pump", "show": True}]}
    assert await describe(primary, plug, lone) == []
    assert copy.devices.async_get(device_id).name_by_user == "Kettle"
    assert copy.entry("switch.pump").name == "Pump"
    assert standby.runtime_data.shown == ["switch.kettle", "switch.pump"]


async def test_a_child_device_gets_its_own_name(standby: MockConfigEntry, primary, copy: Copy, home: Home) -> None:
    bridge = home.device("matter", "bridge", identifier=f"deviceid_{FABRIC}-{7:016X}-MatterNodeDevice")
    child = home.child("matter", bridge, "child", identifier=f"deviceid_{FABRIC}-{7:016X}-3")
    copy.matter("lock.matter_lock", 7, device_id=child)
    assert await describe(primary, lock_item()) == []
    device = copy.devices.async_get(child)
    assert (device.name_by_user, copy.area_name(device.area_id)) == ("Front door", "Entry Hall")
    assert copy.devices.async_get(bridge).name_by_user is None


async def test_one_bad_item_does_not_stop_the_others(standby: MockConfigEntry, primary, copy: Copy, caplog: pytest.LogCaptureFixture) -> None:
    copy.matter("lock.matter_lock", 7)
    bad = [None, {"kind": "matter"}, {**lock_item(), "standby_ref": ["no node"]}, {**lock_item(), "entities": [{"key": PRIMARY_KEY}]}, {**lock_item(), "kind": "added_later"}]
    good = {**lock_item(), "added_later": 1}
    assert await describe(primary, *bad, good) == []
    assert copy.entry("lock.front_door").name == "Bolt"
    assert standby.runtime_data.shown == ["lock.front_door"]
    assert "Could not apply" in caplog.text
