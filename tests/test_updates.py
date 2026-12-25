"""Tests for keeping firmware updates off the standby."""

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from awesomeversion import AwesomeVersion
from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from wled import Releases

from .fake_devices import WLEDNetwork, set_up_by_user
from .home import Home

SHELF = {"type": "lifeboat/adopt_entry", "kind": "wled", "host": "shelf.test", "unique_id": "aabbccddeeff"}
INTEGRATION = er.RegistryEntryDisabler.INTEGRATION


@pytest.fixture
def shelf(wled: WLEDNetwork):
    """A WLED device with an update to offer."""
    wled.devices["shelf.test"] = "aabbccddeeff"
    releases = AsyncMock(return_value=Releases(beta=None, stable=AwesomeVersion("16.1.0"), nightly=None, repo="wled/WLED"))
    with patch("homeassistant.components.wled.coordinator.WLEDReleases") as library:
        library.return_value.releases = releases
        yield


def update_entity(hass: HomeAssistant) -> er.RegistryEntry:
    [entry] = [entry for entry in er.async_get(hass).entities.values() if entry.domain == "update"]
    return entry


def offered(hass: HomeAssistant) -> list[str]:
    return hass.states.async_entity_ids("update")


async def enable_by_hand(hass: HomeAssistant) -> None:
    er.async_get(hass).async_update_entity(update_entity(hass).entity_id, disabled_by=None)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1))
    await hass.async_block_till_done()


async def test_the_standby_offers_no_update_for_a_shared_device(hass: HomeAssistant, primary, shelf: None) -> None:
    assert (await primary(SHELF))["success"]
    assert update_entity(hass).disabled_by is INTEGRATION
    assert offered(hass) == []
    assert hass.states.async_entity_ids("light")


async def test_nor_for_one_that_was_there_before_lifeboat(hass: HomeAssistant, world, shelf: None) -> None:
    await set_up_by_user(hass, "wled", host="shelf.test")
    assert offered(hass)
    entry = MockConfigEntry(domain="lifeboat", data={"role": "standby"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert offered(hass) == []


async def test_an_update_enabled_by_hand_stays(hass: HomeAssistant, primary, standby: MockConfigEntry, shelf: None) -> None:
    await primary(SHELF)
    await enable_by_hand(hass)
    assert offered(hass)
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()
    assert update_entity(hass).disabled_by is None
    assert offered(hass)


@pytest.mark.parametrize(("platform", "disabled_by"), [("matter", INTEGRATION), ("mqtt", INTEGRATION), ("esphome", INTEGRATION), ("hacs", None)])
async def test_only_of_the_kinds_that_are_shared(hass: HomeAssistant, standby: MockConfigEntry, home: Home, platform: str, disabled_by: Any) -> None:
    home.entity("update.firmware", platform)
    hass.states.async_set("update.firmware", "on")
    # Not in the registry, and no update.
    hass.states.async_set("update.other", "on")
    home.entity("light.lamp", platform)
    hass.states.async_set("light.lamp", "on")
    await hass.async_block_till_done()
    assert update_entity(hass).disabled_by is disabled_by
    assert er.async_get(hass).async_get("light.lamp").disabled_by is None


async def test_the_primary_keeps_its_updates(hass: HomeAssistant, primary_entry: MockConfigEntry, home: Home) -> None:
    assert await hass.config_entries.async_setup(primary_entry.entry_id)
    home.entity("update.firmware", "wled")
    hass.states.async_set("update.firmware", "on")
    await hass.async_block_till_done()
    assert update_entity(hass).disabled_by is None
