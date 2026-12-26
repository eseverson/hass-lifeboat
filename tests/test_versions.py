"""Tests for telling the user that the standby runs older versions."""

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.lifeboat.const import PROTOCOL

from .fake_standby import until
from .household import Household

STORE = "lifeboat.versions"
HA_ISSUE = "standby_home_assistant_outdated"
LIFEBOAT_ISSUE = "standby_lifeboat_outdated"
HOURS = 3600
DAYS = 24 * HOURS


class Clock:
    """The primary's wall clock."""

    now = 1_800_000_000.0


@pytest.fixture
def clock() -> Iterator[Clock]:
    """This server runs Home Assistant 2027.1.2."""
    clock = Clock()
    with patch("custom_components.lifeboat.versions.wall_time", lambda: clock.now), patch("custom_components.lifeboat.versions.HA_VERSION", "2027.1.2"):
        yield clock


async def after(house: Household, clock: Clock, seconds: float) -> ir.IssueEntry | None:
    """Let time pass, and return the issue about Home Assistant."""
    clock.now += seconds
    # A heartbeat in flight would time out.
    await until(lambda: house.pauses.waiting)
    # A little more than the interval, because the clock of the tests is only exact to a second.
    await house.later(HOURS + 2)
    return house.issue(HA_ISSUE)


async def test_an_older_home_assistant_is_reported_after_two_weeks(house: Household, clock: Clock) -> None:
    house.hello(ha_version="2026.12.3")
    await house.start()
    assert house.issue(HA_ISSUE) is None
    assert await after(house, clock, 14 * DAYS - 1) is None
    found = await after(house, clock, 1)
    assert (found.severity, found.is_fixable, found.translation_placeholders) == (ir.IssueSeverity.WARNING, False, {"standby": "2026.12.3", "primary": "2027.1.2"})
    # Updating the standby restarts it, which ends the connection.
    house.hello(ha_version="2027.1.0")
    await house.reconnect()
    assert house.issue(HA_ISSUE) is None


@pytest.mark.parametrize("version", ["2027.1.0", "2027.1.0.dev202612260214", "2027.1.2", "2027.2.0b1", "2028.1.0", "unknown", "", 5, None])
async def test_what_is_not_an_older_release_is_not_reported(house: Household, clock: Clock, version: Any) -> None:
    house.hello(ha_version=version)
    await house.start()
    assert await after(house, clock, 15 * DAYS) is None
    assert await after(house, clock, 15 * DAYS) is None


async def test_the_two_weeks_start_over_once_the_standby_has_caught_up(house: Household, clock: Clock) -> None:
    house.hello(ha_version="2026.12.3")
    await house.start()
    await after(house, clock, 10 * DAYS)
    house.hello(ha_version="2027.1.0")
    await house.reconnect()
    house.hello(ha_version="2026.12.3")
    await house.reconnect()
    assert await after(house, clock, 10 * DAYS) is None
    assert await after(house, clock, 4 * DAYS) is not None


async def test_the_two_weeks_go_on_across_a_restart(house: Household, clock: Clock, hass_storage: dict[str, Any]) -> None:
    house.hello(ha_version="2026.12.3")
    await house.start()
    began = clock.now
    assert hass_storage[STORE]["data"] == {"behind_since": began}
    clock.now += 14 * DAYS
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    await house.start()
    assert house.issue(HA_ISSUE) is not None
    # Lifeboat says nothing any more once it is unloaded, and leaves nothing behind once it is removed.
    assert await house.hass.config_entries.async_unload(house.entry.entry_id)
    assert house.issue(HA_ISSUE) is None
    await house.hass.config_entries.async_remove(house.entry.entry_id)
    assert STORE not in hass_storage


@pytest.mark.parametrize("stored", [[], {}, {"behind_since": "yesterday"}, {"behind_since": None}, {"behind_since": 9e12}], ids=str)
async def test_a_record_that_makes_no_sense_starts_the_two_weeks_over(house: Household, clock: Clock, hass_storage: dict[str, Any], stored: Any) -> None:
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": stored}
    house.hello(ha_version="2026.12.3")
    await house.start()
    assert await after(house, clock, 13 * DAYS) is None
    assert await after(house, clock, 1 * DAYS) is not None


async def test_nothing_is_said_about_a_standby_that_is_away(house: Household, clock: Clock) -> None:
    """It may be off because it is being updated."""
    house.hello(ha_version="2026.12.3")
    await house.start()
    await house.server.drop()
    await until(lambda: not house.entry.runtime_data.link.connected)
    assert await after(house, clock, 15 * DAYS) is None


# The first version that says which one it is was 0.2.0.
@pytest.mark.parametrize(("version", "shown"), [("0.1.9", "0.1.9"), (None, "0.1.0")])
async def test_an_older_lifeboat_is_reported_at_once(house: Household, version: str | None, shown: str) -> None:
    with patch("custom_components.lifeboat.versions.async_get_integration") as get:
        get.return_value.version = "0.10.0"
        house.hello(lifeboat_version=version)
        await house.start()
        found = house.issue(LIFEBOAT_ISSUE)
        assert (found.severity, found.is_fixable, found.translation_placeholders) == (ir.IssueSeverity.WARNING, False, {"standby": shown, "primary": "0.10.0"})
        house.hello(lifeboat_version="0.10.0")
        await house.reconnect()
        assert house.issue(LIFEBOAT_ISSUE) is None


@pytest.mark.parametrize("changes", [{}, {"lifeboat_version": "99.0.0"}, {"lifeboat_version": "main"}, {"lifeboat_version": "0.0.1", "protocol": PROTOCOL + 1}], ids=["same", "newer", "not a number", "another issue says so"])
async def test_a_lifeboat_that_is_not_older_is_not_reported(house: Household, changes: dict[str, Any]) -> None:
    house.hello(**changes)
    await house.start()
    assert house.issue(LIFEBOAT_ISSUE) is None


async def test_the_sensor_shows_the_versions_of_the_standby(house: Household) -> None:
    def shown() -> tuple[Any, Any]:
        attributes = house.hass.states.get("sensor.lifeboat_coverage").attributes
        return attributes.get("standby_home_assistant"), attributes.get("standby_lifeboat")

    house.hello(ha_version="2026.12.3", lifeboat_version="0.2.0")
    await house.start()
    assert shown() == ("2026.12.3", "0.2.0")
    house.hello(ha_version="2027.1.0", lifeboat_version="0.3.0")
    await house.reconnect()
    assert shown() == ("2027.1.0", "0.3.0")
    house.hello(ha_version=None, lifeboat_version=None)
    await house.reconnect()
    assert shown() == (None, None)
