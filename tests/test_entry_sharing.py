"""Tests for sharing the primary's WLED and ESPHome devices with the standby. The primary has them through Home Assistant's own integrations; the devices and the standby are fake."""

import asyncio
import logging
from typing import Any

import pytest
from aioesphomeapi import SerialProxyInfo, SerialProxyPortType
from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import label_registry as lr

from custom_components.lifeboat.const import REASON_UPDATE
from custom_components.lifeboat.plan import Adopted, Kind, Target

from .fake_devices import NEW_PSK, NOISE_PSK, ESPHomeNetwork, WLEDNetwork, set_up_by_user
from .fake_standby import until
from .home import Home
from .household import Household

MINUTES = 60
SHELF = {"kind": "wled", "host": "shelf.test", "unique_id": "aabbccddeeff", "options": {"keep_main_light": False}}
DESK = {"kind": "esphome", "host": "desk.test", "port": 6053, "unique_id": "11:22:33:44:55:aa", "token": NOISE_PSK, "options": {}}


class Shared:
    """The WLED and ESPHome devices of the household, and what the standby has set up."""

    def __init__(self, house: Household, wled: WLEDNetwork, esphome: ESPHomeNetwork) -> None:
        self.house = house
        self.wled = wled
        self.esphome = esphome
        # The standby's entries: their unique IDs by entry ID.
        self.entries: dict[str, str] = {}
        self.count = 0
        self.matter_test = house.server.replies["lifeboat/test"]
        house.server.replies |= {"lifeboat/adopt_entry": self._adopt, "lifeboat/release_entry": self._release, "lifeboat/test": self._test}

    async def add_shelf(self, *, labeled: bool = True) -> str:
        self.wled.devices["shelf.test"] = "aabbccddeeff"
        return self._label(await set_up_by_user(self.house.hass, "wled", host="shelf.test"), labeled)

    async def add_desk(self, *, labeled: bool = True, **device: Any) -> str:
        self.esphome.add(**device)
        return self._label(await set_up_by_user(self.house.hass, "esphome", host="desk.test", port=6053), labeled)

    def _label(self, entry: ConfigEntry, labeled: bool) -> str:
        [device] = dr.async_entries_for_config_entry(self.house.home.devices, entry.entry_id)
        self.house.label(device.id, labeled)
        return device.id

    def entry(self, domain: str) -> ConfigEntry:
        [entry] = self.house.hass.config_entries.async_entries(domain)
        return entry

    def change(self, domain: str, **data: Any) -> None:
        """What discovery or the user changes about a device on the primary."""
        entry = self.entry(domain)
        self.house.hass.config_entries.async_update_entry(entry, data={**entry.data, **data})

    def _adopt(self, message: dict[str, Any]) -> dict[str, Any]:
        entry_id = next((known for known, unique_id in self.entries.items() if unique_id == message["unique_id"]), None)
        if entry_id is None:
            self.count += 1
            entry_id = f"entry-{self.count}"
            self.entries[entry_id] = message["unique_id"]
        return {"entry_id": entry_id, "unique_id": message["unique_id"]}

    def _release(self, message: dict[str, Any]) -> dict[str, Any]:
        self.entries.pop(message["entry_id"], None)
        return {}

    def _test(self, message: dict[str, Any]) -> dict[str, Any]:
        if message["kind"] == "matter":
            return self.matter_test(message)
        ok = message["standby_ref"][0] in self.entries
        confirmed = {"confirmed": [entity["entity_id"] for entity in message["entities"]]}
        return {"ok": ok, "evidence": "live", **(confirmed if ok else {"reason": "The standby no longer has this device"})}


@pytest.fixture
def shared(house: Household, wled: WLEDNetwork, esphome: ESPHomeNetwork) -> Shared:
    return Shared(house, wled, esphome)


def told(house: Household) -> dict[str, dict[str, Any]]:
    """What the standby was last told about each device, by kind. It is told again in every run, then with the entry it has."""
    return {message["kind"]: {name: value for name, value in message.items() if name != "entry_id"} for message in house.sent("adopt_entry")}


