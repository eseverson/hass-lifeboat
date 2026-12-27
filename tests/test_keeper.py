"""Tests for sharing the primary's Matter devices with the standby and taking them back."""

import asyncio
import dataclasses
import logging
from typing import Any

import pytest
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import Context, CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration
from matter_server.common.errors import NodeNotResolving
from pytest_homeassistant.common import MockConfigEntry, MockUser

from custom_components.lifeboat.const import DOMAIN, REASON_UPDATE
from custom_components.lifeboat.homekit import REASON_TRANSPORT
from custom_components.lifeboat.plan import Adopted, Kind

from .fake_matter import CODE
from .fake_standby import FakeStandby, until
from .home import Home
from .household import Household

STORE = "lifeboat.primary"
NAME = "Give the standby Home Assistant a unique name (Settings > System > Home information) and restart it"
NAME_TAKEN = "The device already has a pairing with the standby's name. If that is left over from a standby that no longer exists, remove it under Manage fabrics on the device's page, otherwise give the standby a unique name (Settings > System > Home information) and restart it"
OWN_FABRIC = "00000000000000AA"
MINUTES = 60
DAY = 86400


async def test_pairing_stores_the_node_and_the_new_index(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add(labels={1: "Google", 3: "noir"})
    await house.start()
    # Index 2 was free, so the new pairing is not the last one in the list.
    assert house.labels(lock) == {1: "Google", 2: "Lifeboat", 3: "noir"}
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}
    assert house.keeper.problems == {}
    assert house.client.made("open_commissioning_window") == [(15, 300)]
    assert house.sent("adopt_matter") == [{"token": CODE}]
    # It could have had the device already.
    assert house.server.types().index("find_matter") < house.server.types().index("adopt_matter")
    assert len(house.sent("find_matter")) == 1
    assert hass_storage[STORE]["data"] == {
        "matter_fabric": "0000000000000ABC",
        "adopted": {lock: {"kind": "matter", "standby_ref": ["7"], "fabric_index": 2, "fabric_label": "Lifeboat", "identity": house.identity(lock), "releasing": False, "controller": None}},
        "replaced": {},
        "last_slot": [],
        "label": {"configured": "critical", "label_id": "critical", "created_at": lr.async_get(house.hass).async_get_label("critical").created_at.isoformat()},
        "carriers": {lock: [lock]},
        "zigbee": None,
    }

    # Neither another run nor a restart pairs it again.
    await house.keeper.reconcile()
    assert await house.hass.config_entries.async_reload(house.entry.entry_id)
    await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()
    assert len(house.sent("adopt_matter")) == 1
    assert house.client.made("remove_matter_fabric") == []


@pytest.mark.parametrize(
    ("joins", "tells_index"),
    [([], True), (["Other"], True), ([], False), (["Other"], False), (["Lifeboat", "Lifeboat"], False)],
    ids=["nothing new", "another label", "nothing new, old standby", "another label, old standby", "two with the label, old standby"],
)
async def test_an_unclear_pairing_is_a_failure_but_keeps_the_node(house: Household, joins: list[str], tells_index: bool) -> None:
    lock = house.add()
    house.joins = joins
    house.tells_index = tells_index
    await house.start()
    assert house.keeper.adopted == {lock: house.record(lock, "7")}
    assert "which pairing" in house.keeper.problems[lock]
    assert house.client.made("remove_matter_fabric") == []

    # The standby has it, so it is never paired a second time, however long that takes to sort out.
    await house.later(11 * MINUTES)
    assert len(house.sent("adopt_matter")) == 1

    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == [{"node_id": 7, **house.identity(lock)}]
    assert house.keeper.adopted == {}
    assert house.client.made("remove_matter_fabric") == []
    # Nobody knows whether the standby's pairing is really gone.
    issue = house.issue(f"pairing_may_remain_{lock}")
    assert issue.is_fixable
    assert issue.translation_placeholders == {"device": "The lock"}


async def leave_unclear_pairing(house: Household, labels: dict[int, str]) -> str:
    """Release a device whose pairing with the standby was never told apart, and return its device ID."""
    lock = house.add(labels=labels)
    house.joins = []
    await house.start()
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}
    return lock


async def test_a_pairing_that_may_remain_is_shown_until_the_user_has_looked(house: Household) -> None:
    lock = await leave_unclear_pairing(house, {1: "Google", 3: "noir"})
    # The record is gone, so nothing else would bring it up again.
    house.label(lock, True)
    await house.keeper.reconcile()
    house.label(lock, False)
    await house.keeper.reconcile()
    assert await house.hass.config_entries.async_reload(house.entry.entry_id)
    await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()
    issue = house.issue(f"pairing_may_remain_{lock}")
    assert issue.is_persistent
    result = await house.confirm(issue.issue_id)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert house.issue(issue.issue_id) is None
    # That was no permission to take a slot.
    assert house.keeper._last_slot == set()  # noqa: SLF001


@pytest.mark.parametrize("left", [False, True], ids=["nothing left", "one left"])
async def test_a_new_pairing_settles_whether_an_old_one_remains(house: Household, left: bool) -> None:
    lock = await leave_unclear_pairing(house, {1: "Google", 3: "noir"})
    if left:
        # The old one is of a standby that has been replaced since, by one of the same name.
        house.labels(lock).update({2: "Lifeboat", 4: "Lifeboat"})
        house.nodes = {9: (house.node(lock).device, 4)}
    else:
        house.joins = ["Lifeboat"]
    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {lock: house.record(lock, "9" if left else "7", 4 if left else 2)}
    # Whoever follows the issue removes an entry with the standby's name, which would now be the one in use.
    assert (house.issue(f"pairing_may_remain_{lock}") is not None) is left


async def test_removing_the_entry_also_removes_the_issue_about_a_pairing_that_may_remain(house: Household) -> None:
    lock = await leave_unclear_pairing(house, {1: "Google", 3: "noir"})
    await house.hass.config_entries.async_remove(house.entry.entry_id)
    assert house.issue(f"pairing_may_remain_{lock}") is None


async def test_no_pairing_of_the_standby_remains_where_there_is_only_our_own(house: Household) -> None:
    lock = await leave_unclear_pairing(house, {3: "noir"})
    assert house.issue(f"pairing_may_remain_{lock}") is None


async def test_nobody_is_sent_to_a_device_that_is_gone(house: Household) -> None:
    lock = house.add()
    house.joins = []
    await house.start()
    house.home.devices.async_remove_device(lock)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}
    assert house.issue(f"pairing_may_remain_{lock}") is None


async def test_a_pairing_may_remain_on_a_device_that_does_not_answer(house: Household) -> None:
    lock = house.add()
    house.joins = []
    await house.start()
    house.node(lock).available = False
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}
    assert house.issue(f"pairing_may_remain_{lock}") is not None


async def test_the_standby_knows_which_of_two_pairings_is_its_own(house: Household) -> None:
    lock = house.add(labels={1: "Google", 3: "noir"})
    adopt = house.server.replies["lifeboat/adopt_matter"]

    def adopt_with_a_namesake(message: dict[str, Any]) -> dict[str, Any]:
        reply = adopt(message)
        house.node(lock).device.join("Lifeboat")
        return reply

    house.server.replies["lifeboat/adopt_matter"] = adopt_with_a_namesake
    await house.start()
    assert house.labels(lock) == {1: "Google", 2: "Lifeboat", 3: "noir", 4: "Lifeboat"}
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}


@pytest.mark.parametrize("tells_index", [True, False])
async def test_a_pairing_that_gets_its_label_late_is_completed(house: Household, tells_index: bool) -> None:
    lock = house.add(labels={1: "Google", 2: "noir"}, own=2)
    house.tells_index = tells_index
    house.joins = [""]
    await house.start()
    assert house.keeper.adopted[lock].fabric_index is None
    house.labels(lock)[3] = "Lifeboat"
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {lock: house.record(lock, "7", 3)})
    assert house.keeper.problems == {}
    assert len(house.sent("adopt_matter")) == 1


async def test_completing_a_record_takes_the_node_the_standby_has_now(house: Household) -> None:
    lock = house.add()
    house.joins = [""]
    await house.start()
    assert house.keeper.adopted == {lock: house.record(lock, "7")}
    device, index = house.nodes.pop(7)
    house.nodes[9] = (device, index)
    house.labels(lock)[index] = "Lifeboat"
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {lock: house.record(lock, "9", index)})
    house.label(lock, False)
    await house.keeper.reconcile()
    assert [message["node_id"] for message in house.sent("release_matter")] == [9]
    assert house.nodes == {}


async def test_a_record_keeps_its_node_if_the_standby_does_not_find_the_device(house: Household) -> None:
    lock = house.add()
    house.joins = [""]
    await house.start()
    house.nodes.clear()
    await house.later(11 * MINUTES)
    await until(lambda: len(house.sent("find_matter")) == 2)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {lock: house.record(lock, "7")}


async def test_a_late_label_on_another_pairing_completes_nothing(house: Household) -> None:
    lock = house.add(labels={1: "Google", 2: "noir"}, own=2)
    house.joins = [""]
    await house.start()
    house.labels(lock)[4] = "Lifeboat"
    await house.later(11 * MINUTES)
    await until(lambda: len(house.sent("find_matter")) == 2)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {lock: house.record(lock, "7")}


@pytest.mark.parametrize("tells_index", [True, False])
async def test_an_index_that_another_controller_left_meanwhile_needs_the_word_of_the_standby(house: Household, tells_index: bool) -> None:
    lock = house.add(labels={1: "Google", 2: "noir"}, own=2)
    device = house.node(lock).device

    def adopt(_message: dict[str, Any]) -> dict[str, Any]:
        device.labels[1] = "Lifeboat"
        return {"node_id": 7, "fabric_index": 1} if tells_index else {"node_id": 7}

    house.server.replies["lifeboat/adopt_matter"] = adopt
    await house.start()
    assert house.keeper.adopted == {lock: house.record(lock, "7", 1 if tells_index else None)}


