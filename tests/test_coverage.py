"""Tests for telling which of the labeled devices would work from the standby."""

# A fixture is imported, and then named again as a parameter.
# ruff: noqa: F401, F811

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_CALL_SERVICE, EVENT_HOMEASSISTANT_STARTED, EVENT_STATE_CHANGED
from homeassistant.core import CoreState, Event, HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.device_registry import DeviceEntryDisabler, async_config_entry_disabled_by_changed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.issue_registry import IssueSeverity
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.const import DOMAIN
from custom_components.lifeboat.link import StandbyLink

from .fake_matter import CODE
from .fake_standby import until
from .household import Household
from .test_homekit import STANDBY
from .test_homekit_sharing import HomeKit, homekit
from .test_keeper import add_bridge, bring_back, recreate_label
from .test_zigbee_sharing import LAMP, Zigbee, zigbee

STORE = "lifeboat.coverage"
SENSOR = "sensor.lifeboat_coverage"
MINUTES = 60
HOURS = 3600
DAY = 86400
START = datetime(2026, 12, 24, 9, 30, tzinfo=UTC).timestamp()

LIVE = {"ok": True, "evidence": "live", "confirmed": ["lock.lock"]}
SILENT = {"ok": False, "evidence": "live", "reason": "The standby got no answer from the device"}
UNTESTED = "Not tested yet"
OLD = "The last successful test is more than 48 hours old"
CHANGED = "Changed since the last successful test"
NO_LOCK = "The standby does not have lock.lock"
NOT_SHOWN = "Not on the standby's page: lock.lock"
OLD_COPY = "The standby's copy of the Zigbee network is out of date"
NOT_PROVEN = "Run the Zigbee takeover test"
NO_MATTER = "Matter is not running on the standby"
KEPT_DISABLED = "Still shared with the standby: it is disabled on this server"
DISABLED = "Disabled on this server"


class Clock:
    """The primary's wall clock."""

    def __init__(self, house: Household) -> None:
        self.now = START
        self.house = house

    async def advance(self, seconds: float) -> None:
        """Let time pass, on this clock and for the timers. Those count from when they were set, so one call has to reach them."""
        self.now += seconds
        await self.house.later(seconds)


@pytest.fixture
def clock(house: Household):
    clock = Clock(house)
    with patch("custom_components.lifeboat.coverage.wall_time", lambda: clock.now), patch("custom_components.lifeboat.zigbee.wall_time", lambda: clock.now):
        yield clock


def asked(house: Household) -> list[dict[str, Any]]:
    return house.sent("test")


def state(house: Household) -> State:
    return house.hass.states.get(SENSOR)


def row(house: Household, name: str = "The lock") -> dict[str, Any]:
    """What the sensor says about a device."""
    return next(row for row in state(house).attributes["devices"] if row["name"] == name)


def verdict(house: Household, name: str = "The lock") -> tuple[bool, str | None]:
    return row(house, name)["covered"], row(house, name)["reason"]


def covered(name: str, evidence: str = "live", tested: float = START) -> dict[str, Any]:
    return {"name": name, "covered": True, "evidence": evidence, "reason": None, "tested": datetime.fromtimestamp(tested, UTC).isoformat()}


def answer(house: Household, reply: Any) -> None:
    house.server.replies["lifeboat/test"] = reply


async def start_covered(house: Household) -> str:
    """Start with one device that passes its first test."""
    lock = house.add()
    await house.start()
    await until(lambda: verdict(house) == (True, None))
    return lock


async def go_offline(house: Household) -> None:
    await house.server.drop()
    await until(lambda: not house.entry.runtime_data.link.connected)


async def restart(house: Household, *, offline: bool = False) -> None:
    """Start the primary anew, with or without a standby that answers."""
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    house.server.silent_auth = offline
    if not offline:
        await house.start()
        return
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await house.hass.async_block_till_done()
    await house.keeper.reconcile()
    assert not house.entry.runtime_data.link.connected


def capture_verdicts(house: Household) -> list[str]:
    """Every state of the sensor from now on."""
    states: list[str] = []
    house.hass.bus.async_listen(EVENT_STATE_CHANGED, lambda event: states.append(event.data["new_state"].state) if event.data["entity_id"] == SENSOR else None)
    return states


def add_plug(house: Household, **kwargs: Any) -> str:
    device_id = house.home.device("mqtt", "plug", labeled=True, name_by_user="Kettle", **kwargs)
    house.home.entity("switch.plug", "mqtt", device_id)
    house.home.entity("sensor.power", "mqtt", device_id)
    return device_id


@pytest.fixture
def mqtt(hass: HomeAssistant, house: Household):
    entry = house.home.entry("mqtt")
    entry.mock_state(hass, ConfigEntryState.LOADED)
    yield entry
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_the_sensor_shows_what_the_tests_found(house: Household, clock: Clock, mqtt: MockConfigEntry) -> None:
    calls: list[Event] = []
    house.hass.bus.async_listen(EVENT_CALL_SERVICE, calls.append)
    lock = house.add()
    add_plug(house)
    house.home.entity("light.bulb", "hue", house.home.device("hue", "bulb", labeled=True, name_by_user="Bulb"))
    await house.start()
    await until(lambda: state(house).state == "2")
    assert state(house).attributes["total"] == 3
    assert state(house).attributes["devices"] == [
        {"name": "Bulb", "covered": False, "evidence": None, "reason": "hue devices are not supported", "tested": None},
        covered("Kettle", "mirrored"),
        covered("The lock"),
    ]
    # Nothing but reading happens, and only on the standby.
    assert sorted(asked(house), key=lambda test: test["kind"]) == [
        {"kind": "matter", "standby_ref": ["7"], "entities": [{"key": "lock", "entity_id": "lock.lock"}], **house.identity(lock)},
        {"kind": "mqtt", "standby_ref": ["plug", "power"], "entities": [{"key": "plug", "entity_id": "switch.plug"}]},
    ]
    assert calls == []
    done = list(house.client.calls)
    await clock.advance(DAY + 1)
    await until(lambda: len(asked(house)) == 4)
    assert not {name for name, *_ in house.client.calls[len(done) :]} - {"read_attribute", "get_matter_fabrics"}


async def test_the_sensor_keeps_its_id_whatever_the_language(house: Household) -> None:
    house.hass.config.language = "de"
    await house.start()
    entry = er.async_get(house.hass).async_get(SENSOR)
    assert entry.unique_id == f"{house.entry.entry_id}_coverage"
    assert (state(house).state, state(house).attributes["total"], state(house).attributes["devices"]) == ("0", 0, [])


async def test_the_sensor_says_nothing_before_the_labels_have_been_looked_at(house: Household) -> None:
    house.add()
    with patch("custom_components.lifeboat.keeper.Keeper.async_request"):
        assert await house.hass.config_entries.async_setup(house.entry.entry_id)
        await house.hass.async_block_till_done()
    assert state(house).state == "unknown"


async def test_the_sensor_only_changes_with_what_it_shows(house: Household, clock: Clock) -> None:
    await start_covered(house)
    changes: list[Event] = []
    house.hass.bus.async_listen(EVENT_STATE_CHANGED, changes.append)
    reported = state(house).last_reported
    clock.now += 5
    await house.keeper.reconcile()
    house.home.device("hue", "unlabeled")
    await house.keeper.reconcile()
    assert (changes, state(house).last_reported) == ([], reported)
    assert len(asked(house)) == 1


