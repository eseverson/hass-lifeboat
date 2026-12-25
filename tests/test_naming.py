"""Tests for the keys both sides share and for the standby taking over the primary's names."""

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.naming import async_describe, entity_key
from custom_components.lifeboat.plan import Adopted, Kind

from .fake_matter import FakeDevice, FakeMatterHelpers, FakeNode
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

    def matter(self, entity_id: str, node: int, key: str = PRIMARY_KEY, device_id: str | None = None, fabric: str = FABRIC, **kwargs: Any) -> str:
        if device_id is None:
            device_id = self.home.device("matter", f"node {node} of {fabric}", identifier=f"deviceid_{fabric}-{node:016X}-MatterNodeDevice")
        domain, object_id = entity_id.split(".")
        unique_id = f"{fabric}-{node:016X}-{key}"
        entry = self.entities.async_get_or_create(domain, "matter", unique_id, suggested_object_id=object_id, device_id=device_id, config_entry=self.home.entry("matter"), **kwargs)
        assert entry.entity_id == entity_id
        return device_id

    def entry(self, entity_id: str) -> er.RegistryEntry:
        return self.entities.async_get(entity_id)

    def area_name(self, area_id: str | None) -> str | None:
        return self.areas.async_get_area(area_id).name if area_id else None


@pytest.fixture
def copy(hass: HomeAssistant, home: Home, matter: FakeMatterHelpers) -> Copy:
    matter.client.server_info.compressed_fabric_id = int(FABRIC, 16)
    return Copy(hass, home)


def lock_item(node: int = 7, **entity: Any) -> dict[str, Any]:
    fields = {"key": PRIMARY_KEY, "platform": "matter", "entity_id": "lock.front_door", "name": "Bolt", "icon": "mdi:door", "show": True, **entity}
    return {"kind": "matter", "standby_ref": [str(node)], "name": "Front door", "area": "Entry Hall", "entities": [fields]}


async def describe_all(primary, *items: dict[str, Any], **fields: Any) -> dict[str, list[str]]:
    reply = await primary("lifeboat/describe", devices=list(items), **fields)
    assert reply["success"], reply
    return reply["result"]


async def describe(primary, *items: dict[str, Any], **fields: Any) -> list[str]:
    """What the standby says is missing."""
    result = await describe_all(primary, *items, **fields)
    assert result["unchecked"] == []
    return result["missing"]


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


async def test_held_devices_stay_on_the_page_after_the_described_ones(standby: MockConfigEntry, primary, copy: Copy, home: Home, matter: FakeMatterHelpers) -> None:
    copy.matter("lock.front_door", 7)
    copy.matter("lock.back_door", 26)
    home.entity("switch.kettle", "mqtt", home.device("mqtt", "plug"))
    lock, back = lock_item(), lock_item(26, entity_id="lock.back_door")
    plug = {"kind": "mqtt", "standby_ref": ["kettle"], "entities": [{"key": "kettle", "entity_id": "switch.kettle", "show": True}]}
    assert await describe(primary, lock, plug, back) == []
    held = [{"kind": "matter", "standby_ref": ["26"]}, {"kind": "matter", "standby_ref": ["7"]}]
    # In their old order, and nothing is changed on them.
    copy.entities.async_update_entity("lock.front_door", name="Mine")
    assert await describe(primary, plug, held=held) == []
    assert standby.runtime_data.shown == ["switch.kettle", "lock.front_door", "lock.back_door"]
    assert copy.entry("lock.front_door").name == "Mine"

    # Matter need not be running here for that.
    matter.client.server_info = None
    assert await describe(primary, held=[*held, {"kind": "mqtt", "standby_ref": ["other", "kettle"]}]) == []
    assert standby.runtime_data.shown == ["switch.kettle", "lock.front_door", "lock.back_door"]
    assert await describe(primary, held=held[:1]) == []
    assert standby.runtime_data.shown == ["lock.back_door"]
    # What is off the page does not come back without a description.
    assert await describe(primary, held=held) == []
    assert standby.runtime_data.shown == ["lock.back_door"]