async def test_the_last_slot_is_used_only_after_a_confirmation(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add(labels={1: "Google", 2: "Apple", 3: "noir", 4: "Aqara"})
    await house.start()
    issue = house.issue(f"last_slot_{lock}")
    assert issue.is_fixable
    assert issue.translation_placeholders == {"device": "The lock"}
    assert "last" in house.keeper.problems[lock]
    assert house.client.made("open_commissioning_window") == []
    assert house.keeper.adopted == {}

    house.server.replies["lifeboat/adopt_matter"], pair = "matter_failed", house.server.replies["lifeboat/adopt_matter"]
    assert (await house.confirm(f"last_slot_{lock}"))["type"] is FlowResultType.CREATE_ENTRY
    assert len(house.sent("adopt_matter")) == 1
    assert hass_storage[STORE]["data"]["last_slot"] == [lock]

    # A retry does not ask again, not even after a restart.
    house.server.replies["lifeboat/adopt_matter"] = pair
    assert await house.hass.config_entries.async_reload(house.entry.entry_id)
    await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()
    assert house.issue(f"last_slot_{lock}") is None
    assert house.labels(lock)[5] == "Lifeboat"
    assert house.keeper.adopted[lock].fabric_index == 5
    assert hass_storage[STORE]["data"]["last_slot"] == []

    # Labeling it anew is a new decision.
    house.label(lock, False)
    await house.keeper.reconcile()
    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.issue(f"last_slot_{lock}") is not None


async def test_the_last_slot_issue_goes_away_with_its_cause(house: Household) -> None:
    lock = house.add(labels={1: "Google", 2: "Apple", 3: "noir", 4: "Aqara"})
    light = house.add("light", labels={1: "Google", 2: "Apple", 3: "noir", 4: "Aqara"})
    await house.start()
    house.label(lock, False)
    del house.labels(light)[1]
    await house.keeper.reconcile()
    assert house.issue(f"last_slot_{lock}") is None
    assert house.issue(f"last_slot_{light}") is None
    assert list(house.keeper.adopted) == [light]
    assert house.keeper.problems == {}


async def test_a_full_device_is_only_reported(house: Household) -> None:
    lock = house.add(labels={1: "Google", 3: "noir"}, supported=2)
    await house.start()
    issue = house.issue(f"no_slot_{lock}")
    assert not issue.is_fixable
    assert issue.translation_placeholders == {"device": "The lock"}
    assert "slot" in house.keeper.problems[lock]
    assert house.client.made("open_commissioning_window") == []

    # Down to the last one, which is another question.
    house.node(lock).device.supported = 3
    await house.keeper.reconcile()
    assert house.issue(f"no_slot_{lock}") is None
    assert house.issue(f"last_slot_{lock}") is not None
    house.node(lock).device.supported = 5
    await house.keeper.reconcile()
    assert house.issue(f"last_slot_{lock}") is None
    assert lock in house.keeper.adopted


async def test_a_standby_without_a_name_is_refused(house: Household) -> None:
    lock = house.add()
    house.hello(matter_label="")
    await house.start()
    assert house.keeper.problems == {lock: NAME}
    assert house.client.calls == []
    house.hello(matter_label="Lifeboat")
    await house.keeper.reconcile()
    assert lock in house.keeper.adopted


async def test_a_standby_that_could_not_read_its_name_is_not_ready(house: Household) -> None:
    lock = house.add()
    house.hello(matter_label=None)
    await house.start()
    assert "not said its name" in house.keeper.problems[lock]
    assert house.client.calls == []
    house.hello(matter_label="Lifeboat")
    await house.later(11 * MINUTES)
    await until(lambda: lock in house.keeper.adopted)
    assert house.keeper.problems == {}


@pytest.mark.parametrize(
    ("labels", "known"),
    [({1: "Lifeboat", 3: "noir"}, False), ({1: "Lifeboat", 2: "Lifeboat", 3: "noir"}, True), ({1: "Google", 3: "Lifeboat"}, True)],
    ids=["unknown to the standby", "two of that name", "our own name"],
)
async def test_a_name_already_on_the_device_is_refused(house: Household, labels: dict[int, str], known: bool) -> None:
    lock = house.add(labels=labels)
    # With only the label to go by.
    house.tells_index = False
    if known:
        house.nodes[9] = (house.node(lock).device, 1)
    await house.start()
    assert house.keeper.problems == {lock: NAME_TAKEN}
    assert house.keeper.adopted == {}
    assert house.labels(lock) == labels
    assert house.client.made("open_commissioning_window") == []


async def test_a_name_that_belongs_to_another_controller_is_refused(house: Household) -> None:
    lock = house.add(labels={1: "Lifeboat", 3: "noir"})
    await house.start()
    assert house.keeper.problems == {lock: NAME_TAKEN}
    assert house.keeper.adopted == {}
    assert house.client.made("open_commissioning_window") == []
    # It was a leftover, and the user has removed it.
    del house.labels(lock)[1]
    await house.keeper.reconcile()
    assert house.keeper.adopted == {lock: house.record(lock, "7", 1)}


async def test_recovery_never_takes_the_pairing_of_a_namesake(house: Household) -> None:
    # The standby was renamed, which the device does not know yet, and another controller has that name.
    lock = house.add(labels={1: "Google", 2: "Lifeboat", 3: "noir", 4: "Standby"})
    house.nodes[9] = (house.node(lock).device, 2)
    house.hello(matter_label="Standby")
    await house.start()
    assert house.keeper.adopted == {lock: house.record(lock, "9")}
    assert "which pairing" in house.keeper.problems[lock]
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.labels(lock) == {1: "Google", 3: "noir", 4: "Standby"}
    assert house.client.made("remove_matter_fabric") == []
    assert house.keeper.adopted == {}


@pytest.mark.parametrize("tells_index", [True, False])
async def test_a_pairing_without_a_record_is_recovered(house: Household, tells_index: bool) -> None:
    lock = house.add(labels={1: "Google", 2: "Lifeboat", 3: "noir"})
    house.tells_index = tells_index
    device = house.node(lock).device
    house.nodes[9] = (device, 2)
    await house.start()
    assert house.keeper.adopted == {lock: house.record(lock, "9", 2)}
    assert house.sent("find_matter") == [{"vendor_id": 0x1234, "product_id": 1, "serial_number": device.info.serialNumber, "unique_id": device.info.uniqueID}]
    assert house.sent("adopt_matter") == []
    assert house.client.made("open_commissioning_window") == []


async def test_a_failed_pairing_is_retried_three_times_then_daily(house: Household) -> None:
    lock = house.add()
    house.server.replies["lifeboat/adopt_matter"] = "matter_failed"
    await house.start()
    assert "refused: matter_failed" in house.keeper.problems[lock]
    for attempts in (1, 2, 3):
        # Nothing brings a retry forward.
        await house.keeper.reconcile()
        await house.later(9 * MINUTES)
        assert len(house.sent("adopt_matter")) == attempts
        await house.later(11 * MINUTES)
        await until(lambda count=attempts + 1: len(house.sent("adopt_matter")) == count)
        await house.keeper.reconcile()
    await house.later(11 * MINUTES)
    await house.later(DAY - MINUTES)
    assert len(house.sent("adopt_matter")) == 4
    await house.later(DAY + MINUTES)
    await until(lambda: len(house.sent("adopt_matter")) == 5)


async def test_the_reason_of_a_failure_stays_until_the_retry(house: Household) -> None:
    lock = house.add()
    house.server.replies["lifeboat/adopt_matter"] = "matter_failed"
    await house.start()
    house.hello(matter_fabric=None)
    await house.keeper.reconcile()
    assert "matter_failed" in house.keeper.problems[lock]


async def test_a_lost_reply_is_not_paired_twice(house: Household) -> None:
    lock = house.add()
    adopt = house.server.replies["lifeboat/adopt_matter"]

    def paired_but_silent(message: dict[str, Any]) -> None:
        adopt(message)

    house.server.replies["lifeboat/adopt_matter"] = paired_but_silent
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.sent("adopt_matter"))
    await house.reconnect()
    await until(lambda: lock in house.keeper.problems)
    # It connected at once, but the standby may still be pairing.
    await house.keeper.reconcile()
    assert len(house.sent("find_matter")) == 1
    await house.later(11 * MINUTES)
    await until(lambda: lock in house.keeper.adopted)
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}
    assert len(house.sent("adopt_matter")) == 1


@pytest.mark.parametrize("tells_index", [True, False])
async def test_a_lost_reply_is_not_paired_twice_while_the_device_lacks_the_name(house: Household, tells_index: bool) -> None:
    lock = house.add()
    house.tells_index = tells_index
    house.joins = [""]
    adopt = house.server.replies["lifeboat/adopt_matter"]
    house.server.replies["lifeboat/adopt_matter"] = lambda message: adopt(message) and "matter_failed"
    await house.start()
    assert (house.keeper.adopted, house.labels(lock)) == ({}, {1: "Google", 2: "", 3: "noir"})
    await house.later(11 * MINUTES)
    await until(lambda: lock in house.keeper.adopted)
    # A release can clean up from now on.
    assert house.keeper.adopted == {lock: house.record(lock, "7")}
    house.labels(lock)[2] = "Lifeboat"
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {lock: house.record(lock, "7", 2)})
    assert len(house.sent("adopt_matter")) == 1
    assert len(house.client.made("open_commissioning_window")) == 1


async def test_a_pairing_that_ends_just_before_the_standby_is_asked_is_not_made_twice(house: Household) -> None:
    lock = house.add()
    device, find = house.node(lock).device, house.server.replies["lifeboat/find_matter"]

    def end_pairing_and_find(message: dict[str, Any]) -> Any:
        # Begun before this server restarted.
        if not house.nodes:
            house.nodes[7] = (device, device.join("Lifeboat"))
        return find(message)

    house.server.replies["lifeboat/find_matter"] = end_pairing_and_find
    await house.start()
    assert house.client.made("open_commissioning_window") == house.sent("adopt_matter") == []
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}
    assert house.labels(lock) == {1: "Google", 2: "Lifeboat", 3: "noir"}


async def test_a_device_that_was_reset_is_paired_again(house: Household) -> None:
    lock = house.add(labels={3: "noir"})
    # The standby still has it from before.
    house.nodes[9] = (house.node(lock).device, None)
    await house.start()
    assert house.keeper.adopted == {lock: house.record(lock, "10", 1)}
    assert house.keeper.problems == {}


@pytest.mark.parametrize("tells_index", [True, False])
async def test_a_node_on_record_for_another_device_is_not_taken(house: Household, tells_index: bool) -> None:
    # Whatever has the same index there does not make it the same device.
    first, second = house.add("first"), house.add("second", labels={1: "Google", 2: "Apple", 3: "noir"}, labeled=False)
    house.share_identity(first, second)
    house.tells_index = tells_index
    await house.start()
    house.label(second, True)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {first: house.record(first, "7", 2), second: house.record(second, "8", 4)}


async def test_a_node_in_a_record_that_cannot_be_read_is_not_taken(house: Household, hass_storage: dict[str, Any]) -> None:
    first, second = house.add("first"), house.add("second", labels={1: "Google", 2: "Apple", 3: "noir"})
    house.share_identity(first, second)
    house.labels(first)[2] = "Lifeboat"
    house.nodes[7] = (house.node(first).device, 2)
    stored = {"kind": "matter", "standby_ref": ["7"], "fabric_index": "two"}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": {"matter_fabric": "0000000000000ABC", "adopted": {first: stored}, "replaced": {}, "last_slot": []}}
    await house.start()
    assert house.keeper.adopted == {second: house.record(second, "8", 4)}


async def test_what_an_mqtt_device_is_called_is_no_node(house: Household) -> None:
    lamp, lock = house.home.device("mqtt", "lamp", labeled=True), house.add(labeled=False)
    house.home.entity("light.7", "mqtt", lamp)
    house.labels(lock)[2] = "Lifeboat"
    house.nodes[7] = (house.node(lock).device, 2)
    await house.start()
    assert house.keeper.adopted[lamp].standby_ref == ["7"]
    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.keeper.adopted[lock] == house.record(lock, "7", 2)


@pytest.mark.parametrize("known", ["handled first", "handled second"])
async def test_a_node_without_a_record_only_goes_to_a_device_that_lists_its_pairing(house: Household, known: str) -> None:
    """The primary has lost its records, and the standby has one of two devices that share an identity."""
    devices = sorted([house.add("first"), house.add("second")])
    house.share_identity(*devices)
    ours, other = devices if known == "handled first" else reversed(devices)
    house.labels(ours)[2] = "Lifeboat"
    house.nodes[7] = (house.node(ours).device, 2)
    await house.start()
    assert house.keeper.adopted[other] == house.record(other, "8", 2)
    if known == "handled second":
        # The standby cannot tell its two nodes apart by now.
        assert (ours in house.keeper.adopted, house.keeper.problems) == (False, {ours: NAME_TAKEN})
        # The user does as the reason says.
        del house.labels(ours)[2], house.nodes[7]
        await house.keeper.reconcile()
        assert house.keeper.adopted[ours].standby_ref == ["9"]
    else:
        assert house.keeper.adopted[ours] == house.record(ours, "7", 2)
    assert house.keeper.problems == {}


async def test_no_device_is_opened_to_pairing_while_the_standby_is_gone(house: Household) -> None:
    house.add("lock")
    house.add("light")
    house.server.replies["lifeboat/adopt_matter"] = None
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.sent("adopt_matter"))
    await house.server.drop()
    await house.keeper.reconcile()
    assert len(house.client.made("open_commissioning_window")) == 1


async def test_a_device_that_does_not_know_our_own_pairing_is_not_touched(house: Household) -> None:
    lock = house.add(labels={1: "Google", 2: "Apple"}, own=9)
    await house.start()
    assert "which pairing belongs to this server" in house.keeper.problems[lock]
    assert house.client.made("open_commissioning_window") == []


async def test_one_device_and_one_run_at_a_time(house: Household) -> None:
    first, second = sorted([house.add("lock"), house.add("light")])
    adopt = house.server.replies["lifeboat/adopt_matter"]
    house.server.replies["lifeboat/adopt_matter"] = None
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.sent("adopt_matter"))
    overlapping = [house.hass.async_create_task(house.keeper.reconcile()) for _ in range(5)]
    await asyncio.sleep(0.05)
    assert len(house.client.made("open_commissioning_window")) == 1
    assert not any(task.done() for task in overlapping)
    # One hello from connecting, and one for each run.
    assert len(house.sent("hello")) == 2

    house.server.replies["lifeboat/adopt_matter"] = adopt
    await house.later(5 * MINUTES)
    await asyncio.gather(*overlapping)
    assert list(house.keeper.problems) == [first]
    assert list(house.keeper.adopted) == [second]
    assert len(house.sent("hello")) == 3


