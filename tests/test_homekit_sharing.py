"""Tests for sharing the primary's HomeKit accessories with the standby. The primary has them through Home Assistant's own integration, and the accessories are simulated; the standby is fake."""

import asyncio
import dataclasses
import logging
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from homeassistant.components.homekit_controller.const import KNOWN_DEVICES
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntry, ConfigEntryDisabler, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from pyhap.hap_handler import HAPServerHandler
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.const import CHANGE_LIMIT, DOMAIN, PROTOCOL, REASON_UPDATE, RETRY_AFTER
from custom_components.lifeboat.entry_sharing import REASON_NOT_CONNECTED, REASON_NOT_SEEN
from custom_components.lifeboat.homekit import REASON_NO_ROOM, REASON_NOT_ADMIN
from custom_components.lifeboat.link import StandbyLink
from custom_components.lifeboat.matter_sharing import REASON_REPLACED, REASON_UNEXPECTED
from custom_components.lifeboat.plan import KEPT_NO_LABEL, KEPT_NOT_RUNNING, Adopted, Kind

from .fake_accessory import FakeAccessory, is_connected, set_up_entry, without_room
from .fake_standby import until
from .household import Household
from .test_homekit import STANDBY, STANDBY_KEY
from .test_keeper import store

MINUTES = 60
STORE = "lifeboat.primary"
# What accessories know another standby by, and yet another one.
OTHER = "0d7e6a3c-41c8-4f0e-9a55-7c1b2e9d8f22"
OTHER_KEY = "0c" * 32
THIRD = "7b1f2d90-6c3e-4d11-8f0a-93e5a4c6b733"
KEYS = {STANDBY: STANDBY_KEY, OTHER: OTHER_KEY, THIRD: "0d" * 32, None: None}
# The same for Matter.
FABRIC = "0000000000000ABC"
OTHER_FABRIC = "0000000000000DEF"
REPLACED = "standby_replaced"
NOT_CONNECTED = "This server is not connected to the accessory"


class HomeKit:
    """The HomeKit accessories of the household, and what the standby has set up."""

    def __init__(self, house: Household, start: Any) -> None:
        self.house = house
        self._start = start
        # By the ID of the device that stands for the accessory.
        self.accessories: dict[str, FakeAccessory] = {}
        # The standby's entries: the IDs of their accessories by entry ID.
        self.entries: dict[str, str] = {}
        # What each standby has: its entries by its controller ID, and its Matter nodes by its fabric.
        self._entries = {STANDBY: self.entries}
        self._nodes = {FABRIC: house.nodes}
        self.count = 0
        self._other_tests = house.server.replies["lifeboat/test"]
        house.hello(homekit_controller=STANDBY, homekit_key=STANDBY_KEY)
        house.server.replies |= {"lifeboat/adopt_homekit": self.adopt, "lifeboat/release_entry": self.release, "lifeboat/test": self._test}

    async def add(self, name: str | None = None, *, labeled: bool = True, bridge: bool = False, admin: bool = True) -> str:
        """Pair this server with a new accessory, and return the ID of the device that stands for it."""
        accessory = await self._start(bridge=bridge)
        if not admin:
            # Somebody has to be.
            accessory.pair()
        entry = await set_up_entry(self.house.hass, accessory.pair(admin=admin), title="Bridge" if bridge else "Thermostat")
        [device_id] = [device.id for device in self.devices(entry) if device.via_device_id is None]
        self.accessories[device_id] = accessory
        self.house.home.devices.async_update_device(device_id, name_by_user=name)
        self.house.label(device_id, labeled)
        return device_id

    def devices(self, entry: ConfigEntry) -> list[dr.DeviceEntry]:
        return dr.async_entries_for_config_entry(self.house.home.devices, entry.entry_id)

    def entry(self, device_id: str) -> ConfigEntry:
        return self.house.hass.config_entries.async_get_entry(self.house.home.devices.async_get(device_id).config_entry_id)

    def knows_standby(self, device_id: str, controller_id: str = STANDBY) -> str | None:
        """What the accessory takes the standby for, or None if it does not know it."""
        return self.accessories[device_id].controllers().get(controller_id)

    def unique_id(self, device_id: str) -> str:
        """The unique ID of the entry that the standby has for the accessory."""
        return self.accessories[device_id].driver.state.mac.lower()

    async def turn_off(self, device_id: str) -> None:
        await self.accessories[device_id].stop()
        await until(lambda: not is_connected(self.house.hass, self.entry(device_id)))

    async def turn_on(self, device_id: str) -> None:
        await self.accessories[device_id].restart()
        await self.settle(device_id)

    async def settle(self, device_id: str) -> None:
        """Wait until Home Assistant is connected to the accessory and has subscribed to it again. If time passed before that, the library would take it for a timeout."""
        entry = self.entry(device_id)
        await until(lambda: is_connected(self.house.hass, entry) and self.house.hass.data[KNOWN_DEVICES][entry.data["AccessoryPairingID"]].pairing.connection._connector.done())

    @property
    def controller(self) -> str | None:
        """What the standby says accessories know it by."""
        return self.house.server.replies["lifeboat/hello"]["homekit_controller"]

    async def connect_as(self, controller: str | None, fabric: str | None = FABRIC) -> None:
        """The standby connects again and says that it is this one. If it does not say one of the two, it is still the same."""
        if controller is not None:
            self.entries = self._entries.setdefault(controller, {})
        if fabric is not None:
            self.house.nodes = self._nodes.setdefault(fabric, {})
        self.house.hello(homekit_controller=controller, homekit_key=KEYS[controller], matter_fabric=fabric)
        self.house.server.received.clear()
        await self.house.reconnect()
        await self.house.keeper.reconcile()

    def adopt(self, message: dict[str, Any]) -> dict[str, Any] | str:
        if message["controller"] != self.controller:
            return "homekit_failed"
        entry_id = next((known for known, accessory_id in self.entries.items() if accessory_id == message["accessory_id"]), None)
        if entry_id is None:
            self.count += 1
            entry_id = f"e-{self.count}"
            self.entries[entry_id] = message["accessory_id"]
        return {"entry_id": entry_id}

    def release(self, message: dict[str, Any]) -> dict[str, Any]:
        self.entries.pop(message["entry_id"], None)
        return {}

    def _test(self, message: dict[str, Any]) -> dict[str, Any]:
        if message["kind"] != Kind.HOMEKIT:
            return self._other_tests(message)
        accessory_id = self.entries.get(message["standby_ref"][0])
        if (self.controller or STANDBY) not in {known for accessory in self.accessories.values() if accessory.driver.state.mac == accessory_id for known in accessory.controllers()}:
            return {"ok": False, "evidence": "live", "reason": "The standby got no answer from the device"}
        return {"ok": True, "evidence": "live", "confirmed": [entity["entity_id"] for entity in message["entities"]]}


@pytest.fixture
def homekit(house: Household, accessories) -> HomeKit:
    return HomeKit(house, accessories)


def finished(entry_id: str = "e-1", *, releasing: bool = False, controller: str = STANDBY) -> Adopted:
    return Adopted(Kind.HOMEKIT, [entry_id], controller=controller, releasing=releasing)


UNFINISHED = Adopted(Kind.HOMEKIT, [], controller=STANDBY)


def stored(hass_storage: dict[str, Any]) -> dict[str, tuple[list[str], str, bool]]:
    """What is on record on the disk about each accessory: the standby's entry, the ID the accessory knows the standby by, and whether it is being released."""
    return {device_id: (record["standby_ref"], record["controller"], record["releasing"]) for device_id, record in hass_storage[STORE]["data"]["adopted"].items() if record["kind"] == Kind.HOMEKIT}


def reasons(house: Household) -> list[tuple[bool, str | None]]:
    """What the coverage says about each device: whether it is covered, and if not, why."""
    return [(device["covered"], device["reason"]) for device in house.entry.runtime_data.coverage.devices]


def lose_reply(homekit: HomeKit) -> Any:
    """The standby sets the accessory up, but this server never hears of it."""

    def lost(message: dict[str, Any]) -> str:
        homekit.adopt(message)
        return "homekit_failed"

    return lost


async def let_changes_settle(house: Household) -> None:
    """Have the run that follows a change take place now. What happens later on is not due to the change any more."""
    await house.later(CHANGE_LIMIT + 1)


async def go_offline(house: Household) -> None:
    await house.server.drop()
    await until(lambda: not house.entry.runtime_data.link.connected)


# Sharing.


