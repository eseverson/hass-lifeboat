"""Tests for sharing the primary's Zigbee network with the standby. ZHA's entry, devices and database are filled in by hand; the standby is fake, except where the test is about it."""

import asyncio
import base64
import gc
import logging
import zlib
from collections.abc import AsyncIterator, Iterator
from contextlib import nullcontext
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EntityCategory
from homeassistant.core import Context, CoreState, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant.common import MockConfigEntry, MockUser

from custom_components.lifeboat.const import PROTOCOL, REASON_UPDATE
from custom_components.lifeboat.plan import KEPT_NOT_RUNNING, Adopted, Kind
from custom_components.lifeboat.watch import ZigbeeRecord
from custom_components.lifeboat.zigbee import async_fingerprint, async_make_copy

from .fake_standby import until
from .household import Household
from .test_zigbee import ALARM_CODE, DATA, ENTRY_ID, NETWORK_KEY, OPTIONS, db

STORE = "lifeboat.primary"
MINUTES = 60
ISSUE = "zigbee_not_released"
IN_USE = "zigbee_radio_not_free"
PLUGGED_IN = "The Zigbee radio is plugged into this server, where the standby cannot reach it"
OTHER_TYPE = "Zigbee radios of this type are not supported yet"
SINK = "00:15:8d:00:01:02:03:04"
LAMP = "00:0d:6f:00:0a:90:69:e7"


def path(value: str) -> dict[str, Any]:
    """The data of a ZHA entry with the radio at this address."""
    return {**DATA, "device": {**DATA["device"], "path": value}}


class Zigbee:
    """The primary's ZHA, with a network that the tests can change."""

    def __init__(self, house: Household, database: Path) -> None:
        self.house = house
        self.hass = house.hass
        self.database = database
        self.entry = house.home.entry("zha", entry_id=ENTRY_ID, title="SLZB-06M", unique_id="epid=aa:bb", version=5, minor_version=2, data=DATA, options=OPTIONS)
        key = SimpleNamespace(key=NETWORK_KEY, seq=3)
        self.network = SimpleNamespace(channel=15, pan_id=0x1A62, extended_pan_id="aa:bb:cc:dd:ee:ff:00:11", network_key=key)
        self.load()

    def load(self) -> None:
        """What ZHA has once it is running."""
        from homeassistant.components.zha.helpers import get_zha_data  # noqa: PLC0415

        self.hass.config.components.add("zha")
        data = get_zha_data(self.hass)
        data.yaml_config = {"database_path": str(self.database)}
        data.gateway_proxy = SimpleNamespace(gateway=SimpleNamespace(state=SimpleNamespace(network_info=self.network)))
        self.entry.mock_state(self.hass, ConfigEntryState.LOADED)

    def unload(self) -> None:
        self.entry.mock_state(self.hass, ConfigEntryState.NOT_LOADED)

    def change(self, **changes: Any) -> None:
        self.hass.config_entries.async_update_entry(self.entry, **changes)

    def device(self, name: str, ieee: str, *, labeled: bool = True, **changes: Any) -> str:
        """A device with a light, as ZHA registers them."""
        device_id = self.house.home.device("zha", name, identifier=ieee, labeled=labeled, name_by_user=name, **changes)
        self._entity(f"light.{name.lower().replace(' ', '_')}", f"{ieee}-1", device_id)
        return device_id

    def leak_sensor(self, *, labeled: bool = True, on: bool = False) -> str:
        """A device with a water sensor, which is a safety sensor."""
        device_id = self.house.home.device("zha", "Sink", identifier=SINK, labeled=labeled, name_by_user="Sink")
        self._entity("binary_sensor.sink", f"{SINK}-1-1280", device_id, original_device_class="moisture")
        self.wet(on)
        return device_id

    def wet(self, on: bool | None) -> None:
        """What the water sensor says, or that it is unavailable."""
        self.hass.states.async_set("binary_sensor.sink", {True: "on", False: "off", None: "unavailable"}[on])

    def _entity(self, entity_id: str, unique_id: str, device_id: str, **fields: Any) -> None:
        domain, object_id = entity_id.split(".")
        self.house.home.entities.async_get_or_create(domain, "zha", unique_id, suggested_object_id=object_id, device_id=device_id, config_entry=self.entry, has_entity_name=True, **fields)

    def copies(self) -> list[dict[str, Any]]:
        """Every copy that went out."""
        return self.house.sent("prepare_zigbee")

    async def nothing_more(self, count: int) -> None:
        """No other copy is on its way, also not 40 seconds after what has happened so far."""
        await self.house.later(40)
        await self.house.keeper.reconcile()
        assert len(self.copies()) == count