async def test_removing_the_label_releases(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add()
    await house.start()
    house.label(lock, False)
    await house.later(9)
    assert house.sent("release_matter") == []
    await house.later(11)
    await until(lambda: house.keeper.adopted == {})
    assert house.sent("release_matter") == [{"node_id": 7, **house.identity(lock)}]
    assert house.labels(lock) == {1: "Google", 3: "noir"}
    assert house.client.made("remove_matter_fabric") == []
    assert hass_storage[STORE]["data"]["adopted"] == {}


async def test_a_release_waits_for_the_standby(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.server.replies["lifeboat/hello"], hello = "not_standby", house.server.replies["lifeboat/hello"]
    await house.server.drop()
    await until(lambda: house.pauses.lengths[-1:] == [5])
    house.label(lock, False)
    await house.keeper.reconcile()
    assert lock in house.keeper.adopted
    assert house.keeper.problems[lock] == "Not connected to the standby"
    assert house.labels(lock)[2] == "Lifeboat"

    house.server.replies["lifeboat/hello"] = hello
    await house.pauses.end()
    await until(lambda: house.keeper.adopted == {})
    assert house.labels(lock) == {1: "Google", 3: "noir"}


async def test_a_release_the_standby_refuses_stays_pending(house: Household, caplog: pytest.LogCaptureFixture) -> None:
    lock = house.add()
    await house.start()
    house.server.replies["lifeboat/release_matter"], release = "matter_failed", house.server.replies["lifeboat/release_matter"]
    house.label(lock, False)
    await house.keeper.reconcile()
    assert "matter_failed" in house.keeper.problems[lock]
    assert lock in house.keeper.adopted
    assert house.client.made("remove_matter_fabric") == []
    # It is tried every ten minutes, but only reported once.
    await house.keeper.reconcile()
    assert len(house.sent("release_matter")) == 2
    assert len([record for record in caplog.records if record.levelno == logging.WARNING and "The lock" in record.getMessage()]) == 1

    house.server.replies["lifeboat/release_matter"] = release
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {})
    assert house.keeper.problems == {}


UNRELEASED = "devices_not_released"


async def test_a_release_that_does_not_work_for_a_while_is_an_issue(house: Household) -> None:
    """Without the label, the device is not in the coverage any more."""
    lock, door = house.add(), house.add("door")
    await house.start()
    house.server.replies["lifeboat/release_matter"], release = "matter_failed", house.server.replies["lifeboat/release_matter"]
    house.label(lock, False)
    await house.keeper.reconcile()
    await house.later(14 * MINUTES)
    assert house.issue(UNRELEASED) is None
    await house.later(16 * MINUTES)
    assert house.issue(UNRELEASED).translation_placeholders == {"devices": f"- The lock: {house.keeper.problems[lock]}"}

    # Each device has its own time.
    house.label(door, False)
    await house.keeper.reconcile()
    assert "The door" not in house.issue(UNRELEASED).translation_placeholders["devices"]
    await house.later(16 * MINUTES)
    assert [line.partition(":")[0] for line in house.issue(UNRELEASED).translation_placeholders["devices"].splitlines()] == ["- The door", "- The lock"]

    house.server.replies["lifeboat/release_matter"] = release
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}
    assert house.issue(UNRELEASED) is None


async def test_a_release_that_works_in_time_is_no_issue(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.label(lock, False)
    house.node(lock).available = False
    await house.keeper.reconcile()
    house.node(lock).available = True
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {})
    await house.later(16 * MINUTES)
    assert house.issue(UNRELEASED) is None


async def test_a_release_that_could_not_begin_is_an_issue_too(house: Household) -> None:
    """The standby is away, and nothing runs again before it is back."""
    lock = house.add()
    await house.start()
    house.server.replies["lifeboat/hello"] = "not_standby"
    await house.server.drop()
    await until(lambda: house.pauses.lengths[-1:] == [5])
    house.label(lock, False)
    await house.keeper.reconcile()
    assert not house.keeper.adopted[lock].releasing
    await house.later(16 * MINUTES)
    assert house.issue(UNRELEASED).translation_placeholders == {"devices": "- The lock: Not connected to the standby"}
    # It is wanted again.
    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.issue(UNRELEASED) is None


async def test_the_issue_about_releases_ends_with_the_orphan_action_and_with_the_entry(hass: HomeAssistant, house: Household) -> None:
    lock, door = house.add(), house.add("door")
    await house.start()
    house.server.replies["lifeboat/release_matter"] = "matter_failed"
    for device_id in (lock, door):
        house.label(device_id, False)
    await house.keeper.reconcile()
    await house.later(16 * MINUTES)
    await house.remove_orphaned(lock)
    assert house.issue(UNRELEASED).translation_placeholders["devices"].startswith("- The door: ")
    await hass.config_entries.async_unload(house.entry.entry_id)
    assert house.issue(UNRELEASED) is None


async def test_a_pairing_that_a_previous_standby_keeps_is_an_issue(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.hello(matter_fabric="0000000000000DEF")
    await house.reconnect()
    house.label(lock, False)
    await house.keeper.reconcile()
    await house.later(16 * MINUTES)
    # Until the user has answered, that question is all there is to say.
    assert house.issue("standby_replaced") is not None and house.issue(UNRELEASED) is None

    house.node(lock).available = False
    await house.confirm("standby_replaced")
    await house.later(16 * MINUTES)
    assert house.issue(UNRELEASED).translation_placeholders["devices"].startswith("- The lock: ")
    house.node(lock).available = True
    await house.keeper.reconcile()
    assert house.issue(UNRELEASED) is None
    assert house.labels(lock) == {1: "Google", 3: "noir"}


async def test_the_primary_removes_a_pairing_the_standby_left_behind(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.server.replies["lifeboat/release_matter"] = {}
    house.client.removes = False
    house.label(lock, False)
    await house.keeper.reconcile()
    # Asked to, but the device did not do it: only what is really gone is forgotten.
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert lock in house.keeper.adopted
    assert lock in house.keeper.problems

    house.client.removes = True
    await house.keeper.reconcile()
    assert house.labels(lock) == {1: "Google", 3: "noir"}
    assert house.keeper.adopted == {}


async def test_a_release_is_pending_until_the_device_can_be_checked(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.label(lock, False)
    house.node(lock).available = False
    await house.keeper.reconcile()
    assert len(house.sent("release_matter")) == 1
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2, releasing=True)}

    house.node(lock).available = True
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {})
    assert len(house.sent("release_matter")) == 2


async def test_nothing_is_released_while_matter_is_not_running(hass: HomeAssistant, house: Household) -> None:
    lock = house.add()
    await house.start()
    house.label(lock, False)
    house.home.entry("matter").mock_state(hass, ConfigEntryState.SETUP_RETRY)
    # Including the run that the change itself causes.
    await house.later(11)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []

    house.home.entry("matter").mock_state(hass, ConfigEntryState.LOADED)
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {})


@pytest.mark.parametrize("removed", [False, True], ids=["disabled", "removed"])
async def test_taking_matter_off_the_primary_releases_nothing(hass: HomeAssistant, house: Household, removed: bool) -> None:
    house.add("lock"), house.add("light")
    await house.start()
    before = dict(house.keeper.adopted)
    entry = house.home.entry("matter")
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    if removed:
        # What removing it does, without setting up the real integration.
        del hass.config_entries._entries[entry.entry_id]  # noqa: SLF001
        house.home.devices.async_clear_config_entry(entry.entry_id)
    else:
        object.__setattr__(entry, "disabled_by", ConfigEntryDisabler.USER)
        dr.async_config_entry_disabled_by_changed(house.home.devices, entry)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []
    assert house.keeper.adopted == before
    # Nothing is about to change, so there is nothing to look at every ten minutes.
    runs = len(house.sent("hello"))
    await house.later(11 * MINUTES)
    await house.later(11 * MINUTES)
    assert len(house.sent("hello")) <= runs + 1


async def test_a_disabled_device_stays_shared(house: Household) -> None:
    lock = house.add()
    unlabeled = house.add("light")
    await house.start()
    house.label(unlabeled, False)
    for device_id in (lock, unlabeled):
        house.home.devices.async_update_device(device_id, disabled_by=dr.DeviceEntryDisabler.USER)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []
    assert set(house.keeper.adopted) == {lock, unlabeled}

    # Now it can be told that the label is gone.
    house.home.devices.async_update_device(unlabeled, disabled_by=None)
    await house.keeper.reconcile()
    assert set(house.keeper.adopted) == {lock}


async def test_disabling_the_labeled_entity_releases_nothing(house: Household) -> None:
    lock = house.add(labeled=False)
    house.home.entities.async_update_entity("lock.lock", labels={house.home.label})
    await house.start()
    assert lock in house.keeper.adopted
    house.home.entities.async_update_entity("lock.lock", disabled_by=er.RegistryEntryDisabler.USER)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []
    house.home.entities.async_update_entity("lock.lock", labels=set())
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_release_that_is_held_back_says_why(hass: HomeAssistant, house: Household) -> None:
    lock, light = house.add(), house.add("light")
    await house.start()
    house.label(light, False)
    house.home.devices.async_update_device(light, disabled_by=dr.DeviceEntryDisabler.USER)
    await house.keeper.reconcile()
    assert set(house.keeper.problems) == {light}
    assert "disabled" in house.keeper.problems[light]
    house.home.devices.async_update_device(light, disabled_by=None)

    house.home.entry("matter").mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await house.keeper.reconcile()
    assert set(house.keeper.problems) == {light}
    assert "not running" in house.keeper.problems[light]
    # Having the label again settles it.
    house.label(light, True)
    await house.keeper.reconcile()
    assert house.keeper.problems == {}
    house.home.entry("matter").mock_state(hass, ConfigEntryState.LOADED)

    # The label can also be on what is disabled.
    house.home.devices.async_update_device(light, disabled_by=dr.DeviceEntryDisabler.USER)
    recreate_label(house)
    house.home.devices.async_update_device(light, labels={house.home.label})
    await house.keeper.reconcile()
    assert "disabled" in house.keeper.problems[light]
    assert "Repairs" in house.keeper.problems[lock]
    # Without the label there is another message for all of them.
    lr.async_get(hass).async_delete(house.home.label)
    await house.keeper.reconcile()
    assert house.keeper.problems == {}
    assert house.sent("release_matter") == []


async def test_a_device_that_can_no_longer_be_shared_keeps_that_reason(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.home.entities.async_remove("lock.lock")
    await house.keeper.reconcile()
    assert house.keeper.problems == {lock: "No entity that can be controlled"}
    assert house.sent("release_matter") == []


def add_bridge(house: Household, *, labeled: str = "device") -> tuple[str, str]:
    """Add a bridge with a part, and put the label on the part or on its entity."""
    bridge = house.add("bridge", labeled=False)
    identifier = f"deviceid_{0xAA:016X}-{house.node(bridge).node_id:016X}-5"
    part = house.home.device("matter", "bulb", identifier=identifier, labeled=labeled == "device")
    house.home.entity("light.bulb", "matter", part, labeled=labeled == "entity")
    return bridge, part


def bring_back(house: Household, bridge: str, part: str) -> None:
    """What the Matter integration does when the part is there again. Home Assistant remembers IDs and labels."""
    assert house.home.device("matter", "bulb", identifier=f"deviceid_{0xAA:016X}-{house.node(bridge).node_id:016X}-5") == part
    house.home.entity("light.bulb", "matter", part)


async def test_a_device_that_was_paired_before_is_shared(house: Household) -> None:
    lock = house.add()
    house.add_old_pairings(lock)
    await house.start()
    assert house.keeper.problems == {}
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}


async def test_a_part_of_a_bridge_that_was_paired_before_is_shared_with_the_bridge(house: Household) -> None:
    bridge, part = add_bridge(house)
    # The entry of the bridge was deleted in between.
    house.add_old_pairings(part, "5")
    await house.start()
    assert house.keeper.problems == {}
    assert list(house.keeper.adopted) == [bridge]


async def test_a_device_that_was_part_of_a_bridge_before_is_shared_alone(house: Household) -> None:
    bridge = house.add("bridge", labeled=False)
    lock = house.add()
    house.add_old_pairings(lock, "5")
    house.add_old_pairings(bridge)
    await house.start()
    assert house.keeper.problems == {}
    assert list(house.keeper.adopted) == [lock]


async def test_the_newest_of_two_pairings_with_this_server_counts(house: Household) -> None:
    old = house.add("old", labeled=False)
    lock = house.add()
    identifiers = house.home.devices.async_get(old).identifiers
    house.home.devices.async_remove_device(old)
    house.home.devices.async_update_device(lock, new_identifiers=house.home.devices.async_get(lock).identifiers | identifiers)
    house.node(old).available = False
    await house.start()
    assert house.keeper.problems == {}
    assert list(house.keeper.adopted) == [lock]


