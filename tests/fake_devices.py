"""WLED and ESPHome devices behind the libraries that Home Assistant's integrations talk to them with. Everything above the libraries is real."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from aioesphomeapi import APIClient, APIConnectionError, APIVersion, DeviceInfo, EncryptionPlaintextAPIError, InvalidEncryptionKeyAPIError, RequiresEncryptionAPIError, ResolveAPIError, SwitchInfo
from aioesphomeapi.model import DeviceCapabilities
from homeassistant.config_entries import SOURCE_USER, ConfigEntry
from homeassistant.core import HomeAssistant
from wled import WLED, Device, Releases, WLEDConnectionError

# Nothing may log this. It is a well-formed key, 32 bytes in base64.
NOISE_PSK = "QRTIErOb/fcE9Ukd/5qA3RGYMn0Y+p06U58SCtOXvPc="
NEW_PSK = "bOFFzzvfpg5DB94DuBGLXD/hMnhpDKgP9UQyBulwWVU="


async def set_up_by_user(hass: HomeAssistant, domain: str, **answer: Any) -> ConfigEntry:
    """What a user does to set up a device, on either instance."""
    form = await hass.config_entries.flow.async_init(domain, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(form["flow_id"], answer)
    if result.get("step_id") == "encryption_key":
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"noise_psk": NOISE_PSK})
    await hass.async_block_till_done()
    return result["result"]


@dataclass
class FakeESPHome:
    """An ESPHome device with one switch."""

    host: str
    mac: str = "11:22:33:44:55:AA"
    name: str = "desk"
    psk: str | None = NOISE_PSK
    # Whether it takes a key while it has none, as with `encryption:` but no key in its configuration.
    takes_key: bool = False
    port: int = 6053
    info: dict[str, Any] = field(default_factory=dict)

    def device_info(self) -> DeviceInfo:
        return DeviceInfo(name=self.name, friendly_name=self.name.title(), mac_address=self.mac, esphome_version="2026.12.0", api_encryption_supported=self.takes_key or self.psk is not None, **self.info)


class ESPHomeNetwork:
    """Stands in for aioesphomeapi."""

    def __init__(self) -> None:
        self.devices: list[FakeESPHome] = []
        # The keys set on a device, by MAC address. An empty one clears the key.
        self.keys_set: list[tuple[str, bytes]] = []
        # Where a config entry connected to a device, as opposed to a flow that only asks who is there.
        self.sessions: list[str] = []
        # What a connection attempt does instead of connecting.
        self.connecting: Callable[[], Any] | None = None

    def add(self, host: str = "desk.test", **changes: Any) -> FakeESPHome:
        self.devices.append(FakeESPHome(host, **changes))
        return self.devices[-1]

    def client(self, host: str, port: int, password: str | None, *, noise_psk: str | None = None, **_: Any) -> MagicMock:
        """Stands in for APIClient."""
        found = next((device for device in self.devices if (device.host, device.port) == (host, port)), None)

        async def connect(login: bool = False, **_: Any) -> None:
            if self.connecting is not None:
                await self.connecting()
            if found is None:
                raise ResolveAPIError
            if found.psk and not noise_psk:
                raise RequiresEncryptionAPIError
            if noise_psk and not found.psk:
                raise EncryptionPlaintextAPIError
            if (found.psk or None) != (noise_psk or None):
                raise InvalidEncryptionKeyAPIError("Invalid key", found.name, found.mac)

        async def set_key(key: bytes) -> bool:
            if found not in self.devices:
                raise APIConnectionError
            self.keys_set.append((found.mac, key))
            found.psk, found.takes_key = key.decode() or None, True
            return True

        client = MagicMock(spec=APIClient)
        client.connect = connect
        client.api_version = APIVersion(1, 14)
        client.connected_address = "192.0.2.1"
        client.outgoing_connection_target = False
        client.noise_encryption_set_key = set_key
        client.session = lambda: self.sessions.append(host)
        if found is not None:
            entities = [SwitchInfo(object_id="relay", key=1, name="Relay")]
            client.device_info = AsyncMock(side_effect=found.device_info)
            client.device_info_and_list_entities = AsyncMock(side_effect=lambda: (found.device_info(), entities, []))
            client.device_capabilities_compat = AsyncMock(return_value=DeviceCapabilities())
        return client


class FakeReconnectLogic:
    """Stands in for ReconnectLogic: connects once, right away."""

    def __init__(self, *, client: MagicMock, on_connect: Callable[[], Any], on_connect_error: Callable[[Exception], Any], **_: Any) -> None:
        self.name: str | None = None
        self.deep_sleep = False
        self._client = client
        self._on_connect = on_connect
        self._on_connect_error = on_connect_error

    async def start(self) -> None:
        try:
            await self._client.connect()
        except APIConnectionError as err:
            await self._on_connect_error(err)
            return
        self._client.session()
        await self._on_connect()

    async def stop(self) -> None: ...

    def stop_callback(self) -> None: ...


class WLEDNetwork:
    """Stands in for the wled library."""

    def __init__(self) -> None:
        # MAC addresses by host.
        self.devices: dict[str, str] = {}
        self.connecting: Callable[[], Any] | None = None

    def client(self, host: str, **_: Any) -> MagicMock:
        """Stands in for WLED."""

        async def update(**_: Any) -> Device:
            if self.connecting is not None:
                await self.connecting()
            if host not in self.devices:
                raise WLEDConnectionError
            return _wled(self.devices[host])

        client = MagicMock(spec=WLED)
        client.update = update
        client.connected = False
        client.host = host
        return client

    def releases(self, **_: Any) -> MagicMock:
        """Stands in for WLEDReleases, which would ask GitHub."""
        return MagicMock(releases=AsyncMock(return_value=Releases(beta=None, stable=None, nightly=None, repo="wled/WLED")))


def _wled(mac: str) -> Device:
    segment = {"id": 0, "start": 0, "stop": 30, "len": 30, "on": True, "bri": 255, "col": [[255, 0, 0], [0, 0, 0], [0, 0, 0]], "lc": 1}
    return Device.from_dict(
        {
            "info": {"ver": "16.0.0", "vid": 2612010, "name": "Shelf", "mac": mac, "leds": {"count": 30, "lc": 1, "seglc": [1]}, "fs": {"u": 1, "t": 100, "pmt": 0}, "fxcount": 1, "palcount": 1},
            "state": {"on": True, "bri": 200, "seg": [segment], "nl": {"on": False, "dur": 60, "mode": 1, "tbri": 0}, "udpn": {"send": False, "recv": True}, "lor": 0},
            "effects": ["Solid"],
            "palettes": {"0": "Default"},
            "presets": {},
        }
    )