def turn_into(shared: Shared, **info: Any) -> None:
    """Have the ESPHome device say something new about itself, as after a firmware update."""
    runtime = shared.entry("esphome").runtime_data
    runtime.device_info = type(runtime.device_info)(name=runtime.device_info.name, mac_address=runtime.device_info.mac_address, **info)


VOICE = {"voice_assistant_feature_flags": 1}
REASON_VOICE = "Voice assistant: a second connection could take it away from this server"
REASON_NO_KEY = "Give the device an encryption key in ESPHome: without one, the standby could set its own and lock this server out"


async def test_devices_are_shared_and_recorded(house: Household, shared: Shared, hass_storage: dict[str, Any]) -> None:
    shelf, desk = await shared.add_shelf(), await shared.add_desk()
    await house.start()
    assert told(house) == {"wled": SHELF, "esphome": DESK}
    assert {device_id: held.kind for device_id, held in house.keeper.adopted.items()} == {shelf: Kind.WLED, desk: Kind.ESPHOME}
    assert {tuple(held.standby_ref) for held in house.keeper.adopted.values()} == {("entry-1",), ("entry-2",)}
    assert house.keeper.problems == {}
    assert set(hass_storage["lifeboat.primary"]["data"]["adopted"]) == {shelf, desk}

    [group] = [item for item in house.sent("describe")[-1]["devices"] if item["kind"] == "wled"]
    assert group["standby_ref"] == house.keeper.adopted[shelf].standby_ref
    assert [entity["entity_id"] for entity in group["entities"] if entity["show"]] == ["button.shelf_next_playlist_entry", "light.shelf"]


async def test_what_a_later_version_has_stored_in_a_record_is_kept(house: Household, shared: Shared, hass_storage: dict[str, Any]) -> None:
    shelf = await shared.add_shelf()
    record = {"kind": "wled", "standby_ref": ["entry-0"], "added_later": [1]}
    hass_storage["lifeboat.primary"] = {"version": 1, "minor_version": 1, "key": "lifeboat.primary", "data": {"matter_fabric": None, "adopted": {shelf: record}, "replaced": {}, "last_slot": []}}
    await house.start()
    stored = hass_storage["lifeboat.primary"]["data"]["adopted"][shelf]
    assert (stored["standby_ref"], stored["added_later"]) == (["entry-1"], [1])


async def test_a_shared_device_is_covered(house: Household, shared: Shared) -> None:
    await shared.add_shelf()
    await house.start()
    await until(lambda: house.sent("test"))
    await house.hass.async_block_till_done()
    [test] = house.sent("test")
    assert (test["kind"], test["standby_ref"]) == ("wled", ["entry-1"])
    assert [entity["entity_id"] for entity in test["entities"]] == ["button.shelf_next_playlist_entry", "light.shelf"]
    [device] = house.entry.runtime_data.coverage.devices
    assert (device["covered"], device["evidence"]) == (True, "live")


# Taking a device back.


async def test_a_device_without_the_label_is_released(house: Household, shared: Shared) -> None:
    shelf = await shared.add_shelf()
    await house.start()
    house.label(shelf, False)
    await house.keeper.reconcile()
    assert house.sent("release_entry") == [{"entry_id": "entry-1"}]
    assert house.keeper.adopted == {}
    assert house.keeper.problems == {}


@pytest.mark.parametrize("remove", [False, True])
async def test_an_integration_that_is_off_releases_nothing(house: Household, shared: Shared, remove: bool) -> None:
    shelf = await shared.add_shelf()
    await house.start()
    entry = shared.entry("wled")
    if remove:
        await house.hass.config_entries.async_remove(entry.entry_id)
    else:
        await house.hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await house.keeper.reconcile()
    assert house.sent("release_entry") == []
    assert house.keeper.adopted == {shelf: Adopted(Kind.WLED, ["entry-1"])}


