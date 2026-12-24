"""Tests for the config and options flows."""

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from custom_components.lifeboat.const import DOMAIN


async def start_standby(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["standby"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "standby"})
    assert result["type"] is FlowResultType.FORM
    return result


async def test_standby_entry(hass: HomeAssistant) -> None:
    async_mock_service(hass, "notify", "phone")
    result = await start_standby(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"notify_actions": ["notify.phone"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"role": "standby"}
    assert result["options"] == {"notify_actions": ["notify.phone"], "away_hint": ""}
    await hass.async_block_till_done()


async def test_only_one_entry(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, data={"role": "standby"}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_options_can_change_and_clear(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    watcher = standby.runtime_data
    result = await hass.config_entries.options.async_init(standby.entry_id)
    assert result["type"] is FlowResultType.FORM
    # An emptied text field is left out of the input.
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"notify_actions": ["notify.tablet"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert standby.options == {"notify_actions": ["notify.tablet"], "away_hint": ""}
    # A reload would restart the startup grace and delay detection.
    assert standby.runtime_data is watcher