@pytest.fixture(autouse=True)
def no_key_in_the_log(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Whatever happens, no log has the key of the network or the code of the alarm panel in it, or a copy."""
    caplog.set_level(logging.DEBUG)
    yield
    secrets = (NETWORK_KEY, ALARM_CODE, "'token'")
    for when in ("setup", "call"):
        records = [record for record in caplog.get_records(when) if not record.name.startswith("homeassistant.components.websocket_api")]
        assert not [record for record in records if any(secret in caplog.handler.format(record) for secret in secrets)]


@pytest.fixture
def zigbee(house: Household, tmp_path: Path) -> Iterator[Zigbee]:
    zigbee = Zigbee(house, db(tmp_path / "primary"))
    with patch("custom_components.lifeboat.zigbee_sharing.monotonic", lambda: monotonic() + house.passed):
        yield zigbee
    zigbee.unload()


# Sharing the network.


async def test_a_labeled_zigbee_device_shares_the_network_once(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    lamp, sink = zigbee.device("Lamp", LAMP), zigbee.leak_sensor(on=True)
    zigbee.device("Other lamp", "00:0d:6f:00:0a:90:69:e8", labeled=False)
    await house.start()
    await house.keeper.reconcile()
    [copy] = zigbee.copies()
    token = copy.pop("token")
    made = copy.pop("made")
    assert copy == {"entry_id": ENTRY_ID, "title": "SLZB-06M", "unique_id": "epid=aa:bb", "version": 5, "minor_version": 2, "data": DATA}
    assert token["options"] == OPTIONS and NETWORK_KEY.encode() in zlib.decompress(base64.b64decode(token["database"]))
    assert house.keeper.adopted == {lamp: Adopted(Kind.ZHA, [f"{LAMP}-1"]), sink: Adopted(Kind.ZHA, [f"{SINK}-1-1280"])}
    assert house.keeper.zigbee_copied == made
    assert house.keeper.problems == {}
    assert hass_storage[STORE]["data"]["zigbee"] == {"entry_id": ENTRY_ID, "releasing": False}
    # The standby registers them for the entry that it has by then.
    assert [command for command in house.server.types() if command in ("prepare_zigbee", "describe")] == ["describe", "prepare_zigbee", "describe"]
    assert [{item["name"] for item in message["devices"]} for message in house.sent("describe")] == [set(), {"Lamp", "Sink"}]


async def test_a_device_that_is_labeled_later_needs_no_new_copy(house: Household, zigbee: Zigbee) -> None:
    zigbee.device("Lamp", LAMP)
    other = zigbee.device("Other lamp", "00:0d:6f:00:0a:90:69:e8", labeled=False)
    await house.start()
    house.label(other, True)
    await house.later(10)
    assert other in house.keeper.adopted
    assert {item["name"] for item in house.sent("describe")[-1]["devices"]} == {"Lamp", "Other lamp"}
    await zigbee.nothing_more(1)


async def test_nothing_is_shared_without_a_label(house: Household, zigbee: Zigbee) -> None:
    zigbee.device("Lamp", LAMP, labeled=False)
    await house.start()
    zigbee.device("Other lamp", "00:0d:6f:00:0a:90:69:e8", labeled=False)
    zigbee.network.channel = 20
    await house.later(3600)
    await zigbee.nothing_more(0)
    assert house.sent("release_zigbee") == []


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (path("/dev/ttyUSB0"), PLUGGED_IN),
        (path("/dev/serial/by-id/usb-Silicon_Labs_CP2102N-if00-port0"), PLUGGED_IN),
        (path("socket://127.0.0.1:9999"), PLUGGED_IN),
        (path("socket://localhost:9999"), PLUGGED_IN),
        (path("socket://core-silabs-multiprotocol:9999"), PLUGGED_IN),
        # As the standby calls this server, and as it calls itself.
        (path("socket://Primary.test:9999"), PLUGGED_IN),
        (path("socket://10.10.10.10:9999"), PLUGGED_IN),
        ({**DATA, "radio_type": "znp"}, OTHER_TYPE),
        (path("esphome://proxy.test:6053"), OTHER_TYPE),
        (path("socket://[::1"), OTHER_TYPE),
        ({}, OTHER_TYPE),
    ],
)
async def test_what_cannot_be_shared_says_why(house: Household, zigbee: Zigbee, data: dict[str, Any], reason: str) -> None:
    zigbee.change(data=data)
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    assert [(target.device_id, target.kind, target.reason) for target in house.keeper.targets] == [(lamp, Kind.UNSUPPORTED, reason)]
    [device] = house.entry.runtime_data.coverage.devices
    assert (device["covered"], device["reason"]) == (False, reason)
    await house.later(3600)
    await zigbee.nothing_more(0)


async def test_a_radio_that_moves_to_this_server_is_not_sent(house: Household, zigbee: Zigbee) -> None:
    """The standby would look for it at an address of its own."""
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    zigbee.change(data=path("/dev/ttyUSB0"))
    await house.later(3600)
    await zigbee.nothing_more(1)
    assert house.keeper.problems[lamp] == PLUGGED_IN
    assert house.sent("release_zigbee") == []


@pytest.mark.parametrize(("code", "reason"), [("zigbee_failed", "refused: zigbee_failed"), ("busy", "refused: busy"), ("unknown_command", REASON_UPDATE)])
async def test_a_refused_copy_says_why(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any], code: str, reason: str) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    house.server.replies["lifeboat/prepare_zigbee"] = code
    await house.start()
    assert house.keeper.problems == {lamp: reason}
    assert house.keeper.adopted == {} and house.keeper.zigbee_copied is None
    [device] = house.entry.runtime_data.coverage.devices
    assert (device["covered"], device["reason"]) == (False, reason)
    assert house.sent("describe")[-1]["devices"] == []
    # An older standby has not even looked at it. Any other may have kept a part.
    assert (hass_storage[STORE]["data"]["zigbee"] is None) == (code == "unknown_command")


async def test_a_busy_standby_is_asked_again(house: Household, zigbee: Zigbee) -> None:
    """Its own ZHA may still be running after an outage."""
    lamp, sink = zigbee.device("Lamp", LAMP), zigbee.leak_sensor(labeled=False, on=True)
    accept = house.server.replies["lifeboat/prepare_zigbee"]
    house.server.replies["lifeboat/prepare_zigbee"] = "busy"
    await house.start()
    # Not with every run, because each copy can take the standby minutes. What gets the label meanwhile says why too.
    house.label(sink, True)
    await house.keeper.reconcile()
    await house.later(40)
    assert (len(zigbee.copies()), house.keeper.problems) == (1, dict.fromkeys((lamp, sink), "refused: busy"))
    house.server.replies["lifeboat/prepare_zigbee"] = accept
    await house.later(10 * MINUTES)
    await until(lambda: lamp in house.keeper.adopted)
    await house.keeper.reconcile()
    assert (len(zigbee.copies()), house.keeper.problems) == (2, {})
    assert {item["name"] for item in house.sent("describe")[-1]["devices"]} == {"Lamp", "Sink"}


async def test_a_copy_that_is_too_large_is_reported(house: Household, zigbee: Zigbee) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    with patch("custom_components.lifeboat.zigbee_sharing.ZIGBEE_COPY_MAX", 100):
        await house.start()
    assert house.keeper.problems == {lamp: "The Zigbee network is too large to be copied to the standby"}
    assert (zigbee.copies(), house.keeper.adopted) == ([], {})
    await house.later(3600)
    await until(lambda: lamp in house.keeper.adopted)
    assert house.keeper.problems == {}


async def test_a_database_that_cannot_be_read_is_tried_again(house: Household, zigbee: Zigbee, tmp_path: Path) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    zigbee.database.rename(tmp_path / "away.db")
    await house.start()
    assert house.keeper.problems == {lamp: "The Zigbee database on this server could not be read: unable to open database file"}
    assert zigbee.copies() == [] and not zigbee.database.exists()
    (tmp_path / "away.db").rename(zigbee.database)
    await house.later(10 * MINUTES)
    await until(lambda: lamp in house.keeper.adopted)


async def test_an_error_that_quotes_the_copy_is_not_passed_on(house: Household, zigbee: Zigbee, caplog: pytest.LogCaptureFixture) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    with patch("custom_components.lifeboat.zigbee_sharing.async_make_copy", side_effect=ValueError(NETWORK_KEY)):
        await house.start()
    assert house.keeper.problems == {lamp: "Unexpected error, see the log"}
    assert "ValueError" in caplog.text


async def test_the_devices_wait_for_the_standby(house: Household, zigbee: Zigbee) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    other = zigbee.device("Other lamp", "00:0d:6f:00:0a:90:69:e8", labeled=False)
    await house.server.drop()
    await until(lambda: not house.keeper.link.connected)
    await house.later(3600)
    house.label(other, True)
    await house.keeper.reconcile()
    assert house.keeper.problems == {lamp: "Not connected to the standby", other: "Not connected to the standby"}
    house.label(other, False)
    await house.keeper.reconcile()
    assert house.keeper.problems == {lamp: "Not connected to the standby"}
    house.label(other, True)
    await house.reconnect()
    await until(lambda: len(zigbee.copies()) == 2)
    await house.keeper.reconcile()
    assert house.keeper.problems == {} and set(house.keeper.adopted) == {lamp, other}


async def test_a_standby_that_comes_back_later_gets_a_copy(house: Household, zigbee: Zigbee) -> None:
    """It can be another one, or restored from an old backup. A connection that keeps breaking must not wear its storage out."""
    zigbee.device("Lamp", LAMP)
    await house.start()
    house.passed += 590
    await house.reconnect()
    await house.keeper.reconcile()
    assert len(zigbee.copies()) == 1
    house.passed += 10
    await house.reconnect()
    await house.keeper.reconcile()
    assert len(zigbee.copies()) == 2


async def test_a_standby_that_a_copy_brings_down_gets_the_next_one_later(house: Household, zigbee: Zigbee) -> None:
    """A small one can run out of memory while it loads ZHA."""
    lamp = zigbee.device("Lamp", LAMP, labeled=False)
    await house.start()
    accept = house.server.replies["lifeboat/prepare_zigbee"]
    house.server.replies["lifeboat/prepare_zigbee"] = lambda _message: house.server.drop()
    house.label(lamp, True)
    await house.keeper.reconcile()
    for _ in range(3):
        await house.reconnect()
        await house.keeper.reconcile()
    assert len(zigbee.copies()) == 1
    house.server.replies["lifeboat/prepare_zigbee"] = accept
    await house.later(10 * MINUTES)
    await until(lambda: lamp in house.keeper.adopted)
    assert len(zigbee.copies()) == 2


async def test_a_standby_that_was_updated_gets_a_copy_at_once(house: Household, zigbee: Zigbee) -> None:
    """The older version did not look at the first one."""
    lamp = zigbee.device("Lamp", LAMP)
    accept = house.server.replies["lifeboat/prepare_zigbee"]
    house.server.replies["lifeboat/prepare_zigbee"] = "unknown_command"
    await house.start()
    assert house.keeper.problems == {lamp: REASON_UPDATE}
    house.server.replies["lifeboat/prepare_zigbee"] = accept
    await house.reconnect()
    await house.keeper.reconcile()
    assert house.keeper.problems == {} and lamp in house.keeper.adopted


async def test_other_devices_do_not_wait_for_a_copy(house: Household, zigbee: Zigbee) -> None:
    """The standby can take minutes for it, or never answer."""
    lamp, lock = zigbee.device("Lamp", LAMP), house.add(labeled=False)
    await house.start()
    accepted = house.hass.loop.create_future()
    house.server.replies["lifeboat/prepare_zigbee"] = accepted
    house.label(lock, True)
    house.passed += 10 * MINUTES
    await house.reconnect()
    await until(lambda: len(zigbee.copies()) == 2)
    assert {item["name"] for item in house.sent("describe")[-1]["devices"]} == {"Lamp", "The lock"}
    before = len(house.sent("describe"))
    # Nor does what changes just before the hourly copy.
    house.home.devices.async_update_device(lamp, name_by_user="Desk lamp")
    accepted.set_result({})
    await until(lambda: len(house.sent("describe")) == before + 1)
    accepted = house.hass.loop.create_future()
    house.server.replies["lifeboat/prepare_zigbee"] = accepted
    house.home.devices.async_update_device(lamp, name_by_user="Old lamp")
    await house.later(3600)
    await until(lambda: len(zigbee.copies()) == 3)
    assert {item["name"] for item in house.sent("describe")[-1]["devices"]} == {"Old lamp", "The lock"}
    accepted.set_result({})


# When a copy goes out.


async def test_a_copy_goes_out_every_hour_and_after_a_change(house: Household, zigbee: Zigbee) -> None:
    lamp, sink = zigbee.device("Lamp", LAMP), zigbee.leak_sensor()
    await house.start()

    async def copied(count: int, *, after: float = 40) -> dict[str, Any]:
        """This many copies have gone out, the last one only now."""
        await house.later(10)
        assert len(zigbee.copies()) == count - 1
        await house.later(after)
        await until(lambda: len(zigbee.copies()) == count)
        await house.keeper.reconcile()
        await zigbee.nothing_more(count)
        # Otherwise these are too many changes in a short time.
        house.passed += 30 * MINUTES
        return zigbee.copies()[-1]

    await copied(2, after=3600)
    new = zigbee.device("New lamp", "00:0d:6f:00:0a:90:69:e9", labeled=False)
    await copied(3)
    house.home.devices.async_remove_device(new)
    await copied(4)
    zigbee.network.channel = 20
    await house.later(15)
    await copied(5)
    zigbee.change(options={})
    await house.later(15)
    assert (await copied(6))["token"]["options"] == {}
    zigbee.wet(True)
    await copied(7)
    zigbee.wet(False)
    await copied(8)
    # Whatever is new, one copy has all of it.
    zigbee.wet(True)
    zigbee.device("New lamp", "00:0d:6f:00:0a:90:69:e9", labeled=False)
    zigbee.network.channel = 25
    await house.later(15)
    await copied(9)

    # None of this is about the network, or about what the standby has to know.
    house.home.device("mqtt", "plug")
    house.home.devices.async_update_device(lamp, name_by_user="Desk lamp")
    house.hass.states.async_set("light.lamp", "on")
    house.hass.states.async_set("binary_sensor.sink", "on", {"battery": 90})
    await house.later(15)
    await zigbee.nothing_more(9)

    zigbee.unload()
    await house.later(3600)
    await zigbee.nothing_more(9)
    # What was missed meanwhile goes out as soon as it is back.
    zigbee.load()
    await house.later(15)
    await copied(10)
    assert set(house.keeper.adopted) == {lamp, sink}


async def test_a_sensor_that_is_on_when_it_is_labeled_is_told(house: Household, zigbee: Zigbee) -> None:
    zigbee.device("Lamp", LAMP)
    sink = zigbee.leak_sensor(labeled=False, on=True)
    await house.start()
    assert len(zigbee.copies()) == 1
    house.label(sink, True)
    await house.later(10)
    await house.later(40)
    await until(lambda: len(zigbee.copies()) == 2)


async def test_a_sensor_that_keeps_changing_does_not_wear_the_standby_out(house: Household, zigbee: Zigbee) -> None:
    zigbee.leak_sensor()
    await house.start()

    async def change(wet: bool, count: int) -> None:
        zigbee.wet(wet)
        await house.later(40)
        await house.keeper.reconcile()
        assert len(zigbee.copies()) == count

    for wet, count in ((True, 2), (False, 3), (True, 4)):
        await change(wet, count)
    # From now on, 10 minutes after the last copy.
    await change(False, 4)
    await change(True, 4)
    await change(False, 4)
    await house.later(470)
    assert len(zigbee.copies()) == 4
    await house.later(480)
    await until(lambda: len(zigbee.copies()) == 5)
    await change(True, 5)
    await house.later(10 * MINUTES)
    await until(lambda: len(zigbee.copies()) == 6)
    # Once it has been quiet for a while, a change goes out as soon as ever.
    house.passed += 30 * MINUTES
    await change(False, 7)
    await change(True, 8)


async def test_a_change_goes_out_soon_even_if_the_copy_before_it_fails(house: Household, zigbee: Zigbee) -> None:
    zigbee.leak_sensor()
    await house.start()
    refused = house.hass.loop.create_future()
    house.server.replies["lifeboat/prepare_zigbee"] = refused
    await house.later(3600)
    await until(lambda: len(zigbee.copies()) == 2)
    zigbee.wet(True)
    house.server.replies["lifeboat/prepare_zigbee"] = {}
    refused.set_result("zigbee_failed")
    await house.keeper.reconcile()
    await house.later(40)
    await until(lambda: len(zigbee.copies()) == 3)
    await house.keeper.reconcile()
    # With that, there is nothing left to try again.
    await house.later(10 * MINUTES)
    await zigbee.nothing_more(3)


async def test_a_start_makes_one_copy(house: Household, zigbee: Zigbee) -> None:
    """ZHA is running before Home Assistant has started everything else."""
    lamp = zigbee.device("Lamp", LAMP)
    house.hass.set_state(CoreState.starting)
    await house.start()
    await house.later(15)
    assert zigbee.copies() == []
    house.hass.set_state(CoreState.running)
    house.hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await until(lambda: lamp in house.keeper.adopted)
    await zigbee.nothing_more(1)


async def test_a_zha_that_is_late_is_copied_once_it_runs(house: Household, zigbee: Zigbee) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    zigbee.unload()
    await house.start()
    assert house.keeper.problems == {lamp: "ZHA, Home Assistant's Zigbee integration, is not running on this server"}
    zigbee.load()
    await house.later(15)
    await house.later(40)
    await until(lambda: lamp in house.keeper.adopted)
    await house.keeper.reconcile()
    assert house.keeper.problems == {}


async def test_a_zha_that_starts_with_another_radio_is_copied_soon(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    """Its radio was plugged into this server until the last stop, and nothing was running when Lifeboat looked at it."""
    lamp = zigbee.device("Lamp", LAMP)
    data = {"matter_fabric": None, "adopted": {lamp: {"kind": "zha", "standby_ref": [f"{LAMP}-1"]}}, "replaced": {}, "last_slot": [], "zigbee": {"entry_id": ENTRY_ID}}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": data}
    zigbee.change(data=path("/dev/ttyUSB0"))
    zigbee.unload()
    await house.start()
    assert zigbee.copies() == []
    zigbee.change(data=DATA)
    zigbee.load()
    await house.later(15)
    await house.later(40)
    await until(lambda: len(zigbee.copies()) == 1)


async def test_a_change_during_a_copy_is_in_the_next_one(house: Household, zigbee: Zigbee) -> None:
    zigbee.leak_sensor()
    await house.start()
    accepted = house.hass.loop.create_future()
    house.server.replies["lifeboat/prepare_zigbee"] = lambda _message: accepted
    await house.later(3600)
    await until(lambda: len(zigbee.copies()) == 2)
    zigbee.wet(True)
    await house.later(40)
    house.server.replies["lifeboat/prepare_zigbee"] = {}
    accepted.set_result({})
    await until(lambda: len(zigbee.copies()) == 3)


async def test_the_network_stays_up_to_date_while_the_label_is_missing(house: Household, zigbee: Zigbee) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    zigbee.leak_sensor()
    await house.start()
    lr.async_get(house.hass).async_delete(house.home.label)
    await house.later(10)
    zigbee.wet(True)
    await house.later(40)
    await until(lambda: len(zigbee.copies()) == 2)
    await house.later(3600)
    await until(lambda: len(zigbee.copies()) == 3)
    assert lamp in house.keeper.adopted and house.sent("release_zigbee") == []


async def test_a_problem_does_not_outlast_its_end_while_the_label_is_missing(house: Household, zigbee: Zigbee) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    house.server.replies["lifeboat/prepare_zigbee"] = "zigbee_failed"
    await house.later(3600)
    await until(lambda: house.keeper.problems == {lamp: "refused: zigbee_failed"})
    lr.async_get(house.hass).async_delete(house.home.label)
    for reply, problems in (("busy", {lamp: "refused: busy"}), ({}, {})):
        house.server.replies["lifeboat/prepare_zigbee"] = reply
        before = len(zigbee.copies())
        await house.later(10 * MINUTES)
        await until(lambda: len(zigbee.copies()) == before + 1)  # noqa: B023
        await house.keeper.reconcile()
        assert house.keeper.problems == problems


async def test_a_copy_during_a_run_is_described_too(house: Household, zigbee: Zigbee) -> None:
    zigbee.device("Lamp", LAMP)
    lock = house.add(labeled=False)
    await house.start()
    before = len(house.sent("describe"))
    accepted = house.hass.loop.create_future()
    house.server.replies["lifeboat/adopt_matter"] = accepted
    house.label(lock, True)
    await house.later(10)
    await until(lambda: house.sent("adopt_matter"))
    await house.later(3600)
    accepted.set_result("matter_failed")
    await until(lambda: len(house.sent("describe")) == before + 1)
    assert len(zigbee.copies()) == 2


async def test_a_new_network_is_described_again(house: Household, zigbee: Zigbee) -> None:
    """If the user has deleted the entry on the standby, the next copy creates another one, but not its devices."""
    zigbee.device("Lamp", LAMP)
    await house.start()
    before = len(house.sent("describe"))
    await house.later(3600)
    await until(lambda: len(house.sent("describe")) == before + 1)
    assert house.sent("describe")[-1] == house.sent("describe")[-2]


async def test_the_fingerprint_follows_the_network_and_tells_nothing(hass: HomeAssistant, zigbee: Zigbee) -> None:
    seen = [async_fingerprint(hass)]
    for name, value in (("channel", 20), ("pan_id", 0x1A63), ("extended_pan_id", "aa:bb:cc:dd:ee:ff:00:12")):
        setattr(zigbee.network, name, value)
        seen.append(async_fingerprint(hass))
    zigbee.network.network_key.seq += 1
    seen.append(async_fingerprint(hass))
    zigbee.change(data=path("socket://192.0.2.10:6638"))
    seen.append(async_fingerprint(hass))
    zigbee.change(options={})
    seen.append(async_fingerprint(hass))
    assert len(set(seen)) == len(seen)
    assert async_fingerprint(hass) == seen[-1]
    assert all(len(fingerprint) == 64 and int(fingerprint, 16) for fingerprint in seen)
    zigbee.unload()
    assert async_fingerprint(hass) is None


async def test_a_zha_that_keeps_its_network_elsewhere_is_still_copied(house: Household, zigbee: Zigbee) -> None:
    """With a later Home Assistant, a change of the channel may only be noticed after an hour."""
    del zigbee.network.network_key
    zigbee.device("Lamp", LAMP)
    await house.start()
    assert len(zigbee.copies()) == 1
    zigbee.change(options={})
    await house.later(15)
    await house.later(40)
    await until(lambda: len(zigbee.copies()) == 2)


# Letting go of it.


async def test_removing_the_last_label_releases_the_network(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    lamp, sink = zigbee.device("Lamp", LAMP), zigbee.leak_sensor()
    await house.start()
    house.label(lamp, False)
    await house.later(10)
    assert set(house.keeper.adopted) == {sink} and house.sent("release_zigbee") == []
    assert [item["name"] for item in house.sent("describe")[-1]["devices"]] == ["Sink"]

    await house.server.drop()
    await until(lambda: not house.keeper.link.connected)
    house.label(sink, False)
    await house.later(10)
    assert house.keeper.adopted == {}
    assert hass_storage[STORE]["data"]["zigbee"] == {"entry_id": ENTRY_ID, "releasing": True}
    assert house.issue(ISSUE).translation_placeholders == {"reason": "Not connected to the standby"}
    await house.reconnect()
    await until(lambda: house.sent("release_zigbee"))
    await house.keeper.reconcile()
    assert house.sent("release_zigbee") == [{}]
    assert hass_storage[STORE]["data"]["zigbee"] is None and house.issue(ISSUE) is None
    assert house.keeper.zigbee_copied is None and house.keeper.problems == {}
    # And that is the end of it.
    zigbee.wet(True)
    await house.later(3600)
    await zigbee.nothing_more(1)
    assert len(house.sent("release_zigbee")) == 1
    # Unless a device gets the label again.
    house.label(sink, True)
    await house.later(10)
    await until(lambda: sink in house.keeper.adopted)
    assert len(zigbee.copies()) == 2


async def test_a_release_that_fails_is_shown_until_it_works(house: Household, zigbee: Zigbee, caplog: pytest.LogCaptureFixture) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    house.server.replies["lifeboat/release_zigbee"] = "zigbee_failed"
    house.label(lamp, False)
    await house.later(10)
    await until(lambda: house.issue(ISSUE))
    assert house.issue(ISSUE).translation_placeholders == {"reason": "refused: zigbee_failed"}
    await house.later(10 * MINUTES)
    await until(lambda: len(house.sent("release_zigbee")) == 2)
    await house.keeper.reconcile()
    assert len([record for record in caplog.records if record.levelno == logging.WARNING and "refused: zigbee_failed" in record.getMessage()]) == 1
    house.server.replies["lifeboat/release_zigbee"] = {}
    await house.later(10 * MINUTES)
    await until(lambda: house.issue(ISSUE) is None)
    assert len(zigbee.copies()) == 1
    # It has nothing any more.
    house.label(lamp, True)
    await house.keeper.reconcile()
    assert len(zigbee.copies()) == 2 and set(house.keeper.adopted) == {lamp}


async def test_a_release_goes_on_after_a_restart(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    """Also while the label is missing: this one was begun before."""
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    house.server.replies["lifeboat/release_zigbee"] = "zigbee_failed"
    house.label(lamp, False)
    await house.keeper.reconcile()
    lr.async_get(house.hass).async_delete(house.home.label)
    house.server.replies["lifeboat/release_zigbee"] = {}
    before = len(house.sent("release_zigbee"))
    assert await house.hass.config_entries.async_reload(house.entry.entry_id)
    await until(lambda: len(house.sent("release_zigbee")) > before)
    await house.keeper.reconcile()
    assert hass_storage[STORE]["data"]["zigbee"] is None and house.issue(ISSUE) is None


async def test_a_device_labeled_again_ends_the_release(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    house.server.replies["lifeboat/release_zigbee"] = "zigbee_failed"
    house.label(lamp, False)
    await house.keeper.reconcile()
    assert house.issue(ISSUE)
    await house.server.drop()
    await until(lambda: not house.keeper.link.connected)
    house.label(lamp, True)
    await house.keeper.reconcile()
    assert house.issue(ISSUE) is None
    await house.reconnect()
    await house.keeper.reconcile()
    assert len(zigbee.copies()) == 2 and set(house.keeper.adopted) == {lamp}
    assert hass_storage[STORE]["data"]["zigbee"] == {"entry_id": ENTRY_ID, "releasing": False}


async def test_a_copy_whose_reply_was_lost_is_released(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    """The standby may have it, and with it the key of the network."""
    lamp = zigbee.device("Lamp", LAMP)
    recorded: list[Any] = []
    # Before it goes out, because this server can stop at any time.
    house.server.replies["lifeboat/prepare_zigbee"] = lambda _message: recorded.append(hass_storage[STORE]["data"]["zigbee"])
    with patch("custom_components.lifeboat.zigbee_sharing.ENTRY_TIMEOUT", 0.05):
        await house.start()
    assert house.keeper.adopted == {} and house.keeper.problems == {lamp: "The standby did not answer in time"}
    assert recorded == [{"entry_id": ENTRY_ID, "releasing": False}]
    house.label(lamp, False)
    await house.keeper.reconcile()
    assert house.sent("release_zigbee") == [{}]


async def test_no_release_begins_while_the_label_is_missing(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    """Also if the standby has not accepted a copy yet: the label may have been deleted by mistake."""
    zigbee.device("Lamp", LAMP)
    house.server.replies["lifeboat/prepare_zigbee"] = "zigbee_failed"
    await house.start()
    lr.async_get(house.hass).async_delete(house.home.label)
    await house.keeper.reconcile()
    await house.later(3600)
    await zigbee.nothing_more(1)
    assert house.sent("release_zigbee") == [] and house.issue(ISSUE) is None
    assert hass_storage[STORE]["data"]["zigbee"] == {"entry_id": ENTRY_ID, "releasing": False}


async def test_unloading_zha_releases_nothing(house: Household, zigbee: Zigbee) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    zigbee.unload()
    house.label(lamp, False)
    await house.keeper.reconcile()
    assert house.sent("release_zigbee") == [] and lamp in house.keeper.adopted
    assert house.keeper.problems == {lamp: KEPT_NOT_RUNNING}
    zigbee.load()
    await house.keeper.reconcile()
    assert house.sent("release_zigbee") == [{}] and house.keeper.adopted == {}


async def test_a_record_that_cannot_be_read_keeps_the_network(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    data = {"matter_fabric": None, "adopted": {lamp: {"kind": "zha", "standby_ref": "of a later version"}}, "replaced": {}, "last_slot": [], "zigbee": {"entry_id": ENTRY_ID, "releasing": False, "added_later": 1}}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": data}
    await house.start()
    assert house.sent("release_zigbee") == [] and len(zigbee.copies()) == 1


@pytest.mark.parametrize("stored", ["zigbee", {"releasing": True}, {"entry_id": 5}])
async def test_a_record_of_the_network_that_cannot_be_read_counts_as_one(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any], stored: Any) -> None:
    """Better to ask the standby once too often to delete the key than never."""
    data = {"matter_fabric": None, "adopted": {}, "replaced": {}, "last_slot": [], "zigbee": stored}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": data}
    await house.start()
    assert house.sent("release_zigbee") == [{}]
    assert hass_storage[STORE]["data"]["zigbee"] is None


async def test_what_is_kept_and_shown_has_no_secret_in_it(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    await house.start()
    house.server.replies["lifeboat/release_zigbee"] = "zigbee_failed"
    house.label(lamp, False)
    await house.keeper.reconcile()
    shown = [str(hass_storage[STORE]), str(house.issue(ISSUE)), str(house.keeper.problems), str(house.sent("describe"))]
    assert not [text for text in shown for secret in (NETWORK_KEY, ALARM_CODE, async_fingerprint(house.hass)) if secret in text]


# Taking the radio back.


class Starts(list[bool]):
    """Each start of the primary's own ZHA, with whether it got the radio."""

    # How many of the next ones do not get it.
    refused = 0

    async def setup_entry(self, _hass: HomeAssistant, _entry: MockConfigEntry) -> None:
        self.append(self.refused == 0)
        if self.refused:
            self.refused -= 1
            raise ConfigEntryNotReady("The radio is in use")


@pytest.fixture
def starts(zigbee: Zigbee) -> Iterator[Starts]:
    starts = Starts()
    with patch("homeassistant.components.zha.async_setup_entry", starts.setup_entry):
        yield starts
    zigbee.entry.async_cancel_retry_setup()


async def begin(house: Household) -> None:
    """Start Lifeboat on the primary, and wait for its first question to the standby but not for the answer."""
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.sent("free_radio"))
    await house.hass.async_block_till_done()