async def test_a_device_that_is_not_shared_counts_as_not_covered(house: Household) -> None:
    house.add("lock", {1: "a", 2: "b", 3: "noir", 4: "c", 5: "d"})
    house.home.entity("light.strip", "wled", house.home.device("wled", "strip", labeled=True, name_by_user="Strip"))
    house.home.entity("switch.fan", "demo", labeled=True, original_name="Fan")
    await house.start()
    assert (state(house).state, state(house).attributes["total"]) == ("0", 3)
    assert verdict(house) == (False, "No pairing slot is free: remove a controller you no longer use from the device")
    assert verdict(house, "Strip") == (False, "This server has no connection to the device yet")
    # One without a device goes by its own name.
    assert verdict(house, "Fan") == (False, "demo devices are not supported")
    assert asked(house) == []


async def test_the_sensor_does_not_wait_for_a_pairing(house: Household) -> None:
    await start_covered(house)
    house.add("door")
    pair = house.server.replies["lifeboat/adopt_matter"]
    paired = asyncio.get_running_loop().create_future()
    house.server.replies["lifeboat/adopt_matter"] = paired
    run = asyncio.create_task(house.keeper.reconcile())
    await until(lambda: len(house.sent("adopt_matter")) == 2)
    assert (state(house).state, state(house).attributes["total"]) == ("1", 2)
    assert verdict(house, "The door") == (False, "Waiting to be paired")
    paired.set_result(pair({"token": CODE}))
    await run
    await until(lambda: state(house).state == "2")


async def test_the_sensor_does_not_wait_for_a_pairing_when_home_assistant_starts(house: Household) -> None:
    await start_covered(house)
    house.add("door")
    house.server.replies["lifeboat/adopt_matter"] = "matter_failed"
    await house.keeper.reconcile()
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    # The standby is connected before the first run, and nothing has changed since the last one, so nothing is recorded.
    house.server.replies["lifeboat/adopt_matter"] = None
    house.hass.set_state(CoreState.starting)
    await house.start()
    assert state(house).state == "unknown"
    house.hass.set_state(CoreState.running)
    house.hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await until(lambda: len(house.sent("adopt_matter")) == 3)
    assert (state(house).state, state(house).attributes["total"]) == ("1", 2)


async def test_a_label_put_back_during_a_release_covers_nothing_yet(house: Household) -> None:
    lock = await start_covered(house)
    release, house.server.replies["lifeboat/release_matter"] = house.server.replies["lifeboat/release_matter"], "matter_failed"
    house.label(lock, False)
    await house.keeper.reconcile()
    # From here on the standby may no longer have it.
    house.label(lock, True)
    await house.keeper.reconcile()
    assert verdict(house) == (False, "refused: matter_failed")
    assert len(asked(house)) == 1
    house.server.replies["lifeboat/release_matter"] = release
    await house.keeper.reconcile()
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 2


async def test_a_failed_pairing_is_explained_in_plain_words(house: Household) -> None:
    house.add()
    house.server.replies["lifeboat/adopt_matter"] = "matter_failed"
    await house.start()
    assert verdict(house) == (False, "refused: matter_failed")
    house.server.replies["lifeboat/adopt_matter"] = None
    house.label(house.add("door"), True)
    run = asyncio.create_task(house.keeper.reconcile())
    await until(lambda: len(house.sent("adopt_matter")) == 2)
    await house.later(301)
    await run
    assert verdict(house, "The door") == (False, "The standby did not answer in time")


async def test_a_standby_too_old_to_pair_is_to_be_updated(house: Household) -> None:
    house.add()
    house.server.replies["lifeboat/adopt_matter"] = "unknown_command"
    await house.start()
    assert verdict(house) == (False, "Update Lifeboat on the standby")


async def test_a_device_shared_as_another_kind_is_not_covered(house: Household, mqtt: MockConfigEntry) -> None:
    plug = add_plug(house)
    await house.start()
    await until(lambda: verdict(house, "Kettle") == (True, None))
    # The same device, now also through Matter: the record still stands for the other way.
    house.home.entity("light.plug", "matter", plug, labeled=True)
    await house.keeper.reconcile()
    assert verdict(house, "Kettle") == (False, "The standby has this device through another integration: take the label off, wait until it is released, and label it again")
    assert len(asked(house)) == 1


async def test_an_entity_the_standby_lacks_is_not_hidden_by_a_test(house: Household, clock: Clock) -> None:
    lock = house.add()
    house.home.entity("sensor.battery", "matter", lock)
    house.absent = {"lock.lock", "sensor.battery"}
    # A standby that only looks at the device.
    answer(house, LIVE)
    await house.start()
    assert verdict(house) == (False, NO_LOCK)
    # It needs a moment to create them, so the first test waits for that, but not forever.
    await clock.advance(9 * MINUTES)
    assert asked(house) == []
    await clock.advance(10 * MINUTES)
    await until(lambda: len(asked(house)) == 1)
    await until(lambda: row(house)["tested"] is not None)
    assert verdict(house) == (False, NO_LOCK)

    # What the page does not show does not count.
    house.absent = {"sensor.battery"}
    await clock.advance(11 * MINUTES)
    await until(lambda: verdict(house) == (True, None))


async def test_a_failed_test_knows_better_why_an_entity_is_missing(house: Household, clock: Clock) -> None:
    house.add()
    house.absent = {"lock.lock"}
    # As a standby that does not know this kind of device: nothing of it is there, and this is why.
    answer(house, {"ok": False, "reason": "Update Lifeboat on the standby"})
    await house.start()
    assert verdict(house) == (False, NO_LOCK)
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (False, "Update Lifeboat on the standby"))
    await house.keeper.reconcile()
    assert verdict(house) == (False, "Update Lifeboat on the standby")


async def test_the_first_test_runs_once_nothing_is_missing(house: Household) -> None:
    house.add()
    house.absent = {"lock.lock"}
    await house.start()
    assert asked(house) == []
    house.absent = set()
    await house.later(31)
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 1


@pytest.mark.parametrize("reply", ["failure", "not_ready"])
async def test_a_test_during_the_wait_does_not_end_it(house: Household, clock: Clock, reply: str) -> None:
    house.add()
    house.absent = {"lock.lock"}
    await house.start()
    # So that nothing else leads to another look.
    await house.later(11)
    real = house.server.replies["lifeboat/test"]
    if reply == "not_ready":
        answer(house, reply)
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: len(asked(house)) == 1)
    await asyncio.sleep(0.05)
    answer(house, real)
    house.absent = set()
    await house.later(31)
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 2


async def test_a_covered_device_is_not_tested_for_a_description(house: Household) -> None:
    await start_covered(house)
    describe, house.server.replies["lifeboat/describe"] = house.server.replies["lifeboat/describe"], "unknown_error"
    await house.reconnect()
    await until(lambda: len(house.sent("describe")) == 2)
    await house.keeper.reconcile()
    house.server.replies["lifeboat/describe"] = describe
    refused = len(house.sent("describe"))
    await house.later(10 * MINUTES + 1)
    await until(lambda: len(house.sent("describe")) > refused)
    await asyncio.sleep(0.05)
    assert verdict(house) == (True, None)
    assert len(asked(house)) == 1


