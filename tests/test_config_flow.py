"""Tests for the config and options flows."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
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


def no_actions_issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, "no_notify_actions")


async def test_an_issue_says_that_nobody_is_alerted(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    assert no_actions_issue(hass) is None
    for actions, expected in (([], True), (["notify.phone"], False)):
        result = await hass.config_entries.options.async_init(standby.entry_id)
        await hass.config_entries.options.async_configure(result["flow_id"], {"notify_actions": actions})
        await hass.async_block_till_done()
        assert (no_actions_issue(hass) is not None) is expected


async def test_the_issue_is_raised_at_setup_and_removed_with_the_entry(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"role": "standby"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issue = no_actions_issue(hass)
    assert issue.severity is ir.IssueSeverity.WARNING
    assert not issue.is_fixable
    await hass.config_entries.async_remove(entry.entry_id)
    assert no_actions_issue(hass) is None


@pytest.mark.parametrize("action", ["phone", "mobile_app.phone", "notify.", "notify.my phone"])
async def test_a_typed_action_must_be_a_notify_action(hass: HomeAssistant, action: str) -> None:
    result = await start_standby(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"notify_actions": ["notify.phone", action]})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"notify_actions": "invalid_notify_action"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"notify_actions": ["notify.phone"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_the_options_refuse_an_action_that_is_not_notify(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    result = await hass.config_entries.options.async_init(standby.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"notify_actions": ["phone"]})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"notify_actions": "invalid_notify_action"}
    assert standby.options["notify_actions"] == ["notify.phone"]