async def start_zha(zigbee: Zigbee) -> None:
    """The primary's own ZHA starts."""
    zigbee.unload()
    await zigbee.hass.config_entries.async_setup(ENTRY_ID)
    await zigbee.hass.async_block_till_done()


@pytest.mark.parametrize("labeled", [True, False])
async def test_the_primary_reloads_a_waiting_zha(house: Household, zigbee: Zigbee, starts: Starts, labeled: bool) -> None:
    """Once the standby has answered, and not before. Also if nothing has the label any more: the standby can have taken the radio before it was told."""
    zigbee.device("Lamp", LAMP, labeled=labeled)
    starts.refused = 1
    await start_zha(zigbee)
    assert zigbee.entry.state is ConfigEntryState.SETUP_RETRY
    free = house.server.replies["lifeboat/free_radio"] = house.hass.loop.create_future()
    await begin(house)
    await asyncio.sleep(0.05)
    assert starts == [False]
    free.set_result({"held": True})
    await until(lambda: zigbee.entry.state is ConfigEntryState.LOADED)
    # Neither ZHA nor the standby is bothered again, not even by the daily run.
    await house.later(86400)
    await house.keeper.reconcile()
    assert starts == [False, True] and house.sent("free_radio") == [{}]
    assert bool(zigbee.copies()) is labeled
    assert house.issue(IN_USE) is None