async def test_a_held_device_is_shown_once_and_a_bad_one_is_skipped(standby: MockConfigEntry, primary, copy: Copy) -> None:
    copy.matter("lock.front_door", 7)
    copy.matter("lock.back_door", 8)
    back = lock_item(8, entity_id="lock.back_door")
    assert await describe(primary, lock_item(), back) == []
    held = [None, {"kind": "matter"}, {"kind": "added_later", "standby_ref": ["7"]}, {"kind": "matter", "standby_ref": ["8"], "added_later": 1}]
    assert await describe(primary, back, held=held) == []
    assert standby.runtime_data.shown == ["lock.back_door"]


async def test_a_held_node_of_an_earlier_fabric_is_not_kept(standby: MockConfigEntry, primary, copy: Copy, matter: FakeMatterHelpers) -> None:
    copy.matter("lock.front_door", 7)
    assert await describe(primary, lock_item()) == []
    matter.client.server_info.compressed_fabric_id = 0xBB
    assert await describe(primary, held=[{"kind": "matter", "standby_ref": ["7"]}]) == []
    assert standby.runtime_data.shown == []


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


@pytest.mark.parametrize("platform", [kind.value for kind in Kind if kind is not Kind.UNSUPPORTED])
def test_the_primary_says_what_a_sensor_is_shown_as(hass: HomeAssistant, home: Home, platform: str) -> None:
    """The standby has to announce the same sensors that the label picks on the primary."""
    device = home.device(platform, "sink", labeled=True)
    home.entity("binary_sensor.cable", platform, device, original_device_class="problem")
    home.entities.async_update_entity("binary_sensor.cable", device_class="moisture")
    home.entity("binary_sensor.leak", platform, device, original_device_class="moisture")
    home.entity("binary_sensor.other", platform, device)
    home.entity("sensor.humidity", platform, device, original_device_class="moisture")
    [target] = home.targets()
    [item] = async_describe(hass, [target], {device: Adopted(target.kind, ["sink"])})[device]
    assert {entity["entity_id"]: entity.get("device_class", "not said") for entity in item["entities"]} == {
        "binary_sensor.cable": "moisture",
        "binary_sensor.leak": "moisture",
        "binary_sensor.other": None,
        "sensor.humidity": "not said",
    }


@pytest.mark.parametrize(
    ("says", "before", "described", "after"),
    [
        ("problem", None, {"device_class": "moisture"}, "moisture"),
        ("moisture", None, {"device_class": "moisture"}, None),
        # The user has set it back on the primary, or taken a false alarm out.
        ("problem", "moisture", {"device_class": "problem"}, None),
        ("moisture", None, {"device_class": "door"}, "door"),
        # A primary that is older than this says nothing about it.
        ("problem", "moisture", {}, "moisture"),
    ],
)
async def test_a_sensor_is_shown_as_on_the_primary(standby: MockConfigEntry, primary, copy: Copy, home: Home, says: str, before: str | None, described: dict[str, str], after: str | None) -> None:
    home.entity("binary_sensor.cable", "mqtt", home.device("mqtt", "sink"), original_device_class=says)
    home.entities.async_update_entity("binary_sensor.cable", device_class=before)
    entity = {"key": "cable", "platform": "mqtt", "entity_id": "binary_sensor.cable", "show": True, **described}
    assert await describe(primary, {"kind": "mqtt", "standby_ref": ["cable"], "entities": [entity]}) == []
    assert copy.entry("binary_sensor.cable").device_class == after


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
    bad = [None, {"kind": "matter"}, {**lock_item(), "standby_ref": ["no node"]}]
    good = {**lock_item(), "added_later": 1}
    assert await describe(primary, *bad, good) == []
    assert copy.entry("lock.front_door").name == "Bolt"
    assert standby.runtime_data.shown == ["lock.front_door"]
    assert "Could not apply" in caplog.text


