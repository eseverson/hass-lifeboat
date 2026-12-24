"""Shared fixtures: a standby with a clock and a network the tests control."""

import asyncio
import logging
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.lifeboat.const import DOMAIN

from .fake_matter import CODE, QR_CODE, FakeMatterClient, FakeMatterHelpers
from .fake_standby import TOKEN, FakeStandby, Pauses
from .home import Home
from .household import Household

HELLO = {
    "type": "lifeboat/hello",
    "protocol": 1,
    "primary_name": "noir",
    "primary_host": "primary.test",
    "primary_port": 8123,
    "router_host": "router.test",
}


@dataclass
class World:
    """The time and the network as the standby sees them."""

    mono: float = 1000.0
    wall: float = datetime(2026, 12, 23, 14, 5, tzinfo=UTC).timestamp()
    open_hosts: set[str] = field(default_factory=lambda: {"primary.test", "router.test"})

    probed: list[tuple[str, int]] = field(default_factory=list)

    async def tcp_open(self, host: str, port: int, timeout: float = 5) -> bool:
        self.probed.append((host, port))
        return host in self.open_hosts

    async def advance(self, hass: HomeAssistant, seconds: float) -> None:
        """Let time pass, then run whatever was due."""
        self.mono += seconds
        self.wall += seconds
        # Far enough for both the evaluation loop and a pending retry.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        # The loop runs as a background task, which block_till_done does not wait for.
        for _ in range(10):
            await asyncio.sleep(0)
        await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration under test."""


@pytest.fixture
def world():
    world = World()
    with (
        patch("custom_components.lifeboat.watch.monotonic", lambda: world.mono),
        patch("custom_components.lifeboat.watch.wall_time", lambda: world.wall),
        patch("custom_components.lifeboat.watch.tcp_open", world.tcp_open),
    ):
        yield world


@pytest.fixture
async def standby(hass: HomeAssistant, world: World, hass_storage: dict[str, Any]) -> MockConfigEntry:
    """A set-up standby that notifies notify.phone."""
    await hass.config.async_set_time_zone("Europe/Helsinki")
    entry = MockConfigEntry(domain=DOMAIN, data={"role": "standby"}, options={"notify_actions": ["notify.phone"], "away_hint": "Turn on Tailscale."})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def primary(hass: HomeAssistant, hass_ws_client, standby: MockConfigEntry):
    """The primary's connection: an async function that sends one command and returns the reply."""
    client = await hass_ws_client(hass)

    async def send(command: str | dict[str, Any], **fields: Any) -> dict[str, Any]:
        message = {"type": command} if isinstance(command, str) else command
        await client.send_json_auto_id({**message, **fields})
        reply = await client.receive_json()
        await hass.async_block_till_done()
        return reply

    return send


@pytest.fixture
async def server(socket_enabled: None, caplog: pytest.LogCaptureFixture):
    """A standby for the primary to connect to. No test may log its token or a pairing code."""
    caplog.set_level(logging.DEBUG, "custom_components.lifeboat")
    caplog.set_level(logging.DEBUG, "homeassistant")
    server = FakeStandby()
    await server.start()
    yield server
    await server.close()
    for when in ("setup", "call"):
        assert not [record for record in caplog.get_records(when) if any(secret in caplog.handler.format(record) for secret in (TOKEN, CODE, QR_CODE))]


@pytest.fixture
def pauses():
    pauses = Pauses()
    with patch("custom_components.lifeboat.link.sleep", pauses):
        yield pauses


@pytest.fixture
def primary_entry(hass: HomeAssistant, server: FakeStandby, pauses: Pauses) -> MockConfigEntry:
    """A primary's config entry, not yet set up."""
    hass.config.location_name = "noir"
    data = {"role": "primary", "url": server.url, "token": TOKEN, "label": "critical", "address": "http://primary.test:8123", "router_host": "router.test"}
    entry = MockConfigEntry(domain=DOMAIN, title="Lifeboat primary", data=data)
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def home(hass: HomeAssistant) -> Home:
    return Home(hass)


@pytest.fixture
def matter(hass: HomeAssistant, home: Home, monkeypatch: pytest.MonkeyPatch):
    """A running Matter integration whose devices and server are fake."""
    helpers = FakeMatterHelpers(FakeMatterClient())
    monkeypatch.setitem(sys.modules, "homeassistant.components.matter.helpers", helpers)
    entry = home.entry("matter")
    entry.mock_state(hass, ConfigEntryState.LOADED)
    yield helpers
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


@pytest.fixture
def house(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, home: Home, matter: FakeMatterHelpers, pauses: Pauses) -> Household:
    return Household(hass, primary_entry, server, home, matter, pauses)
