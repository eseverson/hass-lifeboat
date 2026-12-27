"""Tests for the config and options flows."""

import ast
import json
from collections import defaultdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

import probatio
import pytest
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.selector import validate_selector
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from custom_components.lifeboat import config_flow
from custom_components.lifeboat.const import DOMAIN

from .fake_standby import TOKEN, FakeStandby, until


async def start_standby(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["primary", "standby"]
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


@pytest.mark.parametrize("action", ["phone", "mobile_app.phone", "notify.", "notify.my phone", "notify.send_message"])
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


@pytest.fixture(autouse=True)
def routers():
    """What answers on a router's DNS port, as this server sees it, and what has been asked."""
    answering = {"router.test"}

    async def tcp_open(host: str, port: int, timeout: float = 5) -> bool:
        assert port == 53
        return host in answering

    with patch("custom_components.lifeboat.watch.tcp_open", tcp_open):
        yield answering


async def start_primary(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "primary"})
    assert result["type"] is FlowResultType.FORM
    return result


def primary_input(server: FakeStandby, **changes: str) -> dict[str, str]:
    return {"url": f"{server.url}/", "token": TOKEN, "address": "https://primary.test", "router_host": " router.test ", **changes}


def suggestions(result) -> dict[str, str]:
    return {str(key): key.description["suggested_value"] for key in result["data_schema"].schema if key.description}


async def test_the_address_defaults_to_the_internal_url(hass: HomeAssistant) -> None:
    await hass.config.async_update(internal_url="http://192.0.2.10:8123")
    result = await start_primary(hass)
    defaults = {str(key): key.default() for key in result["data_schema"].schema if key.default is not probatio.UNDEFINED}
    assert defaults == {"label": "critical", "address": "http://192.0.2.10:8123", "router_host": ""}


async def test_primary_entry(hass: HomeAssistant, server: FakeStandby, pauses) -> None:
    hass.config.location_name = "noir"
    result = await start_primary(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server, label=" "))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"role": "primary", "url": server.url, "token": TOKEN, "label": "critical", "address": "https://primary.test", "router_host": "router.test"}
    assert result["options"] == {}
    hello = server.received[0]
    assert (hello["primary_name"], hello["primary_host"], hello["primary_port"], hello["router_host"]) == ("noir", "primary.test", 443, "router.test")
    await hass.async_block_till_done()
    assert not result["result"].supports_options
    await until(lambda: "heartbeat" in server.types())


@pytest.mark.parametrize(
    ("broken", "error"),
    [
        ({"down": True}, "cannot_connect"),
        ({"token": "another"}, "invalid_auth"),
        ({"hello": "unauthorized"}, "not_admin"),
        ({"hello": "unknown_command"}, "lifeboat_missing"),
        ({"hello": "not_standby"}, "lifeboat_missing"),
        ({"hello": "something_else"}, "cannot_connect"),
        ({"hello": {"protocol": 2}}, "protocol"),
    ],
)
async def test_primary_errors(hass: HomeAssistant, server: FakeStandby, pauses, broken: dict, error: str) -> None:
    good = (server.token, dict(server.replies))
    server.token = broken.get("token", server.token)
    if "hello" in broken:
        server.replies["lifeboat/hello"] = broken["hello"]
    user_input = primary_input(server)
    if "down" in broken:
        user_input["url"] = "http://127.0.0.1:1"
    result = await start_primary(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    # What was typed stays, except the token, which must not be sent back.
    assert suggestions(result)["address"] == "https://primary.test"
    assert result["description_placeholders"]["example_url"]
    assert "token" not in suggestions(result)

    server.token, server.replies = good
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


@pytest.mark.parametrize("field", ["url", "address"])
@pytest.mark.parametrize("value", ["primary.test:8123", "ftp://primary.test", "http://", "http://bad host"])
async def test_primary_urls_are_checked(hass: HomeAssistant, server: FakeStandby, field: str, value: str) -> None:
    result = await start_primary(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server, **{field: value}))
    assert result["errors"] == {field: "invalid_url"}
    assert server.connections == 0


@pytest.mark.parametrize("value", ["ruoter.test", "http://router.test", "router.test:53"])
async def test_setup_refuses_a_router_address_that_does_not_answer(hass: HomeAssistant, server: FakeStandby, pauses, value: str) -> None:
    result = await start_primary(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server, router_host=value))
    assert (result["type"], result["errors"]) == (FlowResultType.FORM, {"router_host": "router_unreachable"})
    assert suggestions(result)["router_host"] == value
    # The standby would take it over from the hello.
    assert server.connections == 0
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server, router_host=" "))
    assert (result["type"], result["data"]["router_host"]) == (FlowResultType.CREATE_ENTRY, "")
    await hass.async_block_till_done()