async def test_an_entity_that_disappears_from_the_standby_is_a_loss_until_it_is_back(house: Household, clock: Clock) -> None:
    await start_covered(house)
    house.absent = {"lock.lock"}
    await house.reconnect()
    await until(lambda: verdict(house) == (False, NO_LOCK))
    assert len(asked(house)) == 1
    # Known after a restart too, when the standby cannot be asked.
    await restart(house, offline=True)
    assert verdict(house) == (False, NO_LOCK)

    clock.now += 11 * MINUTES
    await restart(house)
    await until(lambda: len(asked(house)) == 2)
    # That failed again, so it is an hour until the next test, unless the description says that one is worth it.
    await clock.advance(11 * MINUTES)
    await asyncio.sleep(0.05)
    assert len(asked(house)) == 2
    house.absent = set()
    await house.later(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 3


@pytest.mark.parametrize("offline", [True, False])
async def test_a_restart_does_not_forget_that_an_entity_is_missing(house: Household, clock: Clock, hass_storage: dict[str, Any], offline: bool) -> None:
    lock = house.add()
    house.absent = {"lock.lock"}
    await house.start()
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: row(house)["tested"] is not None)
    states = capture_verdicts(house)
    await restart(house, offline=offline)
    await asyncio.sleep(0.05)
    assert verdict(house) == (False, NO_LOCK)
    assert "1" not in states
    await clock.advance(16 * MINUTES)
    assert house.issue(f"coverage_lost_{lock}") is None
    await house.entry.runtime_data.stop()
    assert hass_storage[STORE]["data"]["covered_before"] == []


@pytest.mark.parametrize("reply", ["unknown_error", "invalid_format", None])
async def test_a_device_the_standby_was_never_told_about_is_not_covered(house: Household, clock: Clock, reply: str | None) -> None:
    house.add()
    describe, house.server.replies["lifeboat/describe"] = house.server.replies["lifeboat/describe"], reply
    assert await house.hass.config_entries.async_setup(house.entry.entry_id)
    await until(lambda: house.sent("describe"))
    await house.later(31)
    states = capture_verdicts(house)
    for _ in range(3):
        await clock.advance(11 * MINUTES)
        await house.later(31)
    await until(lambda: verdict(house) == (False, NOT_SHOWN))
    assert "1" not in states
    # The next test would be in an hour, but this is news.
    house.server.replies["lifeboat/describe"] = describe
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (True, None))


@pytest.mark.parametrize("change", ["another entity", "another entity under the same ID"])
async def test_what_the_standby_has_not_confirmed_is_not_covered(house: Household, change: str) -> None:
    lock = await start_covered(house)
    await go_offline(house)
    if change == "another entity":
        house.home.entity("light.keypad", "matter", lock)
    else:
        house.home.entities.async_remove("lock.lock")
        house.home.entities.async_get_or_create("lock", "matter", "bolt", suggested_object_id="lock", device_id=lock, config_entry=house.home.entry("matter"))
    await house.keeper.reconcile()
    assert verdict(house) == (False, CHANGED)
    await house.pauses.end()
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 2


async def test_an_entity_that_is_gone_is_not_covered_even_if_the_keeper_fails(house: Household, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = house.add()
    house.home.entity("light.keypad", "matter", lock)
    await house.start()
    await until(lambda: verdict(house) == (True, None))
    house.home.entities.async_remove("light.keypad")
    monkeypatch.setattr("custom_components.lifeboat.keeper.find_targets", MagicMock(side_effect=RuntimeError("boom")))
    await house.keeper.reconcile()
    assert verdict(house) == (False, CHANGED)


async def test_fewer_entities_need_no_new_word_of_the_standby(house: Household) -> None:
    lock = house.add()
    house.home.entity("light.keypad", "matter", lock)
    await house.start()
    await until(lambda: verdict(house) == (True, None))
    await go_offline(house)
    house.home.entities.async_remove("light.keypad")
    await house.keeper.reconcile()
    assert verdict(house) == (True, None)


async def test_a_success_is_about_one_pairing(house: Household) -> None:
    lock = await start_covered(house)
    answer(house, None)
    # As after a pairing by hand; the device is the same, but the standby knows it as another node.
    house.keeper.adopted[lock] = house.record(lock, "8", 1)
    await house.keeper.reconcile()
    assert verdict(house) == (False, CHANGED)
    await until(lambda: len(asked(house)) == 2)


@pytest.mark.parametrize("confirmed", [{}, {"confirmed": []}, {"confirmed": ["lock.lock"]}, {"confirmed": "lock.lock light.keypad"}, {"confirmed": None}, {"confirmed": [{}]}])
async def test_a_yes_counts_only_with_every_entity_named(house: Household, confirmed: dict[str, Any]) -> None:
    house.home.entity("light.keypad", "matter", house.add())
    answer(house, {"ok": True, "evidence": "live", **confirmed})
    await house.start()
    await until(lambda: verdict(house) == (False, "Update Lifeboat on the standby"))


async def test_a_covered_device_is_tested_daily(house: Household, clock: Clock) -> None:
    await start_covered(house)
    await clock.advance(DAY - 60)
    assert len(asked(house)) == 1
    clock.now = START
    await clock.advance(DAY + 1)
    await until(lambda: len(asked(house)) == 2)
    await until(lambda: state(house).attributes["devices"] == [covered("The lock", tested=START + DAY + 1)])


async def test_a_change_is_followed_by_a_test(house: Household) -> None:
    lock = await start_covered(house)
    house.home.entity("light.keypad", "matter", lock)
    await house.keeper.reconcile()
    await until(lambda: len(asked(house)) == 2)
    await until(lambda: verdict(house) == (True, None))
    await house.keeper.reconcile()
    await asyncio.sleep(0.05)
    assert len(asked(house)) == 2


async def test_a_change_is_tested_only_after_the_standby_was_told(house: Household) -> None:
    lock = await start_covered(house)
    house.home.entity("light.keypad", "matter", lock)
    await house.keeper.reconcile()
    await until(lambda: len(asked(house)) == 2)
    types = [kind for kind in house.server.types() if kind in ("describe", "test")]
    assert types == ["describe", "test", "describe", "test"]


async def test_a_failure_is_tested_again_after_ten_minutes_then_hourly(house: Household, clock: Clock) -> None:
    lock = house.add()
    answer(house, SILENT)
    await house.start()
    await until(lambda: verdict(house) == (False, SILENT["reason"]))
    assert row(house)["evidence"] == "live"
    assert row(house)["tested"] == covered("The lock")["tested"]
    # Never covered: the sensor shows it, and nothing was lost.
    assert house.issue(f"coverage_lost_{lock}") is None
    for count, wait in ((1, 10 * MINUTES), (2, HOURS), (3, HOURS)):
        await clock.advance(wait - 30)
        assert len(asked(house)) == count
        await clock.advance(wait + 1)
        await until(lambda expected=count + 1: len(asked(house)) == expected)
        await asyncio.sleep(0.05)
    answer(house, LIVE)
    await clock.advance(HOURS + 1)
    await until(lambda: verdict(house) == (True, None))
    await clock.advance(HOURS + 1)
    assert len(asked(house)) == 5
    # Another failure starts over.
    answer(house, SILENT)
    await clock.advance(DAY + 1)
    await until(lambda: len(asked(house)) == 6)
    await until(lambda: verdict(house) == (False, SILENT["reason"]))
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: len(asked(house)) == 7)


async def test_losing_a_device_raises_an_issue_until_it_is_back(house: Household, clock: Clock) -> None:
    lock = await start_covered(house)
    issue_id = f"coverage_lost_{lock}"
    assert house.issue(issue_id) is None
    answer(house, SILENT)
    await clock.advance(DAY + 1)
    # The success of yesterday does not count against a clear no.
    await until(lambda: verdict(house) == (False, SILENT["reason"]))
    # The user is only told if it lasts, and hears of a second test first.
    await clock.advance(15 * MINUTES - 30)
    await until(lambda: len(asked(house)) == 3)
    assert house.issue(issue_id) is None
    await clock.advance(15 * MINUTES + 1)
    issue = house.issue(issue_id)
    assert (issue.is_fixable, issue.severity, issue.translation_key) == (False, IssueSeverity.WARNING, "coverage_lost")
    assert issue.translation_placeholders == {"device": "The lock", "reason": SILENT["reason"]}

    # It is still lost after a restart, before anything has been tested.
    answer(house, None)
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert house.issue(issue_id) is None
    await house.start()
    assert verdict(house) == (False, SILENT["reason"])
    assert house.issue(issue_id) is not None

    answer(house, LIVE)
    await clock.advance(HOURS + 1)
    await until(lambda: verdict(house) == (True, None))
    assert house.issue(issue_id) is None

    # Another loss has to last as long.
    answer(house, SILENT)
    await clock.advance(DAY + 1)
    await until(lambda: verdict(house) == (False, SILENT["reason"]))
    assert house.issue(issue_id) is None


