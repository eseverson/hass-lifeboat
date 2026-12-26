"""The HomeKit accessories of the end-to-end test: a thermostat, and a bridge with a lock and a leak sensor.

compose.yml runs this in a container on the test host. It logs what the controllers write and who they are. Two files next to it stand in for what nobody can do over the network: while there is one named `leak`, the leak sensor is wet, and while there is one named `drop`, both accessories have forgotten every controller that is not an admin and accept no new one.
"""

import asyncio
import contextlib
import logging
import signal
from pathlib import Path
from typing import Any

from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.characteristic import Characteristic
from pyhap.const import CATEGORY_DOOR_LOCK, CATEGORY_SENSOR, CATEGORY_THERMOSTAT, HAP_PERMISSIONS
from zeroconf import InterfaceChoice

HERE = Path(__file__).parent
STATE = Path("/state")
# Announced to the whole network, but with an address that only means something on the test host: the setup codes are in the repository.
ADDRESS = "127.0.0.1"

_LOGGER = logging.getLogger("accessories")


class Driver(AccessoryDriver):
    """Runs one accessory, and logs who its controllers are whenever that changes."""

    def __init__(self, name: str, *, port: int, accessory_id: str, code: bytes) -> None:
        state = STATE / f"{name}.state"
        super().__init__(address=ADDRESS, port=port, mac=accessory_id, pincode=code, persist_file=str(state), loop=asyncio.get_running_loop(), interface_choice=InterfaceChoice.Default)
        self.name = name

    def pair(self, controller: bytes, public_key: bytes, permissions: bytes) -> bool:
        if permissions != HAP_PERMISSIONS.ADMIN and (HERE / "drop").exists():
            # Whoever asks is told that it may not do this.
            _LOGGER.info("%s: turned down another controller", self.name)
            return False
        paired = super().pair(controller, public_key, permissions)
        self.tell()
        return paired

    def unpair(self, controller: Any) -> None:
        super().unpair(controller)
        self.tell()

    def tell(self) -> None:
        are_admins = [self.state.is_admin(known) for known in self.state.paired_clients]
        counts = [f"{count} {kind}" for kind, count in (("admin", are_admins.count(True)), ("regular", are_admins.count(False))) if count]
        _LOGGER.info("%s: controllers: %s", self.name, ", ".join(counts) or "none")

    def drop(self) -> None:
        """Forget the regular controllers, without a word to anybody."""
        for known in [known for known in self.state.paired_clients if not self.state.is_admin(known)]:
            self.unpair(known)
        # HAP-python would go on answering over a connection that is open.
        for connection in list(self.http_server.connections.values()):
            if (known := connection.handler.client_uuid) is not None and known not in self.state.paired_clients:
                connection.close()


def describe(accessory: Accessory, serial_number: str) -> None:
    accessory.set_info_service(firmware_revision="1.0", manufacturer="Lifeboat", model="End to end", serial_number=serial_number)


def make_thermostat() -> Driver:
    driver = Driver("E2E thermostat", port=51826, accessory_id="E2:E0:00:00:00:01", code=b"163-29-457")
    accessory = Accessory(driver, driver.name)
    accessory.category = CATEGORY_THERMOSTAT
    describe(accessory, "E2E-1")
    service = accessory.add_preload_service("Thermostat")
    service.configure_char("CurrentHeatingCoolingState", value=1)
    service.configure_char("TargetHeatingCoolingState", value=1, setter_callback=lambda value: _LOGGER.info("%s: mode is now %s", driver.name, value))
    service.configure_char("CurrentTemperature", value=20)
    service.configure_char("TargetTemperature", value=20, setter_callback=lambda value: _LOGGER.info("%s: target temperature is now %s", driver.name, value))
    driver.add_accessory(accessory)
    return driver


def make_bridge() -> tuple[Driver, Characteristic]:
    """The bridge, and what its leak sensor says."""
    driver = Driver("E2E bridge", port=51827, accessory_id="E2:E0:00:00:00:02", code=b"728-41-936")
    bridge = Bridge(driver, driver.name)
    describe(bridge, "E2E-2")

    door = Accessory(driver, "E2E side door")
    door.category = CATEGORY_DOOR_LOCK
    describe(door, "E2E-3")
    lock = door.add_preload_service("LockMechanism")
    current = lock.configure_char("LockCurrentState", value=1)

    def turn(wanted: int) -> None:
        _LOGGER.info("%s: lock is now %s", door.display_name, "secured" if wanted else "unsecured")
        current.set_value(wanted)

    lock.configure_char("LockTargetState", value=1, setter_callback=turn)
    bridge.add_accessory(door)

    cellar = Accessory(driver, "E2E cellar")
    cellar.category = CATEGORY_SENSOR
    describe(cellar, "E2E-4")
    leak = cellar.add_preload_service("LeakSensor").configure_char("LeakDetected", value=0)
    bridge.add_accessory(cellar)

    driver.add_accessory(bridge)
    return driver, leak


async def follow_files(drivers: list[Driver], leak: Characteristic) -> None:
    """Do what the files say, forever."""
    while True:
        if (wet := int((HERE / "leak").exists())) != leak.get_value():
            _LOGGER.info("E2E cellar: leak is now %s", "detected" if wet else "over")
            leak.set_value(wet)
        if (HERE / "drop").exists():
            for driver in drivers:
                driver.drop()
        await asyncio.sleep(0.5)


async def main() -> None:
    thermostat, (bridge, leak) = make_thermostat(), make_bridge()
    drivers = [thermostat, bridge]
    for driver in drivers:
        await driver.async_start()
        driver.tell()
    following = asyncio.create_task(follow_files(drivers, leak))
    # Without a handler, the first process of a container does not react to this at all.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, following.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await following
    for driver in drivers:
        await driver.async_stop()


logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
_LOGGER.setLevel(logging.INFO)
asyncio.run(main())