async def test_a_release_that_failed_is_finished_first(house: Household, shared: Shared) -> None:
    shelf = await shared.add_shelf()
    await house.start()
    house.server.replies["lifeboat/release_entry"] = "unknown_error"
    house.label(shelf, False)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {shelf: Adopted(Kind.WLED, ["entry-1"], releasing=True)}

    # Labeling it again does not make the standby keep what it may already have lost.
    house.label(shelf, True)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert len(house.sent("release_entry")) == 1
    assert house.sent("adopt_entry") == []
    assert house.keeper.problems[shelf] == "refused: unknown_error"

    house.server.replies["lifeboat/release_entry"] = shared._release
    await house.later(11 * MINUTES)
    await until(lambda: house.keeper.adopted == {shelf: Adopted(Kind.WLED, ["entry-2"])})
    assert house.keeper.problems == {}


async def test_a_release_is_finished_without_the_label(house: Household, shared: Shared) -> None:
    shelf = await shared.add_shelf()
    await house.start()
    house.server.replies["lifeboat/release_entry"] = "unknown_error"
    house.label(shelf, False)
    await house.keeper.reconcile()
    house.server.replies["lifeboat/release_entry"] = shared._release
    lr.async_get(house.hass).async_delete(house.home.label)
    await house.keeper.reconcile()
    assert house.keeper.adopted == {}


async def test_a_device_that_a_second_connection_harms_by_now_is_released(house: Household, shared: Shared) -> None:
    """The standby has taken over what is new by then. A device gives that back to nobody, so this server has to connect again."""
    desk = await shared.add_desk()
    await house.start()
    shared.esphome.devices[0].info = VOICE
    turn_into(shared, **VOICE)
    shared.esphome.sessions.clear()
    await house.keeper.reconcile()
    await house.hass.async_block_till_done()
    assert house.sent("release_entry") == [{"entry_id": "entry-1"}]
    assert house.keeper.adopted == {}
    assert shared.esphome.sessions == ["desk.test"]
    assert house.keeper.targets == [Target(desk, Kind.UNSUPPORTED, ("switch.desk_relay",), REASON_VOICE)]
    [device] = house.entry.runtime_data.coverage.devices
    assert (device["covered"], device["reason"]) == (False, REASON_VOICE)


@pytest.mark.parametrize("takes_key", [False, True])
async def test_a_device_that_loses_its_key_is_released(house: Household, shared: Shared, takes_key: bool) -> None:
    """The standby has taken nothing over. Home Assistant may be setting a new key right now, which this server would never learn if it connected again."""
    desk = await shared.add_desk()
    await house.start()
    shared.change("esphome", noise_psk="")
    shared.esphome.devices[0].psk, shared.esphome.devices[0].takes_key = None, takes_key
    turn_into(shared, api_encryption_supported=takes_key)
    shared.esphome.sessions.clear()
    await house.keeper.reconcile()
    await house.hass.async_block_till_done()
    assert house.sent("release_entry") == [{"entry_id": "entry-1"}]
    assert house.keeper.adopted == {}
    assert shared.esphome.sessions == []
    assert house.keeper.targets == [Target(desk, Kind.UNSUPPORTED, ("switch.desk_relay",), REASON_NO_KEY)]
    [device] = house.entry.runtime_data.coverage.devices
    assert (device["covered"], device["reason"]) == (False, REASON_NO_KEY)


async def test_this_server_connects_again_once_the_standbys_key_is_cleared(house: Household, shared: Shared) -> None:
    """The standby's reason tells the user to do this, so it has to be all there is to do. Home Assistant gives up on a device whose key is wrong, hence the reload."""

    async def question() -> dict[str, Any]:
        await house.hass.config_entries.async_reload(entry.entry_id)
        await house.hass.async_block_till_done()
        [flow] = house.hass.config_entries.flow.async_progress_by_handler("esphome")
        return flow

    await shared.add_desk()
    [desk], entry = shared.esphome.devices, shared.entry("esphome")
    desk.psk = NEW_PSK
    assert (await question())["step_id"] == "reauth_confirm"
    desk.psk, desk.takes_key = None, True
    flow = await question()
    assert flow["step_id"] == "reauth_encryption_removed_confirm"
    await house.hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await house.hass.async_block_till_done()
    assert entry.runtime_data.available
    await house.start()
    assert told(house) == {"esphome": {**DESK, "token": desk.psk}}