async def test_one_bad_entity_does_not_cost_its_device_the_rest(standby: MockConfigEntry, primary, copy: Copy) -> None:
    device_id = copy.matter("lock.matter_lock", 7)
    item = lock_item()
    item["entities"] = [None, {"key": PRIMARY_KEY}, {**item["entities"][0], "name": 5}, *item["entities"]]
    assert await describe(primary, item) == []
    assert copy.entry("lock.front_door").name == "Bolt"
    device = copy.devices.async_get(device_id)
    assert (device.name_by_user, copy.area_name(device.area_id)) == ("Front door", "Entry Hall")
    assert standby.runtime_data.shown == ["lock.front_door"]


@pytest.mark.parametrize(
    "changes",
    [{"area": 5}, {"kind": "added_later"}, {"standby_ref": ["no node"]}, {"standby_ref": []}, {"entities": [{**lock_item()["entities"][0], "name": 5}]}, {"entities": [None, {"entity_id": 5}, {"entity_id": "lock.front_door"}]}],
    ids=["bad field", "unknown kind", "bad node", "no node", "bad entity", "no key"],
)
async def test_the_entities_of_what_cannot_be_applied_are_missing(standby: MockConfigEntry, primary, copy: Copy, changes: dict[str, Any]) -> None:
    copy.matter("lock.front_door", 7)
    copy.matter("lock.back_door", 8)
    back = lock_item(8, entity_id="lock.back_door")
    assert await describe(primary, back, {**lock_item(), **changes}) == ["lock.front_door"]
    assert standby.runtime_data.shown == ["lock.back_door"]


async def test_a_device_that_only_kept_its_old_name_is_not_missing(standby: MockConfigEntry, primary, copy: Copy, monkeypatch: pytest.MonkeyPatch) -> None:
    copy.matter("lock.front_door", 7)
    monkeypatch.setattr("custom_components.lifeboat.naming._apply_device", MagicMock(side_effect=RuntimeError("boom")))
    assert await describe(primary, lock_item()) == []
    assert standby.runtime_data.shown == ["lock.front_door"]


@pytest.mark.parametrize("bad", [5, {"kind": "matter"}, {"kind": "matter", "entities": 5}])
async def test_an_item_that_names_no_entities_is_skipped(standby: MockConfigEntry, primary, copy: Copy, bad: Any) -> None:
    assert await describe(primary, bad) == []


async def test_what_cannot_be_applied_is_logged_once(standby: MockConfigEntry, primary, copy: Copy, caplog: pytest.LogCaptureFixture) -> None:
    copy.matter("lock.matter_lock", 7)
    bad_entity = {**lock_item(), "entities": [{"key": PRIMARY_KEY}]}
    unknown = {**lock_item(), "kind": "added_later", "entities": []}
    for _ in range(2):
        assert await describe(primary, {"kind": "matter"}, bad_entity, unknown, {**unknown, "name": "Another"}) == []
    records = [record for record in caplog.records if record.name.startswith("custom_components") and record.levelno >= logging.WARNING]
    assert len(records) == 3
    assert [bool(record.exc_info) for record in records if "added_later" in record.getMessage()] == [False]


async def test_only_the_current_fabric_counts(standby: MockConfigEntry, primary, copy: Copy, matter: FakeMatterHelpers) -> None:
    old = copy.matter("lock.old_lock", 7, fabric="1111111111111111")
    assert await describe(primary, lock_item()) == ["lock.front_door"]
    copy.matter("lock.matter_lock", 7)
    # Registered before and after the current one, so that order does not decide.
    copy.matter("lock.older_lock", 7, fabric="2222222222222222")
    assert await describe(primary, lock_item()) == []
    assert copy.entry("lock.front_door").unique_id.startswith(FABRIC)
    assert copy.devices.async_get(old).name_by_user is None