@pytest.mark.parametrize("labeled", ["device", "entity"])
async def test_a_labeled_part_of_a_bridge_that_drops_out_for_a_while_releases_nothing(house: Household, labeled: str) -> None:
    bridge, part = add_bridge(house, labeled=labeled)
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    # In the very run that shares it, so that no later one has to notice the label first.
    await until(lambda: bridge in house.keeper.adopted and house.keeper.adopted[bridge].fabric_index)
    house.home.devices.async_remove_device(part)
    await house.keeper.reconcile()
    assert house.home.entities.async_get("light.bulb") is None
    assert house.sent("release_matter") == []
    assert "missing" in house.keeper.problems[bridge]

    # A restart does not forget what is missing.
    assert await house.hass.config_entries.async_reload(house.entry.entry_id)
    await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []

    bring_back(house, bridge, part)
    await house.keeper.reconcile()
    assert list(house.keeper.adopted) == [bridge]
    assert house.keeper.problems == {}
    assert len(house.sent("adopt_matter")) == 1

    house.home.devices.async_update_device(part, labels=set())
    house.home.entities.async_update_entity("light.bulb", labels=set())
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_missing_part_also_counts_when_another_one_loses_its_label(house: Household) -> None:
    bridge, part = add_bridge(house)
    house.home.entities.async_update_entity("lock.bridge", labels={house.home.label})
    await house.start()
    house.home.devices.async_remove_device(part)
    await house.keeper.reconcile()
    assert house.keeper.problems == {}
    house.home.entities.async_update_entity("lock.bridge", labels=set())
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []
    assert "missing" in house.keeper.problems[bridge]

    # Unlike one that was there without its label.
    bring_back(house, bridge, part)
    house.home.devices.async_update_device(part, labels=set())
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_part_that_never_had_the_label_or_lost_it_before_holds_nothing_back(house: Household) -> None:
    bridge, part = add_bridge(house, labeled="nothing")
    house.home.entities.async_update_entity("lock.bridge", labels={house.home.label})
    await house.start()
    house.home.devices.async_update_device(part, labels={house.home.label})
    await house.keeper.reconcile()
    house.home.devices.async_update_device(part, labels=set())
    await house.keeper.reconcile()
    house.home.devices.async_remove_device(part)
    house.home.entities.async_update_entity("lock.bridge", labels=set())
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_bridge_whose_labeled_part_is_gone_for_good_can_still_be_released(house: Household) -> None:
    bridge, part = add_bridge(house)
    await house.start()
    house.home.devices.async_remove_device(part)
    await house.keeper.reconcile()
    # A label on the device itself stands for all of its parts, and so does taking it off.
    house.label(bridge, True)
    await house.keeper.reconcile()
    house.label(bridge, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_bridge_that_is_removed_with_its_labeled_part_is_released(house: Household) -> None:
    bridge, part = add_bridge(house)
    await house.start()
    for device_id in (part, bridge):
        house.home.devices.async_remove_device(device_id)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_begun_release_is_finished_before_the_device_is_shared_again(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add()
    await house.start()
    house.node(lock).available = False
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.nodes == {}
    assert hass_storage[STORE]["data"]["adopted"][lock]["releasing"]

    # The standby has let go of it already, so the record alone would say that all is well.
    house.label(lock, True)
    await house.keeper.reconcile()
    assert len(house.sent("adopt_matter")) == 1
    house.node(lock).available = True
    await house.keeper.reconcile()
    assert house.nodes[7][0] is house.node(lock).device
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}
    assert house.keeper.problems == {}


async def test_a_lost_reply_to_a_release_does_not_hide_that_it_happened(house: Household) -> None:
    lock = house.add()
    await house.start()
    release = house.server.replies["lifeboat/release_matter"]

    def released_but_silent(message: dict[str, Any]) -> None:
        release(message)

    house.server.replies["lifeboat/release_matter"] = released_but_silent
    house.label(lock, False)
    run = house.hass.async_create_task(house.keeper.reconcile())
    await until(lambda: house.sent("release_matter"))
    house.server.replies["lifeboat/release_matter"] = release
    await house.reconnect()
    await run
    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.nodes
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}


async def test_a_begun_release_that_the_standby_refuses_keeps_the_device_from_being_shared(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.server.replies["lifeboat/release_matter"] = "matter_failed"
    house.label(lock, False)
    await house.keeper.reconcile()
    house.label(lock, True)
    await house.keeper.reconcile()
    assert "matter_failed" in house.keeper.problems[lock]
    # Only the one before the pairing.
    assert len(house.sent("find_matter")) == 1
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2, releasing=True)}


async def test_a_begun_release_is_finished_even_without_the_label(house: Household) -> None:
    lock, light = house.add(), house.add("light")
    await house.start()
    house.node(lock).available = False
    house.label(lock, False)
    await house.keeper.reconcile()
    lr.async_get(house.hass).async_delete(house.home.label)
    house.node(lock).available = True
    await house.keeper.reconcile()
    assert set(house.keeper.adopted) == {light}
    assert house.issue("label_missing") is not None


async def test_a_begun_release_of_a_device_that_vanished_with_matter_waits(hass: HomeAssistant, house: Household) -> None:
    lock = house.add()
    await house.start()
    house.node(lock).available = False
    house.label(lock, False)
    await house.keeper.reconcile()
    entry = house.home.entry("matter")
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    house.home.devices.async_clear_config_entry(entry.entry_id)
    await house.keeper.reconcile()
    # Its pairing could not be checked, and the device may come back.
    assert lock in house.keeper.adopted
    entry.mock_state(hass, ConfigEntryState.LOADED)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_an_old_node_id_never_unpairs_another_device(house: Household) -> None:
    lock = house.add()
    await house.start()
    # The standby was restored from a backup older than the lock, and has given its node ID to the light.
    house.nodes.clear()
    light = house.add("light")
    await house.keeper.reconcile()
    assert house.keeper.adopted[light].standby_ref == house.keeper.adopted[lock].standby_ref == ["7"]
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == [{"node_id": 7, **house.identity(lock)}]
    assert house.nodes[7][0] is house.node(light).device
    assert house.labels(light)[2] == "Lifeboat"
    # The standby does not have the lock, so what is left of its pairing goes, as with a node it does not know.
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert house.labels(lock) == {1: "Google", 3: "noir"}
    assert set(house.keeper.adopted) == {light}


async def test_a_record_without_an_identity_is_released_by_its_node_id(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add()
    record = {"kind": "matter", "standby_ref": ["7"], "fabric_index": 2, "fabric_label": "Lifeboat"}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": {"matter_fabric": "0000000000000ABC", "adopted": {lock: record}, "replaced": {}, "last_slot": []}}
    house.labels(lock)[2] = "Lifeboat"
    house.nodes[7] = (house.node(lock).device, 2)
    await house.start()
    assert house.sent("adopt_matter") == []
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == [{"node_id": 7}]
    assert house.keeper.adopted == {}


async def test_an_index_reused_by_another_controller_is_left_alone(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.server.replies["lifeboat/release_matter"] = {}
    house.labels(lock)[2] = "Apple"
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.client.made("remove_matter_fabric") == []
    assert house.labels(lock)[2] == "Apple"
    assert house.keeper.adopted == {}


async def test_a_device_gone_from_the_primary_needs_only_the_standby(house: Household) -> None:
    lock = house.add()
    await house.start()
    identity = house.identity(lock)
    house.home.devices.async_remove_device(lock)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == [{"node_id": 7, **identity}]
    assert house.keeper.adopted == {}


async def replace_standby(house: Household, name: str = "Lifeboat") -> None:
    """The standby comes back with an empty Matter server."""
    house.nodes.clear()
    house.hello(matter_fabric="0000000000000DEF", matter_label=name)
    await house.reconnect()
    await house.keeper.reconcile()


async def test_a_replaced_standby_changes_nothing_until_confirmed(house: Household) -> None:
    lock = house.add()
    await house.start()
    light = house.add("light")
    house.home.device("mqtt", "unrelated")
    before = len(house.client.calls)
    await replace_standby(house)
    issue = house.issue("standby_replaced")
    assert issue.is_fixable
    assert issue.translation_placeholders == {"devices": "The lock"}
    assert "Repairs" in house.keeper.problems[light]
    house.label(lock, False)
    await house.keeper.reconcile()
    # Node 7 can be another device on the new standby.
    assert house.sent("release_matter") == []
    assert len(house.client.calls) == before

    # The old one is back after all.
    house.hello(matter_fabric="0000000000000ABC")
    await house.keeper.reconcile()
    assert house.issue("standby_replaced") is None
    assert house.sent("release_matter") == [{"node_id": 7, **house.identity(lock)}]
    assert light in house.keeper.adopted


@pytest.mark.parametrize("name", ["Lifeboat", "Lifeboat 2"])
async def test_confirming_a_replaced_standby_pairs_again(house: Household, name: str) -> None:
    lock = house.add()
    unlabeled = house.add("light")
    await house.start()
    house.joins = [name]
    await replace_standby(house, name)
    house.label(unlabeled, False)
    await house.confirm("standby_replaced")
    assert house.issue("standby_replaced") is None
    assert sorted(house.client.made("remove_matter_fabric")) == [(15, 2), (16, 2)]
    assert house.labels(lock) == {1: "Google", 2: name, 3: "noir"}
    assert house.labels(unlabeled) == {1: "Google", 3: "noir"}
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2, name)}
    assert house.sent("release_matter") == []


async def test_old_pairings_that_cannot_be_removed_yet_are_not_forgotten(house: Household, hass_storage: dict[str, Any]) -> None:
    lock, light = house.add(), house.add("light")
    await house.start()
    house.node(lock).available = False
    # Someone else has this index by now.
    house.labels(light)[2] = "Apple"
    await replace_standby(house)
    await house.confirm("standby_replaced")
    assert house.client.made("remove_matter_fabric") == []
    assert house.labels(light) == {1: "Google", 2: "Apple", 3: "noir", 4: "Lifeboat"}
    assert list(house.keeper.adopted) == [light]
    assert list(hass_storage[STORE]["data"]["replaced"]) == [lock]

    house.node(lock).available = True
    assert await house.hass.config_entries.async_reload(house.entry.entry_id)
    await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert set(house.keeper.adopted) == {lock, light}
    assert house.labels(lock) == {1: "Google", 2: "Lifeboat", 3: "noir"}


async def test_an_old_pairing_goes_before_a_new_one_is_made(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.joins = ["Lifeboat 2"]
    house.client.removes = False
    await replace_standby(house, "Lifeboat 2")
    await house.confirm("standby_replaced")
    # Otherwise the standby would hold two slots of the device.
    assert len(house.sent("adopt_matter")) == 1
    assert house.labels(lock) == {1: "Google", 2: "Lifeboat", 3: "noir"}
    house.client.removes = True
    await house.keeper.reconcile()
    assert house.labels(lock) == {1: "Google", 2: "Lifeboat 2", 3: "noir"}


async def test_a_standby_replaced_between_two_calls_gets_no_old_node_ids(house: Household) -> None:
    locks = [house.add("lock"), house.add("light")]
    await house.start()
    link = house.entry.runtime_data.link

    def replaced(_message: dict[str, Any]) -> dict[str, Any]:
        # As after a reconnection.
        link.info = dataclasses.replace(link.info, matter_fabric="0000000000000DEF")
        return {}

    house.server.replies["lifeboat/release_matter"] = replaced
    for lock in locks:
        house.label(lock, False)
    await house.keeper.reconcile()
    assert len(house.sent("release_matter")) == 1
    assert len(house.keeper.adopted) == 1


async def test_confirming_after_the_old_standby_returned_removes_nothing(house: Household) -> None:
    house.add()
    await house.start()
    await replace_standby(house)
    flows = repairs_flow_manager(house.hass)
    form = await flows.async_init(DOMAIN, context={"issue_id": "standby_replaced"})
    house.hello(matter_fabric="0000000000000ABC")
    await house.keeper.reconcile()
    result = await flows.async_configure(form["flow_id"], {})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "not_replaced")
    await house.keeper.reconcile()
    assert house.client.made("remove_matter_fabric") == []


OWN_SERVER = "The standby uses this server's Matter server: give it its own"