@pytest.mark.parametrize(("after", "reloaded"), [(0, True), (115, True), (125, False)])
async def test_a_zha_that_starts_to_wait_after_the_answer_is_reloaded_too(house: Household, zigbee: Zigbee, starts: Starts, after: float, reloaded: bool) -> None:
    """It has connected too early, or has been trying since before. Later than that, it has nothing to do with the standby."""
    zigbee.device("Lamp", LAMP)
    zigbee.unload()
    await house.start()
    await house.later(after)
    starts.refused = 1
    await start_zha(zigbee)
    await house.hass.async_block_till_done()
    assert starts == ([False, True] if reloaded else [False])
    # Home Assistant's own next try, which there is no need for any more.
    await house.later(6)
    assert starts == [False, True] and zigbee.entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("before", [True, False])
async def test_a_zha_that_does_not_get_the_radio_is_left_to_home_assistant(house: Household, zigbee: Zigbee, starts: Starts, before: bool) -> None:
    """The radio may be off, and each start costs time. The reload also makes it begin with the short waits again."""
    zigbee.device("Lamp", LAMP)
    starts.refused = 4
    for step in (start_zha(zigbee), house.start()) if before else (house.start(), start_zha(zigbee)):
        await step
    assert starts == [False, False]
    await house.later(4)
    assert starts == [False, False]
    await house.later(6)
    assert starts == [False] * 3
    await house.later(11)
    assert starts == [False] * 4


@pytest.mark.parametrize("state", ["loaded", "disabled", "failed", "not there"])
async def test_a_zha_that_does_not_wait_is_left_alone(house: Household, zigbee: Zigbee, starts: Starts, state: str) -> None:
    match state:
        case "disabled":
            zigbee.unload()
            await house.hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)
        case "failed":
            zigbee.entry.mock_state(house.hass, ConfigEntryState.SETUP_ERROR)
        case "not there":
            zigbee.unload()
            await house.hass.config_entries.async_remove(ENTRY_ID)
    await house.start()
    await house.hass.async_block_till_done()
    assert (starts, house.sent("free_radio"), house.issue(IN_USE)) == ([], [{}], None)


@pytest.mark.parametrize("reply", ["unknown_command", "not_standby", "protocol", "gone"])
async def test_an_older_or_absent_standby_holds_nothing_up(house: Household, zigbee: Zigbee, starts: Starts, reply: str) -> None:
    lamp = zigbee.device("Lamp", LAMP)
    starts.refused = 1
    await start_zha(zigbee)
    if reply == "protocol":
        house.hello(protocol=PROTOCOL + 1)
    else:
        house.server.replies["lifeboat/free_radio"] = (lambda _message: house.server.drop()) if reply == "gone" else reply
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.sent("heartbeat"))
    if reply == "gone":
        await until(lambda: not house.keeper.link.connected)
    async with asyncio.timeout(3):
        await house.keeper.reconcile()
    await house.hass.async_block_till_done()
    assert house.issue(IN_USE) is None
    if reply == "protocol":
        # The link has sent it nothing but the hello, which has made it let go.
        assert house.sent("free_radio") == [] and starts == [False, True]
        assert house.keeper.problems == {lamp: "The standby runs an incompatible version of Lifeboat"}
        return
    # Without an answer, nobody knows whether the radio is free, so ZHA goes on by itself.
    assert starts == [False]
    if reply != "gone":
        zigbee.entry.async_cancel_retry_setup()
        zigbee.load()
        await house.later(3600)
        await until(lambda: len(zigbee.copies()) == 1)
        await house.keeper.reconcile()
        assert house.keeper.problems == {} and house.sent("free_radio") == [{}]
        return
    assert house.keeper.problems == {lamp: "Not connected to the standby"}
    house.server.replies["lifeboat/free_radio"] = {"held": True}
    await house.reconnect()
    await until(lambda: zigbee.entry.state is ConfigEntryState.LOADED)
    await house.keeper.reconcile()
    assert len(zigbee.copies()) == 1 and house.keeper.problems == {}


@pytest.mark.parametrize(("reply", "reason"), [("radio_in_use", "refused: radio_in_use"), (None, "The standby did not answer in time")])
async def test_a_radio_that_is_not_free_is_asked_for_again(house: Household, zigbee: Zigbee, starts: Starts, caplog: pytest.LogCaptureFixture, reply: str | None, reason: str) -> None:
    zigbee.device("Lamp", LAMP)
    starts.refused = 1
    await start_zha(zigbee)
    house.server.replies["lifeboat/free_radio"] = reply
    with patch("custom_components.lifeboat.zigbee_sharing.RADIO_FREE_TIMEOUT", 0.05):
        await house.start()
        await until(lambda: house.issue(IN_USE))
        assert house.issue(IN_USE).translation_placeholders == {"reason": reason}
        for count in (2, 3):
            zigbee.entry.async_cancel_retry_setup()
            await house.later(60)
            await until(lambda: len(house.sent("free_radio")) == count)  # noqa: B023
            await asyncio.sleep(0.1)
    assert starts == [False] and house.issue(IN_USE)
    assert len([record for record in caplog.records if record.levelno == logging.WARNING and reason in record.getMessage()]) == 1
    house.server.replies["lifeboat/free_radio"] = {"held": True}
    await house.later(60)
    await until(lambda: zigbee.entry.state is ConfigEntryState.LOADED)
    assert house.issue(IN_USE) is None
    await house.later(60)
    assert len(house.sent("free_radio")) == 4


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("then", [{}, "unknown_command"])
async def test_the_standby_gets_no_copy_while_it_may_use_the_radio(house: Household, zigbee: Zigbee, known: bool, then: dict[str, Any] | str) -> None:
    """It could only refuse it, or keep the primary waiting for minutes, in which that does not ask for the radio. Once the radio is free, the copy does not wait for the hour or the next try."""
    lamp = zigbee.device("Lamp", LAMP)
    free = house.hass.loop.create_future()
    house.server.replies["lifeboat/free_radio"] = "radio_in_use" if known else free
    await begin(house)
    # The copy is ready before the answer, or it is not even made.
    await asyncio.sleep(0.05)
    free.set_result("radio_in_use")
    await until(lambda: house.keeper.problems == {lamp: "refused: radio_in_use"})
    assert house.issue(IN_USE)
    house.server.replies["lifeboat/free_radio"] = "radio_in_use"
    with patch("custom_components.lifeboat.zigbee_sharing.async_make_copy") as make:
        await house.later(3600)
        await house.keeper.reconcile()
    assert not make.called and zigbee.copies() == []
    house.server.replies["lifeboat/free_radio"] = then
    await house.later(60)
    await until(lambda: len(zigbee.copies()) == 1)
    await house.keeper.reconcile()
    assert house.keeper.problems == {} and lamp in house.keeper.adopted and house.issue(IN_USE) is None
    # That was the one that waited, and not one more for each time it was asked.
    await house.later(60)
    assert len(zigbee.copies()) == 1


