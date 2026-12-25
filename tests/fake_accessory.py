"""A HomeKit accessory on this computer. It is one of HAP-python's, so Home Assistant's own integration talks to a real server."""

import asyncio
import logging
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from homeassistant.components.homekit_controller.const import KNOWN_DEVICES
from homeassistant.config_entries import SOURCE_USER, ConfigEntry
from homeassistant.core import HomeAssistant
from pyhap import tlv
from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.hap_handler import HAP_TLV_STATES, HAP_TLV_TAGS, HAPResponse, HAPServerHandler
from pyhap.hap_protocol import HAPServerProtocol
from pyhap.hap_server import HAPServer
from pytest_homeassistant.common import MockConfigEntry

# Nothing may log this: the private key of every controller that pair() makes, 32 bytes in hex. An accessory tells controllers apart by their IDs.
PRIVATE_KEY = "4f9d1c0e7ab25368d1e40b97c3f8625a0de17b946c52f8a3b06e9d2471c5fa38"

_HOST = "127.0.0.1"

# The accessory is another device, so what it logs does not belong in Home Assistant's log. A controller that it does not know is an error to it.
logging.getLogger("pyhap").setLevel(logging.CRITICAL)


async def set_up_entry(hass: HomeAssistant, data: dict[str, Any], *, source: str = SOURCE_USER, title: str = "Thermostat") -> ConfigEntry:
    """Add an accessory to Home Assistant with this entry data, as FakeAccessory.pair() returns it. Whether it could connect is for the test to look at."""
    entry = MockConfigEntry(domain="homekit_controller", title=title, unique_id=data["AccessoryPairingID"].lower(), data=data, source=source)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def is_connected(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether Home Assistant has a connection to the accessory right now. The entry stays loaded without one."""
    return bool(hass.data[KNOWN_DEVICES][entry.data["AccessoryPairingID"]].pairing.is_connected)


def without_room() -> Any:
    """While this context lasts, no accessory has room for another controller. HAP-python's take any number of them."""

    def refuse(handler: HAPServerHandler, _: dict[bytes, Any]) -> None:
        # MaxPeers, which HAP-python does not know.
        handler._send_tlv_pairing_response(tlv.encode(HAP_TLV_TAGS.SEQUENCE_NUM, HAP_TLV_STATES.M2, HAP_TLV_TAGS.ERROR_CODE, b"\x04"))

    return patch.object(HAPServerHandler, "_handle_add_pairing", refuse)


class FakeAccessory:
    """A thermostat, or a bridge with a lock and a leak sensor."""

    def __init__(self, driver: AccessoryDriver) -> None:
        self.driver = driver
        # Where it listens, also while it is stopped.
        self.port = 0
        # Whether it ends a connection after it has rejected the key. HAP-python does not, but other accessories may.
        self.hangs_up = False
        # How often a controller has connected.
        self.attempts = 0

    @property
    def connections(self) -> int:
        """How many connections are open."""
        return len(self.driver.http_server.connections)

    @classmethod
    async def start(cls, path: Path, *, bridge: bool = False) -> Self:
        """Start a new accessory that keeps its state in this file."""
        loop = asyncio.get_running_loop()
        # It reads and writes files.
        accessory = cls(await loop.run_in_executor(None, _make_driver, loop, path, bridge))
        await accessory._listen(0)
        return accessory

    async def stop(self) -> None:
        """Turn it off: it ends its connections and refuses new ones."""
        await self.driver.async_stop()

    async def restart(self, *, port: int | None = None) -> None:
        """Turn it on again after stop(), on the same port unless another one is given. 0 stands for any that is free."""
        await self._listen(self.port if port is None else port)

    async def _listen(self, port: int) -> None:
        self.driver.http_server = _Server(self, (_HOST, port), self.driver)
        await self.driver.async_start()
        self.port = self.driver.state.port = self.driver.http_server.server.sockets[0].getsockname()[1]

    def pair(self, *, admin: bool = True) -> dict[str, Any]:
        """Add a new controller without going through the setup code, and return the data of the entry that Home Assistant would have for it."""
        controller_id = str(uuid4())
        public_key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(PRIVATE_KEY)).public_key().public_bytes_raw()
        self.driver.state.add_paired_client(controller_id.encode(), public_key, b"\x01" if admin else b"\x00")
        return {
            "AccessoryPairingID": self.driver.state.mac,
            "AccessoryLTPK": self.driver.state.public_key.public_bytes_raw().hex(),
            "iOSPairingId": controller_id,
            "iOSDeviceLTSK": PRIVATE_KEY,
            "iOSDeviceLTPK": public_key.hex(),
            "AccessoryIP": _HOST,
            "AccessoryIPs": [_HOST],
            "AccessoryPort": self.port,
            "Connection": "IP",
        }

    def controllers(self) -> dict[str, str]:
        """What each controller is, "admin" or "regular", by its ID."""
        state = self.driver.state
        return {state.uuid_to_bytes[known].decode(): "admin" if state.is_admin(known) else "regular" for known in state.paired_clients}

    def drop(self, controller_id: str) -> None:
        """Remove a controller. If no admin is left, that removes the others too."""
        state = self.driver.state
        state.remove_paired_client(UUID(controller_id))
        # HAP-python would go on answering over a connection that is open.
        for connection in list(self.driver.http_server.connections.values()):
            if (known := connection.handler.client_uuid) is not None and known not in state.paired_clients:
                connection.close()


class _Server(HAPServer):
    def __init__(self, accessory: FakeAccessory, *args: Any) -> None:
        super().__init__(*args)
        self.accessory = accessory

    async def async_start(self, loop: asyncio.AbstractEventLoop) -> None:
        """The same as in HAP-python, but with the class below."""
        self.loop = loop
        self.server = await loop.create_server(lambda: _Connection(self.accessory, loop, self.connections, self.accessory_handler), *self._addr_port)
        self.async_cleanup_connections()


class _Connection(HAPServerProtocol):
    def __init__(self, accessory: FakeAccessory, *args: Any) -> None:
        super().__init__(*args)
        self.accessory = accessory

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        self.accessory.attempts += 1

    def _process_response(self, response: HAPResponse) -> None:
        super()._process_response(response)
        if self.accessory.hangs_up and self.request.target == b"/pair-verify" and HAP_TLV_TAGS.ERROR_CODE in tlv.decode(response.body):
            self.close()


def _make_driver(loop: asyncio.AbstractEventLoop, path: Path, bridge: bool) -> AccessoryDriver:
    driver = AccessoryDriver(address=_HOST, persist_file=str(path), loop=loop, advertise=False)
    if bridge:
        accessory = Bridge(driver, "Bridge")
        for name, service in (("Lock", "LockMechanism"), ("Leak", "LeakSensor")):
            bridged = Accessory(driver, name)
            bridged.add_preload_service(service)
            accessory.add_accessory(bridged)
    else:
        accessory = Accessory(driver, "Thermostat")
        accessory.add_preload_service("Thermostat")
    # That would print the setup code.
    accessory.setup_message = lambda: None
    driver.add_accessory(accessory)
    return driver