@pytest.mark.parametrize("cannot_tell", [False, True])
async def test_only_the_device_itself_can_cause_such_a_release(house: Household, shared: Shared, cannot_tell: bool) -> None:
    """Home Assistant also remembers what a device said before a restart, and a later version may keep it elsewhere."""
    desk = await shared.add_desk()
    await house.start()
    if cannot_tell:
        shared.entry("esphome").runtime_data.device_info = object()
    else:
        turn_into(shared, **VOICE)
        shared.entry("esphome").runtime_data.available = False
    await house.keeper.reconcile()
    assert house.sent("release_entry") == []
    assert set(house.keeper.adopted) == {desk}


async def test_a_release_leaves_the_connection_of_this_server_alone(house: Household, shared: Shared) -> None:
    desk = await shared.add_desk()
    await house.start()
    shared.esphome.sessions.clear()
    house.label(desk, False)
    await house.keeper.reconcile()
    await house.hass.async_block_till_done()
    assert house.keeper.adopted == {}
    assert shared.esphome.sessions == []


async def test_the_standby_hears_what_is_still_to_be_shared(house: Household, shared: Shared) -> None:
    """It deletes what it has set up without this server having a record of it, as when its reply was lost, but only once nobody wants it."""
    shelf = await shared.add_shelf()
    await shared.add_desk(info=VOICE)

    def lost(message: dict[str, Any]) -> str:
        shared._adopt(message)
        return "entry_failed"

    house.server.replies["lifeboat/adopt_entry"] = lost
    await house.start()
    assert house.sent("describe")[-1] == {"devices": [], "held": [], "wanted": ["aabbccddeeff"]}
    house.label(shelf, False)
    await house.keeper.reconcile()
    assert house.sent("describe")[-1] == {"devices": [], "held": [], "wanted": []}

    house.server.replies["lifeboat/adopt_entry"] = shared._adopt
    house.label(shelf, True)
    await house.keeper.reconcile()
    assert house.sent("describe")[-1]["wanted"] == []
    assert [item["standby_ref"] for item in house.sent("describe")[-1]["devices"]] == [house.keeper.adopted[shelf].standby_ref]


# What changes.


async def test_the_standby_hears_which_entry_it_has(house: Household, shared: Shared) -> None:
    """If the device has moved to new hardware, that entry is in the way of the new one."""
    await shared.add_desk()
    await house.start()
    first, *_, last = house.sent("adopt_entry")
    assert ("entry_id" in first, last["entry_id"]) == (False, "entry-1")


async def test_changes_on_the_primary_are_passed_on(house: Household, shared: Shared) -> None:
    await shared.add_shelf()
    desk = await shared.add_desk()
    await house.start()
    shared.change("esphome", host="new.test", port=6054, noise_psk=NEW_PSK)
    house.hass.config_entries.async_update_entry(shared.entry("wled"), options={"keep_master_light": True})
    await house.keeper.reconcile()
    assert told(house) == {"esphome": {**DESK, "host": "new.test", "port": 6054, "token": NEW_PSK}, "wled": {**SHELF, "options": {"keep_main_light": True}}}
    assert house.keeper.adopted[desk].standby_ref in (["entry-1"], ["entry-2"])
    assert len(shared.entries) == 2


async def test_a_replaced_standby_gets_the_devices_too(house: Household, shared: Shared) -> None:
    shelf = await shared.add_shelf()
    await house.start()
    shared.entries.clear()
    await house.reconnect()
    await until(lambda: house.keeper.adopted == {shelf: Adopted(Kind.WLED, ["entry-2"])})
    assert house.issue("standby_replaced") is None