@pytest.mark.parametrize("known", [True, False])
async def test_the_standby_keeps_its_copy_while_it_may_use_the_radio(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any], known: bool) -> None:
    data = {"matter_fabric": None, "adopted": {}, "replaced": {}, "last_slot": [], "zigbee": {"entry_id": ENTRY_ID, "releasing": True}}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": data}
    free = house.hass.loop.create_future()
    house.server.replies["lifeboat/free_radio"] = "radio_in_use" if known else free
    await begin(house)
    await asyncio.sleep(0.05)
    free.set_result("radio_in_use")
    # The key of the network is still there, which the user has to know whatever the reason.
    await until(lambda: (issue := house.issue(ISSUE)) and issue.translation_placeholders == {"reason": "refused: radio_in_use"})
    house.server.replies["lifeboat/free_radio"] = "radio_in_use"
    await house.later(3600)
    free = house.server.replies["lifeboat/free_radio"] = house.hass.loop.create_future()
    asked = len(house.sent("free_radio"))
    await house.later(60)
    assert len(house.sent("free_radio")) == asked + 1
    # Until that has an answer, everything else goes on.
    async with asyncio.timeout(3):
        await house.keeper.reconcile()
    assert house.sent("release_zigbee") == []
    free.set_result({})
    await until(lambda: house.issue(ISSUE) is None)
    assert house.sent("release_zigbee") == [{}] and hass_storage[STORE]["data"]["zigbee"] is None


async def test_a_radio_that_is_not_free_stays_shown_without_a_connection(house: Household, zigbee: Zigbee) -> None:
    """Nothing says that this has changed, and only the next connection can ask."""
    zigbee.device("Lamp", LAMP)
    house.server.replies["lifeboat/free_radio"] = "radio_in_use"
    await house.start()
    await house.server.drop()
    await until(lambda: not house.keeper.link.connected)
    for _ in range(3):
        await house.later(60)
    assert house.issue(IN_USE) and len(house.sent("free_radio")) == 1
    house.server.replies["lifeboat/free_radio"] = {}
    await house.reconnect()
    await until(lambda: len(zigbee.copies()) == 1)
    assert house.issue(IN_USE) is None and len(house.sent("free_radio")) == 2


async def test_the_radio_does_not_wait_for_a_copy_from_before(house: Household, zigbee: Zigbee) -> None:
    """The copy is still being made when the standby is back. The standby gets one command after the other, and the radio comes first."""
    zigbee.device("Lamp", LAMP)
    await house.start()
    made = asyncio.Event()

    async def slowly(*args: Any) -> Any:
        copy = await async_make_copy(*args)
        await made.wait()
        return copy

    free = house.server.replies["lifeboat/free_radio"] = house.hass.loop.create_future()
    with patch("custom_components.lifeboat.zigbee_sharing.async_make_copy", side_effect=slowly) as make:
        await house.later(3600)
        await until(lambda: make.called)
        await house.reconnect()
        await until(lambda: len(house.sent("free_radio")) == 2)
        made.set()
        await asyncio.sleep(0.05)
        assert len(zigbee.copies()) == 1
        free.set_result({})
        await until(lambda: len(zigbee.copies()) == 2)
        await house.keeper.reconcile()
    assert house.keeper.problems == {}


async def test_a_copy_that_did_not_go_out_does_not_count(house: Household, zigbee: Zigbee) -> None:
    """The connection is lost while the copy waits for the radio, so the next one brings it at once."""
    zigbee.device("Lamp", LAMP)
    free = house.server.replies["lifeboat/free_radio"] = house.hass.loop.create_future()
    await begin(house)
    await asyncio.sleep(0.05)
    assert zigbee.copies() == []
    await house.server.drop()
    await until(lambda: not house.keeper.link.connected)
    free.cancel()
    house.server.replies["lifeboat/free_radio"] = {}
    await house.reconnect()
    await until(lambda: len(zigbee.copies()) == 1)
    await house.keeper.reconcile()
    assert house.keeper.problems == {}


async def test_the_standby_gives_the_radio_back_before_it_deletes_its_copy(house: Household, zigbee: Zigbee, hass_storage: dict[str, Any]) -> None:
    data = {"matter_fabric": None, "adopted": {}, "replaced": {}, "last_slot": [], "zigbee": {"entry_id": ENTRY_ID, "releasing": True}}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": data}
    free = house.server.replies["lifeboat/free_radio"] = house.hass.loop.create_future()
    await begin(house)
    await asyncio.sleep(0.05)
    assert house.sent("release_zigbee") == []
    free.set_result({"held": True})
    await until(lambda: house.sent("release_zigbee"))


@pytest.mark.parametrize("at_once", [True, False])
async def test_the_radio_is_taken_back_while_home_assistant_starts(house: Household, zigbee: Zigbee, starts: Starts, at_once: bool) -> None:
    """Everything else waits until all integrations are there, also if the standby lets go of the radio only when it is asked again."""
    zigbee.device("Lamp", LAMP)
    house.hass.set_state(CoreState.starting)
    starts.refused = 1
    await start_zha(zigbee)
    if not at_once:
        house.server.replies["lifeboat/free_radio"] = "radio_in_use"
    await begin(house)
    if not at_once:
        await until(lambda: house.issue(IN_USE))
        house.server.replies["lifeboat/free_radio"] = {}
        zigbee.entry.async_cancel_retry_setup()
        await house.later(60)
    await until(lambda: zigbee.entry.state is ConfigEntryState.LOADED)
    await house.later(1)
    assert starts == [False, True] and house.issue(IN_USE) is None
    assert zigbee.copies() == house.sent("describe") == []
    house.hass.set_state(CoreState.running)
    house.hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await until(lambda: len(zigbee.copies()) == 1)
    await house.keeper.reconcile()
    assert house.keeper.problems == {}


async def test_nothing_is_taken_back_after_lifeboat_has_stopped(house: Household, zigbee: Zigbee, starts: Starts) -> None:
    zigbee.device("Lamp", LAMP)
    zigbee.unload()
    await house.start()
    house.keeper.halt()
    await house.reconnect()
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert house.sent("free_radio") == [{}]
    starts.refused = 1
    await start_zha(zigbee)
    assert starts == [False]
    house.server.replies["lifeboat/free_radio"] = "radio_in_use"
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.issue(IN_USE))
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert house.issue(IN_USE) is None
    asked = len(house.sent("free_radio"))
    await house.later(120)
    assert len(house.sent("free_radio")) == asked


# The takeover test.

TAKEOVER = "lifeboat/test_zigbee_takeover"
COPY = "lifeboat/prepare_zigbee"
NOT_BACK = "ZHA is not running again on this server: see Settings > Devices & services"
NOT_BEGUN = "ZHA was started again on this server before the standby could begin"


def has_failed_tasks(caplog: pytest.LogCaptureFixture) -> bool:
    """Whether something went wrong that nobody has waited for. Python says so once it cleans up."""
    gc.collect()
    return "exception was never retrieved" in caplog.text


def failed(reason: str) -> Any:
    """Expect that the user is told that nothing came of the test, and why."""
    return pytest.raises(HomeAssistantError, check=lambda err: (err.translation_key, err.translation_placeholders) == ("takeover_test_failed", {"reason": reason}))


def refused(reason: str) -> Any:
    """Expect that the user is told why there can be no test now."""
    return pytest.raises(ServiceValidationError, check=lambda err: (err.translation_key, err.translation_placeholders) == ("takeover_test_not_now", {"reason": reason}))


class Stage:
    """What becomes of the radio during a test, in order."""

    def __init__(self, house: Household, zigbee: Zigbee) -> None:
        self.house = house
        self.zigbee = zigbee
        self.steps: list[str] = []
        # When ZHA has stopped, or what goes wrong with that.
        self.unloaded: asyncio.Future[None] | Exception | None = None
        # When it has started again, if that takes long.
        self.started: asyncio.Future[None] | None = None
        # Whether the radio refuses ZHA.
        self.refuses = False
        for command, step in ((COPY, "copy"), (TAKEOVER, "test"), ("lifeboat/free_radio", "free"), ("lifeboat/test", "coverage")):
            self._note(command, step)

    def _note(self, command: str, step: str) -> None:
        reply = self.house.server.replies.get(command, {})

        def noted(message: dict[str, Any]) -> Any:
            self.steps.append(step)
            return reply(message) if callable(reply) else reply

        self.house.server.replies[command] = noted

    def answer(self, reply: Any, command: str = TAKEOVER) -> Any:
        """Have the standby answer that, and return it."""
        self.house.server.replies[command] = reply
        self._note(command, {TAKEOVER: "test", COPY: "copy", "lifeboat/free_radio": "free"}[command])
        return reply

    async def setup_entry(self, _hass: HomeAssistant, _entry: MockConfigEntry) -> None:
        self.steps.append("setup")
        if self.started is not None:
            await self.started
        if self.refuses:
            raise ConfigEntryNotReady
        self.zigbee.wet(True)

    async def unload_entry(self, _hass: HomeAssistant, _entry: MockConfigEntry) -> None:
        self.steps.append("unload")
        if isinstance(self.unloaded, Exception):
            raise self.unloaded
        if self.unloaded is not None:
            await self.unloaded
        self.zigbee.wet(None)

    def begin(self) -> asyncio.Task[dict[str, Any]]:
        """The user runs the action."""
        self.steps.clear()
        return asyncio.create_task(self.house.hass.services.async_call("lifeboat", "test_zigbee_takeover", {}, blocking=True, return_response=True))

    async def under_way(self) -> asyncio.Task[dict[str, Any]]:
        """A test whose answer has not come yet."""
        task = self.begin()
        await until(lambda: "test" in self.steps)
        return task

    @property
    def before_coverage(self) -> list[str]:
        """What happened until the coverage was tested again."""
        return self.steps[: self.steps.index("coverage")] if "coverage" in self.steps else self.steps

    @property
    def is_back(self) -> bool:
        return self.zigbee.entry.state is ConfigEntryState.LOADED


@pytest.fixture
async def radio(house: Household, zigbee: Zigbee) -> AsyncIterator[Stage]:
    """A lamp and a leak sensor are shared, and ZHA can be stopped and started."""
    zigbee.device("Lamp", LAMP)
    zigbee.leak_sensor(on=True)
    stage = Stage(house, zigbee)
    with (
        patch("homeassistant.components.zha.async_setup_entry", stage.setup_entry),
        patch("homeassistant.components.zha.async_unload_entry", stage.unload_entry),
        # Nobody else is at this radio, and the time is real here.
        patch("custom_components.lifeboat.zigbee.RADIO_PAUSE", 0),
    ):
        await house.start()
        await until(lambda: stage.steps.count("coverage") == 2)
        # The answer to the second one can still be on its way.
        await until(lambda: all(device["tested"] for device in house.entry.runtime_data.coverage.devices))
        yield stage