async def test_reconfigure_refuses_a_router_address_that_does_not_answer(hass: HomeAssistant, server: FakeStandby, pauses, primary_entry: MockConfigEntry, routers: set[str]) -> None:
    lr.async_get(hass).async_create("critical")
    before = dict(primary_entry.data)
    result = await primary_entry.start_reconfigure_flow(hass)
    data = {"url": server.url, "label": "critical", "address": "http://primary.test:8123", "router_host": "192.0.2.1"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert (result["type"], result["errors"]) == (FlowResultType.FORM, {"router_host": "router_unreachable"})
    assert (server.connections, dict(primary_entry.data)) == (0, before)
    routers.add("192.0.2.1")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["reason"] == "reconfigure_successful"
    assert primary_entry.data["router_host"] == "192.0.2.1"
    await hass.async_block_till_done()


async def test_reauth_asks_only_for_the_token(hass: HomeAssistant, server: FakeStandby, pauses, primary_entry: MockConfigEntry) -> None:
    server.token = "new-token"
    result = await primary_entry.start_reauth_flow(hass)
    assert [str(key) for key in result["data_schema"].schema] == ["token"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"token": TOKEN})
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"token": "new-token"})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "reauth_successful")
    assert primary_entry.data["token"] == "new-token"
    assert primary_entry.data["address"] == "http://primary.test:8123"
    await hass.async_block_till_done()


async def test_reauth_works_with_an_incompatible_standby(hass: HomeAssistant, server: FakeStandby, pauses, primary_entry: MockConfigEntry) -> None:
    server.replies["lifeboat/hello"] = {"protocol": 2}
    result = await primary_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"token": TOKEN})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()


async def test_reconfigure_changes_everything_but_the_token(hass: HomeAssistant, server: FakeStandby, pauses, primary_entry: MockConfigEntry) -> None:
    lr.async_get(hass).async_create("Vital")
    result = await primary_entry.start_reconfigure_flow(hass)
    assert [str(key) for key in result["data_schema"].schema] == ["url", "label", "address", "router_host"]
    assert result["description_placeholders"]["example_url"]
    assert suggestions(result) == {"url": server.url, "label": "critical", "address": "http://primary.test:8123", "router_host": "router.test"}
    # An emptied router field is left out of the input.
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"url": server.url, "label": "vital", "address": "http://moved.test:8123"})
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
    assert dict(primary_entry.data) == {"role": "primary", "url": server.url, "token": TOKEN, "label": "vital", "address": "http://moved.test:8123", "router_host": ""}
    await hass.async_block_till_done()


def watching_another(message: dict[str, Any]) -> dict[str, Any] | str:
    """The reply to a hello of a standby that has a primary already."""
    return {"protocol": 1} if message.get("replace") else "other_primary"


async def test_setup_asks_before_it_replaces_another_primary(hass: HomeAssistant, server: FakeStandby, pauses) -> None:
    server.replies["lifeboat/hello"] = watching_another
    result = await start_primary(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server))
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "replace_primary")
    assert result["description_placeholders"]["reason"]
    assert not any("replace" in message for message in server.received)
    assert not lr.async_get(hass).async_list_labels()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert (result["data"]["url"], result["data"]["token"]) == (server.url, TOKEN)
    await hass.async_block_till_done()


async def test_a_replacement_that_fails_shows_the_form_again(hass: HomeAssistant, server: FakeStandby, pauses) -> None:
    server.replies["lifeboat/hello"] = watching_another
    result = await start_primary(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server))
    server.token = "another"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert (result["step_id"], result["errors"]) == ("primary", {"base": "invalid_auth"})
    assert "token" not in suggestions(result)


async def test_reconfigure_asks_before_it_replaces_another_primary(hass: HomeAssistant, server: FakeStandby, pauses, primary_entry: MockConfigEntry) -> None:
    lr.async_get(hass).async_create("critical")
    server.replies["lifeboat/hello"] = watching_another
    before = dict(primary_entry.data)
    result = await primary_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"url": server.url, "label": "critical", "address": "http://moved.test:8123"})
    assert (result["step_id"], dict(primary_entry.data)) == ("replace_primary", before)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "reconfigure_successful"
    assert primary_entry.data["address"] == "http://moved.test:8123"
    await hass.async_block_till_done()


async def test_reauth_never_replaces_another_primary(hass: HomeAssistant, server: FakeStandby, pauses, primary_entry: MockConfigEntry) -> None:
    server.replies["lifeboat/hello"] = watching_another
    result = await primary_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"token": TOKEN})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert not any("replace" in message for message in server.received)


async def test_setup_creates_the_label_if_it_is_missing(hass: HomeAssistant, server: FakeStandby, pauses) -> None:
    def names() -> list[str]:
        return [label.name for label in lr.async_get(hass).async_list_labels()]

    result = await start_primary(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server, token="wrong", label="Vital"))
    assert result["errors"] == {"base": "invalid_auth"}
    assert names() == []
    result = await hass.config_entries.flow.async_configure(result["flow_id"], primary_input(server, label="Vital"))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert names() == ["Vital"]
    await hass.async_block_till_done()