async def test_a_standby_on_this_servers_matter_server_is_left_alone(house: Household) -> None:
    # The device knows this server by the name that the standby gives too, since both have the one Matter server.
    lock, light = house.add(labels={1: "Google", 3: "Lifeboat"}), house.add("light")
    house.hello(matter_fabric=OWN_FABRIC)
    house.nodes[15] = (house.node(lock).device, 3)
    await house.start()
    assert (house.keeper.adopted, house.keeper.problems) == ({}, {lock: OWN_SERVER, light: OWN_SERVER})
    house.label(lock, False)
    await house.keeper.reconcile()
    assert [command for command in house.server.types() if "matter" in command] == []
    assert house.client.calls == []

    # It gets its own.
    house.nodes.clear()
    house.hello(matter_fabric="0000000000000ABC")
    await house.keeper.reconcile()
    assert house.keeper.adopted == {light: house.record(light, "7", 2)}


@pytest.mark.parametrize("fabric", ["0000000000000ABC", "00000000000000AA"], ids=["the standby moved", "this server moved"])
async def test_no_device_is_taken_back_from_this_servers_matter_server(house: Household, hass_storage: dict[str, Any], fabric: str) -> None:
    lock = house.add()
    house.labels(lock)[2] = "Lifeboat"
    record = {"kind": "matter", "standby_ref": ["15"], "fabric_index": 2, "fabric_label": "Lifeboat", "identity": house.identity(lock), "releasing": True, "controller": None}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": {"matter_fabric": fabric, "adopted": {lock: record}, "replaced": {}, "last_slot": []}}
    house.hello(matter_fabric=OWN_FABRIC)
    house.nodes[15] = (house.node(lock).device, 3)
    await house.start()
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []
    assert house.labels(lock) == {1: "Google", 2: "Lifeboat", 3: "noir"}
    assert house.keeper.problems == {lock: OWN_SERVER}
    # Confirming would not help, and the record is still needed.
    assert house.issue("standby_replaced") is None
    assert not await house.keeper.async_confirm_replaced(OWN_FABRIC, None)
    assert hass_storage[STORE]["data"]["adopted"] == {lock: record}
    # Nor are the standby's names and page changed by what another server's node IDs say.
    assert held(house) == []


async def test_nothing_is_released_while_it_is_unknown_whose_matter_server_the_standby_uses(hass: HomeAssistant, house: Household) -> None:
    lock = house.add()
    await house.start()
    house.server.replies["lifeboat/release_matter"] = "matter_failed"
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted[lock].releasing
    house.home.entry("matter").mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await house.keeper.reconcile()
    assert len(house.sent("release_matter")) == 1
    assert house.keeper.problems == {lock: "Matter is not running"}
    house.home.entry("matter").mock_state(hass, ConfigEntryState.LOADED)
    await house.later(11 * MINUTES)
    await until(lambda: len(house.sent("release_matter")) > 1)


async def test_the_replaced_issue_goes_away_with_the_last_old_pairing(house: Household) -> None:
    lock = house.add()
    await house.start()
    await replace_standby(house)
    house.label(lock, False)
    await house.remove_orphaned(lock)
    await house.keeper.reconcile()
    assert house.issue("standby_replaced") is None


async def test_a_renamed_standby_keeps_its_records(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add()
    await house.start()
    house.hello(matter_label="Standby")
    await house.keeper.reconcile()
    # The new name has not reached the device yet.
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}
    house.node(lock).available = False
    await house.keeper.reconcile()
    house.node(lock).available = True
    house.labels(lock)[2] = "Standby"
    # It looks again soon, not just the next day.
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted[lock].fabric_label == "Standby")
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2, "Standby")}
    assert hass_storage[STORE]["data"]["adopted"][lock]["fabric_label"] == "Standby"
    assert house.keeper.problems == {}
    assert len(house.sent("adopt_matter")) == 1
    assert house.sent("release_matter") == []

    # Reading the device is only necessary until the names match.
    before = len(house.client.calls)
    await house.keeper.reconcile()
    assert len(house.client.calls) == before


@pytest.mark.parametrize(
    ("labels", "own", "name"),
    [
        ({1: "Google", 2: "Apple", 3: "noir"}, 3, "Standby"),
        ({1: "Google", 3: "noir", 4: "Standby"}, 3, "Standby"),
        ({1: "Google", 2: "Standby"}, 2, "Standby"),
        ({1: "Google", 2: "standby", 3: "noir"}, 3, "Standby"),
        ({1: "Google", 2: "", 3: "noir"}, 3, ""),
        ({1: "Google", 2: "", 3: "noir"}, 3, None),
    ],
    ids=["another name", "another index", "our own", "other case", "empty name", "unknown name"],
)
async def test_a_record_follows_only_the_new_name_at_its_own_index(house: Household, labels: dict[int, str], own: int, name: str | None) -> None:
    lock = house.add()
    await house.start()
    house.hello(matter_label=name)
    house.node(lock).device.labels = labels
    house.node(lock).own = own
    await house.keeper.reconcile()
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}
    assert house.client.made("remove_matter_fabric") == []


async def test_after_a_rename_an_unreachable_device_does_not_hold_up_the_others(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.hello(matter_label="Standby")
    house.joins = ["Standby"]
    house.node(lock).available = False
    light = house.add("light")
    await house.keeper.reconcile()
    assert house.keeper.adopted[lock].fabric_label == "Lifeboat"
    assert house.keeper.adopted[light].fabric_label == "Standby"


async def test_a_release_after_a_rename_leaves_nothing_behind(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.hello(matter_label="Standby")

    def release(_message: dict[str, Any]) -> dict[str, Any]:
        # The name arrives at the last moment, and the standby could not reach the device.
        house.labels(lock)[2] = "Standby"
        return {}

    house.server.replies["lifeboat/release_matter"] = release
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert house.labels(lock) == {1: "Google", 3: "noir"}
    assert house.keeper.adopted == {}


async def test_remove_orphaned_pairing_after_a_rename(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.hello(matter_label="Standby")
    await house.keeper.reconcile()
    house.server.replies["lifeboat/hello"] = "not_standby"
    await house.server.drop()
    # Nothing has looked at the device since.
    house.labels(lock)[2] = "Standby"
    await house.remove_orphaned(lock)
    assert house.labels(lock) == {1: "Google", 3: "noir"}
    assert house.keeper.adopted == {}


async def test_a_standby_replaced_after_a_rename_is_cleaned_up(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.hello(matter_label="Standby")
    house.labels(lock)[2] = "Standby"
    await house.keeper.reconcile()
    await replace_standby(house)
    await house.confirm("standby_replaced")
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert house.labels(lock) == {1: "Google", 2: "Lifeboat", 3: "noir"}


async def test_the_name_of_a_new_standby_is_no_rename(house: Household) -> None:
    lock = house.add()
    await house.start()
    await replace_standby(house, "Standby")
    # The new standby's own pairing, made by hand after the old one had been removed.
    house.labels(lock)[2] = "Standby"
    with pytest.raises(HomeAssistantError):
        await house.remove_orphaned(lock)
    await house.confirm("standby_replaced")
    assert house.client.made("remove_matter_fabric") == []
    assert house.labels(lock)[2] == "Standby"


async def test_a_new_standby_without_old_pairings_needs_no_confirmation(house: Household) -> None:
    lock = house.add(labeled=False)
    await house.start()
    await replace_standby(house)
    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.issue("standby_replaced") is None
    assert lock in house.keeper.adopted


async def test_an_unknown_fabric_is_not_a_replaced_standby(house: Household) -> None:
    lock = house.add()
    await house.start()
    light = house.add("light")
    house.label(lock, False)
    # The standby's Matter server is still starting.
    house.hello(matter_fabric=None, matter_label=None)
    await house.keeper.reconcile()
    assert house.issue("standby_replaced") is None
    assert house.sent("release_matter") == []
    assert "Matter" in house.keeper.problems[light]
    house.hello(matter_fabric="0000000000000ABC", matter_label="Lifeboat")
    await house.later(11 * MINUTES)
    await until(lambda: list(house.keeper.adopted) == [light])


async def test_a_missing_label_releases_nothing(house: Household) -> None:
    lock = house.add()
    await house.start()
    labels = lr.async_get(house.hass)
    labels.async_delete(house.home.label)
    await house.later(11)
    await until(lambda: house.issue("label_missing"))
    issue = house.issue("label_missing")
    assert not issue.is_fixable
    assert issue.translation_placeholders == {"label": "critical"}
    assert lock in house.keeper.adopted
    assert house.sent("release_matter") == []

    house.home.label = labels.async_create("Critical").label_id
    house.label(lock, True)
    await house.later(11)
    await until(lambda: house.issue("label_missing") is None)
    await house.keeper.reconcile()
    assert lock in house.keeper.adopted
    assert house.sent("release_matter") == []
    # Every device had the new label at once, so there was nothing to ask.
    assert house.issue("label_changed") is None
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


def recreate_label(house: Household) -> None:
    """As label_missing says. The new one has the same name and ID, but no device has it."""
    labels = lr.async_get(house.hass)
    labels.async_delete(house.home.label)
    house.home.label = labels.async_create("critical").label_id


async def test_a_recreated_label_releases_only_after_a_confirmation(house: Household) -> None:
    lock, light = house.add(), house.add("light")
    await house.start()
    recreate_label(house)
    lamp = house.add("lamp")
    await house.keeper.reconcile()
    issue = house.issue("label_changed")
    assert issue.is_fixable
    assert issue.translation_placeholders == {"label": "critical", "devices": "The light, The lock"}
    assert house.sent("release_matter") == []
    # Sharing goes on.
    assert set(house.keeper.adopted) == {lock, light, lamp}

    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.issue("label_changed").translation_placeholders["devices"] == "The light"
    assert (await house.confirm("label_changed"))["type"] is FlowResultType.CREATE_ENTRY
    assert house.issue("label_changed") is None
    assert set(house.keeper.adopted) == {lock, lamp}
    assert len(house.sent("release_matter")) == 1

    # It is the known label from now on.
    house.label(lock, False)
    await house.keeper.reconcile()
    assert set(house.keeper.adopted) == {lamp}


async def test_the_question_about_a_label_goes_away_once_every_device_has_it(house: Household) -> None:
    lock = house.add()
    await house.start()
    recreate_label(house)
    await house.keeper.reconcile()
    flows = repairs_flow_manager(house.hass)
    form = await flows.async_init(DOMAIN, context={"issue_id": "label_changed"})
    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.issue("label_changed") is None
    # A form that is still open must not confirm what nobody asked.
    result = await flows.async_configure(form["flow_id"], {})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "nothing_to_confirm")
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def open_form(house: Household) -> str:
    return (await repairs_flow_manager(house.hass).async_init(DOMAIN, context={"issue_id": "label_changed"}))["flow_id"]


@pytest.mark.parametrize("noticed", [True, False])
@pytest.mark.parametrize("change", ["label", "device"])
async def test_an_open_form_about_a_label_confirms_only_what_it_named(house: Household, change: str, noticed: bool) -> None:
    lock = house.add()
    house.add("light")
    await house.start()
    recreate_label(house)
    house.label(lock, True)
    await house.keeper.reconcile()
    assert house.issue("label_changed").translation_placeholders["devices"] == "The light"
    form = await open_form(house)
    if change == "label":
        recreate_label(house)
    else:
        house.label(lock, False)
    if noticed:
        await house.keeper.reconcile()
    result = await repairs_flow_manager(house.hass).async_configure(form, {})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "nothing_to_confirm")
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []
    assert house.issue("label_changed").translation_placeholders["devices"] == "The light, The lock"
    # Asked again, with everything named.
    await house.confirm("label_changed")
    assert house.keeper.adopted == {}


async def test_an_open_form_about_a_label_does_not_count_for_the_next_one(house: Household) -> None:
    lock = house.add()
    house.add("light")
    await house.start()
    recreate_label(house)
    house.label(lock, True)
    await house.keeper.reconcile()
    form = await open_form(house)
    recreate_label(house)
    house.label(lock, True)
    # The same device is named, but the user may be about to give it this label too.
    result = await repairs_flow_manager(house.hass).async_configure(form, {})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "nothing_to_confirm")
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []


async def test_an_open_form_about_a_label_still_counts_for_fewer_devices(house: Household) -> None:
    lock = house.add()
    house.add("light")
    await house.start()
    recreate_label(house)
    await house.keeper.reconcile()
    form = await open_form(house)
    house.label(lock, True)
    result = await repairs_flow_manager(house.hass).async_configure(form, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await house.keeper.reconcile()
    assert list(house.keeper.adopted) == [lock]


async def test_a_recreated_label_is_not_accepted_while_matter_is_not_running(hass: HomeAssistant, house: Household) -> None:
    lock = house.add()
    await house.start()
    house.home.entry("matter").mock_state(hass, ConfigEntryState.SETUP_RETRY)
    recreate_label(house)
    await house.keeper.reconcile()
    assert house.issue("label_changed") is None
    house.home.entry("matter").mock_state(hass, ConfigEntryState.LOADED)
    await house.keeper.reconcile()
    assert house.issue("label_changed") is not None
    assert house.sent("release_matter") == []
    assert lock in house.keeper.adopted


async def choose_other_label(house: Household, label: str) -> None:
    house.hass.config_entries.async_update_entry(house.entry, data={**house.entry.data, "label": label})
    assert await house.hass.config_entries.async_reload(house.entry.entry_id)
    await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()


async def test_a_part_that_drops_out_while_another_label_is_chosen_releases_nothing(house: Household) -> None:
    bridge, part = add_bridge(house)
    await house.start()
    lr.async_get(house.hass).async_create("Vital")
    await choose_other_label(house, "vital")
    assert house.issue("label_changed") is not None
    house.home.devices.async_remove_device(part)
    # The user thinks better of it.
    await choose_other_label(house, "critical")
    assert house.sent("release_matter") == []
    assert "missing" in house.keeper.problems[bridge]


async def test_another_label_chosen_in_reconfigure_asks_too(house: Household) -> None:
    lock = house.add()
    await house.start()
    vital = lr.async_get(house.hass).async_create("Vital").label_id
    await choose_other_label(house, "vital")
    assert house.issue("label_changed").translation_placeholders == {"label": "Vital", "devices": "The lock"}
    assert house.sent("release_matter") == []

    # Back to the old one.
    await choose_other_label(house, "critical")
    assert house.issue("label_changed") is None
    house.home.devices.async_update_device(lock, labels={vital})
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_new_label_cannot_take_the_name_of_the_known_one(house: Household) -> None:
    lock = house.add()
    await house.start()
    labels = lr.async_get(house.hass)
    labels.async_update(house.home.label, name="Vital")
    labels.async_create("critical")
    await house.keeper.reconcile()
    assert house.issue("label_changed") is None
    assert house.sent("release_matter") == []
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_device_that_cannot_be_reached_is_skipped_without_counting(hass: HomeAssistant, house: Household) -> None:
    lock = house.add()
    house.node(lock).available = False
    await house.start()
    for _ in range(5):
        await house.later(11 * MINUTES)
    assert house.client.calls == []
    assert lock in house.keeper.problems
    house.home.entry("matter").mock_state(hass, ConfigEntryState.SETUP_RETRY)
    await house.later(11 * MINUTES)
    house.home.entry("matter").mock_state(hass, ConfigEntryState.LOADED)
    house.node(lock).available = True
    await house.later(11 * MINUTES)
    await until(lambda: lock in house.keeper.adopted)
    assert house.keeper.problems == {}


@pytest.mark.parametrize(
    "error",
    [NodeNotResolving("no route"), TypeError(f"Value {CODE} of type str is invalid"), asyncio.CancelledError()],
    ids=["device", "parsing", "connection lost"],
)
async def test_a_failure_on_one_device_does_not_stop_the_others(house: Household, caplog: pytest.LogCaptureFixture, error: BaseException) -> None:
    locks = [house.add("lock"), house.add("light")]
    house.client.errors["open_commissioning_window"] = error
    await house.start()
    assert set(house.keeper.problems) == set(locks)
    assert not any(CODE in problem for problem in house.keeper.problems.values())
    assert house.sent("adopt_matter") == []
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []
    # The kind of error is in the log and not in the reason, which is for the user.
    assert type(error).__name__ not in "".join(house.keeper.problems.values())
    logged = [record.levelno for record in caplog.records if record.getMessage().endswith(f"answered with {type(error).__name__}")]
    assert logged == ([] if isinstance(error, asyncio.CancelledError) else [logging.WARNING] * 2)


async def test_reconcile_never_raises(house: Household, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = house.add()
    await house.start()

    def broken(*_: Any) -> None:
        raise ValueError("a bug")

    with monkeypatch.context() as patch:
        patch.setattr("custom_components.lifeboat.keeper.find_targets", broken)
        await house.keeper.reconcile()
    assert [record for record in caplog.records if record.levelno == logging.ERROR and "a bug" in str(record.exc_info[1])]
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_unloading_during_a_pairing_is_recovered_later(house: Household) -> None:
    lock = house.add()
    adopt = house.server.replies["lifeboat/adopt_matter"]
    house.server.replies["lifeboat/adopt_matter"] = None
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.sent("adopt_matter"))
    async with asyncio.timeout(1):
        assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert house.server.types()[-1] == "goodbye"
    adopt(house.server.received[-2])

    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}
    assert len(house.sent("adopt_matter")) == 1


async def test_the_goodbye_waits_for_nothing(house: Household, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    house.add()
    house.server.replies["lifeboat/adopt_matter"] = None
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.sent("adopt_matter"))
    disk, save = asyncio.Event(), Store.async_save

    async def slowly(self: Store[Any], data: Any) -> None:
        await disk.wait()
        await save(self, data)

    monkeypatch.setattr(Store, "async_save", slowly)
    stopping = house.hass.async_create_task(house.entry.runtime_data.stop())
    try:
        # Home Assistant may be about to kill what does not end in time, and a restart without a goodbye is soon taken for an outage.
        await until(lambda: house.server.types()[-1] == "goodbye")
        assert not stopping.done()
    finally:
        disk.set()
        await stopping
    assert house.server.types()[-1] == "goodbye"
    # Stopping is no failure of the pairing.
    assert "The lock" not in " ".join(record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING)


async def test_unloading_ends_a_call_to_the_matter_server(house: Household, monkeypatch: pytest.MonkeyPatch) -> None:
    house.add("lock")
    house.add("light")
    opened: list[int] = []

    async def hang(node_id: int, timeout: int) -> None:
        opened.append(node_id)
        await asyncio.Event().wait()

    monkeypatch.setattr(house.client, "open_commissioning_window", hang)
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: opened)
    async with asyncio.timeout(1):
        assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert len(opened) == 1