@pytest.mark.parametrize("state", ["connecting", "not loaded"])
async def test_what_was_shown_stays_while_matter_is_starting(hass: HomeAssistant, standby: MockConfigEntry, primary, copy: Copy, home: Home, matter: FakeMatterHelpers, state: str) -> None:
    """The primary can be gone before Matter is up, and the page is needed then."""
    home.entity("switch.kettle", "mqtt", home.device("mqtt", "plug"))
    device_id = copy.matter("lock.front_door", 7)
    copy.matter("sensor.battery", 7, "battery", device_id)
    copy.matter("lock.back_door", 8)
    copy.matter("lock.never_shown", 9)
    lock, back, new = lock_item(), lock_item(8, entity_id="lock.back_door"), lock_item(9, entity_id="lock.never_shown")
    lock["entities"].append({"key": "battery", "entity_id": "sensor.battery"})
    plug = {"kind": "mqtt", "standby_ref": ["kettle"], "entities": [{"key": "kettle", "entity_id": "switch.kettle", "show": True}]}
    assert await describe(primary, lock, plug, back) == []

    if state == "connecting":
        matter.client.server_info = None
    else:
        home.entry("matter").mock_state(hass, ConfigEntryState.SETUP_RETRY)
    renamed = {**lock, "name": "Main door"}
    result = await describe_all(primary, back, renamed, new, plug, held=[{"kind": "matter", "standby_ref": ["8"]}])
    assert standby.runtime_data.shown == ["lock.back_door", "lock.front_door", "switch.kettle"]
    # Whether they are still there is not known. The others were not on the page, so they are not there now.
    assert result == {"missing": ["sensor.battery", "lock.never_shown"], "unchecked": ["lock.back_door", "lock.front_door"]}
    # Nor is it known whose they are, so nothing is changed on them.
    assert copy.devices.async_get(device_id).name_by_user == "Front door"
    # What the primary no longer shares goes all the same.
    assert (await describe_all(primary, {**renamed, "entities": [{**lock["entities"][0], "show": False}]}))["unchecked"] == []
    assert standby.runtime_data.shown == []


async def test_a_shown_entity_that_its_integration_disabled_is_enabled(standby: MockConfigEntry, primary, copy: Copy) -> None:
    off = er.RegistryEntryDisabler.INTEGRATION
    copy.matter("lock.matter_lock", 7, disabled_by=off)
    copy.matter("lock.hidden_one", 8, disabled_by=off)
    copy.matter("lock.by_the_user", 9, disabled_by=er.RegistryEntryDisabler.USER)
    hidden = lock_item(8, entity_id="lock.hidden_one", show=False)
    by_the_user = lock_item(9, entity_id="lock.by_the_user")
    assert await describe(primary, lock_item(), hidden, by_the_user) == []
    assert copy.entry("lock.front_door").disabled_by is None
    assert copy.entry("lock.hidden_one").disabled_by is off
    assert copy.entry("lock.by_the_user").disabled_by is er.RegistryEntryDisabler.USER


async def test_a_node_that_is_another_device_is_left_alone(standby: MockConfigEntry, primary, copy: Copy, matter: FakeMatterHelpers) -> None:
    device_id = copy.matter("lock.matter_lock", 7)
    info = matter.client.nodes.setdefault(7, FakeNode(7, FakeDevice({}), own=2)).device.info
    identity = {"vendor_id": info.vendorID, "product_id": info.productID, "serial_number": info.serialNumber, "unique_id": info.uniqueID}
    # A restored backup can have given the node ID to another device.
    assert await describe(primary, {**lock_item(), **identity, "unique_id": "another"}) == ["lock.front_door"]
    assert copy.entry("lock.matter_lock").name is None
    assert copy.devices.async_get(device_id).name_by_user is None
    assert standby.runtime_data.shown == []

    assert await describe(primary, {**lock_item(), **identity}) == []
    assert copy.entry("lock.front_door").name == "Bolt"