async def test_a_short_loss_is_not_reported(house: Household, clock: Clock) -> None:
    lock = await start_covered(house)
    answer(house, SILENT)
    await clock.advance(DAY + 1)
    await until(lambda: verdict(house) == (False, SILENT["reason"]))
    answer(house, LIVE)
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (True, None))
    # The time counts from the next loss.
    answer(house, SILENT)
    with patch("custom_components.lifeboat.coverage.LOSS_REPORTED_AFTER", 2 * HOURS):
        await clock.advance(DAY + 1)
        await until(lambda: verdict(house) == (False, SILENT["reason"]))
    await clock.advance(HOURS)
    assert house.issue(f"coverage_lost_{lock}") is None
    await clock.advance(2 * HOURS + 1)
    assert house.issue(f"coverage_lost_{lock}") is not None


async def test_a_loss_counts_from_its_start_whatever_the_reason(house: Household, clock: Clock) -> None:
    await start_covered(house)
    answer(house, SILENT)
    with patch("custom_components.lifeboat.coverage.async_call_later", wraps=async_call_later) as call_later:
        await clock.advance(DAY + 1)
        await until(lambda: verdict(house) == (False, SILENT["reason"]))
        answer(house, {**SILENT, "reason": "Unavailable on the standby: lock.lock"})
        await clock.advance(10 * MINUTES + 1)
        await until(lambda: verdict(house) == (False, "Unavailable on the standby: lock.lock"))
    assert [call.args[1] for call in call_later.call_args_list].count(15 * MINUTES) == 1