async def test_sharing(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    thermostat = await homekit.add()
    data = homekit.entry(thermostat).data
    await house.start()
    accessory = homekit.accessories[thermostat]
    assert accessory.controllers() == {data["iOSPairingId"]: "admin", STANDBY: "regular"}
    assert accessory.driver.state.paired_clients[UUID(STANDBY)].hex() == STANDBY_KEY
    assert house.sent("adopt_homekit")[0] == {
        "controller": STANDBY,
        "accessory_id": data["AccessoryPairingID"],
        "accessory_key": data["AccessoryLTPK"],
        "hosts": ["127.0.0.1"],
        "port": accessory.port,
        "title": "Thermostat",
    }
    assert house.keeper.adopted == {thermostat: finished()}
    assert stored(hass_storage) == {thermostat: (["e-1"], STANDBY, False)}
    assert house.keeper.problems == {}

    described = house.sent("describe")[-1]
    [device] = described["devices"]
    assert (device["kind"], device["standby_ref"], [entity["entity_id"] for entity in device["entities"] if entity["show"]]) == ("homekit_controller", ["e-1"], ["climate.thermostat"])
    assert (described["held"], described["wanted"]) == ([], [homekit.unique_id(thermostat)])
    # Only the commands made for it are used.
    assert house.sent("adopt_entry") == []


async def test_the_record_comes_first(house: Household, homekit: HomeKit, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever happens after the key was added, this server has to know what to remove, also after a power cut."""
    add, before = HAPServerHandler._handle_add_pairing, []

    def note(handler: HAPServerHandler, request: dict[bytes, Any]) -> None:
        before.append(stored(hass_storage))
        add(handler, request)

    monkeypatch.setattr(HAPServerHandler, "_handle_add_pairing", note)
    thermostat = await homekit.add()
    await house.start()
    assert before == [{thermostat: ([], STANDBY, False)}]


async def test_two_devices_behind_a_bridge_are_one_accessory(house: Household, homekit: HomeKit) -> None:
    bridge = await homekit.add(bridge=True, labeled=False)
    parts = {device.name: device.id for device in homekit.devices(homekit.entry(bridge))}
    for name in ("Lock", "Leak"):
        house.label(parts[name], True)
    await house.start()
    assert house.keeper.adopted == {bridge: finished()}
    assert homekit.knows_standby(bridge) == "regular"
    shown = {entity["entity_id"] for item in house.sent("describe")[-1]["devices"] for entity in item["entities"] if entity["show"]}
    assert shown == {"lock.lock", "binary_sensor.leak"}

    # The other one still needs the key.
    house.label(parts["Lock"], False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {bridge: finished()}
    assert homekit.knows_standby(bridge) == "regular"
    house.label(parts["Leak"], False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}
    assert homekit.knows_standby(bridge) is None


async def test_a_new_address_reaches_the_standby(house: Household, homekit: HomeKit) -> None:
    """Discovery may not tell the standby. This server hears of it, and goes through every accessory in each run."""
    thermostat = await homekit.add()
    await house.start()
    entry = homekit.entry(thermostat)
    house.hass.config_entries.async_update_entry(entry, data={**entry.data, "AccessoryIPs": ["127.0.0.2"], "AccessoryPort": 1234})
    await house.keeper.reconcile()
    told = house.sent("adopt_homekit")[-1]
    assert (told["hosts"], told["port"]) == (["127.0.0.2"], 1234)


async def test_the_entry_of_the_standby_can_be_another_one_by_now(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    """Somebody can have deleted the old one there. A release has to name the one that there is."""
    thermostat = await homekit.add()
    await house.start()
    homekit.entries.clear()
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished("e-2")}
    assert stored(hass_storage) == {thermostat: (["e-2"], STANDBY, False)}


async def test_a_lost_key_is_added_again(house: Household, homekit: HomeKit) -> None:
    thermostat = await homekit.add()
    await house.start()
    homekit.accessories[thermostat].drop(STANDBY)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert homekit.knows_standby(thermostat) == "regular"
    assert len(house.sent("adopt_homekit")) == 1
    assert house.keeper.adopted == {thermostat: finished()}


async def test_a_key_without_a_record_is_taken_over(house: Household, homekit: HomeKit, monkeypatch: pytest.MonkeyPatch) -> None:
    """As after Lifeboat was removed and added again here. This is how such a key gets off the accessory: label it, and take the label off."""
    thermostat = await homekit.add()
    await house.start()
    assert await house.hass.config_entries.async_remove(house.entry.entry_id)
    assert homekit.knows_standby(thermostat) == "regular"

    house.entry = MockConfigEntry(domain="lifeboat", title="Lifeboat primary", data=house.entry.data)
    house.entry.add_to_hass(house.hass)
    # Nothing is to be added.
    monkeypatch.delattr(HAPServerHandler, "_handle_add_pairing")
    await house.start()
    assert house.keeper.adopted == {thermostat: finished()}
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert homekit.knows_standby(thermostat) is None


async def test_an_accessory_that_was_paired_anew(house: Household, homekit: HomeKit) -> None:
    """It has another entry here then, but Home Assistant gives the device its old ID and label again. The accessory has forgotten the standby."""
    thermostat = await homekit.add()
    await house.start()
    accessory, before = homekit.accessories[thermostat], homekit.entry(thermostat).entry_id
    await house.hass.config_entries.async_remove(before)
    assert accessory.controllers() == {}
    await set_up_entry(house.hass, accessory.pair())
    assert homekit.entry(thermostat).entry_id != before
    house.label(thermostat, True)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert homekit.knows_standby(thermostat) == "regular"
    assert house.keeper.adopted == {thermostat: finished()}
    assert (len(house.sent("adopt_homekit")), house.sent("release_entry")) == (1, [])


# What keeps an accessory from being shared.


async def test_an_older_standby(house: Household, homekit: HomeKit) -> None:
    thermostat = await homekit.add()
    before = homekit.accessories[thermostat].controllers()
    house.server.replies["lifeboat/hello"] = {"protocol": 1, "matter_fabric": None, "matter_label": None}
    await house.start()
    assert house.keeper.problems == {thermostat: REASON_UPDATE}
    assert homekit.accessories[thermostat].controllers() == before
    assert house.keeper.adopted == {}
    assert house.sent("adopt_homekit") == []


async def test_an_older_standby_without_the_command(house: Household, homekit: HomeKit) -> None:
    """The key is on the accessory by then, so the record has to stay until it is removed."""
    thermostat = await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = "unknown_command"
    await house.start()
    assert house.keeper.problems == {thermostat: REASON_UPDATE}
    assert house.keeper.adopted == {thermostat: UNFINISHED}
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert homekit.knows_standby(thermostat) is None
    assert house.keeper.adopted == {}


async def test_a_standby_that_speaks_another_protocol(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    """It takes no commands, so the key would be of no use there."""
    thermostat = await homekit.add()
    before = homekit.accessories[thermostat].controllers()
    house.hello(protocol=PROTOCOL + 1)
    await house.start()
    assert house.keeper.problems == {thermostat: "The standby runs an incompatible version of Lifeboat"}
    assert homekit.accessories[thermostat].controllers() == before
    assert (house.keeper.adopted, stored(hass_storage)) == ({}, {})


async def test_a_standby_without_an_identity_says_why(house: Household, homekit: HomeKit) -> None:
    """An update of Lifeboat would not help. Once that is put right there, nobody has to restart anything."""
    thermostat = await homekit.add()
    before = homekit.accessories[thermostat].controllers()
    reason = "The standby has no key for HomeKit accessories: it could not be stored"
    house.hello(homekit_controller=None, homekit_key=None, homekit_error=reason)
    await house.start()
    assert house.keeper.problems == {thermostat: reason}
    assert homekit.accessories[thermostat].controllers() == before
    assert house.keeper.adopted == {}

    await let_changes_settle(house)
    house.hello(homekit_controller=STANDBY, homekit_key=STANDBY_KEY, homekit_error=None)
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {thermostat: finished()})
    assert house.keeper.problems == {}


async def test_a_standby_without_an_identity_is_asked_once_in_each_run(house: Household, homekit: HomeKit) -> None:
    accessories = [await homekit.add(), await homekit.add()]
    house.hello(homekit_controller=None, homekit_key=None, homekit_error="The disk is full")
    await house.start()
    house.server.received.clear()
    await house.keeper.reconcile()
    assert len(house.sent("hello")) == 1

    # What it said before still holds if it does not answer that, also for a new accessory.
    house.server.replies["lifeboat/hello"] = "unknown_error"
    accessories.append(await homekit.add())
    await house.keeper.reconcile()
    assert house.keeper.problems == dict.fromkeys(accessories, "The disk is full")

    # Without any accessory, nobody needs to know.
    for device_id in accessories:
        house.label(device_id, False)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert house.sent("hello") == []


async def test_nothing_is_added_without_the_standby(house: Household, homekit: HomeKit, caplog: pytest.LogCaptureFixture) -> None:
    await house.start()
    await go_offline(house)
    thermostat = await homekit.add()
    before = homekit.accessories[thermostat].controllers()
    await house.keeper.reconcile()
    assert house.keeper.problems == {thermostat: REASON_NOT_CONNECTED}
    assert homekit.accessories[thermostat].controllers() == before
    assert house.keeper.adopted == {}
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING and record.name.startswith("custom_components")]


async def test_an_accessory_this_server_is_not_connected_to_waits(house: Household, homekit: HomeKit) -> None:
    """The standby hears by the ID of its own entry what is still to be shared, which is in lower case. It would otherwise delete what it may have by then."""
    thermostat = await homekit.add()
    accessory_id = homekit.entry(thermostat).data["AccessoryPairingID"]
    assert accessory_id != accessory_id.lower()
    await homekit.turn_off(thermostat)
    await house.start()
    assert house.keeper.problems == {thermostat: REASON_NOT_SEEN}
    assert (house.keeper.adopted, house.sent("adopt_homekit")) == ({}, [])
    assert house.sent("describe")[-1] == {"devices": [], "held": [], "wanted": [accessory_id.lower()]}

    await let_changes_settle(house)
    await homekit.turn_on(thermostat)
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {thermostat: finished()})

    # What the standby has stays as it is.
    await homekit.turn_off(thermostat)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert house.sent("adopt_homekit") == house.sent("release_entry") == []
    assert (house.keeper.adopted, house.keeper.problems) == ({thermostat: finished()}, {})


async def test_a_full_accessory_leaves_no_record(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    thermostat = await homekit.add()
    with without_room():
        await house.start()
    assert house.keeper.problems == {thermostat: REASON_NO_ROOM}
    assert (house.keeper.adopted, stored(hass_storage)) == ({}, {})
    assert house.sent("adopt_homekit") == []


async def test_not_an_admin_leaves_no_record(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    thermostat = await homekit.add(admin=False)
    await house.start()
    assert house.keeper.problems == {thermostat: REASON_NOT_ADMIN}
    assert (house.keeper.adopted, stored(hass_storage)) == ({}, {})
    assert homekit.knows_standby(thermostat) is None
    # Asking the accessory every ten minutes would not change that.
    assert house.keeper._cancel_follow_up is None


@pytest.mark.parametrize("is_finished", [True, False])
async def test_a_refusal_never_costs_an_earlier_record(house: Household, homekit: HomeKit, hass_storage: dict[str, Any], is_finished: bool) -> None:
    """The refusal is only about this attempt. The accessory may know the standby all the same, for example if it was off when that was looked at."""
    thermostat = await homekit.add()
    if not is_finished:
        house.server.replies["lifeboat/adopt_homekit"] = "homekit_failed"
    await house.start()
    homekit.accessories[thermostat].drop(STANDBY)
    with without_room():
        await house.keeper.reconcile()
    assert house.keeper.problems == {thermostat: REASON_NO_ROOM}
    assert house.keeper.adopted == {thermostat: finished() if is_finished else UNFINISHED}
    assert stored(hass_storage) == {thermostat: (["e-1"] if is_finished else [], STANDBY, False)}


async def test_a_failure_after_adding_keeps_the_record(house: Household, homekit: HomeKit, monkeypatch: pytest.MonkeyPatch) -> None:
    """The accessory has taken the key, and then refuses to say which controllers it has."""
    thermostat = await homekit.add()
    listed, count = HAPServerHandler._handle_list_pairings, 0

    def deny_the_second(handler: HAPServerHandler) -> None:
        nonlocal count
        count += 1
        listed(handler) if count == 1 else handler._send_authentication_error_tlv_response(b"\x02")

    monkeypatch.setattr(HAPServerHandler, "_handle_list_pairings", deny_the_second)
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.keeper.problems == {thermostat: "The accessory did not say which controllers it has"})
    assert homekit.knows_standby(thermostat) == "regular"
    assert house.keeper.adopted == {thermostat: UNFINISHED}


async def test_the_standby_cannot_set_it_up(house: Household, homekit: HomeKit) -> None:
    thermostat = await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = "homekit_failed"
    await house.start()
    assert house.keeper.problems == {thermostat: "refused: homekit_failed"}
    assert house.keeper.adopted == {thermostat: UNFINISHED}
    await let_changes_settle(house)
    house.server.replies["lifeboat/adopt_homekit"] = homekit.adopt
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {thermostat: finished()})

    # What it has does not go away with a later failure.
    house.server.replies["lifeboat/adopt_homekit"] = "homekit_failed"
    await house.keeper.reconcile()
    assert house.keeper.problems == {thermostat: "refused: homekit_failed"}
    assert house.keeper.adopted == {thermostat: finished()}


async def test_other_kinds_go_on_if_one_accessory_fails(house: Household, homekit: HomeKit) -> None:
    first, second = await homekit.add(), await homekit.add()
    failing = min(first, second)
    accessory_id = homekit.entry(failing).data["AccessoryPairingID"]
    lock = house.add()
    house.server.replies["lifeboat/adopt_homekit"] = lambda message: "homekit_failed" if message["accessory_id"] == accessory_id else homekit.adopt(message)
    await house.start()
    assert house.keeper.problems == {failing: "refused: homekit_failed"}
    assert house.keeper.adopted == {failing: UNFINISHED, max(first, second): finished(), lock: house.record(lock, "7", 2)}
    assert {item["kind"] for item in house.sent("describe")[-1]["devices"]} == {"matter", "homekit_controller"}

    # The same for taking back.
    await homekit.turn_off(failing)
    for device_id in (first, second, lock):
        house.label(device_id, False)
    await house.keeper.reconcile()
    assert set(house.keeper.adopted) == {failing}


async def test_a_record_of_another_kind_stays(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    """The ID of a device can come to stand for something else. What the standby has under it is not lost sight of."""
    thermostat = await homekit.add()
    store(hass_storage, {thermostat: {"kind": "esphome", "standby_ref": ["other"], "fabric_index": None, "fabric_label": None, "identity": None, "releasing": False}})
    await house.start()
    assert house.keeper.adopted == {thermostat: Adopted(Kind.ESPHOME, ["other"])}
    assert (homekit.knows_standby(thermostat), house.sent("adopt_homekit")) == (None, [])


# Being cut off.


async def test_cut_off_after_adding(house: Household, homekit: HomeKit) -> None:
    """The standby has the accessory, but this server does not know the entry. The standby must neither show it nor delete it."""
    thermostat = await homekit.add()
    accessory_id = homekit.entry(thermostat).data["AccessoryPairingID"].lower()
    house.server.replies["lifeboat/adopt_homekit"] = lose_reply(homekit)
    await house.start()
    assert homekit.knows_standby(thermostat) == "regular"
    assert house.keeper.adopted == {thermostat: UNFINISHED}
    assert house.sent("describe")[-1] == {"devices": [], "held": [], "wanted": [accessory_id]}
    assert reasons(house) == [(False, "refused: homekit_failed")]

    house.server.replies["lifeboat/adopt_homekit"] = homekit.adopt
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished()}
    described = house.sent("describe")[-1]
    assert ([item["standby_ref"] for item in described["devices"]], described["held"], described["wanted"]) == ([["e-1"]], [], [accessory_id])


async def test_an_unfinished_accessory_that_is_disabled_here_is_still_wanted(house: Household, homekit: HomeKit) -> None:
    """Nobody wants it to be taken back, just as if it were finished."""
    thermostat = await homekit.add()
    entry = homekit.entry(thermostat)
    house.server.replies["lifeboat/adopt_homekit"] = lose_reply(homekit)
    await house.start()
    await house.hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await house.hass.async_block_till_done()
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: UNFINISHED}
    assert house.sent("describe")[-1] == {"devices": [], "held": [], "wanted": [entry.data["AccessoryPairingID"].lower()]}


@pytest.mark.parametrize("then", ["connected", "off", "disabled"])
async def test_an_entry_that_the_record_does_not_name_is_still_wanted(house: Household, homekit: HomeKit, then: str) -> None:
    """Somebody has deleted the first one on the standby, and the reply about the second was lost. The standby would delete that one too, and until this server reaches the accessory again, it would have none."""
    thermostat = await homekit.add()
    unique_id = homekit.unique_id(thermostat)
    await house.start()
    homekit.entries.clear()
    house.server.replies["lifeboat/adopt_homekit"] = lose_reply(homekit)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert list(homekit.entries) == ["e-2"]
    if then == "off":
        await homekit.turn_off(thermostat)
    elif then == "disabled":
        await house.hass.config_entries.async_set_disabled_by(homekit.entry(thermostat).entry_id, ConfigEntryDisabler.USER)
    # Something else is news, so the standby gets a description in any case.
    house.add()
    await house.keeper.reconcile()
    assert house.keeper.adopted[thermostat] == finished("e-1")
    assert (descriptions := house.sent("describe"))
    assert [described["wanted"] for described in descriptions] == [[unique_id]] * len(descriptions)


async def test_an_unfinished_accessory_that_goes_off_waits(house: Household, homekit: HomeKit) -> None:
    """The coverage would otherwise have no reason to give, and nothing would go on with it."""
    thermostat = await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = lose_reply(homekit)
    await house.start()
    house.server.replies["lifeboat/adopt_homekit"] = homekit.adopt
    await homekit.turn_off(thermostat)
    await let_changes_settle(house)
    await house.keeper.reconcile()
    assert (house.keeper.adopted, house.keeper.problems) == ({thermostat: UNFINISHED}, {thermostat: REASON_NOT_SEEN})
    await homekit.turn_on(thermostat)
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {thermostat: finished()})


async def test_label_taken_off_while_unfinished(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    thermostat = await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = lose_reply(homekit)
    await house.start()
    assert (homekit.knows_standby(thermostat), house.keeper.adopted) == ("regular", {thermostat: UNFINISHED})
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert homekit.knows_standby(thermostat) is None
    assert house.sent("release_entry") == []
    assert (house.keeper.adopted, stored(hass_storage), house.keeper.problems) == ({}, {}, {})
    # From this, the standby knows that it can delete what it has.
    assert house.sent("describe")[-1] == {"devices": [], "held": [], "wanted": []}


async def test_label_taken_off_while_unfinished_and_off(house: Household, homekit: HomeKit) -> None:
    """The key has to wait for the accessory. The entry that the standby may have does not."""
    thermostat = await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = lose_reply(homekit)
    await house.start()
    await homekit.turn_off(thermostat)
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: Adopted(Kind.HOMEKIT, [], controller=STANDBY, releasing=True)}
    assert house.sent("describe")[-1] == {"devices": [], "held": [], "wanted": []}


async def test_an_unfinished_accessory_is_released_last(house: Household, homekit: HomeKit) -> None:
    """The standby may have an entry for it, and hears only from the description that nobody wants that. Sharing the others can take minutes, and it would try a rejected key all that time."""
    unlabeled, other = await homekit.add(), await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = lose_reply(homekit)
    await house.start()
    assert house.keeper.adopted == {unlabeled: UNFINISHED, other: UNFINISHED}
    seen = []

    def adopt(message: dict[str, Any]) -> dict[str, Any]:
        seen.append(homekit.knows_standby(unlabeled))
        return homekit.adopt(message)

    house.server.replies["lifeboat/adopt_homekit"] = adopt
    house.label(unlabeled, False)
    await house.keeper.reconcile()
    assert seen == ["regular"]
    assert homekit.knows_standby(unlabeled) is None
    assert list(house.keeper.adopted) == [other]
    assert house.sent("describe")[-1]["wanted"] == [homekit.unique_id(other)]


async def test_a_label_put_back_on_an_unfinished_accessory(house: Household, homekit: HomeKit) -> None:
    """One run is enough to finish the release and share it again."""
    thermostat = await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = lose_reply(homekit)
    await house.start()
    await homekit.turn_off(thermostat)
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted[thermostat].releasing
    await homekit.turn_on(thermostat)
    house.label(thermostat, True)
    house.server.replies["lifeboat/adopt_homekit"] = homekit.adopt
    await house.keeper.reconcile()
    assert (homekit.knows_standby(thermostat), house.keeper.adopted) == ("regular", {thermostat: finished()})


def never_answer(monkeypatch: pytest.MonkeyPatch, request: str) -> asyncio.Event:
    """Accessories do what a request asks for, but never answer it. Set as soon as one was asked."""
    asked, handle = asyncio.Event(), getattr(HAPServerHandler, request)

    def ignore(handler: HAPServerHandler, *args: Any) -> None:
        handle(handler, *args)
        handler.response.task = asyncio.get_running_loop().create_future()
        asked.set()

    monkeypatch.setattr(HAPServerHandler, request, ignore)
    return asked


async def interrupt(house: Household, homekit: HomeKit, device_id: str, step: str, run: Any) -> None:
    """Stop Lifeboat, as when Home Assistant stops, while a run waits for the answer to this step."""
    with pytest.MonkeyPatch.context() as patched:
        replies = dict(house.server.replies)
        house.server.received.clear()
        if step.startswith("lifeboat/"):
            house.server.replies[step] = None
            task = asyncio.create_task(run())
            await until(lambda: house.sent(step.removeprefix("lifeboat/")))
        else:
            asked = never_answer(patched, step)
            task = asyncio.create_task(run())
            await until(asked.is_set)
        async with asyncio.timeout(2):
            assert await house.hass.config_entries.async_unload(house.entry.entry_id)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        house.server.replies.update(replies)
    # The library connects anew, because the answer could still come.
    await homekit.settle(device_id)


@pytest.mark.parametrize("step", ["_handle_list_pairings", "_handle_add_pairing", "lifeboat/adopt_homekit"])
async def test_interrupted_while_sharing(house: Household, homekit: HomeKit, hass_storage: dict[str, Any], step: str) -> None:
    thermostat = await homekit.add()
    await interrupt(house, homekit, thermostat, step, house.start)
    is_added = step != "_handle_list_pairings"
    assert (homekit.knows_standby(thermostat) is not None) == is_added
    assert stored(hass_storage) == ({thermostat: ([], STANDBY, False)} if is_added else {})
    await house.start()
    assert homekit.knows_standby(thermostat) == "regular"
    assert house.keeper.adopted == {thermostat: finished()}


@pytest.mark.parametrize("step", ["_handle_list_pairings", "_handle_remove_pairing", "lifeboat/release_entry"])
async def test_interrupted_while_releasing(house: Household, homekit: HomeKit, hass_storage: dict[str, Any], step: str) -> None:
    thermostat = await homekit.add()
    await house.start()
    house.label(thermostat, False)
    await interrupt(house, homekit, thermostat, step, house.keeper.reconcile)
    assert stored(hass_storage) == {thermostat: (["e-1"], STANDBY, True)}
    await house.start()
    assert homekit.knows_standby(thermostat) is None
    assert (house.keeper.adopted, homekit.entries) == ({}, {})


# Taking an accessory back.


async def test_the_order_of_a_release(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    """The standby lets go first. Rejected by the accessory, it would connect again and again for as long as it has the entry."""
    thermostat = await homekit.add()
    before = homekit.accessories[thermostat].controllers()
    await house.start()
    seen = []

    def release(message: dict[str, Any]) -> dict[str, Any]:
        seen.append((homekit.knows_standby(thermostat), stored(hass_storage)))
        return homekit.release(message)

    house.server.replies["lifeboat/release_entry"] = release
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert seen == [("regular", {thermostat: (["e-1"], STANDBY, True)})]
    assert homekit.accessories[thermostat].controllers() == before
    assert house.sent("release_entry") == [{"entry_id": "e-1"}]
    assert (house.keeper.adopted, stored(hass_storage), house.keeper.problems) == ({}, {}, {})


async def test_the_standby_does_not_let_go(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    """It loses its access all the same. The record says that it still has an entry."""
    thermostat = await homekit.add()
    await house.start()
    house.server.replies["lifeboat/release_entry"] = "homekit_failed"
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert homekit.knows_standby(thermostat) is None
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}
    assert stored(hass_storage) == {thermostat: (["e-1"], STANDBY, True)}
    assert house.keeper.problems == {thermostat: "refused: homekit_failed"}

    await let_changes_settle(house)
    house.server.replies["lifeboat/release_entry"] = homekit.release
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {})
    assert (homekit.entries, house.keeper.problems) == ({}, {})


async def test_an_older_standby_does_not_let_go(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    """As after a downgrade there. It says yes to everything that it did not set up, and keeps the entry."""
    thermostat = await homekit.add()
    await house.start()
    greeting = house.server.replies["lifeboat/hello"]
    house.server.replies |= {"lifeboat/hello": {key: value for key, value in greeting.items() if not key.startswith("homekit")}, "lifeboat/release_entry": {}}
    await house.reconnect()
    house.label(thermostat, False)
    await house.keeper.reconcile()
    # It loses its access all the same.
    assert homekit.knows_standby(thermostat) is None
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}
    assert stored(hass_storage) == {thermostat: (["e-1"], STANDBY, True)}
    assert house.keeper.problems == {thermostat: REASON_UPDATE}

    house.server.replies |= {"lifeboat/hello": greeting, "lifeboat/release_entry": homekit.release}
    await house.reconnect()
    await until(lambda: house.keeper.adopted == {})
    assert (homekit.entries, house.keeper.problems) == ({}, {})


@pytest.mark.parametrize("is_connected_to_standby", [True, False])
async def test_neither_the_standby_nor_the_accessory_lets_go(house: Household, homekit: HomeKit, is_connected_to_standby: bool) -> None:
    """The user hears about the accessory: the standby still has access to it, and only the user can turn it on."""
    thermostat = await homekit.add()
    await house.start()
    await homekit.turn_off(thermostat)
    if is_connected_to_standby:
        house.server.replies["lifeboat/release_entry"] = "homekit_failed"
    else:
        await go_offline(house)
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert house.keeper.problems == {thermostat: "This server is not connected to the accessory"}
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}

    await homekit.turn_on(thermostat)
    if is_connected_to_standby:
        house.server.replies["lifeboat/release_entry"] = homekit.release
        await house.keeper.reconcile()
    else:
        await house.reconnect()
        await until(lambda: house.keeper.adopted == {})
    assert (homekit.knows_standby(thermostat), house.keeper.adopted, homekit.entries, house.keeper.problems) == (None, {}, {}, {})


async def test_a_bug_in_a_release_is_not_hidden(house: Household, homekit: HomeKit, caplog: pytest.LogCaptureFixture) -> None:
    """The accessory is off too, and that would be all the user hears of."""
    thermostat = await homekit.add()
    await house.start()
    await homekit.turn_off(thermostat)
    call = StandbyLink.call

    async def fail(link: StandbyLink, command: str, **fields: Any) -> dict[str, Any]:
        if command == "lifeboat/release_entry":
            raise TypeError("A bug")
        return await call(link, command, **fields)

    house.label(thermostat, False)
    with patch.object(StandbyLink, "call", fail):
        await house.keeper.reconcile()
    assert house.keeper.problems == {thermostat: REASON_UNEXPECTED}
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}
    assert "TypeError: A bug" in caplog.text


async def test_the_standby_is_asked_again_although_the_accessory_refuses(house: Household, homekit: HomeKit) -> None:
    """A refusal of the accessory alone is not tried again before the next run."""
    thermostat = await homekit.add()
    await house.start()
    house.server.replies["lifeboat/release_entry"] = "homekit_failed"
    house.label(thermostat, False)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(HAPServerHandler, "_handle_list_pairings", lambda handler: handler._send_authentication_error_tlv_response(b"\x02"))
        await house.keeper.reconcile()
        assert house.keeper.problems == {thermostat: REASON_NOT_ADMIN}
        await let_changes_settle(house)
        house.server.replies["lifeboat/release_entry"] = homekit.release
        await house.later(11 * MINUTES)
        await until(lambda: homekit.entries == {})
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}


async def test_the_accessory_is_off_while_unlabeled(house: Household, homekit: HomeKit) -> None:
    thermostat = await homekit.add()
    await house.start()
    await homekit.turn_off(thermostat)
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}
    assert homekit.entries == {}
    assert house.keeper.problems == {thermostat: "This server is not connected to the accessory"}

    await let_changes_settle(house)
    await homekit.turn_on(thermostat)
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {})
    assert homekit.knows_standby(thermostat) is None
    assert house.keeper.problems == {}


async def test_an_accessory_that_keeps_the_key_is_an_issue(house: Household, homekit: HomeKit) -> None:
    """It is gone from the standby, so nothing there shows it either."""
    device_id = await homekit.add("The thermostat")
    await house.start()
    await homekit.turn_off(device_id)
    house.label(device_id, False)
    await house.keeper.reconcile()
    assert not homekit.entries
    await house.later(16 * MINUTES)
    assert house.issue("devices_not_released").translation_placeholders == {"devices": f"- The thermostat: {house.keeper.problems[device_id]}"}
    await homekit.turn_on(device_id)
    await house.keeper.reconcile()
    assert homekit.knows_standby(device_id) is None
    assert house.issue("devices_not_released") is None


async def test_a_label_put_back_during_a_release(house: Household, homekit: HomeKit) -> None:
    """The standby can have lost the accessory by then, so the release is finished first."""
    thermostat = await homekit.add()
    await house.start()
    house.server.replies["lifeboat/release_entry"] = "homekit_failed"
    house.label(thermostat, False)
    await house.keeper.reconcile()
    house.label(thermostat, True)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}
    assert (homekit.knows_standby(thermostat), house.sent("adopt_homekit")) == (None, [])
    house.server.replies["lifeboat/release_entry"] = homekit.release
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished("e-2")}
    assert homekit.knows_standby(thermostat) == "regular"


async def test_the_standby_is_off_while_unlabeled(house: Household, homekit: HomeKit, caplog: pytest.LogCaptureFixture) -> None:
    thermostat = await homekit.add()
    await house.start()
    await go_offline(house)
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert homekit.knows_standby(thermostat) is None
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}
    assert house.keeper.problems == {thermostat: REASON_NOT_CONNECTED}
    assert house.sent("release_entry") == []
    # That is no news: there is an issue about the standby.
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING and record.name.startswith("custom_components")]
    await house.reconnect()
    await until(lambda: house.keeper.adopted == {})
    assert house.sent("release_entry") == [{"entry_id": "e-1"}]


async def test_releases_of_other_kinds_are_left_to_them(house: Household, homekit: HomeKit) -> None:
    """A Matter device cannot be released without the standby."""
    lock = house.add()
    await house.start()
    records = dict(house.keeper.adopted)
    await go_offline(house)
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == records


@pytest.mark.parametrize("others", ["none", "one that runs", "one that is ignored", "one that is disabled", "one that is not loaded"])
@pytest.mark.parametrize("is_off", [False, True])
async def test_deleting_the_accessory_here(house: Household, homekit: HomeKit, others: str, is_off: bool) -> None:
    """The accessory forgets everybody together with its last admin. If it is off, this server cannot remove anything from it any more."""
    thermostat = await homekit.add()
    if others == "one that runs":
        await homekit.add(labeled=False)
    elif others != "none":
        changes = {"one that is ignored": {"source": SOURCE_IGNORE}, "one that is disabled": {"disabled_by": ConfigEntryDisabler.USER}, "one that is not loaded": {}}[others]
        MockConfigEntry(domain="homekit_controller", unique_id="another", **changes).add_to_hass(house.hass)
    await house.start()
    if is_off:
        await homekit.turn_off(thermostat)
    await house.hass.config_entries.async_remove(homekit.entry(thermostat).entry_id)
    await house.keeper.reconcile()
    assert (homekit.knows_standby(thermostat) is None) != is_off
    assert house.sent("release_entry") == [{"entry_id": "e-1"}]
    assert (house.keeper.adopted, house.keeper.problems) == ({}, {})
    # Nothing is left to wait for.
    assert house.keeper._cancel_follow_up is None


@pytest.mark.parametrize("another_runs", [False, True])
async def test_the_accessory_is_not_running_here_while_unlabeled(house: Household, homekit: HomeKit, another_runs: bool) -> None:
    """As after a restart during which the accessory was off. The key can only be removed once it runs again."""
    thermostat = await homekit.add()
    if another_runs:
        await homekit.add(labeled=False)
    await house.start()
    entry = homekit.entry(thermostat)
    assert await house.hass.config_entries.async_unload(entry.entry_id)
    house.label(thermostat, False)
    await house.keeper.reconcile()
    # Without any that runs, it is the integration that is off, and that releases nothing.
    assert house.keeper.adopted == {thermostat: finished(releasing=another_runs)}
    assert len(house.sent("release_entry")) == another_runs
    assert house.keeper.problems == {thermostat: "This server is not connected to the accessory" if another_runs else KEPT_NOT_RUNNING}
    assert homekit.knows_standby(thermostat) == "regular"

    await let_changes_settle(house)
    assert await house.hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {})
    assert (homekit.knows_standby(thermostat), homekit.entries) == (None, {})


async def test_an_accessory_that_is_disabled_here_stays_shared(house: Household, homekit: HomeKit) -> None:
    thermostat = await homekit.add()
    await house.start()
    await house.hass.config_entries.async_set_disabled_by(homekit.entry(thermostat).entry_id, ConfigEntryDisabler.USER)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished()}
    assert (homekit.knows_standby(thermostat), house.sent("release_entry")) == ("regular", [])
    assert house.sent("describe")[-1] == {"devices": [], "held": [{"kind": "homekit_controller", "standby_ref": ["e-1"]}], "wanted": [homekit.unique_id(thermostat)]}


@pytest.mark.parametrize("is_finished", [True, False])
async def test_label_deleted_by_mistake(house: Household, homekit: HomeKit, is_finished: bool) -> None:
    released, kept = await homekit.add(), await homekit.add()
    if not is_finished:
        house.server.replies["lifeboat/adopt_homekit"] = "homekit_failed"
    await house.start()
    before = house.keeper.adopted[kept]
    assert before.is_unfinished != is_finished
    await homekit.turn_off(released)
    house.label(released, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted[released].releasing

    lr.async_get(house.hass).async_delete(house.home.label)
    await homekit.turn_on(released)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert house.keeper.adopted == {kept: before}
    assert (homekit.knows_standby(released), homekit.knows_standby(kept)) == (None, "regular")
    assert len(house.sent("release_entry")) == is_finished
    assert house.sent("adopt_homekit") == []
    assert [target.reason for target in house.keeper.targets] == [KEPT_NO_LABEL]


async def test_an_accessory_that_no_longer_lets_this_server_remove_a_key(house: Household, homekit: HomeKit) -> None:
    """The record is all that says that the key is there. Every run tries again."""
    thermostat = await homekit.add()
    await house.start()
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(HAPServerHandler, "_handle_list_pairings", lambda handler: handler._send_authentication_error_tlv_response(b"\x02"))
        house.label(thermostat, False)
        await house.keeper.reconcile()
    assert house.keeper.problems == {thermostat: REASON_NOT_ADMIN}
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}
    await house.keeper.reconcile()
    assert (house.keeper.adopted, homekit.knows_standby(thermostat)) == ({}, None)


# Another standby.


def asked_about(house: Household) -> tuple[str, str | None, str | None] | None:
    """What the question in Repairs names: the devices, and the new Matter fabric and controller ID."""
    if (issue := house.issue(REPLACED)) is None:
        return None
    assert issue.is_fixable
    return (issue.translation_placeholders["devices"], issue.data["fabric"], issue.data["controller"])


async def open_form(house: Household) -> str:
    return (await repairs_flow_manager(house.hass).async_init(DOMAIN, context={"issue_id": REPLACED}))["flow_id"]


async def submit(house: Household, flow_id: str) -> str | None:
    """Confirm. Returns why nothing came of it, if so."""
    result = await repairs_flow_manager(house.hass).async_configure(flow_id, {})
    assert (result["type"] is FlowResultType.ABORT) == ("reason" in result)
    return result.get("reason")


def hold_pairing(house: Household) -> Callable[[], None]:
    """Have the standby take its time with pairing a Matter device, which can be minutes. Returns how to let it finish."""
    pair, reply = house.server.replies["lifeboat/adopt_matter"], asyncio.get_running_loop().create_future()
    house.server.replies["lifeboat/adopt_matter"] = reply

    def finish() -> None:
        [message] = house.sent("adopt_matter")
        house.server.replies["lifeboat/adopt_matter"] = pair
        reply.set_result(pair(message))

    return finish


def note_controllers(homekit: HomeKit, monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """Whenever a key is added to an accessory, what standbys it knows until then."""
    add, noted = HAPServerHandler._handle_add_pairing, []

    def note(handler: HAPServerHandler, request: dict[bytes, Any]) -> None:
        [accessory] = [accessory for accessory in homekit.accessories.values() if accessory.driver.state is handler.state]
        noted.append(accessory.controllers().keys() & KEYS.keys())
        add(handler, request)

    monkeypatch.setattr(HAPServerHandler, "_handle_add_pairing", note)
    return noted


async def test_another_standby_gets_nothing(house: Household, homekit: HomeKit) -> None:
    shared, unlabeled, new = await homekit.add("The hall"), await homekit.add("The bedroom"), await homekit.add("The attic", labeled=False)
    lock = house.add()
    await house.start()
    records = dict(house.keeper.adopted)
    before = {device_id: accessory.controllers() for device_id, accessory in homekit.accessories.items()}
    house.label(unlabeled, False)
    house.label(new, True)
    await homekit.connect_as(OTHER)
    assert house.keeper.problems == dict.fromkeys((shared, unlabeled, new), REASON_REPLACED)
    assert {device_id: house.keeper.homekit_mismatch(device_id) for device_id in (shared, unlabeled, new, lock)} == {shared: REASON_REPLACED, unlabeled: REASON_REPLACED, new: None, lock: None}
    assert {device_id: accessory.controllers() for device_id, accessory in homekit.accessories.items()} == before
    assert house.sent("adopt_homekit") == house.sent("release_entry") == []
    assert house.keeper.adopted == records
    assert sorted(reasons(house)) == [(False, REASON_REPLACED), (False, REASON_REPLACED), (True, None)]
    described = house.sent("describe")[-1]
    assert ([item["kind"] for item in described["devices"]], described["held"]) == (["matter"], [])
    # Only these have a key of the previous one.
    assert asked_about(house) == ("The bedroom, The hall", None, OTHER)


async def test_confirming_moves_the_accessories(house: Household, homekit: HomeKit, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    thermostat, unlabeled = await homekit.add(), await homekit.add()
    before = {device_id: homekit.accessories[device_id].controllers() for device_id in (thermostat, unlabeled)}
    await house.start()
    await homekit.connect_as(OTHER)
    house.label(unlabeled, False)
    await house.keeper.reconcile()
    known, second_form = note_controllers(homekit, monkeypatch), await open_form(house)
    assert (await house.confirm(REPLACED))["type"] is FlowResultType.CREATE_ENTRY
    assert homekit.accessories[thermostat].controllers() == {**before[thermostat], OTHER: "regular"}
    assert homekit.accessories[thermostat].driver.state.paired_clients[UUID(OTHER)].hex() == OTHER_KEY
    # An accessory that is full has no room before.
    assert known == [set()]
    assert homekit.accessories[unlabeled].controllers() == before[unlabeled]
    assert house.keeper.adopted == {thermostat: finished("e-3", controller=OTHER)}
    assert stored(hass_storage) == {thermostat: (["e-3"], OTHER, False)}
    assert hass_storage[STORE]["data"]["replaced"] == {}
    # The new one has nothing to let go of.
    assert house.sent("release_entry") == []
    assert (house.issue(REPLACED), house.keeper.problems) == (None, {})
    await until(lambda: reasons(house) == [(True, None)])

    # Confirming the same in another window does nothing.
    records = dict(house.keeper.adopted)
    assert await submit(house, second_form) is None
    await house.keeper.reconcile()
    assert (house.keeper.adopted, house.keeper._replaced, len(known)) == (records, {}, 1)


async def test_the_previous_standby_comes_back(house: Household, homekit: HomeKit) -> None:
    shared, unlabeled, new = await homekit.add(), await homekit.add(), await homekit.add(labeled=False)
    await house.start()
    entries, before = dict(homekit.entries), {device_id: homekit.accessories[device_id].controllers() for device_id in (shared, unlabeled)}
    await homekit.connect_as(OTHER)
    form = await open_form(house)
    await homekit.connect_as(STANDBY)
    assert (house.issue(REPLACED), house.keeper.problems) == (None, {})
    assert (homekit.entries, house.sent("release_entry")) == (entries, [])
    assert {device_id: homekit.accessories[device_id].controllers() for device_id in before} == before
    # A form that is still open changes nothing either.
    assert await submit(house, form) == "not_replaced"
    house.label(unlabeled, False)
    house.label(new, True)
    await house.keeper.reconcile()
    assert {device_id: homekit.knows_standby(device_id) for device_id in (shared, unlabeled, new)} == {shared: "regular", unlabeled: None, new: "regular"}


async def test_only_homekit_changed(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    """As after Lifeboat was removed from the standby and added again: its Matter server is still the same."""
    thermostat, lock = await homekit.add("The hall"), house.add()
    await house.start()
    record = house.keeper.adopted[lock]
    await homekit.connect_as(OTHER)
    assert asked_about(house) == ("The hall", None, OTHER)
    await house.confirm(REPLACED)
    assert house.keeper.adopted == {thermostat: finished("e-2", controller=OTHER), lock: record}
    assert hass_storage[STORE]["data"]["matter_fabric"] == FABRIC
    assert (house.sent("adopt_matter"), house.sent("release_matter"), house.client.made("remove_matter_fabric")) == ([], [], [])


async def test_only_matter_changed(house: Household, homekit: HomeKit) -> None:
    thermostat, new, lock = await homekit.add(), await homekit.add(labeled=False), house.add()
    await house.start()
    record = house.keeper.adopted[thermostat]
    await homekit.connect_as(STANDBY, OTHER_FABRIC)
    assert asked_about(house) == ("The lock", OTHER_FABRIC, None)
    # Accessories do not have to wait for the answer.
    house.label(new, True)
    await house.keeper.reconcile()
    assert homekit.knows_standby(new) == "regular"
    await house.confirm(REPLACED)
    assert house.keeper.adopted == {thermostat: record, new: finished("e-2"), lock: house.record(lock, "7", 2)}
    assert (homekit.knows_standby(thermostat), house.sent("release_entry")) == ("regular", [])
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert house.issue(REPLACED) is None


async def test_both_changed_is_one_issue(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    thermostat, lock = await homekit.add("The hall"), house.add()
    await house.start()
    await homekit.connect_as(OTHER, OTHER_FABRIC)
    assert asked_about(house) == ("The hall, The lock", OTHER_FABRIC, OTHER)
    await house.confirm(REPLACED)
    assert house.issue(REPLACED) is None
    assert house.keeper.adopted == {thermostat: finished("e-2", controller=OTHER), lock: house.record(lock, "7", 2)}
    assert (homekit.knows_standby(thermostat), homekit.knows_standby(thermostat, OTHER)) == (None, "regular")
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    data = hass_storage[STORE]["data"]
    assert (data["matter_fabric"], data["replaced"]) == (OTHER_FABRIC, {})


@pytest.mark.parametrize(
    ("controller", "fabric", "moved", "still_asked"),
    [(STANDBY, OTHER_FABRIC, "lock", None), (OTHER, FABRIC, "thermostat", None), (OTHER, None, "thermostat", "The lock"), (None, OTHER_FABRIC, "lock", None)],
    ids=["HomeKit is back", "Matter is back", "Matter is starting", "no HomeKit identity"],
)
async def test_an_open_form_moves_only_what_still_holds(house: Household, homekit: HomeKit, controller: str | None, fabric: str | None, moved: str, still_asked: str | None) -> None:
    """The form is about both, and one of them has changed since."""
    devices = {"thermostat": await homekit.add("The hall"), "lock": house.add()}
    await house.start()
    records = dict(house.keeper.adopted)
    await homekit.connect_as(OTHER, OTHER_FABRIC)
    form = await open_form(house)
    await homekit.connect_as(controller, fabric)
    # A standby whose Matter server is starting may still be the new one.
    assert asked_about(house) == {
        (STANDBY, OTHER_FABRIC): ("The lock", OTHER_FABRIC, None),
        (OTHER, FABRIC): ("The hall", None, OTHER),
        (OTHER, None): ("The hall, The lock", OTHER_FABRIC, OTHER),
        (None, OTHER_FABRIC): ("The lock", OTHER_FABRIC, None),
    }[controller, fabric]
    assert await submit(house, form) is None
    await house.keeper.reconcile()
    [stays] = devices.keys() - {moved}
    assert house.keeper.adopted[devices[stays]] == records[devices[stays]]
    assert (homekit.knows_standby(devices["thermostat"]) is None) == (moved == "thermostat")
    assert (house.client.made("remove_matter_fabric") == [(15, 2)]) == (moved == "lock")
    assert (still_asked and (still_asked, OTHER_FABRIC, None)) == asked_about(house)


@pytest.mark.parametrize("noticed", [True, False])
@pytest.mark.parametrize("now", [THIRD, STANDBY, None], ids=["yet another one", "the previous one", "it does not say"])
async def test_a_change_after_the_question(house: Household, homekit: HomeKit, now: str | None, noticed: bool) -> None:
    thermostat = await homekit.add("The hall")
    await house.start()
    records, before = dict(house.keeper.adopted), homekit.accessories[thermostat].controllers()
    await homekit.connect_as(OTHER)
    form = await open_form(house)
    if noticed:
        await homekit.connect_as(now)
    else:
        link = house.entry.runtime_data.link
        link.info = dataclasses.replace(link.info, homekit_controller=now)
    assert await submit(house, form) == "not_replaced"
    assert house.keeper._replaced == {}
    await house.keeper.reconcile()
    assert (house.keeper.adopted, homekit.accessories[thermostat].controllers()) == (records, before)
    # Asked again about the one that there is now.
    assert asked_about(house) == (("The hall", None, THIRD) if now == THIRD else None)


async def test_matter_appears_after_confirming_homekit(house: Household, homekit: HomeKit) -> None:
    """The Matter server of the new standby starts later than Home Assistant there. To confirm one is not to confirm the other."""
    thermostat, lock = await homekit.add("The hall"), house.add()
    await house.start()
    record = house.keeper.adopted[lock]
    await homekit.connect_as(OTHER, None)
    assert asked_about(house) == ("The hall", None, OTHER)
    assert await submit(house, await open_form(house)) is None
    # Nobody has to wait for the next change or day.
    await until(lambda: house.keeper.adopted == {thermostat: finished("e-2", controller=OTHER), lock: record})
    await house.keeper.reconcile()
    assert house.issue(REPLACED) is None

    await homekit.connect_as(OTHER, OTHER_FABRIC)
    assert asked_about(house) == ("The lock", OTHER_FABRIC, None)
    assert house.keeper.adopted[lock] == record
    assert (house.sent("adopt_matter"), house.client.made("remove_matter_fabric")) == ([], [])
    await house.confirm(REPLACED)
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert homekit.knows_standby(thermostat, OTHER) == "regular"


async def test_a_form_does_not_confirm_what_came_after_it(house: Household, homekit: HomeKit) -> None:
    """It names the accessory only. The other question stays, although Home Assistant deletes the issue when a form is done."""
    thermostat, lock = await homekit.add("The hall"), house.add()
    await house.start()
    record = house.keeper.adopted[lock]
    await homekit.connect_as(OTHER)
    form = await open_form(house)
    await homekit.connect_as(OTHER, OTHER_FABRIC)
    assert asked_about(house) == ("The hall, The lock", OTHER_FABRIC, OTHER)
    assert await submit(house, form) is None
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished("e-2", controller=OTHER), lock: record}
    assert asked_about(house) == ("The lock", OTHER_FABRIC, None)


async def test_a_confirmation_that_names_no_standby(house: Household, homekit: HomeKit) -> None:
    """As with an issue that an earlier version has raised: it did not say what it was about."""
    await homekit.add(), house.add()
    await house.start()
    records = dict(house.keeper.adopted)
    await homekit.connect_as(OTHER, OTHER_FABRIC)
    ir.async_create_issue(house.hass, DOMAIN, REPLACED, data={"device_id": None}, is_fixable=True, severity=ir.IssueSeverity.WARNING, translation_key=REPLACED, translation_placeholders={"devices": "The lock"})
    assert await submit(house, await open_form(house)) == "not_replaced"
    await house.keeper.reconcile()
    assert (house.keeper.adopted, house.keeper._replaced) == (records, {})

    # Matter is unknown now, which is no answer to a question that does not name it.
    await homekit.connect_as(None, None)
    assert not await house.keeper.async_confirm_replaced(None, None)
    assert (house.keeper.adopted, house.keeper._replaced) == (records, {})


@pytest.mark.parametrize("then", [OTHER, THIRD], ids=["still the same", "yet another one"])
async def test_a_confirmation_during_a_run(house: Household, homekit: HomeKit, then: str) -> None:
    """It waits for the run, and what counts is what the standby says after it."""
    thermostat = await homekit.add("The hall")
    await house.start()
    records = dict(house.keeper.adopted)
    await homekit.connect_as(OTHER)
    form = await open_form(house)
    house.add()
    answer = asyncio.get_running_loop().create_future()
    house.server.replies["lifeboat/find_matter"] = answer
    run = asyncio.create_task(house.keeper.reconcile())
    await until(lambda: house.sent("find_matter"))
    confirmation = asyncio.create_task(submit(house, form))
    await asyncio.sleep(0.05)
    assert not confirmation.done()
    assert house.keeper.adopted == records

    link = house.entry.runtime_data.link
    house.hello(homekit_controller=then, homekit_key=KEYS[then])
    link.info = dataclasses.replace(link.info, homekit_controller=then, homekit_key=KEYS[then])
    answer.set_result({"node_id": None, "fabric_index": None})
    await run
    assert await confirmation == (None if then == OTHER else "not_replaced")
    await house.keeper.reconcile()
    known = {controller for controller in KEYS if controller and homekit.knows_standby(thermostat, controller)}
    assert known == ({OTHER} if then == OTHER else {STANDBY})
    assert asked_about(house) == (None if then == OTHER else ("The hall", None, THIRD))


@pytest.mark.parametrize("fabric", [OTHER_FABRIC, FABRIC], ids=["both changed", "only HomeKit changed"])
async def test_an_answered_question_stays_answered_while_a_device_is_paired(house: Household, homekit: HomeKit, fabric: str) -> None:
    """Matter comes before the accessories. The user would take a question that is back for a confirmation that has failed."""
    thermostat, _ = await homekit.add("The hall"), house.add()
    await house.start()
    await homekit.connect_as(OTHER, fabric)
    if fabric == FABRIC:
        house.add("door")
    form, finish = await open_form(house), hold_pairing(house)
    assert await submit(house, form) is None
    await until(lambda: house.sent("adopt_matter"))
    assert homekit.knows_standby(thermostat, OTHER) is None
    assert asked_about(house) is None
    finish()
    await until(lambda: homekit.knows_standby(thermostat, OTHER))
    await house.keeper.reconcile()
    assert (asked_about(house), house.keeper.problems) == (None, {})


@pytest.mark.parametrize("now", [OTHER, THIRD], ids=["the form did not name it", "it has changed again"])
async def test_what_was_not_confirmed_is_asked_while_a_device_is_paired(house: Household, homekit: HomeKit, now: str) -> None:
    """The answer about Matter does not make anybody wait for the question about the accessories, and that is about the standby that there is now."""
    thermostat, lock = await homekit.add("The hall"), house.add()
    await house.start()
    await homekit.connect_as(STANDBY if now == OTHER else OTHER, OTHER_FABRIC)
    form = await open_form(house)
    if now == OTHER:
        await homekit.connect_as(OTHER, OTHER_FABRIC)
        assert asked_about(house) == ("The hall, The lock", OTHER_FABRIC, OTHER)
    else:
        # No run has noticed yet.
        link = house.entry.runtime_data.link
        house.hello(homekit_controller=THIRD, homekit_key=KEYS[THIRD])
        link.info = dataclasses.replace(link.info, homekit_controller=THIRD, homekit_key=KEYS[THIRD])
    finish = hold_pairing(house)
    assert await submit(house, form) is None
    await until(lambda: house.sent("adopt_matter"))
    assert asked_about(house) == ("The hall", None, now)
    finish()
    await until(lambda: lock in house.keeper.adopted)
    await house.keeper.reconcile()
    assert asked_about(house) == ("The hall", None, now)
    assert {controller for controller in KEYS if controller and homekit.knows_standby(thermostat, controller)} == {STANDBY}


@pytest.mark.parametrize("confirmed", ["HomeKit", "Matter"])
async def test_what_was_not_confirmed_is_asked_while_the_standby_is_away(house: Household, homekit: HomeKit, confirmed: str) -> None:
    """Without the standby, the run after the confirmation hardly waits for anything. Home Assistant deletes the issue when the form is done, which must not take the other question with it."""
    await homekit.add("The hall"), house.add()
    await house.start()
    await homekit.connect_as(*((OTHER, FABRIC) if confirmed == "HomeKit" else (STANDBY, OTHER_FABRIC)))
    form = await open_form(house)
    await homekit.connect_as(OTHER, OTHER_FABRIC)
    await go_offline(house)
    assert await submit(house, form) is None
    await until(lambda: asked_about(house) == (("The lock", OTHER_FABRIC, None) if confirmed == "HomeKit" else ("The hall", None, OTHER)))


@pytest.mark.parametrize(
    ("fabric", "controller", "still_asked"),
    [(OTHER_FABRIC, OTHER, None), (OTHER_FABRIC, None, ("The hall", None, OTHER)), (None, OTHER, ("The lock", OTHER_FABRIC, None))],
    ids=["both", "Matter", "HomeKit"],
)
async def test_a_confirmation_leaves_only_what_it_does_not_name(house: Household, homekit: HomeKit, fabric: str | None, controller: str | None, still_asked: tuple[str, str | None, str | None] | None) -> None:
    """At once, not only after the run that follows."""
    await homekit.add("The hall"), house.add()
    await house.start()
    await homekit.connect_as(OTHER, OTHER_FABRIC)
    assert await house.keeper.async_confirm_replaced(fabric, controller)
    assert asked_about(house) == still_asked


@pytest.mark.parametrize("now", [THIRD, STANDBY], ids=["yet another one", "the previous one"])
async def test_the_question_is_up_to_date_while_a_device_is_paired(house: Household, homekit: HomeKit, now: str) -> None:
    """Whoever confirmed the old one would wait for the pairing, only to hear that it does not hold any more."""
    await homekit.add("The hall")
    await house.start()
    await homekit.connect_as(OTHER)
    house.add()
    finish = hold_pairing(house)
    connecting = asyncio.create_task(homekit.connect_as(now))
    await until(lambda: house.sent("adopt_matter"))
    assert asked_about(house) == (("The hall", None, THIRD) if now == THIRD else None)
    finish()
    await connecting


async def test_confirming_while_the_standby_is_away(house: Household, homekit: HomeKit) -> None:
    """The old key can go at once. Whatever takes the new standby waits, and nobody is asked twice."""
    thermostat, lock = await homekit.add("The hall"), house.add()
    await house.start()
    await homekit.connect_as(OTHER, OTHER_FABRIC)
    await go_offline(house)
    await house.confirm(REPLACED)
    assert (homekit.knows_standby(thermostat), homekit.knows_standby(thermostat, OTHER)) == (None, None)
    assert (house.keeper.adopted, list(house.keeper._replaced)) == ({}, [lock])
    assert house.keeper.problems[thermostat] == REASON_NOT_CONNECTED
    assert house.issue(REPLACED) is None
    await house.reconnect()
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished("e-2", controller=OTHER), lock: house.record(lock, "7", 2)}
    assert house.issue(REPLACED) is None


# The keys of the previous standby.


async def test_the_accessory_is_off_while_confirming(house: Household, homekit: HomeKit, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    off, on = await homekit.add(), await homekit.add()
    await house.start()
    await homekit.connect_as(OTHER)
    await homekit.turn_off(off)
    known = note_controllers(homekit, monkeypatch)
    await house.confirm(REPLACED)
    # Only the one waits.
    assert (homekit.knows_standby(on), homekit.knows_standby(on, OTHER)) == (None, "regular")
    assert list(house.keeper.adopted) == [on]
    assert homekit.knows_standby(off) == "regular"
    assert {device_id: record["controller"] for device_id, record in hass_storage[STORE]["data"]["replaced"].items()} == {off: STANDBY}
    assert house.keeper.problems == {off: NOT_CONNECTED}
    assert (False, NOT_CONNECTED) in reasons(house)
    # The question is settled all the same.
    assert house.issue(REPLACED) is None

    await let_changes_settle(house)
    await homekit.turn_on(off)
    await house.later(11 * MINUTES)
    await until(lambda: set(house.keeper.adopted) == {off, on})
    assert (homekit.knows_standby(off), homekit.knows_standby(off, OTHER)) == (None, "regular")
    assert known == [set(), set()]
    assert (hass_storage[STORE]["data"]["replaced"], house.keeper.problems) == ({}, {})


@pytest.mark.parametrize("then", ["unlabeled", "deleted", "labeled again"])
async def test_the_old_key_goes_whatever_the_label_says(house: Household, homekit: HomeKit, hass_storage: dict[str, Any], then: str) -> None:
    thermostat = await homekit.add()
    await house.start()
    await homekit.connect_as(OTHER)
    await homekit.turn_off(thermostat)
    await house.confirm(REPLACED)
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert (list(house.keeper._replaced), house.keeper.problems) == ([thermostat], {thermostat: NOT_CONNECTED})
    if then == "deleted":
        # This server cannot reach it any more, so there is nothing to wait for.
        await house.hass.config_entries.async_remove(homekit.entry(thermostat).entry_id)
    else:
        house.label(thermostat, then == "labeled again")
        await house.keeper.reconcile()
        assert list(house.keeper._replaced) == [thermostat]
        await homekit.turn_on(thermostat)
        assert homekit.knows_standby(thermostat) == "regular"
    await house.keeper.reconcile()
    assert (house.keeper._replaced, hass_storage[STORE]["data"]["replaced"], house.keeper.problems) == ({}, {}, {})
    if then != "deleted":
        assert homekit.knows_standby(thermostat) is None
    assert homekit.knows_standby(thermostat, OTHER) == ("regular" if then == "labeled again" else None)
    assert list(house.keeper.adopted) == ([thermostat] if then == "labeled again" else [])


async def test_an_old_key_that_is_already_gone(house: Household, homekit: HomeKit) -> None:
    """Somebody else has removed it, or the accessory was reset."""
    thermostat = await homekit.add()
    await house.start()
    await homekit.connect_as(OTHER)
    homekit.accessories[thermostat].drop(STANDBY)
    before = homekit.accessories[thermostat].controllers()
    await house.confirm(REPLACED)
    assert homekit.accessories[thermostat].controllers() == {**before, OTHER: "regular"}
    assert (house.keeper.adopted, house.keeper._replaced, house.keeper.problems) == ({thermostat: finished("e-2", controller=OTHER)}, {}, {})


async def test_an_accessory_that_the_previous_standby_never_got_to_know(house: Household, homekit: HomeKit) -> None:
    """The key can be there without an entry on record."""
    thermostat = await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = "homekit_failed"
    await house.start()
    assert house.keeper.adopted == {thermostat: UNFINISHED}
    house.server.replies["lifeboat/adopt_homekit"] = homekit.adopt
    await homekit.connect_as(OTHER)
    assert asked_about(house) is not None
    await house.confirm(REPLACED)
    assert (homekit.knows_standby(thermostat), homekit.knows_standby(thermostat, OTHER)) == (None, "regular")
    assert house.keeper.adopted == {thermostat: finished("e-1", controller=OTHER)}


async def test_each_key_is_replaced_right_before_the_standby_hears_of_it(house: Household, homekit: HomeKit) -> None:
    """If the standby has only lost its identity, it still has entries with the old key. Rejected by an accessory, it would connect again and again until it gets the new one, and sharing the others can take minutes."""
    accessories = [await homekit.add() for _ in range(3)]
    await house.start()
    entries = dict(homekit.entries)
    await homekit.connect_as(OTHER)
    homekit.entries.update(entries)
    house.label(accessories[1], False)
    seen = []

    def adopt(message: dict[str, Any]) -> dict[str, Any] | str:
        seen.append([device_id for device_id in accessories if homekit.knows_standby(device_id)])
        return homekit.adopt(message)

    house.server.replies["lifeboat/adopt_homekit"] = adopt
    await house.confirm(REPLACED)
    # The one without the label is last, because only the description says that nobody wants it.
    assert [len(left) for left in seen[:2]] == [2, 1]
    assert seen[1] == [accessories[1]]
    assert homekit.knows_standby(accessories[1]) is None
    assert accessories[1] not in house.keeper.adopted
    assert homekit.unique_id(accessories[1]) not in house.sent("describe")[-1]["wanted"]


async def test_a_restart_before_the_old_keys_are_gone(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    thermostat, lock = await homekit.add(), house.add()
    await house.start()
    records = dict(hass_storage[STORE]["data"]["adopted"])
    await homekit.connect_as(OTHER, OTHER_FABRIC)
    await homekit.turn_off(thermostat)
    house.node(lock).available = False
    await house.confirm(REPLACED)
    data = hass_storage[STORE]["data"]
    assert (data["adopted"], data["replaced"]) == ({}, records)
    # What is said about Matter pairings is not said about keys, and the other way around.
    assert house.issue(f"pairing_may_remain_{thermostat}") is None
    assert (house.keeper.problems[thermostat], house.keeper.problems[lock]) == (NOT_CONNECTED, "The device cannot be reached")

    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    await homekit.turn_on(thermostat)
    house.node(lock).available = True
    await house.start()
    assert (homekit.knows_standby(thermostat), homekit.knows_standby(thermostat, OTHER)) == (None, "regular")
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert house.keeper.adopted == {thermostat: finished("e-2", controller=OTHER), lock: house.record(lock, "7", 2)}
    assert (hass_storage[STORE]["data"]["replaced"], house.issue(REPLACED)) == ({}, None)


async def test_what_the_version_before_has_left_to_remove(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    """It only knew of Matter there, and its records do not have the field for the controller ID."""
    thermostat, lock = await homekit.add(), house.add()
    house.labels(lock)[2] = "Lifeboat"
    store(hass_storage, {}, replaced={lock: {"kind": "matter", "standby_ref": ["7"], "fabric_index": 2, "fabric_label": "Lifeboat", "identity": house.identity(lock), "releasing": False}})
    await house.start()
    assert house.client.made("remove_matter_fabric") == [(15, 2)]
    assert house.keeper.adopted == {thermostat: finished(), lock: house.record(lock, "7", 2)}
    assert (house.keeper._replaced, house.issue(REPLACED)) == ({}, None)


async def test_old_keys_are_no_reason_to_ask_about_matter(house: Household, homekit: HomeKit) -> None:
    thermostat = await homekit.add()
    await house.start()
    await homekit.connect_as(OTHER)
    await homekit.turn_off(thermostat)
    await house.confirm(REPLACED)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert list(house.keeper._replaced) == [thermostat]
    assert house.sent("hello") == []


@pytest.mark.parametrize(("controller", "holds_back"), [(OTHER, True), (STANDBY, False), ({"added_later": 1}, False)], ids=["of another standby", "of this one", "of nobody knows whom"])
async def test_a_record_that_cannot_be_read(house: Household, homekit: HomeKit, hass_storage: dict[str, Any], controller: Any, holds_back: bool) -> None:
    """A later version has written it. It still says that another standby had this accessory, so a new one is not to get any key without a confirmation."""
    old, new = await homekit.add("The hall"), await homekit.add()
    before = homekit.accessories[old].controllers()
    record = {"kind": "homekit_controller", "standby_ref": {"added_later": "e-1"}, "controller": controller}
    store(hass_storage, {old: record})
    await house.start()
    assert (homekit.knows_standby(new) is None) == holds_back
    assert asked_about(house) == (("The hall", None, STANDBY) if holds_back else None)
    if holds_back:
        assert house.keeper.problems == {new: REASON_REPLACED}
        await house.confirm(REPLACED)
        assert house.issue(REPLACED) is None
        assert homekit.knows_standby(new) == "regular"
    data = hass_storage[STORE]["data"]
    # Whichever version can read it finds it where it belongs, and nobody touches the accessory until then.
    assert data["replaced" if holds_back else "adopted"][old] == record
    assert (list(house.keeper.adopted), homekit.accessories[old].controllers()) == ([new], before)


async def test_a_disabled_accessory_is_still_wanted_from_a_replaced_standby(house: Household, homekit: HomeKit) -> None:
    """Its entry can still be there if the standby has only lost its identity, and nobody wants that to be taken back."""
    thermostat = await homekit.add()
    entry = homekit.entry(thermostat)
    await house.start()
    await house.hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    house.hello(homekit_controller=OTHER, homekit_key=OTHER_KEY)
    await house.reconnect()
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished()}
    assert house.sent("describe")[-1] == {"devices": [], "held": [], "wanted": [entry.data["AccessoryPairingID"].lower()]}


@pytest.mark.parametrize("error", [None, "The disk is full"], ids=["an older version", "it says why"])
async def test_a_standby_that_reports_no_identity_is_not_another_one(house: Household, homekit: HomeKit, error: str | None) -> None:
    """The key can be removed without the standby saying who it is. But an older version does not let go of the accessory, so that waits for the update."""
    first, second = await homekit.add(), await homekit.add()
    await house.start()
    records = dict(house.keeper.adopted)
    house.hello(homekit_controller=None, homekit_key=None, homekit_error=error)
    await house.reconnect()
    await house.keeper.reconcile()
    assert [house.keeper.homekit_mismatch(device_id) for device_id in (first, second)] == [None, None]
    assert house.keeper.adopted == records
    assert len(house.sent("describe")[-1]["devices"]) == 2
    house.label(first, False)
    await house.keeper.reconcile()
    assert (homekit.knows_standby(first), homekit.knows_standby(second)) == (None, "regular")
    left = {} if error else {first: dataclasses.replace(records[first], releasing=True)}
    assert house.keeper.adopted == {second: records[second], **left}


async def test_an_identity_that_turns_out_to_be_another_one(house: Household, homekit: HomeKit) -> None:
    """The standby could not read its identity at first, and has got a new one since."""
    thermostat, new = await homekit.add("The hall"), await homekit.add(labeled=False)
    await house.start()
    house.hello(homekit_controller=None, homekit_key=None, homekit_error="The standby has no key for HomeKit accessories: see the log there")
    await house.reconnect()
    await house.keeper.reconcile()
    house.hello(homekit_controller=OTHER, homekit_key=OTHER_KEY, homekit_error=None)
    house.label(new, True)
    await house.keeper.reconcile()
    assert house.keeper.problems == dict.fromkeys((thermostat, new), REASON_REPLACED)
    assert (homekit.knows_standby(thermostat, OTHER), homekit.knows_standby(new, OTHER)) == (None, None)
    assert set(house.keeper.adopted) == {thermostat}
    # This run has learned it, so nobody has to wait for the next one.
    assert asked_about(house) == ("The hall", None, OTHER)


# Removing a key without the standby.


async def refused(house: Household, device_id: str) -> tuple[str, str | None]:
    """Run the action, which is to fail, and return why it did."""
    with pytest.raises(HomeAssistantError) as error:
        await house.remove_orphaned(device_id)
    return error.value.translation_key, error.value.translation_placeholders.get("reason")


async def test_the_orphan_action(house: Household, homekit: HomeKit, hass_storage: dict[str, Any]) -> None:
    thermostat, other = await homekit.add(), await homekit.add(labeled=False)
    before = homekit.accessories[thermostat].controllers()
    await house.start()
    await go_offline(house)
    assert await refused(house, other) == ("no_pairing", None)

    await homekit.turn_off(thermostat)
    assert await refused(house, thermostat) == ("pairing_not_removed", NOT_CONNECTED)
    assert house.keeper.adopted == {thermostat: finished()}
    assert stored(hass_storage) == {thermostat: (["e-1"], STANDBY, False)}

    await homekit.turn_on(thermostat)
    await house.remove_orphaned(thermostat)
    assert homekit.accessories[thermostat].controllers() == before
    assert (house.keeper.adopted, stored(hass_storage)) == ({}, {})
    assert await refused(house, thermostat) == ("no_pairing", None)


async def test_the_orphan_action_after_the_key_is_gone(house: Household, homekit: HomeKit) -> None:
    """Taking the label off has removed the key. The record waits for the standby, which will never be back."""
    thermostat = await homekit.add()
    await house.start()
    await go_offline(house)
    house.label(thermostat, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {thermostat: finished(releasing=True)}
    await house.remove_orphaned(thermostat)
    assert house.keeper.adopted == {}


@pytest.mark.parametrize("lets_go", [True, False])
async def test_the_orphan_action_while_the_standby_is_there(house: Household, homekit: HomeKit, lets_go: bool) -> None:
    """It lets go first, as in any release. If it does not, that changes nothing about the rest."""
    thermostat = await homekit.add()
    await house.start()
    seen = []

    def release(message: dict[str, Any]) -> dict[str, Any] | str:
        seen.append((message["entry_id"], homekit.knows_standby(thermostat)))
        return homekit.release(message) if lets_go else "homekit_failed"

    house.server.replies["lifeboat/release_entry"] = release
    await house.remove_orphaned(thermostat)
    assert seen == [("e-1", "regular")]
    assert (homekit.knows_standby(thermostat), house.keeper.adopted) == (None, {})


async def test_an_orphan_action_that_fails_changes_nothing(house: Household, homekit: HomeKit) -> None:
    """The standby has not heard of it either, so it can still control the accessory once that is on again."""
    thermostat = await homekit.add()
    await house.start()
    await homekit.turn_off(thermostat)
    assert await refused(house, thermostat) == ("pairing_not_removed", NOT_CONNECTED)
    assert (house.sent("release_entry"), house.keeper.adopted) == ([], {thermostat: finished()})


async def test_an_orphan_action_that_fails_halfway_is_followed_up(house: Household, homekit: HomeKit, monkeypatch: pytest.MonkeyPatch) -> None:
    """The standby has let go, and then the accessory keeps the key. As long as it has the label, it is to be shared, and nobody else would see to that before the next change or day."""
    thermostat = await homekit.add()
    await house.start()
    await let_changes_settle(house)
    house.server.received.clear()
    with monkeypatch.context() as patched:
        patched.setattr(HAPServerHandler, "_handle_remove_pairing", lambda handler, _: handler._send_authentication_error_tlv_response(b"\x02"))
        assert (await refused(house, thermostat))[0] == "pairing_not_removed"
    assert (homekit.knows_standby(thermostat), homekit.entries, len(house.sent("release_entry"))) == ("regular", {}, 1)
    assert house.keeper.adopted == {thermostat: finished()}
    await house.later(RETRY_AFTER + 1)
    await until(lambda: house.keeper.adopted == {thermostat: finished("e-2")})
    assert homekit.entries == {"e-2": homekit.accessories[thermostat].driver.state.mac}


@pytest.mark.parametrize("since", ["not confirmed", "confirmed", "the previous one is back"])
async def test_the_orphan_action_with_another_standby(house: Household, homekit: HomeKit, since: str) -> None:
    thermostat = await homekit.add()
    await house.start()
    await homekit.connect_as(OTHER)
    if since != "not confirmed":
        await homekit.turn_off(thermostat)
        await house.confirm(REPLACED)
        if since == "the previous one is back":
            await homekit.connect_as(STANDBY)
        await homekit.turn_on(thermostat)
        assert list(house.keeper._replaced) == [thermostat]
    await house.remove_orphaned(thermostat)
    assert (homekit.knows_standby(thermostat), homekit.knows_standby(thermostat, OTHER)) == (None, None)
    assert (house.keeper.adopted, house.keeper._replaced) == ({}, {})
    # Only the previous one has the entry on record.
    assert house.sent("release_entry") == ([{"entry_id": "e-1"}] if since == "the previous one is back" else [])
    await house.keeper.reconcile()
    assert house.issue(REPLACED) is None