async def test_a_device_the_standby_lost_is_shared_again(house: Household, shared: Shared) -> None:
    shelf = await shared.add_shelf()
    await house.start()
    coverage = house.entry.runtime_data.coverage
    await until(lambda: [device["covered"] for device in coverage.devices] == [True])
    shared.entries.clear()
    # The daily test finds out.
    house.server.received.clear()
    coverage._plan(shelf, coverage._plans[shelf].subject, 0)
    coverage._test_due()
    await until(lambda: house.keeper.adopted == {shelf: Adopted(Kind.WLED, ["entry-2"])})
    await until(lambda: [device["covered"] for device in coverage.devices] == [True])
    assert [message["standby_ref"] for message in house.sent("test")] == [["entry-1"], ["entry-2"]]
    assert house.issue(f"coverage_lost_{shelf}") is None


# What keeps a device from being shared.


async def test_a_failure_is_a_reason_and_tried_again(house: Household, shared: Shared, caplog: pytest.LogCaptureFixture) -> None:
    shelf, desk = await shared.add_shelf(), await shared.add_desk()
    house.server.replies["lifeboat/adopt_entry"] = lambda message: "entry_failed" if message["kind"] == "wled" else shared._adopt(message)
    await house.start()
    assert house.keeper.problems == {shelf: "refused: entry_failed"}
    assert set(house.keeper.adopted) == {desk}
    assert "The Shelf" not in caplog.text
    assert [record.levelno for record in caplog.records if "entry_failed" in record.getMessage() and record.name.endswith("matter_sharing")] == [logging.WARNING]

    house.server.replies["lifeboat/adopt_entry"] = shared._adopt
    await house.later(11 * MINUTES)
    await until(lambda: set(house.keeper.adopted) == {shelf, desk})
    assert house.keeper.problems == {}


async def test_an_older_standby_needs_an_update(house: Household, shared: Shared) -> None:
    shelf = await shared.add_shelf()
    lock = house.add()
    house.server.replies["lifeboat/adopt_entry"] = "unknown_command"
    await house.start()
    assert house.keeper.problems == {shelf: REASON_UPDATE}
    assert set(house.keeper.adopted) == {lock}


async def test_nothing_is_tried_without_the_standby(house: Household, shared: Shared, caplog: pytest.LogCaptureFixture) -> None:
    await house.start()
    await house.server.drop()
    await until(lambda: not house.entry.runtime_data.link.connected)
    shelf = await shared.add_shelf()
    await house.keeper.reconcile()
    assert house.keeper.problems == {shelf: "Not connected to the standby"}
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING and record.name.startswith("custom_components")]


@pytest.mark.parametrize("kind", ["wled", "esphome"])
async def test_a_device_this_server_is_not_connected_to_waits(house: Household, shared: Shared, kind: str) -> None:
    """Another device can have its address by now. And what a second connection would do is only known from the device itself."""
    device = await (shared.add_shelf() if kind == "wled" else shared.add_desk())
    runtime = shared.entry(kind).runtime_data
    connected = "last_update_success" if kind == "wled" else "available"
    setattr(runtime, connected, False)
    await house.start()
    assert house.sent("adopt_entry") == []
    assert house.keeper.problems == {device: "This server has no connection to the device yet"}

    setattr(runtime, connected, True)
    await house.later(11 * MINUTES)
    await until(lambda: set(house.keeper.adopted) == {device})

    # What the standby has stays as it is.
    setattr(runtime, connected, False)
    house.server.received.clear()
    await house.keeper.reconcile()
    assert house.sent("adopt_entry") == house.sent("release_entry") == []
    assert set(house.keeper.adopted) == {device}
    assert house.keeper.problems == {}


