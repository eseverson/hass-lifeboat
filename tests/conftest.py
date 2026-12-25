"""Shared fixtures: a standby with a clock and a network the tests control."""

import asyncio
import logging
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from aiohomekit.exceptions import AuthenticationError
from homeassistant.components.homekit_controller.const import KNOWN_DEVICES
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.lifeboat.const import DOMAIN

from .fake_accessory import PRIVATE_KEY, FakeAccessory
from .fake_devices import NEW_PSK, NOISE_PSK, ESPHomeNetwork, FakeReconnectLogic, WLEDNetwork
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
        patch("custom_components.lifeboat.outbox.tcp_open", world.tcp_open),
        patch("custom_components.lifeboat.safety.monotonic", lambda: world.mono),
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
    """A standby for the primary to connect to. No test may log its token, a pairing code, or the key of a device or of a controller."""
    caplog.set_level(logging.DEBUG, "custom_components.lifeboat")
    caplog.set_level(logging.DEBUG, "homeassistant")
    server = FakeStandby()
    await server.start()
    yield server
    await server.close()
    for when in ("setup", "call"):
        assert not [record for record in caplog.get_records(when) if any(secret in caplog.handler.format(record) for secret in (TOKEN, CODE, QR_CODE, NOISE_PSK, NEW_PSK, PRIVATE_KEY))]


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
async def wled(hass: HomeAssistant):
    """The WLED devices in reach of Home Assistant's own integration."""
    network = WLEDNetwork()
    with (
        patch("homeassistant.components.wled.config_flow.WLED", network.client),
        patch("homeassistant.components.wled.coordinator.WLED", network.client),
        patch("homeassistant.components.wled.coordinator.WLEDReleases", network.releases),
    ):
        yield network
        await _unload(hass, "wled")


@pytest.fixture
async def esphome(hass: HomeAssistant, mock_bluetooth: None, mock_async_zeroconf: MagicMock):
    """The ESPHome devices in reach of Home Assistant's own integration."""
    network = ESPHomeNetwork()
    with (
        patch("homeassistant.components.esphome.config_flow.APIClient", network.client),
        patch("homeassistant.components.esphome.manager.APIClient", network.client),
        patch("homeassistant.components.esphome.manager.ReconnectLogic", FakeReconnectLogic),
        # It comes with Assist, which wants a folder and a program.
        patch("homeassistant.components.tts._init_tts_cache_dir", return_value=""),
        patch("homeassistant.components.tts._get_cache_files", return_value={}),
        patch("homeassistant.components.ffmpeg.FFVersion.get_version", return_value="7.0"),
    ):
        assert await async_setup_component(hass, "homeassistant", {})
        yield network
        await _unload(hass, "esphome")


@pytest.fixture
async def accessories(hass: HomeAssistant, socket_enabled: None, mock_async_zeroconf: MagicMock, mock_bluetooth: None, tmp_path: Path):
    """Starts HomeKit accessories in reach of Home Assistant's own integration: an async function that returns another one each time."""
    started: list[FakeAccessory] = []

    async def start(*, bridge: bool = False) -> FakeAccessory:
        started.append(await FakeAccessory.start(tmp_path / f"accessory-{len(started)}.state", bridge=bridge))
        return started[-1]

    with (
        # The library wants the browser with which Home Assistant discovers accessories.
        patch("aiohomekit.zeroconf.find_brower_for_hap_type"),
        # It waits ten seconds for one that is off.
        patch("aiohomekit.controller.ip.pairing.asyncio_timeout", lambda _: asyncio.timeout(2)),
        # The integration sets a timer after each poll, which it does not cancel when it is unloaded, and subscribes with a delay, which could fall into any part of a test.
        patch.multiple("homeassistant.components.homekit_controller.connection", DEBOUNCE_COOLDOWN=0, SUBSCRIBE_COOLDOWN=0),
    ):
        yield start
        await _unload(hass, "homekit_controller")
        # When it stops, Home Assistant also disconnects what it could not set up. That raises the error once more if the accessory has rejected the key.
        for device in (devices := hass.data.get(KNOWN_DEVICES, {})).values():
            with suppress(AuthenticationError):
                await device.pairing.shutdown()
        devices.clear()
        for accessory in started:
            await accessory.stop()


@pytest.fixture
async def accessory(accessories) -> FakeAccessory:
    """A HomeKit thermostat."""
    return await accessories()


async def _unload(hass: HomeAssistant, domain: str) -> None:
    for entry in hass.config_entries.async_loaded_entries(domain):
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
def house(hass: HomeAssistant, primary_entry: MockConfigEntry, server: FakeStandby, home: Home, matter: FakeMatterHelpers, pauses: Pauses) -> Household:
    return Household(hass, primary_entry, server, home, matter, pauses)