async def test_unloading_clears_the_issues(house: Household) -> None:
    lock = house.add(supported=2)
    await house.start()
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert house.issue(f"no_slot_{lock}") is None
    received = len(house.server.received)
    house.label(lock, False)
    await house.later(DAY + MINUTES)
    assert len(house.server.received) == received


async def test_a_change_during_the_shutdown_leaves_no_timer(house: Household) -> None:
    lock = house.add()
    await house.start()
    await house.entry.runtime_data.stop()
    # The harness fails a test that leaves a timer behind.
    house.label(lock, False)
    await house.hass.async_block_till_done()


async def test_removing_the_entry_forgets_the_records_but_unpairs_nothing(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add()
    await house.start()
    assert STORE in hass_storage
    await house.hass.config_entries.async_remove(house.entry.entry_id)
    assert STORE not in hass_storage
    assert house.sent("release_matter") == []
    assert house.labels(lock)[2] == "Lifeboat"


async def test_nothing_is_decided_before_home_assistant_has_started(hass: HomeAssistant, house: Household) -> None:
    # Until the helper's integration is loaded, this looks like a label on the lock itself.
    lock = house.add(labeled=False)
    house.home.entity("lock.helper", "template", lock, labeled=True)
    hass.set_state(CoreState.starting)
    await house.start()
    await house.keeper.reconcile()
    assert len(house.sent("hello")) == 1
    await async_get_integration(hass, "template")
    hass.set_state(CoreState.running)
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}
    assert house.sent("adopt_matter") == []

    house.label(lock, True)
    await house.keeper.reconcile()
    assert lock in house.keeper.adopted


async def test_it_runs_on_connect_after_changes_and_daily(house: Household) -> None:
    lock = house.add()
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: lock in house.keeper.adopted)
    await house.keeper.reconcile()

    runs = len(house.sent("hello"))
    # The wait starts over with every change.
    for _ in range(3):
        house.add(f"lamp_{_}", labeled=False)
        await house.later(9)
    assert len(house.sent("hello")) == runs
    await house.later(11)
    await until(lambda: len(house.sent("hello")) == runs + 1)
    await house.later(DAY + MINUTES)
    await until(lambda: len(house.sent("hello")) == runs + 2)