async def test_the_issue_goes_away_with_the_label(house: Household, clock: Clock, hass_storage: dict[str, Any]) -> None:
    lock = await start_covered(house)
    answer(house, SILENT)
    await clock.advance(DAY + 1)
    await until(lambda: verdict(house) == (False, SILENT["reason"]))
    await clock.advance(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{lock}") is not None
    house.label(lock, False)
    await house.keeper.reconcile()
    assert house.issue(f"coverage_lost_{lock}") is None
    assert (state(house).state, state(house).attributes["devices"]) == ("0", [])
    # Labeled anew, it has never been covered.
    house.label(lock, True)
    await house.keeper.reconcile()
    await until(lambda: verdict(house) == (False, SILENT["reason"]))
    await clock.advance(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{lock}") is None


async def test_a_device_that_can_no_longer_be_shared_is_lost(house: Household, clock: Clock) -> None:
    lock = await start_covered(house)
    house.home.entities.async_update_entity("lock.lock", disabled_by=er.RegistryEntryDisabler.USER)
    await house.keeper.reconcile()
    assert verdict(house) == (False, "No entity that can be controlled")
    await clock.advance(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{lock}").translation_placeholders["reason"] == "No entity that can be controlled"
    # Disabled as a whole, it still has the label, and the user still counts on it.
    house.home.devices.async_update_device(lock, disabled_by=DeviceEntryDisabler.USER)
    await house.keeper.reconcile()
    assert (state(house).attributes["total"], verdict(house)) == (1, (False, KEPT_DISABLED))
    assert house.issue(f"coverage_lost_{lock}").translation_placeholders["reason"] == KEPT_DISABLED

    house.home.devices.async_update_device(lock, disabled_by=None)
    house.home.entities.async_update_entity("lock.lock", disabled_by=None)
    await house.keeper.reconcile()
    await until(lambda: verdict(house) == (True, None))
    # Without the label, nobody counts on it, even if it is not released while it is disabled.
    house.home.devices.async_update_device(lock, disabled_by=DeviceEntryDisabler.USER, labels=set())
    await house.keeper.reconcile()
    assert lock in house.keeper.adopted
    assert state(house).attributes["total"] == 0


async def test_what_is_disabled_and_was_never_shared_counts_too(house: Household, mqtt: MockConfigEntry) -> None:
    home, off = house.home, er.RegistryEntryDisabler.USER
    disabled = add_plug(house, disabled_by=DeviceEntryDisabler.USER)
    # Once by the device, however much of it has the label.
    home.entities.async_update_entity("switch.plug", labels={home.label})
    home.entity("sensor.unlabeled", "mqtt", home.device("mqtt", "unlabeled", disabled_by=DeviceEntryDisabler.USER))
    home.entity("switch.lamp", "mqtt", home.device("mqtt", "lamp", name_by_user="Lamp"), labeled=True, disabled_by=off)
    home.entity("switch.pump", "mqtt", labeled=True, disabled_by=off, original_name="Pump")
    home.entity("light.hue", "hue", home.device("hue", "bulb", labeled=True, name_by_user="Bulb"))
    object.__setattr__(home.entry("hue"), "disabled_by", ConfigEntryDisabler.USER)
    async_config_entry_disabled_by_changed(home.devices, home.entry("hue"))
    await house.start()
    nothing = {"covered": False, "evidence": None, "reason": DISABLED, "tested": None}
    assert state(house).attributes["devices"] == [{"name": name, **nothing} for name in ("Bulb", "Kettle", "Lamp", "Pump")]
    assert house.keeper.adopted == {}

    home.devices.async_update_device(disabled, disabled_by=None)
    await house.keeper.reconcile()
    await until(lambda: verdict(house, "Kettle") == (True, None))
    assert (state(house).state, state(house).attributes["total"]) == ("1", 4)


@pytest.mark.parametrize("labeled", ["device", "entity", "both"])
async def test_a_disabled_part_of_a_covered_device_counts_by_itself(house: Household, labeled: str) -> None:
    _, part = add_bridge(house, labeled="entity" if labeled == "entity" else "device")
    house.home.entities.async_update_entity("lock.bridge", labels={house.home.label})
    house.home.devices.async_update_device(part, name_by_user="The bulb")
    if labeled == "both":
        house.home.entities.async_update_entity("light.bulb", labels={house.home.label})
    if labeled == "entity":
        house.home.entities.async_update_entity("light.bulb", disabled_by=er.RegistryEntryDisabler.USER)
    else:
        house.home.devices.async_update_device(part, disabled_by=DeviceEntryDisabler.USER)
    await house.start()
    await until(lambda: verdict(house, "The bridge") == (True, None))
    assert (state(house).state, state(house).attributes["total"]) == ("1", 2)
    assert verdict(house, "The bulb") == (False, DISABLED)


async def test_disabled_parts_count_once_as_the_device_they_would_be_shared_as(house: Household) -> None:
    bridge, part = add_bridge(house)
    house.home.entities.async_update_entity("lock.bridge", labels={house.home.label}, disabled_by=er.RegistryEntryDisabler.USER)
    house.home.devices.async_update_device(part, disabled_by=DeviceEntryDisabler.USER)
    await house.start()
    assert [row["name"] for row in state(house).attributes["devices"]] == ["The bridge"]
    assert verdict(house, "The bridge") == (False, DISABLED)


async def test_a_labeled_part_of_a_bridge_that_drops_out_is_lost(house: Household, clock: Clock) -> None:
    bridge, part = add_bridge(house)
    await house.start()
    await until(lambda: verdict(house, "The bridge") == (True, None))
    house.home.devices.async_remove_device(part)
    await house.keeper.reconcile()
    assert (state(house).state, state(house).attributes["total"]) == ("0", 1)
    reason = "A part of it that had the label is missing. If that will not come back, give the device itself the label for a minute"
    assert verdict(house, "The bridge") == (False, reason)
    await clock.advance(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{bridge}").translation_placeholders == {"device": "The bridge", "reason": reason}

    bring_back(house, bridge, part)
    await house.keeper.reconcile()
    await until(lambda: verdict(house, "The bridge") == (True, None))
    assert house.issue(f"coverage_lost_{bridge}") is None


async def test_a_missing_part_is_not_hidden_by_the_others(house: Household) -> None:
    bridge, part = add_bridge(house)
    house.home.entities.async_update_entity("lock.bridge", labels={house.home.label})
    await house.start()
    await until(lambda: verdict(house, "The bridge") == (True, None))
    house.home.devices.async_remove_device(part)
    await house.keeper.reconcile()
    reason = "A part of it that had the label is missing. If that will not come back, give the device itself the label for a minute"
    assert verdict(house, "The bridge") == (False, reason)
    # As that says.
    house.label(bridge, True)
    await house.keeper.reconcile()
    house.label(bridge, False)
    await house.keeper.reconcile()
    await until(lambda: verdict(house, "The bridge") == (True, None))


async def test_a_missing_part_does_not_hide_that_a_device_is_not_supported(house: Household) -> None:
    bulbs = house.home.device("hue", "bulbs", name_by_user="Bulbs")
    for entity_id in ("light.left", "light.right"):
        house.home.entity(entity_id, "hue", bulbs, labeled=True)
    await house.start()
    house.home.entities.async_remove("light.left")
    await house.keeper.reconcile()
    assert verdict(house, "Bulbs") == (False, "hue devices are not supported")


async def test_a_part_that_was_missing_before_the_pairing_counts_too(house: Household) -> None:
    bridge, part = add_bridge(house)
    house.home.entities.async_update_entity("lock.bridge", labels={house.home.label})
    adopt, house.server.replies["lifeboat/adopt_matter"] = house.server.replies["lifeboat/adopt_matter"], "matter_failed"
    await house.start()
    house.home.devices.async_remove_device(part)
    house.server.replies["lifeboat/adopt_matter"] = adopt
    states = capture_verdicts(house)
    await house.later(10 * MINUTES + 1)
    await until(lambda: bridge in house.keeper.adopted)
    await house.keeper.reconcile()
    await asyncio.sleep(0.05)
    assert "missing" in verdict(house, "The bridge")[1]
    assert set(states) <= {"0"}


@pytest.mark.parametrize("removed", [False, True], ids=["disabled", "removed"])
async def test_a_device_that_goes_with_its_integration_still_counts(house: Household, clock: Clock, hass_storage: dict[str, Any], removed: bool) -> None:
    lock = await start_covered(house)
    entry = house.home.entry("matter")
    entry.mock_state(house.hass, ConfigEntryState.NOT_LOADED)
    if removed:
        # What removing it does, without setting up the real integration.
        del house.hass.config_entries._entries[entry.entry_id]  # noqa: SLF001
        house.home.devices.async_clear_config_entry(entry.entry_id)
    else:
        object.__setattr__(entry, "disabled_by", ConfigEntryDisabler.USER)
        async_config_entry_disabled_by_changed(house.home.devices, entry)
    # Nothing but the name is left of the one, also after a restart.
    reason = "Still shared with the standby: its integration is not running on this server" if removed else KEPT_DISABLED
    for _ in range(2):
        await house.keeper.reconcile()
        assert (state(house).attributes["total"], verdict(house)) == (1, (False, reason))
        await clock.advance(15 * MINUTES + 1)
        assert house.issue(f"coverage_lost_{lock}").translation_placeholders["device"] == "The lock"
        await restart(house)


async def test_a_label_taken_off_counts_even_while_the_release_is_held_back(house: Household) -> None:
    lock = await start_covered(house)
    house.home.entry("matter").mock_state(house.hass, ConfigEntryState.SETUP_RETRY)
    house.label(lock, False)
    await house.keeper.reconcile()
    assert lock in house.keeper.adopted
    assert state(house).attributes["total"] == 0
    house.home.entry("matter").mock_state(house.hass, ConfigEntryState.LOADED)


async def test_without_the_standby_the_last_success_counts_for_48_hours(house: Household, clock: Clock) -> None:
    lock = await start_covered(house)
    await house.server.drop()
    await until(lambda: not house.entry.runtime_data.link.connected)
    await clock.advance(DAY + 1)
    await clock.advance(DAY - 60)
    assert state(house).attributes["devices"] == [covered("The lock")]
    assert len(asked(house)) == 1
    await clock.advance(DAY)
    assert verdict(house) == (False, OLD)
    assert row(house)["tested"] == covered("The lock")["tested"]
    await clock.advance(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{lock}").translation_placeholders["reason"] == OLD

    # The test that was due is made up for.
    clock.now = START + 5 * DAY
    await house.pauses.end()
    await until(lambda: state(house).attributes["devices"] == [covered("The lock", tested=clock.now)])
    assert len(asked(house)) == 2
    assert house.issue(f"coverage_lost_{lock}") is None


async def test_the_last_moment_of_a_success_is_not_watched_all_the_time(house: Household, clock: Clock) -> None:
    await start_covered(house)
    clock.now = START + 2 * DAY - 0.001
    with patch("custom_components.lifeboat.coverage.async_call_later", wraps=async_call_later) as call_later:
        await house.keeper.reconcile()
    assert min(call.args[1] for call in call_later.call_args_list) == 1


async def test_every_success_expires_in_its_own_time(house: Household, clock: Clock) -> None:
    await start_covered(house)
    clock.now += 30 * HOURS
    house.add("door")
    await house.keeper.reconcile()
    await until(lambda: verdict(house, "The door") == (True, None))
    assert verdict(house) == (True, None)
    # So that nothing else leads to another look.
    await house.later(11)
    await go_offline(house)
    await clock.advance(18 * HOURS + 1)
    assert verdict(house) == (False, OLD)
    assert verdict(house, "The door") == (True, None)
    await clock.advance(30 * HOURS)
    assert verdict(house, "The door") == (False, OLD)


async def test_a_success_expires_without_any_other_event(house: Household, clock: Clock) -> None:
    await start_covered(house)
    answer(house, None)
    # The timer set by the success itself.
    await clock.advance(2 * DAY + 1)
    assert verdict(house) == (False, OLD)


@pytest.mark.parametrize("reply", [None, "protocol", "not_standby", "not_ready"])
async def test_no_answer_is_no_result(house: Household, clock: Clock, reply: str | None) -> None:
    lock = await start_covered(house)
    answer(house, reply)
    await clock.advance(DAY + 1)
    await until(lambda: len(asked(house)) == 2)
    # The end of the wait for a reply.
    await house.later(31)
    assert state(house).attributes["devices"] == [covered("The lock")]
    assert house.issue(f"coverage_lost_{lock}") is None
    # Meanwhile it is not asked all the time.
    await house.keeper.reconcile()
    await house.later(9 * MINUTES)
    assert len(asked(house)) == 2
    answer(house, LIVE)
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: state(house).attributes["devices"] == [covered("The lock", tested=clock.now)])


async def test_a_first_test_without_an_answer_is_repeated(house: Household) -> None:
    house.add()
    answer(house, None)
    await house.start()
    await until(lambda: len(asked(house)) == 1)
    await house.later(31)
    assert verdict(house) == (False, UNTESTED)
    await house.keeper.reconcile()
    await asyncio.sleep(0.05)
    assert len(asked(house)) == 1
    answer(house, LIVE)
    await house.later(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (True, None))


async def test_a_connection_lost_during_a_test_is_no_result(house: Household) -> None:
    house.add()
    answer(house, None)
    await house.start()
    await until(lambda: len(asked(house)) == 1)
    answer(house, LIVE)
    await house.reconnect()
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 2


@pytest.mark.parametrize(
    ("reply", "reason", "evidence"),
    [
        ("unknown_command", "Update Lifeboat on the standby", None),
        ("not_started", "refused: not_started", None),
        ("invalid_format", "The standby could not test the device", None),
        ({}, "The standby could not test the device", None),
        ({"ok": "yes", "evidence": "certain", "reason": 5}, "The standby could not test the device", None),
        ({"ok": False, "reason": "A reason of a newer version", "evidence": "mirrored", "added_later": 1}, "A reason of a newer version", "mirrored"),
    ],
)
async def test_other_answers(house: Household, reply: Any, reason: str, evidence: str | None) -> None:
    house.add()
    answer(house, reply)
    await house.start()
    await until(lambda: verdict(house) == (False, reason))
    assert row(house)["evidence"] == evidence


async def test_results_survive_a_restart(house: Household, clock: Clock, hass_storage: dict[str, Any]) -> None:
    await start_covered(house)
    clock.now += 20 * HOURS
    answer(house, None)
    assert await house.hass.config_entries.async_reload(house.entry.entry_id)
    await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()
    assert state(house).attributes["devices"] == [covered("The lock")]
    assert len(asked(house)) == 1
    # A day after the last test, not after the restart.
    await clock.advance(4 * HOURS - 60)
    assert len(asked(house)) == 1
    await clock.advance(4 * HOURS + 1)
    await until(lambda: len(asked(house)) == 2)


@pytest.mark.parametrize(
    "stored",
    [
        5,
        {},
        {"subject": ["7", "lock.lock"], "tested": START, "evidence": "live", "reason": None, "failures": 0},
        {"added_later": 1},
        {"tested": None},
        {"tested": -1e300},
        {"entities": ["lock.lock"]},
        {"evidence": 5},
        {"failures": "none"},
    ],
    ids=["no result", "empty", "earlier format", "later format", "no time", "impossible time", "other entities", "bad evidence", "bad count"],
)
async def test_a_stored_result_that_does_not_load_is_tested_anew(house: Household, clock: Clock, hass_storage: dict[str, Any], stored: Any) -> None:
    lock = house.add()
    house.add("door")
    await house.start()
    await until(lambda: state(house).state == "2")
    answer(house, None)
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    results = hass_storage[STORE]["data"]["results"]
    results[lock] = {**results[lock], **stored} if isinstance(stored, dict) and stored and "subject" not in stored else stored
    await house.start()
    assert verdict(house) == (False, UNTESTED)
    assert verdict(house, "The door") == (True, None)
    await until(lambda: len(asked(house)) == 3)
    assert asked(house)[-1]["standby_ref"] == house.keeper.adopted[lock].standby_ref


@pytest.mark.parametrize("stored", [{}, {"results": None, "covered_before": None}, {"results": [1], "covered_before": {}, "lost": 5, "names": ["x"]}, ["x"]])
async def test_a_store_that_does_not_load_starts_empty(house: Household, hass_storage: dict[str, Any], stored: Any) -> None:
    await start_covered(house)
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    hass_storage[STORE]["data"] = stored
    await house.start()
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 2


async def test_a_change_during_the_downtime_is_tested_at_once(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = await start_covered(house)
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    house.home.entity("light.keypad", "matter", lock)
    await house.start()
    await until(lambda: len(asked(house)) == 2)


async def test_a_result_is_stored_soon_even_without_a_shutdown(house: Household, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    # Each change puts the writing off again, by the real clock.
    monkeypatch.setattr("custom_components.lifeboat.coverage._SAVE_DELAY", 0.01)
    lock = await start_covered(house)
    await until(lambda: STORE in hass_storage and hass_storage[STORE]["data"]["covered_before"] == [lock])
    assert set(hass_storage[STORE]["data"]["results"]) == {lock}
    assert hass_storage[STORE]["data"]["names"] == {lock: "The lock"}
    house.home.devices.async_update_device(lock, name_by_user="Front door")
    await house.keeper.reconcile()
    await until(lambda: hass_storage[STORE]["data"]["names"] == {lock: "Front door"})


async def test_a_result_that_became_too_old_during_the_downtime(house: Household, clock: Clock) -> None:
    lock = await start_covered(house)
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    clock.now += 3 * DAY
    answer(house, None)
    await house.start()
    await until(lambda: len(asked(house)) == 2)
    assert verdict(house) == (False, OLD)
    await clock.advance(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{lock}") is not None


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_clock_that_jumped_back_does_not_make_a_success_last_longer(house: Household, clock: Clock, restarted: bool) -> None:
    await start_covered(house)
    clock.now = START - 10 * DAY
    answer(house, None)
    if restarted:
        assert await house.hass.config_entries.async_reload(house.entry.entry_id)
        await until(lambda: house.entry.runtime_data.link.connected)
    await house.keeper.reconcile()
    # The device did answer, whatever the time was.
    assert verdict(house) == (True, None)
    clock.now += 2 * DAY - 1
    await house.keeper.reconcile()
    assert verdict(house) == (True, None)
    clock.now += 2
    await house.keeper.reconcile()
    assert verdict(house) == (False, OLD)


async def test_a_clock_that_jumped_ahead_costs_no_more_than_a_test(house: Household, clock: Clock) -> None:
    await start_covered(house)
    clock.now += 30 * DAY
    await house.keeper.reconcile()
    assert verdict(house) == (False, OLD)
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (True, None))


async def test_a_test_put_off_for_a_doubtful_result_is_not_put_off_again(house: Household, clock: Clock) -> None:
    await start_covered(house)
    clock.now += 30 * DAY
    with patch("custom_components.lifeboat.coverage.async_call_later", wraps=async_call_later) as call_later:
        await house.keeper.reconcile()
        await house.keeper.reconcile()
    # Every run would otherwise start the wait anew, and frequent ones would never let it end.
    assert [call.args[1] for call in call_later.call_args_list].count(10 * MINUTES) == 1


async def test_one_device_at_a_time(house: Household) -> None:
    house.add("lock")
    house.add("door")
    first = asyncio.get_running_loop().create_future()
    answer(house, first)
    await house.start()
    await until(lambda: len(asked(house)) == 1)
    await house.keeper.reconcile()
    await asyncio.sleep(0.05)
    assert len(asked(house)) == 1
    first.set_result({**LIVE, "confirmed": ["lock.lock", "lock.door"]})
    await until(lambda: state(house).state == "2")
    assert len(asked(house)) == 2


async def test_an_answer_about_a_device_released_meanwhile_is_dropped(house: Household, hass_storage: dict[str, Any]) -> None:
    lock = house.add()
    late = asyncio.get_running_loop().create_future()
    answer(house, late)
    await house.start()
    await until(lambda: len(asked(house)) == 1)
    house.label(lock, False)
    await house.keeper.reconcile()
    house.label(lock, True)
    house.server.replies["lifeboat/adopt_matter"] = "matter_failed"
    await house.keeper.reconcile()
    late.set_result(LIVE)
    await asyncio.sleep(0.05)
    assert verdict(house) == (False, "refused: matter_failed")
    await house.entry.runtime_data.stop()
    assert hass_storage.get(STORE, {"data": {"results": {}}})["data"]["results"] == {}


async def test_an_answer_about_an_earlier_state_is_followed_by_another_test(house: Household) -> None:
    lock = house.add()
    late = asyncio.get_running_loop().create_future()
    answer(house, late)
    await house.start()
    await until(lambda: len(asked(house)) == 1)
    house.home.entity("light.keypad", "matter", lock)
    await house.keeper.reconcile()
    answer(house, SILENT)
    late.set_result(LIVE)
    await until(lambda: verdict(house) == (False, SILENT["reason"]))
    assert len(asked(house)) == 2


async def test_a_pairing_removed_by_hand_ends_the_coverage(house: Household) -> None:
    lock = await start_covered(house)
    house.server.replies["lifeboat/adopt_matter"] = "matter_failed"
    await house.remove_orphaned(lock)
    assert verdict(house) == (False, "Waiting to be paired")
    await house.later(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{lock}") is not None


async def test_two_devices_that_share_an_identity_are_covered_by_their_own_nodes(house: Household) -> None:
    first, second = house.add("first"), house.add("second", labeled=False)
    house.share_identity(first, second)
    await house.start()
    await until(lambda: verdict(house, "The first") == (True, None))
    house.label(second, True)
    await house.keeper.reconcile()
    await until(lambda: verdict(house, "The second") == (True, None))
    assert {message["standby_ref"][0] for message in asked(house)} == {"7", "8"}
    assert house.keeper.adopted == {first: house.record(first, "7", 2), second: house.record(second, "8", 2)}
    assert house.labels(first) == house.labels(second) == {1: "Google", 2: "Lifeboat", 3: "noir"}

    house.label(second, False)
    await house.keeper.reconcile()
    assert [message["node_id"] for message in house.sent("release_matter")] == [8]
    assert house.labels(first) == {1: "Google", 2: "Lifeboat", 3: "noir"}
    assert house.labels(second) == {1: "Google", 3: "noir"}
    assert house.keeper.adopted == {first: house.record(first, "7", 2)}
    assert (state(house).state, verdict(house, "The first")) == ("1", (True, None))


async def test_a_replaced_standby_covers_no_matter_device(house: Household) -> None:
    lock = await start_covered(house)
    house.hello(matter_fabric="0000000000000DEF")
    house.nodes.clear()
    await house.reconnect()
    await house.keeper.reconcile()
    assert verdict(house) == (False, "The standby was replaced: confirm it in Repairs")
    # The node ID can be another device's there.
    assert len(asked(house)) == 1

    await house.confirm("standby_replaced")
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 2
    assert house.issue(f"coverage_lost_{lock}") is None


async def test_a_standby_on_this_servers_matter_server_covers_no_matter_device(house: Household) -> None:
    await start_covered(house)
    house.hello(matter_fabric="00000000000000AA")
    await house.reconnect()
    await house.keeper.reconcile()
    # Nothing in Repairs would settle that.
    assert verdict(house) == (False, "The standby uses this server's Matter server: give it its own")
    assert house.issue("standby_replaced") is None
    assert len(asked(house)) == 1


async def test_what_a_replaced_standby_confirmed_does_not_come_back(house: Household) -> None:
    await start_covered(house)
    fabric = house.server.replies["lifeboat/hello"]["matter_fabric"]
    house.hello(matter_fabric="0000000000000DEF")
    await house.reconnect()
    await house.keeper.reconcile()
    # Offline, the primary does not know which standby it is, and the last word was that it is another one.
    await restart(house, offline=True)
    assert verdict(house) == (False, UNTESTED)
    # The old one is asked again before it counts.
    house.hello(matter_fabric=fabric)
    await restart(house)
    await until(lambda: verdict(house) == (True, None))
    assert len(asked(house)) == 2


async def test_a_standby_that_is_still_starting_matter_has_not_lost_its_entities(house: Household, clock: Clock) -> None:
    await start_covered(house)
    states = capture_verdicts(house)
    house.hello(matter_fabric=None, matter_label=None)
    await house.reconnect()
    await until(lambda: len(house.sent("describe")) == 2)
    await house.keeper.reconcile()
    assert states == []

    # But that is not taken for granted until the next day.
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (False, NO_MATTER))
    house.hello(matter_fabric="0000000000000ABC", matter_label="Lifeboat")
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (True, None))


async def test_a_missing_entity_is_not_excused_by_matter_starting(house: Household, clock: Clock) -> None:
    house.add()
    house.absent = {"lock.lock"}
    await house.start()
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: row(house)["tested"] is not None)
    states = capture_verdicts(house)
    fabric = house.server.replies["lifeboat/hello"]["matter_fabric"]
    for matter_fabric in (None, fabric):
        house.hello(matter_fabric=matter_fabric)
        await house.reconnect()
        await house.keeper.reconcile()
        assert verdict(house) == (False, NO_LOCK)
    assert states == []


async def test_a_standby_whose_matter_comes_back_as_another_one_is_not_asked(house: Household) -> None:
    await start_covered(house)
    house.hello(matter_fabric=None, matter_label=None)
    answer(house, SILENT)
    await house.reconnect()
    await until(lambda: house.entry.runtime_data.link.info.matter_fabric is None)
    await house.keeper.reconcile()
    house.hello(matter_fabric="0000000000000DEF", matter_label="Lifeboat")
    await house.later(DAY + 1)
    await until(lambda: verdict(house) == (False, "The standby was replaced: confirm it in Repairs"))
    assert len(asked(house)) == 1


async def test_a_label_that_is_gone_is_not_taken_off(house: Household, clock: Clock) -> None:
    lock, door = await start_covered(house), house.add("door")
    await house.keeper.reconcile()
    house.server.replies["lifeboat/release_matter"] = "matter_failed"
    house.label(door, False)
    await house.keeper.reconcile()
    lr.async_get(house.hass).async_delete(house.home.label)
    await house.keeper.reconcile()
    # The user did ask for the release of the other one.
    assert [row["name"] for row in state(house).attributes["devices"]] == ["The lock"]
    assert verdict(house) == (False, "Still shared with the standby: the label is missing, see Repairs")
    await clock.advance(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{lock}") is not None

    # Nor by creating another one of the same name.
    house.home.label = lr.async_get(house.hass).async_create("critical").label_id
    await house.keeper.reconcile()
    assert verdict(house) == (False, "Still shared with the standby: confirm the new label in Repairs")
    await house.confirm("label_changed")
    assert state(house).attributes["total"] == 0
    assert house.issue(f"coverage_lost_{lock}") is None


async def test_a_new_label_is_not_the_loss_of_the_old_one_while_matter_is_not_running(house: Household) -> None:
    await start_covered(house)
    house.home.entry("matter").mock_state(house.hass, ConfigEntryState.SETUP_RETRY)
    recreate_label(house)
    await house.keeper.reconcile()
    # Nothing is asked yet, because nothing could be released.
    assert house.issue("label_changed") is None
    assert verdict(house) == (False, "Still shared with the standby: its integration is not running on this server")
    house.home.entry("matter").mock_state(house.hass, ConfigEntryState.LOADED)


async def test_an_unexpected_error_does_not_stop_the_tests(house: Household, caplog: pytest.LogCaptureFixture) -> None:
    house.add()
    real = StandbyLink.call

    async def call(link: StandbyLink, command: str, **kwargs: Any) -> dict[str, Any]:
        if command == "lifeboat/test":
            raise RuntimeError("boom")
        return await real(link, command, **kwargs)

    with patch.object(StandbyLink, "call", call):
        await house.start()
        await until(lambda: "Could not test The lock" in caplog.text)
    assert verdict(house) == (False, UNTESTED)
    await house.later(10 * MINUTES + 1)
    await until(lambda: verdict(house) == (True, None))


async def test_stopping_during_a_test(house: Household) -> None:
    lock = await start_covered(house)
    answer(house, None)
    await house.later(DAY + 1)
    await until(lambda: len(asked(house)) == 2)
    async with asyncio.timeout(1):
        assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert state(house).state == "unavailable"
    assert house.issue(f"coverage_lost_{lock}") is None
    await house.later(3 * DAY)
    assert len(asked(house)) == 2


async def test_nothing_is_reported_after_stopping(house: Household) -> None:
    lock = await start_covered(house)
    await house.entry.runtime_data.stop()
    # The entry is still loaded, as while Home Assistant shuts down.
    await house.remove_orphaned(lock)
    assert house.issue(f"coverage_lost_{lock}") is None


async def test_removing_the_entry_forgets_the_results(house: Household, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.lifeboat.coverage._SAVE_DELAY", 0.01)
    await start_covered(house)
    await until(lambda: STORE in hass_storage)
    await house.hass.config_entries.async_remove(house.entry.entry_id)
    assert STORE not in hass_storage
    assert er.async_get(house.hass).async_get(SENSOR) is None
    assert not [key for key, issue in ir.async_get(house.hass).issues.items() if issue.active and key[0] == DOMAIN]


# Zigbee devices, which nothing can test before the standby has the radio.


async def start_with_a_lamp(house: Household, zigbee: Zigbee, *, proven: bool = True) -> str:
    """Start with a Zigbee lamp of which the standby has a copy of the network, and proof unless told otherwise."""
    lamp = zigbee.device("Lamp", LAMP)
    house.is_proven = proven
    await house.start()
    await until(lambda: verdict(house, "Lamp") == ((True, None) if proven else (False, NOT_PROVEN)))
    return lamp


async def test_a_zigbee_device_is_covered_once_a_takeover_has_worked(house: Household, zigbee: Zigbee, clock: Clock) -> None:
    await start_with_a_lamp(house, zigbee, proven=False)
    assert row(house, "Lamp")["evidence"] == "prepared"
    assert asked(house) == [{"kind": "zha", "standby_ref": [f"{LAMP}-1"], "entities": [{"key": f"{LAMP}-1", "entity_id": "light.lamp"}]}]
    # As a real outage does. The standby is asked again like after any other failure.
    house.is_proven = True
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: state(house).attributes["devices"] == [covered("Lamp", "prepared", clock.now)])


async def test_a_zigbee_device_waits_for_the_first_copy(house: Household, zigbee: Zigbee) -> None:
    """Nothing is paired for it."""
    await house.start()
    zigbee.device("Lamp", LAMP)
    copied = house.server.replies["lifeboat/prepare_zigbee"] = house.hass.loop.create_future()
    run = asyncio.create_task(house.keeper.reconcile())
    await until(zigbee.copies)
    assert verdict(house, "Lamp") == (False, "Waiting for the standby to get a copy of the Zigbee network")
    copied.set_result({})
    await run


async def test_an_old_copy_ends_coverage_without_a_new_test(house: Household, zigbee: Zigbee, clock: Clock, hass_storage: dict[str, Any]) -> None:
    lamp = await start_with_a_lamp(house, zigbee)
    copy, house.server.replies["lifeboat/prepare_zigbee"] = house.server.replies["lifeboat/prepare_zigbee"], "zigbee_failed"
    for _ in range(2):
        await clock.advance(HOURS)
    await clock.advance(59 * MINUTES)
    assert verdict(house, "Lamp") == (True, None)
    await clock.advance(1 * MINUTES)
    assert verdict(house, "Lamp") == (False, OLD_COPY)
    await clock.advance(15 * MINUTES + 1)
    assert house.issue(f"coverage_lost_{lamp}").translation_placeholders["reason"] == OLD_COPY
    # What the standby has said about the device still counts.
    assert len(asked(house)) == 1
    house.server.replies["lifeboat/prepare_zigbee"] = copy
    await clock.advance(HOURS)
    await until(lambda: verdict(house, "Lamp") == (True, None))
    assert len(asked(house)) == 1 and house.issue(f"coverage_lost_{lamp}") is None


async def test_a_copy_becomes_too_old_without_any_other_event(house: Household, zigbee: Zigbee, clock: Clock) -> None:
    await start_with_a_lamp(house, zigbee)
    # So that nothing else leads to another look.
    await house.later(11)
    await go_offline(house)
    with patch("custom_components.lifeboat.keeper.Keeper._copy_again"):
        await clock.advance(3 * HOURS + 1)
    assert verdict(house, "Lamp") == (False, OLD_COPY)


async def test_the_age_of_the_copy_outlasts_a_restart(house: Household, zigbee: Zigbee, clock: Clock) -> None:
    """The primary does not get to send one if it restarts without the standby, and the standby still has the last one."""
    await start_with_a_lamp(house, zigbee)
    await clock.advance(30 * MINUTES)
    await restart(house, offline=True)
    assert verdict(house, "Lamp") == (True, None)
    clock.now += 2 * HOURS
    await restart(house, offline=True)
    assert verdict(house, "Lamp") == (True, None)
    clock.now += 30 * MINUTES
    await restart(house, offline=True)
    assert verdict(house, "Lamp") == (False, OLD_COPY)


async def test_an_old_copy_does_not_concern_other_devices(house: Household, zigbee: Zigbee, clock: Clock) -> None:
    house.add()
    await start_with_a_lamp(house, zigbee)
    await until(lambda: verdict(house) == (True, None))
    house.server.replies["lifeboat/prepare_zigbee"] = "zigbee_failed"
    for _ in range(3):
        await clock.advance(HOURS)
    assert (verdict(house), verdict(house, "Lamp")) == ((True, None), (False, OLD_COPY))


# HomeKit accessories.


async def test_a_homekit_accessory_counts(house: Household, homekit: HomeKit, clock: Clock) -> None:
    await homekit.add()
    await house.start()
    await until(lambda: state(house).state == "1")
    assert state(house).attributes["devices"] == [covered("Thermostat")]
    assert asked(house) == [{"kind": "homekit_controller", "standby_ref": ["e-1"], "entities": [{"key": asked(house)[0]["entities"][0]["key"], "entity_id": "climate.thermostat"}]}]


async def test_an_unfinished_accessory_says_why(house: Household, homekit: HomeKit) -> None:
    """The standby may have nothing for it yet, so there is nothing to test."""
    await homekit.add()
    house.server.replies["lifeboat/adopt_homekit"] = "homekit_failed"
    await house.start()
    assert verdict(house, "Thermostat") == (False, "refused: homekit_failed")
    assert asked(house) == []

    house.server.replies["lifeboat/adopt_homekit"] = homekit.adopt
    await house.keeper.reconcile()
    await until(lambda: verdict(house, "Thermostat") == (True, None))


async def test_an_accessory_that_has_lost_the_key_gets_it_back(house: Household, homekit: HomeKit, clock: Clock) -> None:
    """The daily test finds out, and the run after that puts it right."""
    thermostat = await homekit.add()
    await house.start()
    await until(lambda: verdict(house, "Thermostat") == (True, None))
    homekit.accessories[thermostat].drop(STANDBY)
    await clock.advance(DAY + 1)
    await until(lambda: homekit.knows_standby(thermostat) == "regular")
    await clock.advance(10 * MINUTES + 1)
    await until(lambda: verdict(house, "Thermostat") == (True, None))