async def test_the_takeover_test(house: Household, zigbee: Zigbee, radio: Stage) -> None:
    coverage = house.entry.runtime_data.coverage
    assert [(device["covered"], device["reason"]) for device in coverage.devices] == [(False, "Run the Zigbee takeover test")] * 2
    answer = radio.answer(house.hass.loop.create_future())
    test = await radio.under_way()
    # The radio is only taken from this server once the standby has a copy as new as can be.
    assert radio.steps == ["copy", "unload", "test"]
    assert zigbee.entry.state is ConfigEntryState.NOT_LOADED
    # If this server restarts now, it starts ZHA as usual.
    assert zigbee.entry.disabled_by is None
    [asked] = house.sent("test_zigbee_takeover")
    # What is left of the 5 minutes, less the minute that the standby has for stopping its ZHA, and 10 seconds for the answer.
    assert 225 < asked["limit"] < 230
    assert sorted((entity["entity_id"], entity["key"]) for entity in asked["entities"]) == [("binary_sensor.sink", f"{SINK}-1-1280"), ("light.lamp", f"{LAMP}-1")]
    # Meanwhile the standby still hears from this server, but there is no run, no copy and no other test.
    beats = len(house.sent("heartbeat"))
    await house.pauses.end()
    await until(lambda: len(house.sent("heartbeat")) == beats + 1)
    for _ in range(3):
        await house.later(40, settle=False)
    house.label(zigbee.device("Other lamp", "00:0d:6f:00:0a:90:69:e8", labeled=False), True)
    await house.later(10, settle=False)
    house.keeper.async_request()
    for plan in coverage._plans.values():
        # The time for the next one has come.
        plan.cancel()
        plan.cancel = None
    coverage._test_due()
    await asyncio.sleep(0.05)
    assert radio.steps == ["copy", "unload", "test"] and not test.done()
    house.is_proven = True
    answer.set_result({"results": {"light.lamp": None, "binary_sensor.sink": None}})
    assert await test == {"devices": [{"name": "Lamp", "ok": True, "reason": None}, {"name": "Sink", "ok": True, "reason": None}]}
    assert radio.is_back
    # What was planned for hours later is tested now.
    await until(lambda: radio.steps.count("coverage") >= 2)
    assert radio.steps[:4] == ["copy", "unload", "test", "setup"]
    await until(lambda: [(device["name"], device["covered"]) for device in coverage.devices] == [("Lamp", True), ("Other lamp", True), ("Sink", True)])
    assert house.issue(IN_USE) is None and "free" not in radio.steps


async def test_zha_that_was_away_for_a_test_is_no_change(house: Household, zigbee: Zigbee, radio: Stage) -> None:
    """The network is what it was. Each copy wears the standby's storage."""
    answer = radio.answer(house.hass.loop.create_future())
    test = await radio.under_way()
    for _ in range(3):
        await house.later(15, settle=False)
    answer.set_result({"results": {}})
    await test
    copies = len(zigbee.copies())
    await house.later(15)
    await zigbee.nothing_more(copies)


async def test_a_takeover_test_is_only_about_zigbee(house: Household, radio: Stage) -> None:
    house.add()
    await house.keeper.reconcile()
    await until(lambda: "matter" in [test["kind"] for test in house.sent("test")])
    house.server.received.clear()
    assert [device["name"] for device in (await radio.begin())["devices"]] == ["Lamp", "Sink"]
    [asked] = house.sent("test_zigbee_takeover")
    assert {entity["entity_id"] for entity in asked["entities"]} == {"light.lamp", "binary_sensor.sink"}
    # Nor does the coverage of anything else have to be looked at again.
    await until(lambda: radio.steps.count("coverage") == 2)
    await asyncio.sleep(0.05)
    assert [test["kind"] for test in house.sent("test")] == ["zha", "zha"]


async def test_a_test_goes_on_without_whoever_began_it(house: Household, radio: Stage) -> None:
    """The user closes the browser. Zigbee is back as soon as the standby has answered."""
    answer = radio.answer(house.hass.loop.create_future())
    test = await radio.under_way()
    test.cancel()
    await asyncio.wait([test])
    assert test.cancelled() and house.keeper.is_testing
    answer.set_result({"results": {}})
    await until(lambda: radio.is_back)
    await until(lambda: not house.keeper.is_testing)


async def test_it_names_what_did_not_answer(house: Household, zigbee: Zigbee, radio: Stage) -> None:
    """By the names that the user knows. What the standby does not mention, or says in a way that this version does not know, has not answered."""
    lamp = zigbee.device("Hall", "00:0d:6f:00:0a:90:69:e8")
    for number in (2, 3, 4):
        zigbee._entity(f"light.hall_{number}", f"00:0d:6f:00:0a:90:69:e8-{number}", lamp)
    names = {"Other": "00:01", "Strange": "00:02", "Even stranger": "00:03"}
    for name, ieee in names.items():
        zigbee.device(name, ieee)
    await house.keeper.reconcile()
    silent, unknown = "The standby got no answer from the device", "The standby could not test the device"
    results = {"light.lamp": None, "binary_sensor.sink": silent, "light.hall": silent, "light.hall_2": None, "light.hall_3": silent, "light.hall_4": "Disabled on the standby: light.hall_4", "light.strange": "", "light.even_stranger": {"later": 1}, "light.unknown": None}
    radio.answer({"results": results, "added_later": 1})
    assert await radio.begin() == {
        "devices": [
            {"name": "Even stranger", "ok": False, "reason": unknown},
            {"name": "Hall", "ok": False, "reason": f"{silent}; Disabled on the standby: light.hall_4"},
            {"name": "Lamp", "ok": True, "reason": None},
            {"name": "Other", "ok": False, "reason": unknown},
            {"name": "Sink", "ok": False, "reason": silent},
            {"name": "Strange", "ok": False, "reason": unknown},
        ]
    }
    assert radio.is_back


async def test_devices_with_the_same_name_are_listed_with_their_areas(house: Household, zigbee: Zigbee, radio: Stage) -> None:
    """As on the standby's page. The first one has no area."""
    areas = ar.async_get(house.hass)
    for ieee, area in (("00:01", "Kitchen"), ("00:02", "Attic")):
        zigbee.device("Lamp", ieee, area_id=areas.async_create(area).id)
    zigbee.device("Desk lamp", "00:03", area_id=areas.async_create("Office").id)
    await house.keeper.reconcile()
    assert [device["name"] for device in (await radio.begin())["devices"]] == ["Desk lamp", "Lamp", "Lamp (Attic)", "Lamp (Kitchen)", "Sink"]


@pytest.mark.parametrize("reply", [{}, {"results": None}, {"results": ["light.lamp"]}])
async def test_an_answer_without_results_is_no_success(house: Household, radio: Stage, reply: dict[str, Any]) -> None:
    radio.answer(reply)
    assert {device["ok"] for device in (await radio.begin())["devices"]} == {False}
    assert radio.is_back


@pytest.mark.parametrize("trouble", ["standby_disappears", "standby_hangs", "standby_refuses", "action_cancelled", "lifeboat_unloaded", "lifeboat_reloaded_offline"])
async def test_the_primary_has_its_radio_back_after_5_minutes(house: Household, zigbee: Zigbee, radio: Stage, trouble: str) -> None:
    """Whatever the standby does, and whatever becomes of the action and of Lifeboat."""
    unload = house.hass.config_entries.async_unload
    radio.answer(None)
    reason = None
    match trouble:
        case "standby_disappears":
            radio.answer(lambda _message: house.server.drop())
            reason = "The connection to the standby was lost"
        case "standby_hangs":
            reason = "The standby did not answer in time"
        case "standby_refuses":
            # Both the test and to let go. Without the second, there is nothing to wait for.
            radio.answer("radio_in_use")
            radio.answer("radio_in_use", "lifeboat/free_radio")
            reason = "refused: radio_in_use"
    test = await radio.under_way()
    match trouble:
        case "standby_disappears":
            await until(lambda: not house.keeper.link.connected)
        case "standby_refuses":
            await until(lambda: house.issue(IN_USE))
        case "action_cancelled":
            test.cancel()
            await asyncio.wait([test])
        case "lifeboat_unloaded":
            assert await unload(house.entry.entry_id)
            reason = "Lifeboat was stopped"
        case "lifeboat_reloaded_offline":
            await house.server.close()
            assert await house.hass.config_entries.async_reload(house.entry.entry_id)
            reason = "Lifeboat was stopped"
    await house.later(295, settle=False)
    assert zigbee.entry.state is ConfigEntryState.NOT_LOADED and "setup" not in radio.steps
    await house.later(301, settle=False)
    await until(lambda: radio.is_back)
    assert radio.steps.count("setup") == 1
    if trouble != "action_cancelled":
        with failed(reason):
            await test
    # The next one is not in the way of anything that this one has left.
    if trouble in ("standby_hangs", "action_cancelled"):
        await until(lambda: not house.keeper.is_testing)
        radio.answer({"results": {}})
        await radio.begin()
        assert radio.is_back
    await house.later(301)
    assert radio.steps.count("setup") == 1


@pytest.mark.parametrize("trouble", ["refuses", "is older", "is starting", "reconnects", "unexpected"])
async def test_the_primary_takes_its_radio_back_at_once_if_it_can(house: Household, zigbee: Zigbee, radio: Stage, trouble: str, caplog: pytest.LogCaptureFixture) -> None:
    """Once the standby says that it does not have it."""
    failing = nullcontext()
    match trouble:
        case "refuses":
            radio.answer("zigbee_failed")
            reason = "refused: zigbee_failed"
        case "is older":
            radio.answer("unknown_command")
            reason = REASON_UPDATE
        case "is starting":
            radio.answer("not_ready")
            reason = "refused: not_ready"
        case "reconnects":
            radio.answer(lambda _message: house.server.drop())
            reason = "The connection to the standby was lost"
        case "unexpected":
            failing = patch("custom_components.lifeboat.zigbee_sharing.ZigbeeSharing._report", side_effect=ValueError("broken"))
            reason = "Unexpected error, see the log"
    with failing:
        test = await radio.under_way()
        if trouble == "reconnects":
            # The pause until the next attempt, not the one between two heartbeats, which the lost connection is about to end.
            await until(lambda: not house.keeper.link.connected and house.pauses.lengths[-1:] == [5])
            assert not radio.is_back
            await house.pauses.end()
        with failed(reason):
            await test
    assert radio.is_back
    if trouble != "unexpected":
        # Asked again, to be sure.
        assert radio.steps.index("free") < radio.steps.index("setup")
    assert house.issue(IN_USE) is None
    await house.later(301)
    assert radio.steps.count("setup") == 1


@pytest.mark.parametrize(("code", "reason"), [("busy", "refused: busy"), ("zigbee_failed", "refused: zigbee_failed"), ("unknown_command", REASON_UPDATE)])
async def test_no_test_without_a_new_copy(house: Household, zigbee: Zigbee, radio: Stage, code: str, reason: str) -> None:
    """The standby would take over a network that is out of date, and ZHA here would have stopped for nothing."""
    radio.answer(code, COPY)
    with failed(reason):
        await radio.begin()
    assert radio.before_coverage == ["copy"] and radio.is_back
    assert not house.keeper.is_testing