async def test_reconfigure_refuses_a_label_that_does_not_exist(hass: HomeAssistant, server: FakeStandby, pauses, primary_entry: MockConfigEntry) -> None:
    labels = lr.async_get(hass)
    label = labels.async_create("Critical")
    before = dict(primary_entry.data)
    result = await primary_entry.start_reconfigure_flow(hass)
    data = {"url": server.url, "label": "critcal", "address": "http://primary.test:8123"}
    # A new, empty label would release every device.
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert (result["type"], result["errors"]) == (FlowResultType.FORM, {"label": "label_not_found"})
    assert suggestions(result)["label"] == "critcal"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**data, "url": "standby"})
    assert result["errors"] == {"url": "invalid_url", "label": "label_not_found"}
    assert dict(primary_entry.data) == before
    assert list(labels.async_list_labels()) == [label]
    assert server.received == []

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**data, "label": "critical"})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()


async def test_a_standby_cannot_be_reconfigured(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    result = await standby.start_reconfigure_flow(hass)
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "standby_reconfigure")


def test_every_issue_action_and_exception_has_a_string() -> None:
    component = Path(config_flow.__file__).parent
    strings = json.loads((component / "strings.json").read_text())
    for name, issue in strings["issues"].items():
        # Home Assistant shows one or the other, depending on whether the issue is fixable.
        assert ("description" in issue) != ("fix_flow" in issue), name
    fixable = {name for name, issue in strings["issues"].items() if "fix_flow" in issue}
    assert fixable == {"label_changed", "last_slot", "pairing_may_remain", "standby_replaced"}
    assert set(strings["issues"]) - fixable == {"alert_not_ready", "coverage_lost", "devices_not_released", "label_missing", "no_notify_actions", "no_slot", "other_primary", "protocol_mismatch", "sharing_not_started", "standby_home_assistant_outdated", "standby_lifeboat_outdated", "standby_unreachable", "zigbee_not_released", "zigbee_radio_not_free"}
    assert set(strings["exceptions"]) == {"no_pairing", "no_takeover", "not_primary", "not_standby", "pairing_not_removed", "takeover_not_due", "takeover_test_failed", "takeover_test_not_now", "test_alert_failed"}
    actions = yaml.safe_load((component / "services.yaml").read_text())
    assert {name: set((action or {}).get("fields", ())) for name, action in actions.items()} == {name: set(text.get("fields", ())) for name, text in strings["services"].items()}


def test_the_orphan_action_offers_the_devices_that_have_pairings() -> None:
    """The user can only pick what the selector lets through."""
    actions = yaml.safe_load((Path(config_flow.__file__).parent / "services.yaml").read_text())
    selector = validate_selector(actions["remove_orphaned_pairing"]["fields"]["device_id"]["selector"])
    assert [offered["integration"] for offered in selector["device"]["filter"]] == ["matter", "homekit_controller"]


def test_the_strings_are_exactly_the_steps_errors_and_abort_reasons() -> None:
    component = Path(config_flow.__file__).parent
    strings = json.loads((component / "strings.json").read_text())
    assert strings == json.loads((component / "translations" / "en.json").read_text())

    # Read from the source, so that a new one cannot be forgotten. Home Assistant itself has the texts for a finished reauth or reconfigure.
    produced: dict[tuple[str, str], set[str]] = defaultdict(set)
    for top in ast.parse(Path(config_flow.__file__).read_text()).body:
        flows = {"StandbyOptionsFlow": ["options"], "_standby_errors": ["config", "options"]}.get(getattr(top, "name", ""), ["config"])
        for function in ast.walk(top):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            found: dict[str, set[str]] = defaultdict(set)
            for node in ast.walk(function):
                match node:
                    case ast.keyword(arg="step_id", value=ast.Constant(value=str(step))):
                        found["step"].add(step)
                    case ast.Call(func=ast.Attribute(attr="_show_primary_form"), args=[ast.Constant(value=str(step)), *_]):
                        found["step"].add(step)
                    case ast.keyword(arg="reason", value=ast.Constant(value=str(reason))):
                        found["abort"].add(reason)
                    case ast.Dict(values=values):
                        found["error"].update(value.value for value in values if function.name.startswith(("async_step", "_standby_errors")) and isinstance(value, ast.Constant))
                    case ast.Assign(targets=[ast.Subscript(value=ast.Name(id="errors"))], value=ast.Constant(value=str(error))):
                        found["error"].add(error)
                    case ast.Return(value=value) if function.name == "_async_check_standby":
                        found["error"].update(part.value for part in ast.walk(value) if isinstance(part, ast.Constant) and isinstance(part.value, str))
            for flow in flows:
                for section, keys in found.items():
                    produced[flow, section] |= keys
    produced["config", "error"] |= set(config_flow._ERROR_CODES.values())  # noqa: SLF001

    assert {section: set(texts) for section, texts in strings["config"].items()} == {section: produced["config", section] for section in ("step", "error", "abort")}
    assert {section: set(texts) for section, texts in strings["options"].items()} == {section: produced["options", section] for section in ("step", "error")}