async def test_a_label_counts_within_a_minute_even_if_the_registries_never_rest(house: Household, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    monkeypatch.setattr("custom_components.lifeboat.keeper.monotonic", lambda: now, raising=False)
    lock, lamp = house.add(), house.add("lamp", labeled=False)
    await house.start()
    await house.later(11)
    for labeled in (False, True):
        house.label(lock, labeled)
        runs = len(house.sent("hello"))
        # An integration that keeps renaming its device.
        for second in range(0, 48, 8):
            assert len(house.sent("hello")) == runs
            house.home.devices.async_update_device(lamp, name=f"{labeled} {second}")
            now += 8
            await house.later(8)
        await until(lambda expected=labeled: (lock in house.keeper.adopted) is expected)


async def test_remove_orphaned_pairing(house: Household) -> None:
    lock = house.add()
    await house.start()
    house.server.replies["lifeboat/hello"] = "not_standby"
    await house.server.drop()
    house.label(lock, False)
    await house.remove_orphaned(lock)
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert house.labels(lock) == {1: "Google", 3: "noir"}
    assert house.keeper.adopted == {}
    with pytest.raises(HomeAssistantError) as error:
        await house.remove_orphaned(lock)
    assert error.value.translation_key == "no_pairing"


@pytest.mark.parametrize("tells_index", [True, False])
async def test_a_device_with_the_label_is_paired_again_after_its_pairing_was_removed(house: Household, tells_index: bool) -> None:
    lock = house.add()
    await house.start()
    await house.remove_orphaned(lock)
    if not tells_index:
        # The standby has to ask the device, which no longer talks to it.
        house.nodes[7] = (house.node(lock).device, None)
    await house.keeper.reconcile()
    if tells_index:
        assert house.keeper.adopted == {lock: house.record(lock, "8", 2)}
    else:
        # As with a device that has only just been paired, whose index is not known yet either.
        assert house.keeper.adopted == {lock: house.record(lock, "7")}


@pytest.mark.parametrize("trouble", ["another label", "gone", "our own", "own unknown", "unavailable", "not removed"])
async def test_remove_orphaned_pairing_refuses(house: Household, trouble: str) -> None:
    lock = house.add()
    await house.start()
    match trouble:
        case "another label":
            house.labels(lock)[2] = "Apple"
        case "gone":
            del house.labels(lock)[2]
        case "our own":
            house.node(lock).own = 2
        case "own unknown":
            house.node(lock).own = 9
        case "unavailable":
            house.node(lock).available = False
        case "not removed":
            house.client.removes = False
    labels = dict(house.labels(lock))
    with pytest.raises(HomeAssistantError) as error:
        await house.remove_orphaned(lock)
    assert error.value.translation_key == "pairing_not_removed"
    assert error.value.translation_placeholders["device"] == "The lock"
    assert bool(house.client.made("remove_matter_fabric")) is (trouble == "not removed")
    assert house.labels(lock) == labels
    assert lock in house.keeper.adopted


async def test_remove_orphaned_pairing_needs_an_administrator(house: Household, hass_read_only_user: MockUser) -> None:
    lock = house.add()
    await house.start()
    with pytest.raises(Unauthorized):
        await house.remove_orphaned(lock, Context(user_id=hass_read_only_user.id))
    assert house.client.made("remove_matter_fabric") == []


async def test_remove_orphaned_pairing_on_a_standby(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(DOMAIN, "remove_orphaned_pairing", {"device_id": "any"}, blocking=True)
    assert error.value.translation_key == "not_primary"


# Names, areas and MQTT.


def described(house: Household) -> list[list[dict[str, Any]]]:
    return [message["devices"] for message in house.sent("describe")]


def held(house: Household) -> list[dict[str, Any]]:
    """What the standby was last told to keep on its page without a description."""
    return house.sent("describe")[-1]["held"]


async def asked(house: Household, count: int) -> None:
    """Wait for the standby to have been told that often, and for the keeper to have read its reply, which is what schedules the next try."""
    await until(lambda: len(described(house)) == count)
    await house.keeper.reconcile()


@pytest.fixture
def mqtt(hass: HomeAssistant, home: Home):
    """A running MQTT integration."""
    entry = home.entry("mqtt")
    entry.mock_state(hass, ConfigEntryState.LOADED)
    yield entry
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


def mqtt_plug(house: Household, *, labeled: bool = True) -> str:
    device_id = house.home.device("mqtt", "plug", labeled=labeled, name_by_user="Kettle")
    house.home.entity("switch.plug", "mqtt", device_id)
    house.home.entity("sensor.power", "mqtt", device_id)
    return device_id


async def test_the_standby_is_told_the_names_and_areas(house: Household) -> None:
    lock = house.add()
    areas = ar.async_get(house.hass)
    house.home.devices.async_update_device(lock, area_id=areas.async_create("Hall").id)
    house.home.entities.async_update_entity("lock.lock", name="Bolt", icon="mdi:door", area_id=areas.async_create("Porch").id)
    house.home.entity("sensor.battery", "matter", lock)
    await house.start()
    await until(lambda: described(house))
    # The unique ID as both sides know it: what follows the fabric and the node.
    assert described(house)[-1] == [
        {
            "kind": "matter",
            "standby_ref": ["7"],
            # What tells the device from another that has its node ID on a restored standby.
            **house.identity(lock),
            "name": "The lock",
            "area": "Hall",
            "entities": [
                {"key": "lock", "platform": "matter", "entity_id": "lock.lock", "name": "Bolt", "icon": "mdi:door", "show": True, "area": "Porch"},
                {"key": "battery", "platform": "matter", "entity_id": "sensor.battery", "name": None, "icon": None, "show": False},
            ],
        }
    ]
    sent = len(described(house))
    await house.keeper.reconcile()
    assert len(described(house)) == sent


async def test_a_rename_or_an_area_change_arrives_without_pairing_again(house: Household) -> None:
    lock = house.add()
    areas = ar.async_get(house.hass)
    hall = areas.async_create("Hall")
    house.home.devices.async_update_device(lock, area_id=hall.id)
    await house.start()
    house.home.devices.async_update_device(lock, name_by_user="Front door")
    await house.later(11)
    await until(lambda: described(house)[-1][0]["name"] == "Front door")
    areas.async_update(hall.id, name="Entrance")
    await house.later(11)
    await until(lambda: described(house)[-1][0]["area"] == "Entrance")
    assert len(house.sent("adopt_matter")) == 1


async def test_a_new_connection_gets_the_description_again(house: Household) -> None:
    await house.start()
    await until(lambda: described(house) == [[]])
    await house.reconnect()
    await until(lambda: described(house) == [[], []])


async def test_missing_entities_are_asked_for_again(house: Household) -> None:
    lock = house.add()
    house.server.replies["lifeboat/describe"] = {"missing": ["lock.lock"]}
    await house.start()
    await until(lambda: len(described(house)) == 1)
    assert house.keeper.missing == {lock: ["lock.lock"]}
    for count in range(2, 7):
        await house.later(31)
        await asked(house, count)
    await house.later(31)
    assert len(described(house)) == 6
    house.server.replies["lifeboat/describe"] = {"missing": []}
    await house.later(11 * MINUTES)
    await asked(house, 7)
    assert house.keeper.missing == {}
    await house.later(11 * MINUTES)
    assert len(described(house)) == 7


async def test_entities_the_standby_cannot_vouch_for_are_asked_about_again(house: Household) -> None:
    lock = house.add()
    house.server.replies["lifeboat/describe"] = {"missing": [], "unchecked": ["lock.lock"]}
    await house.start()
    await until(lambda: len(described(house)) == 1)
    assert (house.keeper.missing, house.keeper.unchecked) == ({}, {lock})
    house.server.replies["lifeboat/describe"] = {"missing": []}
    await house.later(31)
    await asked(house, 2)
    assert house.keeper.unchecked == set()
    await house.later(31)
    await asyncio.sleep(0.05)
    assert len(described(house)) == 2


async def test_the_daily_run_sends_the_description_even_if_unchanged(house: Household) -> None:
    await house.start()
    await until(lambda: described(house) == [[]])
    await house.later(DAY + MINUTES)
    await until(lambda: described(house) == [[], []])


async def test_stopping_cancels_the_retry_for_missing_entities(house: Household) -> None:
    house.add()
    house.server.replies["lifeboat/describe"] = {"missing": ["lock.lock"]}
    await house.start()
    await until(lambda: described(house))
    # The keeper alone, so that the link could still carry a retry.
    await house.keeper.stop()
    sent = len(described(house))
    await house.later(31)
    await house.later(11 * MINUTES)
    assert len(described(house)) == sent


async def test_a_connection_lost_during_a_description_sends_it_again(hass: HomeAssistant, house: Household) -> None:
    house.add()
    house.server.replies["lifeboat/describe"] = lambda _message: None
    # Not house.start(), which would wait for the run that is waiting for the reply.
    assert await hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: described(house))
    house.server.replies["lifeboat/describe"] = {"missing": []}
    await house.reconnect()
    await until(lambda: len(described(house)) == 2)
    await house.keeper.reconcile()
    assert len(described(house)) == 2
    assert described(house)[0] == described(house)[1]


async def test_a_reconnect_while_entities_are_missing_starts_the_retries_over(house: Household) -> None:
    house.add()
    house.server.replies["lifeboat/describe"] = {"missing": ["lock.lock"]}
    await house.start()
    await until(lambda: len(described(house)) == 1)
    for count in range(2, 7):
        await house.later(31)
        await asked(house, count)
    # Now it is ten minutes to the next try, unless the standby is back from somewhere.
    await house.reconnect()
    await asked(house, 7)
    await house.later(31)
    await until(lambda: len(described(house)) == 8)
    await asyncio.sleep(0.05)
    assert len(described(house)) == 8


async def test_an_older_standby_without_the_command_is_left_at_that(house: Household, caplog: pytest.LogCaptureFixture) -> None:
    house.add()
    house.server.replies["lifeboat/describe"] = "unknown_command"
    await house.start()
    await until(lambda: described(house))
    await house.keeper.reconcile()
    await house.later(11 * MINUTES)
    assert len(described(house)) == 1
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING and record.name.startswith("custom_components")]


@pytest.mark.parametrize("error", ["not_standby", "unknown_error"])
async def test_a_refused_description_is_sent_again_after_a_while(house: Household, error: str) -> None:
    house.server.replies["lifeboat/describe"] = error
    await house.start()
    await until(lambda: described(house))
    await house.keeper.reconcile()
    refused = len(described(house))
    house.server.replies["lifeboat/describe"] = {"missing": []}
    await house.later(11 * MINUTES)
    await until(lambda: len(described(house)) == refused + 1)
    await house.keeper.reconcile()
    assert len(described(house)) == refused + 1


async def test_an_unlabeled_device_is_no_longer_described(house: Household) -> None:
    lock = house.add()
    house.add("light")
    await house.start()
    await until(lambda: len(described(house)[-1]) == 2)
    # The release cannot happen yet, and the page must not offer the device meanwhile.
    house.node(lock).available = False
    house.label(lock, False)
    await house.keeper.reconcile()
    assert lock in house.keeper.adopted
    assert [item["name"] for item in described(house)[-1]] == ["The light"]
    assert held(house) == []


async def test_a_release_that_was_decided_but_cannot_begin_leaves_the_page_too(house: Household) -> None:
    lock = house.add()
    await house.start()
    # The standby's Matter server is restarting.
    house.hello(matter_fabric=None)
    house.label(lock, False)
    await house.keeper.reconcile()
    assert not house.keeper.adopted[lock].releasing
    assert (described(house)[-1], held(house)) == ([], [])


async def test_a_device_whose_release_is_held_back_stays_on_the_page(house: Household, mqtt: MockConfigEntry) -> None:
    lock, light, plug = house.add(), house.add("light"), mqtt_plug(house)
    await house.start()
    assert held(house) == []
    # Nobody took a label off: the light was disabled, and the label of the others is another one now.
    house.home.devices.async_update_device(light, disabled_by=dr.DeviceEntryDisabler.USER)
    await house.keeper.reconcile()
    assert [item["name"] for item in described(house)[-1]] == ["Kettle", "The lock"]
    assert held(house) == [{"kind": "matter", "standby_ref": house.keeper.adopted[light].standby_ref}]
    recreate_label(house)
    await house.keeper.reconcile()
    assert described(house)[-1] == []
    assert sorted(held(house), key=str) == sorted(({"kind": house.keeper.adopted[device_id].kind, "standby_ref": house.keeper.adopted[device_id].standby_ref} for device_id in (lock, light, plug)), key=str)

    # Once the user agrees, it goes.
    house.home.devices.async_update_device(light, disabled_by=None)
    await house.keeper.reconcile()
    await house.confirm("label_changed")
    assert (described(house)[-1], held(house)) == ([], [])


async def test_each_child_of_a_bridge_is_described(house: Household) -> None:
    bridge = house.add("bridge", labeled=False)
    children = [house.home.child("matter", bridge, name, labeled=True, identifier=f"deviceid_{0xAA:016X}-{15:016X}-{number}") for number, name in enumerate(("one", "two"), 2)]
    for name, child in zip(("one", "two"), children, strict=True):
        house.home.entity(f"light.{name}", "matter", child)
        house.home.devices.async_update_child_device(child, name_by_user=name.title())
    await house.start()
    await until(lambda: described(house) and described(house)[-1])
    items = described(house)[-1]
    assert [(item["name"], item["standby_ref"]) for item in items] == [("One", ["7"]), ("The bridge", ["7"]), ("Two", ["7"])]
    assert [[entity["show"] for entity in item["entities"]] for item in items] == [[True], [False], [True]]


async def test_node_ids_of_a_replaced_standby_are_not_described(house: Household) -> None:
    house.add()
    mqtt_plug(house)
    await house.start()
    await replace_standby(house)
    await until(lambda: [item["kind"] for item in described(house)[-1]] == ["mqtt"])
    assert held(house) == []


async def test_an_mqtt_device_is_adopted_by_its_unique_ids(house: Household, mqtt: MockConfigEntry, hass_storage: dict[str, Any]) -> None:
    plug = mqtt_plug(house)
    await house.start()
    assert house.keeper.adopted == {plug: Adopted(Kind.MQTT, ["plug", "power"])}
    assert hass_storage[STORE]["data"]["adopted"][plug]["standby_ref"] == ["plug", "power"]
    await until(lambda: described(house))
    assert set(house.server.types()) <= {"hello", "heartbeat", "free_radio", "describe", "test"}
    assert house.client.calls == []
    assert described(house)[-1][0]["name"] == "Kettle"

    house.home.entity("sensor.energy", "mqtt", plug)
    await house.keeper.reconcile()
    assert house.keeper.adopted[plug].standby_ref == ["energy", "plug", "power"]

    house.label(plug, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}
    assert hass_storage[STORE]["data"]["adopted"] == {}
    assert described(house)[-1] == []


async def test_an_mqtt_entity_without_a_device(house: Household) -> None:
    house.home.entity("switch.pump", "mqtt", labeled=True)
    await house.start()
    assert house.keeper.adopted == {"switch.pump": Adopted(Kind.MQTT, ["pump"])}
    await until(lambda: described(house))
    assert described(house)[-1] == [{"kind": "mqtt", "standby_ref": ["pump"], "name": None, "area": None, "entities": [{"key": "pump", "platform": "mqtt", "entity_id": "switch.pump", "name": None, "icon": None, "show": True}]}]


async def test_mqtt_is_adopted_without_matter_on_either_side(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, home: Home) -> None:
    server.replies["lifeboat/hello"] = {"protocol": 1}
    plug = home.device("mqtt", "plug", labeled=True)
    home.entity("switch.plug", "mqtt", plug)
    assert await hass.config_entries.async_setup(primary_entry.entry_id)
    await until(lambda: "describe" in server.types())
    assert primary_entry.runtime_data.keeper.adopted == {plug: Adopted(Kind.MQTT, ["plug"])}
    assert primary_entry.runtime_data.keeper.problems == {}


async def test_a_device_whose_kind_changes_stays_as_recorded(house: Household, mqtt: MockConfigEntry) -> None:
    lock = house.add()
    house.home.entity("switch.plug", "mqtt", lock)
    await house.start()
    record = house.keeper.adopted[lock]
    assert record.kind is Kind.MATTER

    # Still labeled, so nobody asked for a release.
    house.home.entities.async_update_entity("lock.lock", disabled_by=er.RegistryEntryDisabler.USER)
    house.home.entities.async_update_entity("switch.plug", labels={house.home.label})
    await house.keeper.reconcile()
    assert house.sent("release_matter") == []
    assert house.keeper.adopted == {lock: record}