@pytest.mark.parametrize("trouble", ["starting", "no connection", "another test", "the standby may have the radio", "ZHA is not running", "plugged in", "nothing labeled", "not started yet"])
async def test_no_test_without_a_connection_or_during_another(house: Household, zigbee: Zigbee, radio: Stage, trouble: str) -> None:
    """The user is told before anything happens."""
    other = None
    match trouble:
        case "starting":
            # Much is not loaded yet, and ZHA is only just getting the radio.
            house.hass.set_state(CoreState.starting)
            reason = "Home Assistant is still starting on this server"
        case "no connection":
            await house.server.drop()
            await until(lambda: not house.keeper.link.connected)
            reason = "Not connected to the standby"
        case "another test":
            answer = radio.answer(house.hass.loop.create_future())
            other = await radio.under_way()
            reason = "Another test is running"
        case "the standby may have the radio":
            radio.answer("radio_in_use", "lifeboat/free_radio")
            await house.reconnect()
            await until(lambda: house.issue(IN_USE))
            reason = "refused: radio_in_use"
        case "ZHA is not running":
            zigbee.unload()
            reason = "ZHA, Home Assistant's Zigbee integration, is not running on this server"
        case "plugged in":
            zigbee.change(data=path("/dev/ttyUSB0"))
            reason = PLUGGED_IN
        case "nothing labeled":
            for target in house.keeper.targets:
                house.label(target.device_id, False)
            await house.keeper.reconcile()
            reason = "No Zigbee device has the label"
        case "not started yet":
            house.keeper.targets = None
            reason = "No Zigbee device has the label"
    steps = [] if other is None else list(radio.steps)
    task = radio.begin()
    with refused(reason):
        await task
    assert "copy" not in radio.steps and "unload" not in radio.steps and "test" not in radio.steps
    house.hass.set_state(CoreState.running)
    if other is not None:
        assert steps == ["copy", "unload", "test"]
        answer.set_result({"results": {}})
        await other
        assert radio.is_back


@pytest.mark.parametrize("trouble", ["refuses", "disappears"])
async def test_no_test_if_the_standby_does_not_say_hello(house: Household, zigbee: Zigbee, radio: Stage, trouble: str) -> None:
    """It would refuse the test, or never hear of it, and Zigbee would be away for nothing."""
    house.server.replies["lifeboat/hello"] = "not_standby" if trouble == "refuses" else lambda _message: house.server.drop()
    with failed("refused: not_standby" if trouble == "refuses" else "The connection to the standby was lost"):
        await radio.begin()
    assert radio.before_coverage == ["copy"] and radio.is_back


async def test_a_zha_that_stops_during_the_copy(house: Household, zigbee: Zigbee, radio: Stage) -> None:
    """A copy can take the standby minutes."""
    copied = radio.answer(house.hass.loop.create_future(), COPY)
    test = radio.begin()
    await until(lambda: "copy" in radio.steps)
    zigbee.unload()
    copied.set_result({})
    with failed("ZHA, Home Assistant's Zigbee integration, is not running on this server"):
        await test
    assert radio.before_coverage == ["copy"]
    zigbee.load()


@pytest.mark.parametrize("change", ["connection", "label", "ZHA"])
async def test_what_changes_while_a_test_waits(house: Household, zigbee: Zigbee, radio: Stage, change: str) -> None:
    """Something else is still being shared, which can take minutes."""
    async with house.keeper._lock:
        test = radio.begin()
        await until(lambda: house.keeper.is_testing)
        match change:
            case "connection":
                await house.server.drop()
                await until(lambda: not house.keeper.link.connected)
                reason = "Not connected to the standby"
            case "label":
                for target in house.keeper.targets:
                    house.label(target.device_id, False)
                reason = "No Zigbee device has the label"
            case "ZHA":
                zigbee.unload()
                reason = "ZHA, Home Assistant's Zigbee integration, is not running on this server"
    with failed(reason):
        await test
    assert radio.before_coverage == []
    if change == "ZHA":
        zigbee.load()


async def test_a_zha_that_does_not_stop_is_not_taken_over(house: Household, zigbee: Zigbee, radio: Stage) -> None:
    """It may still use the radio, and Home Assistant cannot start it again without a restart."""
    radio.unloaded = ValueError("broken")
    with failed("ZHA could not be stopped on this server: restart Home Assistant"):
        await radio.begin()
    assert radio.before_coverage == ["copy", "unload"]
    assert zigbee.entry.state is ConfigEntryState.FAILED_UNLOAD
    zigbee.load()


async def test_a_zha_that_stops_too_slowly_is_started_again(house: Household, zigbee: Zigbee, radio: Stage, caplog: pytest.LogCaptureFixture) -> None:
    """The 5 minutes are over before the standby could begin."""
    radio.unloaded = house.hass.loop.create_future()
    test = radio.begin()
    await until(lambda: "unload" in radio.steps)
    await house.later(301, settle=False)
    radio.unloaded.set_result(None)
    with failed(NOT_BEGUN):
        await test
    assert radio.before_coverage == ["copy", "unload", "setup"] and radio.is_back
    assert not has_failed_tasks(caplog)


@pytest.mark.parametrize("comes_back", [False, True])
async def test_a_connection_that_is_lost_while_zha_stops(house: Household, radio: Stage, comes_back: bool) -> None:
    """The standby is not asked to begin, so there is nothing to wait for."""
    radio.unloaded = house.hass.loop.create_future()
    test = radio.begin()
    await until(lambda: "unload" in radio.steps)
    if comes_back:
        # First of all, the standby has to let go of the radio.
        freed = radio.answer(house.hass.loop.create_future(), "lifeboat/free_radio")
        await house.reconnect()
        await until(lambda: "free" in radio.steps)
    else:
        await house.server.drop()
        await until(lambda: not house.keeper.link.connected)
    radio.unloaded.set_result(None)
    if comes_back:
        await asyncio.sleep(0.05)
        assert "test" not in radio.steps
        freed.set_result({})
    with failed(NOT_BEGUN if comes_back else "Not connected to the standby"):
        await test
    assert "test" not in radio.steps and radio.is_back


async def test_a_zha_that_stops_while_lifeboat_is_unloaded(house: Household, radio: Stage) -> None:
    """Home Assistant could never start it again if that was interrupted."""
    radio.unloaded = house.hass.loop.create_future()
    test = radio.begin()
    await until(lambda: "unload" in radio.steps)
    unloading = asyncio.create_task(house.hass.config_entries.async_unload(house.entry.entry_id))
    with failed("Lifeboat was stopped"):
        await test
    radio.unloaded.set_result(None)
    assert await unloading
    await house.later(301)
    assert radio.is_back


async def test_a_zha_that_does_not_start_again_is_not_waited_for_forever(house: Household, zigbee: Zigbee, radio: Stage) -> None:
    """Everything else that Lifeboat shares would wait with it."""
    radio.started = house.hass.loop.create_future()
    test = radio.begin()
    await until(lambda: "setup" in radio.steps)
    await house.later(415, settle=False)
    assert not test.done()
    await house.later(421, settle=False)
    assert (await test)["warning"] == NOT_BACK
    assert zigbee.entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    radio.started.set_result(None)
    await until(lambda: radio.is_back)


@pytest.mark.parametrize("change", ["disabled", "deleted", "set up", "shutting down", "waiting while shutting down"])
async def test_what_the_user_does_to_zha_during_a_test_counts(house: Household, zigbee: Zigbee, radio: Stage, change: str, caplog: pytest.LogCaptureFixture) -> None:
    answer = radio.answer(house.hass.loop.create_future())
    test = await radio.under_way()
    entries = house.hass.config_entries
    match change:
        case "disabled":
            await entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)
        case "deleted":
            await entries.async_remove(ENTRY_ID)
        case "set up":
            assert await entries.async_setup(ENTRY_ID)
        case "shutting down":
            house.hass.set_state(CoreState.stopping)
        case "waiting while shutting down":
            await house.later(121, settle=False)
            radio.refuses = True
            assert not await entries.async_setup(ENTRY_ID)
            house.hass.set_state(CoreState.stopping)
    answer.set_result({"results": {}})
    await test
    assert radio.steps.count("setup") == (1 if change in ("set up", "waiting while shutting down") else 0)
    assert not has_failed_tasks(caplog)
    house.hass.set_state(CoreState.running)
    if radio.refuses:
        await entries.async_unload(ENTRY_ID)


async def test_a_zha_that_waits_for_the_radio_gets_it_after_the_test(house: Household, zigbee: Zigbee, radio: Stage) -> None:
    """Somebody has started it during the test, and by now Home Assistant would wait for minutes until the next try."""
    # Lifeboat only starts a waiting ZHA by itself in the first 2 minutes of a connection.
    await house.later(121)
    answer = radio.answer(house.hass.loop.create_future())
    test = await radio.under_way()
    radio.refuses = True
    assert not await house.hass.config_entries.async_setup(ENTRY_ID)
    assert zigbee.entry.state is ConfigEntryState.SETUP_RETRY
    radio.refuses = False
    answer.set_result({"results": {"light.lamp": None, "binary_sensor.sink": None}})
    # ZHA is back by the time of the answer.
    assert "warning" not in await test
    assert radio.is_back and radio.steps.count("setup") == 2


@pytest.mark.parametrize("fails", [False, True])
async def test_the_user_is_told_if_zha_is_not_back(house: Household, zigbee: Zigbee, radio: Stage, fails: bool) -> None:
    """Whatever the test has shown: nothing in the house works over Zigbee meanwhile."""
    radio.answer("zigbee_failed" if fails else {"results": {"light.lamp": None, "binary_sensor.sink": None}})
    radio.refuses = True
    if fails:
        with failed(f"refused: zigbee_failed; {NOT_BACK}"):
            await radio.begin()
    else:
        assert await radio.begin() == {"warning": NOT_BACK, "devices": [{"name": name, "ok": True, "reason": None} for name in ("Lamp", "Sink")]}
    assert zigbee.entry.state is ConfigEntryState.SETUP_RETRY
    await house.hass.config_entries.async_unload(ENTRY_ID)


async def test_a_zha_that_the_user_stops_after_a_test_stays_stopped(house: Household, radio: Stage) -> None:
    """The standby says at each connection that it does not have the radio."""
    await radio.begin()
    assert radio.is_back
    assert await house.hass.config_entries.async_unload(ENTRY_ID)
    await house.reconnect()
    await until(lambda: "free" in radio.steps)
    await asyncio.sleep(0.05)
    assert not radio.is_back


async def test_only_an_administrator_can_test(house: Household, radio: Stage, hass_read_only_user: MockUser) -> None:
    radio.steps.clear()
    with pytest.raises(Unauthorized):
        await house.hass.services.async_call("lifeboat", "test_zigbee_takeover", {}, blocking=True, context=Context(user_id=hass_read_only_user.id))
    assert radio.steps == []
    # The result is for whoever wants it.
    await house.hass.services.async_call("lifeboat", "test_zigbee_takeover", {}, blocking=True)
    assert "test" in radio.steps


