"""The outage alert has to work even if everything that deals with devices is broken, as an update of Home Assistant can leave it."""

import ast
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from custom_components.lifeboat.api import DEVICE_COMMANDS
from custom_components.lifeboat.const import DOMAIN

from .conftest import HELLO, World
from .fake_standby import FakeStandby, Pauses, until

PACKAGE = "custom_components.lifeboat"
FOLDER = Path(__file__).parents[1] / "custom_components" / DOMAIN
# What the alert consists of, on either server. A module that is added here must not import anything that only some devices need.
CORE = {"__init__", "api", "config_flow", "const", "label", "link", "network", "outage", "outbox", "primary", "storage", "watch"}
OTHERS = sorted({path.stem for path in FOLDER.glob("*.py")} - CORE)
NOT_STARTED = "Lifeboat could not start what controls devices on the standby: see the log there"


def _imported(module: str) -> set[str]:
    """The modules of Lifeboat that this one imports as it is loaded."""
    tree = ast.parse((FOLDER / f"{module}.py").read_text())
    return {node.module for node in tree.body if isinstance(node, ast.ImportFrom) and node.level == 1}


@contextmanager
def missing(*modules: str) -> Iterator[None]:
    """As if these could not be imported, nor what is built on them: that is imported anew, because earlier tests have loaded it."""
    package = sys.modules[PACKAGE]
    loaded = {name: getattr(package, name) for name in OTHERS if hasattr(package, name)}
    with patch.dict(sys.modules):
        for name in OTHERS:
            sys.modules.pop(f"{PACKAGE}.{name}", None)
        sys.modules.update({f"{PACKAGE}.{module}": None for module in modules})
        try:
            yield
        finally:
            # Other tests patch what is in the modules they have imported.
            for name in OTHERS:
                if name in loaded:
                    setattr(package, name, loaded[name])
                elif hasattr(package, name):
                    delattr(package, name)


def test_the_alert_imports_nothing_else() -> None:
    assert {module: found for module in CORE if (found := _imported(module) - CORE)} == {}


@pytest.fixture
async def frontend(hass: HomeAssistant) -> None:
    """Loaded beforehand, because it cannot be while modules are missing."""
    assert await async_setup_component(hass, "frontend", {})


@pytest.mark.parametrize("modules", [OTHERS, *([module] for module in OTHERS)], ids=lambda modules: modules[0] if len(modules) == 1 else "all")
async def test_a_standby_announces_an_outage_without(hass: HomeAssistant, world: World, frontend: None, hass_ws_client, caplog: pytest.LogCaptureFixture, modules: list[str]) -> None:
    phone = async_mock_service(hass, "notify", "phone")
    entry = MockConfigEntry(domain=DOMAIN, data={"role": "standby"}, options={"notify_actions": ["notify.phone"]})
    entry.add_to_hass(hass)
    with missing(*modules):
        assert await hass.config_entries.async_setup(entry.entry_id)
        client = await hass_ws_client(hass)

        async def send(command: dict[str, Any]) -> dict[str, Any]:
            await client.send_json_auto_id(command)
            return await client.receive_json()

        assert (await send(HELLO))["success"]
        assert (await send({"type": "lifeboat/heartbeat"}))["success"]
        assert (await send({"type": "lifeboat/test_alert"}))["success"]
        world.open_hosts.discard("primary.test")
        await world.advance(hass, 200)
        world.open_hosts.add("primary.test")
        assert (await send({"type": "lifeboat/heartbeat"}))["success"]
        await hass.async_block_till_done()
        assert [call.data["title"] for call in phone] == ["Lifeboat test alert", "noir is down", "noir is back"]
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.config_entries.async_remove(entry.entry_id)


async def test_the_primary_is_told_what_the_standby_lacks(hass: HomeAssistant, world: World, frontend: None, hass_ws_client) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"role": "standby"}, options={"notify_actions": ["notify.phone"]})
    entry.add_to_hass(hass)
    async_mock_service(hass, "notify", "phone")
    with missing(*OTHERS):
        assert await hass.config_entries.async_setup(entry.entry_id)
        client = await hass_ws_client(hass)
        await client.send_json_auto_id(HELLO)
        version = str((await async_get_integration(hass, DOMAIN)).version)
        assert (await client.receive_json())["result"] == {"protocol": 1, "ha_version": HA_VERSION, "lifeboat_version": version, "matter_fabric": None, "matter_label": None, "homekit_controller": None, "homekit_key": None, "homekit_error": NOT_STARTED}
        for command in DEVICE_COMMANDS:
            await client.send_json_auto_id({"type": command, "anything": 1})
            assert (await client.receive_json())["error"] == {"code": "not_started", "message": NOT_STARTED}
        await world.advance(hass, 1)
        await client.send_json_auto_id({"type": "lifeboat/heartbeat"})
        assert (await client.receive_json())["result"] == {"alert_problems": ["The alerts about leaks, smoke and gas could not be started on the standby: see the log there"]}