@pytest.mark.parametrize("removed", [False, True], ids=["disabled", "removed"])
async def test_taking_mqtt_off_the_primary_releases_nothing(hass: HomeAssistant, house: Household, mqtt: MockConfigEntry, removed: bool) -> None:
    mqtt_plug(house)
    house.home.entity("switch.pump", "mqtt", labeled=True)
    await house.start()
    before = dict(house.keeper.adopted)
    assert len(before) == 2
    mqtt.mock_state(hass, ConfigEntryState.NOT_LOADED)
    if removed:
        # What removing it does, without setting up the real integration.
        del hass.config_entries._entries[mqtt.entry_id]  # noqa: SLF001
        house.home.devices.async_clear_config_entry(mqtt.entry_id)
        house.home.entities.async_clear_config_entry(mqtt.entry_id)
    else:
        object.__setattr__(mqtt, "disabled_by", ConfigEntryDisabler.USER)
        dr.async_config_entry_disabled_by_changed(house.home.devices, mqtt)
        er.async_config_entry_disabled_by_changed(house.home.entities, mqtt)
    # Including the run that the change itself causes.
    await house.later(11)
    await house.keeper.reconcile()
    assert house.keeper.adopted == before


async def test_a_recreated_label_releases_mqtt_only_after_a_confirmation(house: Household, mqtt: MockConfigEntry) -> None:
    plug = mqtt_plug(house)
    await house.start()
    recreate_label(house)
    await house.keeper.reconcile()
    assert house.issue("label_changed").translation_placeholders == {"label": "critical", "devices": "Kettle"}
    assert list(house.keeper.adopted) == [plug]
    await house.confirm("label_changed")
    assert house.keeper.adopted == {}


async def test_an_error_in_a_listener_keeps_nothing_from_being_shared(house: Household, caplog: pytest.LogCaptureFixture) -> None:
    await house.start()
    heard: list[bool] = []

    def fail(done: bool) -> None:
        heard.append(done)
        raise RuntimeError("boom")

    remove = house.keeper.async_listen(fail)
    lock = house.add()
    await house.keeper.reconcile()
    assert house.keeper.adopted == {lock: house.record(lock, "7", 2)}
    assert (heard[0], heard[-1]) == (False, True)
    assert "Error in a callback" in caplog.text
    remove()
    heard.clear()
    await house.keeper.reconcile()
    assert heard == []


# HomeKit accessories.


def homekit_accessory(house: Household, *, connection: str = "IP") -> str:
    """A labeled thermostat whose integration is running."""
    house.home.entry("homekit_controller", data={"Connection": connection}).mock_state(house.hass, ConfigEntryState.LOADED)
    thermostat = house.home.device("homekit_controller", "thermostat", labeled=True)
    house.home.entity("climate.thermostat", "homekit_controller", thermostat)
    return thermostat


async def test_a_homekit_record_survives_a_restart(house: Household, hass_storage: dict[str, Any]) -> None:
    """The ID that the accessory is to know the standby by is on record before the standby has anything."""
    thermostat = homekit_accessory(house)
    await house.start()
    unfinished = Adopted(Kind.HOMEKIT, [], controller="c-1")
    house.keeper.adopted[thermostat] = unfinished
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    stored = hass_storage[STORE]["data"]["adopted"][thermostat]
    assert (stored["kind"], stored["standby_ref"], stored["controller"]) == ("homekit_controller", [], "c-1")
    await house.start()
    assert house.keeper.adopted == {thermostat: unfinished}
    assert house.keeper.adopted[thermostat].is_unfinished


@pytest.mark.parametrize(
    ("held", "is_unfinished"),
    [(Adopted(Kind.HOMEKIT, ["entry-1"], controller="c-1"), False), (Adopted(Kind.HOMEKIT, [], controller="c-1", releasing=True), True), (Adopted(Kind.MQTT, []), False)],
    ids=["finished", "being released", "another kind"],
)
def test_only_a_homekit_record_without_an_entry_is_unfinished(held: Adopted, is_unfinished: bool) -> None:
    assert held.is_unfinished is is_unfinished


async def test_records_from_before_have_no_controller(house: Household, hass_storage: dict[str, Any]) -> None:
    store(hass_storage, {"shelf": {"kind": "wled", "standby_ref": ["entry-1"], "fabric_index": None, "fabric_label": None, "identity": None, "releasing": False}})
    await house.start()
    assert house.keeper.adopted == {"shelf": Adopted(Kind.WLED, ["entry-1"], controller=None)}


async def test_an_accessory_that_can_no_longer_be_shared_is_kept_and_says_why(house: Household, hass_storage: dict[str, Any]) -> None:
    thermostat = homekit_accessory(house, connection="CoAP")
    store(hass_storage, {thermostat: {"kind": "homekit_controller", "standby_ref": ["entry-1"], "controller": "c-1"}})
    await house.start()
    assert house.keeper.problems == {thermostat: REASON_TRANSPORT}
    assert house.keeper.adopted == {thermostat: Adopted(Kind.HOMEKIT, ["entry-1"], controller="c-1")}


async def test_an_accessory_is_not_shared_as_wled_and_esphome_devices_are(house: Household) -> None:
    thermostat = homekit_accessory(house)
    await house.start()
    # This standby does not say what accessories know it by, as an older one.
    assert (house.sent("adopt_entry"), house.keeper.adopted, house.keeper.problems) == ([], {}, {thermostat: REASON_UPDATE})


# Records of another version, as after a rollback.

UNREADABLE = "Its record is from a version of Lifeboat that this one cannot read: update Lifeboat on this server"


def store(hass_storage: dict[str, Any], adopted: dict[str, Any], **data: Any) -> None:
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": {"matter_fabric": "0000000000000ABC", "adopted": adopted, "replaced": {}, "last_slot": [], **data}}


def stored_lock(house: Household, lock: str, **changes: Any) -> dict[str, Any]:
    """The record of a lock that is paired with the standby, and the pairing itself."""
    house.labels(lock)[2] = "Lifeboat"
    house.nodes[7] = (house.node(lock).device, 2)
    return {"kind": "matter", "standby_ref": ["7"], "fabric_index": 2, "fabric_label": "Lifeboat", "identity": house.identity(lock), "releasing": False, "controller": None, **changes}


def current_label(house: Household) -> dict[str, str]:
    return {"configured": "critical", "label_id": "critical", "created_at": lr.async_get(house.hass).async_get_label("critical").created_at.isoformat()}


async def test_what_a_later_version_has_stored_in_a_record_is_kept(house: Household, mqtt: MockConfigEntry, hass_storage: dict[str, Any]) -> None:
    lock, plug = house.add(), mqtt_plug(house)
    house.client.removes = False
    old = house.add("light", labeled=False)
    later = {"added_later": {"a": [1]}}
    before = {lock: stored_lock(house, lock, **later), plug: {"kind": "mqtt", "standby_ref": ["plug"], **later}}
    store(hass_storage, before, replaced={old: {**before[lock], "fabric_index": 1, "fabric_label": "Google", **later}})
    await house.start()
    house.hello(matter_label="Standby")
    house.labels(lock)[2] = "Standby"
    await house.keeper.reconcile()
    data = hass_storage[STORE]["data"]
    assert data["adopted"][lock] == {**before[lock], "fabric_label": "Standby"}
    assert (data["adopted"][plug]["standby_ref"], data["adopted"][plug]["added_later"]) == (["plug", "power"], later["added_later"])
    assert data["replaced"][old]["added_later"] == later["added_later"]
    assert house.sent("adopt_matter") == []

    # It is as good as any other.
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.sent("release_matter") == [{"node_id": 7, **house.identity(lock)}]
    assert lock not in hass_storage[STORE]["data"]["adopted"]


@pytest.mark.parametrize("changes", [{"kind": "zwave"}, {"standby_ref": {"node": 7}}, {"standby_ref": [7]}, {"fabric_index": "2"}, None], ids=["kind", "reference", "node ID", "index", "form"])
async def test_a_record_that_cannot_be_read_is_left_alone(house: Household, mqtt: MockConfigEntry, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture, changes: dict[str, Any] | None) -> None:
    lock, light, plug = house.add(), house.add("light"), mqtt_plug(house)
    good = stored_lock(house, lock)
    record = "as text" if changes is None else {**good, **changes}
    store(hass_storage, {lock: record}, label=current_label(house))
    await house.start()
    # The others are shared all the same.
    assert set(house.keeper.adopted) == {light, plug}
    assert hass_storage[STORE]["data"]["adopted"][lock] == record
    assert [target.reason for target in house.keeper.targets if target.device_id == lock] == [UNREADABLE]
    assert [entry for entry in caplog.records if entry.levelno == logging.WARNING and "The lock" in entry.getMessage()]
    # The standby has to know that there is something it cannot be told about, or it would let go of it.
    assert held(house) == [{} if changes is None else {"kind": record["kind"], "standby_ref": record["standby_ref"]}]

    house.label(lock, False)
    await house.keeper.reconcile()
    assert (len(house.sent("adopt_matter")), house.sent("release_matter")) == (1, [])
    assert house.labels(lock)[2] == "Lifeboat"
    assert hass_storage[STORE]["data"]["adopted"][lock] == record

    # A version that can read it takes over from there.
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    hass_storage[STORE]["data"]["adopted"][lock] = good
    await house.start()
    assert [message["node_id"] for message in house.sent("release_matter")] == [7]
    assert set(house.keeper.adopted) == {light, plug}


async def test_a_record_that_cannot_be_read_goes_with_its_standby(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add()
    record = stored_lock(house, lock, fabric_index="2")
    store(hass_storage, {lock: record})
    house.hello(matter_fabric="0000000000000DEF")
    house.nodes.clear()
    await house.start()
    # Its node ID belongs to the old standby, and must not be taken for one of the new one later on.
    assert house.issue("standby_replaced").translation_placeholders == {"devices": "The lock"}
    assert hass_storage[STORE]["data"]["matter_fabric"] == "0000000000000ABC"
    assert held(house) == []
    await house.confirm("standby_replaced")
    data = hass_storage[STORE]["data"]
    assert (data["matter_fabric"], data["adopted"], data["replaced"]) == ("0000000000000DEF", {}, {lock: record})
    # What is left of the old pairing has to go first, and only another version knows what that is.
    assert house.sent("adopt_matter") == []
    assert [target.reason for target in house.keeper.targets] == [UNREADABLE]


async def test_what_is_decided_about_records_that_cannot_be_read_waits_for_them(house: Household, hass_storage: dict[str, Any]) -> None:
    # Meanwhile the label was deleted and created again, and a labeled part of the device dropped out.
    lock = house.add(labeled=False)
    good = stored_lock(house, lock)
    label = {**current_label(house), "created_at": "2026-01-01T00:00:00+00:00"}
    store(hass_storage, {lock: {**good, "kind": "zwave"}}, label=label, carriers={lock: ["part"]})
    await house.start()
    # Something else to save.
    house.add("light")
    await house.keeper.reconcile()
    data = hass_storage[STORE]["data"]
    assert (data["label"], data["carriers"]) == (label, {lock: ["part"]})
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    data["adopted"][lock] = good
    await house.start()
    assert house.sent("release_matter") == []
    assert house.labels(lock)[2] == "Lifeboat"

    # The same label, and the part is still missing.
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    store(hass_storage, {lock: {**good, "kind": "zwave"}}, label=current_label(house), carriers={lock: ["part"]})
    await house.start()
    house.hello(matter_label="Standby")
    await house.keeper.reconcile()
    assert hass_storage[STORE]["data"]["carriers"][lock] == ["part"]


@pytest.mark.parametrize(("label", "asks"), [({"added_later": 1}, False), ({"label_id": None}, True)], ids=["unknown field", "unreadable"])
async def test_a_label_stored_by_another_version(house: Household, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture, label: dict[str, Any], asks: bool) -> None:
    lock = house.add(labeled=False)
    store(hass_storage, {lock: stored_lock(house, lock)}, label={**current_label(house), **label})
    await house.start()
    # Without knowing which label it was, nobody can say that this one was taken off.
    assert (house.issue("label_changed") is not None) is asks
    assert bool(house.sent("release_matter")) is not asks
    assert ("label" in " ".join(entry.getMessage() for entry in caplog.records if entry.levelno == logging.WARNING)) is asks