async def test_a_standby_has_no_test_action(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    with pytest.raises(ServiceValidationError, match="not running as the primary"):
        await hass.services.async_call("lifeboat", "test_zigbee_takeover", {}, blocking=True)


# What the standby registers before its ZHA has ever run.

GROUP = f"{ENTRY_ID}_group_0x0002"
WALL = "00:12:4b:00:0a:0b:0c:0d"


def entity(entity_id: str, key: str, **fields: Any) -> dict[str, Any]:
    """An entity as the primary describes it."""
    return {"key": key, "platform": "zha", "entity_id": entity_id, "name": None, "icon": None, "show": True, "original_name": None, "original_device_class": None, "has_entity_name": True, "entity_category": None, **fields}


SINK_ITEM = {
    "kind": "zha",
    "standby_ref": [f"{SINK}-1-1", f"{SINK}-1-1280"],
    "name": "Kitchen Sink",
    "area": "Kitchen",
    "identifiers": [["zha", SINK]],
    "connections": [["zigbee", SINK]],
    "manufacturer": "LUMI",
    "model": "lumi.sensor_wleak.aq1",
    "entities": [
        entity("binary_sensor.kitchen_sink_water", f"{SINK}-1-1280", name="Water", icon="mdi:water", original_name="Moisture", original_device_class="moisture", device_class="moisture"),
        entity("sensor.kitchen_sink_battery", f"{SINK}-1-1", show=False, original_name="Battery", original_device_class="battery", entity_category="diagnostic"),
    ],
}
LIGHTS_ITEM = {
    "kind": "zha",
    "standby_ref": ["light_zha_group_0x0002"],
    "name": "Cabinet Lights",
    "area": None,
    "identifiers": [["zha", GROUP]],
    "connections": [],
    "manufacturer": "Zigbee",
    "model": "Group",
    "entities": [entity("light.cabinet_lights", "light_zha_group_0x0002")],
}
WALL_REFS = [f"{WALL}-1", f"{WALL}-2"]
WALL_DEVICE = {"identifiers": [["zha", WALL]], "connections": [["zigbee", WALL]], "manufacturer": "Aqara", "model": "Wall switch"}
CHANNEL_ITEM = {
    "kind": "zha",
    "standby_ref": WALL_REFS,
    "name": "Counter",
    "area": "Kitchen",
    "identifiers": [["zha", f"{WALL}-2"]],
    "parent": {**WALL_DEVICE, "name": "Wall", "area": None},
    "entities": [entity("light.counter", f"{WALL}-2")],
}
WALL_ITEM = {"kind": "zha", "standby_ref": WALL_REFS, "name": "Wall", "area": None, **WALL_DEVICE, "entities": [entity("light.wall", f"{WALL}-1")]}


async def test_the_primary_describes_what_the_standby_has_to_register(house: Household, zigbee: Zigbee) -> None:
    home = house.home
    kitchen = {"area_id": ar.async_get(house.hass).async_create("Kitchen").id}

    def register(item: dict[str, Any], **changes: Any) -> str:
        """Fill the primary's registries with what is described like this."""
        fields = {"config_entry_id": ENTRY_ID, "identifiers": {tuple(pair) for pair in item["identifiers"]}}
        if "parent" in item:
            [parent] = item["parent"]["identifiers"]
            parent_id = home.devices.async_get_device_by_identifier(tuple(parent), ENTRY_ID).id
            device = home.devices.async_get_or_create_child(**fields, parent_device_id=parent_id, name="Channel 2")
            home.devices.async_update_child_device(device.id, name_by_user=item["name"], **changes)
        else:
            device = home.devices.async_get_or_create(**fields, connections={tuple(pair) for pair in item["connections"]}, manufacturer=item["manufacturer"], model=item["model"], name="As ZHA names it")
            home.devices.async_update_device(device.id, name_by_user=item["name"], **changes)
        for described in item["entities"]:
            domain, object_id = described["entity_id"].split(".")
            category = described["entity_category"] and EntityCategory(described["entity_category"])
            original = {name: described[name] for name in ("original_name", "original_device_class", "has_entity_name")}
            home.entities.async_get_or_create(domain, "zha", described["key"], suggested_object_id=object_id, device_id=device.id, config_entry=zigbee.entry, entity_category=category, **original)
            home.entities.async_update_entity(described["entity_id"], name=described["name"], icon=described["icon"])
        return device.id

    labeled = {"labels": {home.label}}
    register(SINK_ITEM, **labeled, **kitchen)
    register(LIGHTS_ITEM, **labeled)
    register(WALL_ITEM, **labeled)
    register(CHANNEL_ITEM, **kitchen)
    await house.start()
    items = {item["name"]: item for item in house.sent("describe")[-1]["devices"]}
    assert items == {"Kitchen Sink": SINK_ITEM, "Cabinet Lights": LIGHTS_ITEM, "Wall": WALL_ITEM, "Counter": CHANNEL_ITEM}


@pytest.fixture
async def prepared(hass: HomeAssistant, standby: MockConfigEntry) -> MockConfigEntry:
    """The standby's disabled ZHA entry, as the first copy of the network creates it. None of its devices are registered."""
    entry = MockConfigEntry(domain="zha", source="lifeboat", entry_id=ENTRY_ID, title="SLZB-06M", data=DATA, version=5, minor_version=2, disabled_by=ConfigEntryDisabler.USER)
    entry.add_to_hass(hass)
    await standby.runtime_data.async_set_zigbee(ZigbeeRecord(ENTRY_ID, 5.0))
    return entry


async def described(primary, *items: dict[str, Any]) -> list[str]:
    """What the standby says is missing."""
    reply = await primary("lifeboat/describe", devices=list(items))
    assert reply["success"], reply
    return reply["result"]["missing"]


async def test_the_standby_registers_what_does_not_exist_yet(hass: HomeAssistant, primary, standby: MockConfigEntry, prepared: MockConfigEntry) -> None:
    devices, entities = dr.async_get(hass), er.async_get(hass)
    assert await described(primary, SINK_ITEM) == []
    water, battery = entities.async_get("binary_sensor.kitchen_sink_water"), entities.async_get("sensor.kitchen_sink_battery")
    assert (water.platform, water.unique_id, water.config_entry_id, water.name, water.icon) == ("zha", f"{SINK}-1-1280", ENTRY_ID, "Water", "mdi:water")
    assert (water.original_name, water.original_device_class, water.has_entity_name, water.entity_category) == ("Moisture", "moisture", True, None)
    assert (battery.unique_id, battery.entity_category, battery.name) == (f"{SINK}-1-1", EntityCategory.DIAGNOSTIC, None)
    device = devices.async_get(water.device_id)
    assert battery.device_id == device.id
    assert (device.config_entry_id, device.identifiers, device.connections) == (ENTRY_ID, {("zha", SINK)}, {("zigbee", SINK)})
    # Under "by user", because its integration has a name of its own for it.
    assert (device.manufacturer, device.model, device.name_by_user, area_name(hass, device.area_id)) == ("LUMI", "lumi.sensor_wleak.aq1", "Kitchen Sink", "Kitchen")
    assert (device.disabled_by, water.disabled_by, battery.disabled_by) == (dr.DeviceEntryDisabler.CONFIG_ENTRY, *[er.RegistryEntryDisabler.CONFIG_ENTRY] * 2)
    assert standby.runtime_data.shown == ["binary_sensor.kitchen_sink_water"]

    changes: list[str] = []

    @callback
    def changed(event: Any) -> None:
        changes.append(event.event_type)

    for event_type in (er.EVENT_ENTITY_REGISTRY_UPDATED, dr.EVENT_DEVICE_REGISTRY_UPDATED):
        hass.bus.async_listen(event_type, changed)
    assert await described(primary, SINK_ITEM) == []
    assert changes == []

    # An outage.
    with patch.object(hass.config_entries, "async_reload"):
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, None)
        await hass.async_block_till_done()
    assert not devices.async_get(device.id).disabled
    assert not entities.async_get("binary_sensor.kitchen_sink_water").disabled and not entities.async_get("sensor.kitchen_sink_battery").disabled


def area_name(hass: HomeAssistant, area_id: str | None) -> str | None:
    return ar.async_get(hass).async_get_area(area_id).name if area_id else None


@pytest.mark.parametrize("items", [(WALL_ITEM, CHANNEL_ITEM, LIGHTS_ITEM), (LIGHTS_ITEM, CHANNEL_ITEM, WALL_ITEM), (LIGHTS_ITEM, CHANNEL_ITEM)], ids=["the parent first", "the child first", "no entity on the parent"])
async def test_groups_and_child_devices_are_registered(hass: HomeAssistant, primary, standby: MockConfigEntry, prepared: MockConfigEntry, items: tuple[dict[str, Any], ...]) -> None:
    devices, entities = dr.async_get(hass), er.async_get(hass)
    for _ in range(2):
        assert await described(primary, *items) == []
    group = devices.async_get_device_by_identifier(("zha", GROUP), ENTRY_ID)
    assert (group.manufacturer, group.model, group.name_by_user) == ("Zigbee", "Group", "Cabinet Lights")
    assert entities.async_get("light.cabinet_lights").device_id == group.id
    parent = devices.async_get_device_by_identifier(("zha", WALL), ENTRY_ID)
    assert (parent.connections, parent.manufacturer, parent.model, parent.name_by_user) == ({("zigbee", WALL)}, "Aqara", "Wall switch", "Wall")
    child = devices.async_get_child_device_by_identifier(("zha", f"{WALL}-2"), ENTRY_ID)
    assert (child.parent_device_id, child.name_by_user, area_name(hass, child.area_id)) == (parent.id, "Counter", "Kitchen")
    assert entities.async_get("light.counter").device_id == child.id
    assert (WALL_ITEM in items) == (entities.async_get("light.wall") is not None)
    assert all(device.disabled for device in (group, parent, child))


async def test_nothing_is_registered_without_lifeboats_entry(hass: HomeAssistant, primary, standby: MockConfigEntry) -> None:
    """The user's own ZHA must not get the primary's devices."""
    missing = ["binary_sensor.kitchen_sink_water", "sensor.kitchen_sink_battery"]
    assert await described(primary, SINK_ITEM) == missing
    # On a standby that was set up from a backup of the primary, it even has the same ID.
    MockConfigEntry(domain="zha", entry_id=ENTRY_ID, data=DATA).add_to_hass(hass)
    await standby.runtime_data.async_set_zigbee(ZigbeeRecord(ENTRY_ID, 5.0))
    assert await described(primary, SINK_ITEM) == missing
    assert dr.async_entries_for_config_entry(dr.async_get(hass), ENTRY_ID) == [] and standby.runtime_data.shown == []


async def test_what_cannot_be_registered_is_missing(hass: HomeAssistant, primary, prepared: MockConfigEntry) -> None:
    bad = {**SINK_ITEM, "entities": [None, {**SINK_ITEM["entities"][1], "original_name": 5}, SINK_ITEM["entities"][0]]}
    assert await described(primary, bad) == ["sensor.kitchen_sink_battery"]
    assert er.async_get(hass).async_get("binary_sensor.kitchen_sink_water")
    # From a version that has other categories.
    assert await described(primary, {**LIGHTS_ITEM, "entities": [entity("light.cabinet_lights", "light_zha_group_0x0002", entity_category="added_later")]}) == []
    assert await described(primary, {**WALL_ITEM, "identifiers": "added later"}) == ["light.wall"]
    # A version before this one did not say anything about the device.
    assert await described(primary, {name: value for name, value in WALL_ITEM.items() if name not in WALL_DEVICE}) == ["light.wall"]