async def test_those_without_rights_are_told_nothing(hass: HomeAssistant, frontend: None, hass_ws_client, hass_read_only_access_token: str) -> None:
    with missing("device_api"):
        assert await async_setup_component(hass, DOMAIN, {})
        client = await hass_ws_client(hass, hass_read_only_access_token)
        for command in DEVICE_COMMANDS:
            await client.send_json_auto_id({"type": command})
            assert (await client.receive_json())["error"]["code"] == "unauthorized"


async def test_stand_ins_exist_for_all_commands_about_devices(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    alone = {"lifeboat/hello", "lifeboat/heartbeat", "lifeboat/goodbye", "lifeboat/test_alert"}
    assert {name for name in hass.data["websocket_api"] if name.startswith("lifeboat/")} == {*DEVICE_COMMANDS, *alone}


@pytest.mark.parametrize("modules", [OTHERS, ["keeper"], ["coverage"], ["sensor"], ["zigbee"]], ids=lambda modules: modules[0] if len(modules) == 1 else "all")
async def test_a_primary_sends_heartbeats_without(hass: HomeAssistant, frontend: None, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses, hass_storage: dict[str, Any], modules: list[str]) -> None:
    # Whatever it is, it is not to be lost.
    stored = {"version": 1, "minor_version": 1, "key": "lifeboat.primary", "data": {"matter_fabric": "F", "adopted": {}, "replaced": {}, "last_slot": []}}
    hass_storage["lifeboat.primary"] = stored
    with missing(*modules):
        assert await hass.config_entries.async_setup(primary_entry.entry_id)
        await until(lambda: "heartbeat" in server.types())
        await hass.services.async_call(DOMAIN, "send_test_alert", {}, blocking=True)
        assert ir.async_get(hass).async_get_issue(DOMAIN, "sharing_not_started")
        assert await hass.config_entries.async_unload(primary_entry.entry_id)
    assert server.types()[-1] == "goodbye"
    assert hass_storage["lifeboat.primary"]["data"].items() >= stored["data"].items()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, "sharing_not_started")
    assert primary_entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize("broken", ["keeper.Keeper.async_start", "coverage.Coverage.async_start", "keeper.Keeper.__init__"])
async def test_a_primary_whose_sharing_fails_to_start_sends_heartbeats(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses, broken: str) -> None:
    with patch(f"{PACKAGE}.{broken}", side_effect=AttributeError("changed")):
        assert await hass.config_entries.async_setup(primary_entry.entry_id)
        await until(lambda: "heartbeat" in server.types())
    assert ir.async_get(hass).async_get_issue(DOMAIN, "sharing_not_started")
    await hass.async_block_till_done()
    # Nothing that was half started goes on.
    assert set(server.types()) == {"hello", "heartbeat"}
    # Once it works again, so does everything.
    assert await hass.config_entries.async_reload(primary_entry.entry_id)
    assert not ir.async_get(hass).async_get_issue(DOMAIN, "sharing_not_started")
    assert primary_entry.runtime_data.keeper and hass.states.get("sensor.lifeboat_coverage")


async def test_a_primary_that_cannot_compare_versions_does_all_else(hass: HomeAssistant, frontend: None, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    with missing("versions"):
        assert await hass.config_entries.async_setup(primary_entry.entry_id)
        await until(lambda: "heartbeat" in server.types())
        assert not ir.async_get(hass).async_get_issue(DOMAIN, "sharing_not_started")
        assert primary_entry.runtime_data.keeper


async def test_a_test_alert_that_fails_says_why_without_the_keeper(hass: HomeAssistant, frontend: None, primary_entry: MockConfigEntry, server: FakeStandby, pauses: Pauses) -> None:
    server.replies["lifeboat/test_alert"] = "test_alert_failed"
    with missing("keeper"):
        assert await hass.config_entries.async_setup(primary_entry.entry_id)
        await until(lambda: "heartbeat" in server.types())
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "send_test_alert", {}, blocking=True)