async def test_a_device_is_judged_right_before_it_is_shared(house: Household, shared: Shared) -> None:
    """Pairing other devices can take minutes. This one connects to this server meanwhile, and only then says what it is."""
    desk = await shared.add_desk()
    runtime = shared.entry("esphome").runtime_data
    info, runtime.device_info = runtime.device_info, None
    house.add()
    pair, paired = house.server.replies["lifeboat/adopt_matter"], asyncio.get_running_loop().create_future()
    house.server.replies["lifeboat/adopt_matter"] = lambda _: paired
    start = asyncio.create_task(house.start())
    await until(lambda: house.sent("adopt_matter"))
    runtime.device_info = info
    turn_into(shared, **VOICE)
    paired.set_result(pair(house.sent("adopt_matter")[-1]))
    await start
    assert house.sent("adopt_entry") == []
    assert desk not in house.keeper.adopted
    assert house.keeper.targets is not None
    assert [target.reason for target in house.keeper.targets if target.device_id == desk] == [REASON_VOICE]


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        (VOICE, REASON_VOICE),
        ({"legacy_voice_assistant_version": 1}, REASON_VOICE),
        ({"bluetooth_proxy_feature_flags": 1}, "Bluetooth proxy: a second connection could take Bluetooth away from this server"),
        ({"legacy_bluetooth_proxy_version": 1}, "Bluetooth proxy: a second connection could take Bluetooth away from this server"),
        ({"zwave_proxy_feature_flags": 1}, "Z-Wave adapter: a second connection could take it away from this server"),
        ({"serial_proxies": [SerialProxyInfo(name="Meter", port_type=SerialProxyPortType.TTL)]}, "Serial adapter: a second connection could take it away from this server"),
        ({"api_outgoing_connection_supported": True}, "The device connects to Home Assistant by itself, and would then call the standby instead of this server"),
    ],
    ids=["voice assistant", "old voice assistant", "Bluetooth", "old Bluetooth", "Z-Wave", "serial", "outgoing"],
)
async def test_what_a_second_connection_could_take_away_is_not_shared(house: Household, shared: Shared, info: dict[str, Any], reason: str) -> None:
    desk = await shared.add_desk()
    turn_into(shared, **info)
    assert house.home.targets() == [Target(desk, Kind.UNSUPPORTED, ("switch.desk_relay",), reason)]
    await house.start()
    assert house.sent("adopt_entry") == []


@pytest.mark.parametrize("takes_key", [False, True])
async def test_a_device_without_a_key_is_not_shared(house: Household, shared: Shared, takes_key: bool) -> None:
    """One that does not take a key now can do so after the next update."""
    desk = await shared.add_desk(psk=None)
    turn_into(shared, api_encryption_supported=takes_key)
    assert house.home.targets() == [Target(desk, Kind.UNSUPPORTED, ("switch.desk_relay",), REASON_NO_KEY)]
    await house.start()
    assert house.sent("adopt_entry") == []


async def test_what_a_key_would_not_change_comes_first(house: Household, shared: Shared) -> None:
    await shared.add_desk(psk=None, info=VOICE)
    [target] = house.home.targets()
    assert target.reason == REASON_VOICE


async def test_a_home_assistant_that_keeps_it_elsewhere_shares_the_others(house: Household, shared: Shared) -> None:
    await shared.add_desk()
    shelf = await shared.add_shelf()
    runtime = shared.entry("esphome").runtime_data
    runtime.device_info = object()
    assert {target.kind: target.reason for target in house.home.targets()} == {Kind.WLED: None, Kind.UNSUPPORTED: "Update Lifeboat on this server: it cannot tell with this Home Assistant whether a second connection would do harm"}
    await house.start()
    assert set(house.keeper.adopted) == {shelf}


async def test_a_device_whose_integration_is_not_running_is_still_a_target(hass: HomeAssistant, home: Home) -> None:
    device = home.device("esphome", "desk", labeled=True)
    home.entity("switch.desk", "esphome", device)
    assert home.targets() == [Target(device, Kind.ESPHOME, ("switch.desk",), None)]
