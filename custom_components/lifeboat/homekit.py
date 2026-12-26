"""What the primary knows about HomeKit accessories in Home Assistant, and what both roles say about them. The standby gets a key of its own on each accessory, next to the primary's."""

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import CALL_TIMEOUT

# The library is only installed where HomeKit is used, so everything from it and from the integration is imported where it is needed.
if TYPE_CHECKING:
    from aiohomekit.controller.abstract import AbstractPairing

_LOGGER = logging.getLogger(__name__)

HOMEKIT: Final = "homekit_controller"

REASON_TRANSPORT: Final = "Only HomeKit accessories on the network can be shared, not those on Bluetooth or Thread"
REASON_NOT_ADMIN: Final = "The accessory does not let this server add another controller"
REASON_NO_ROOM: Final = "The accessory has no room for another controller"
REASON_OWN_ENTRY: Final = "The standby has its own HomeKit entry for this accessory, which Lifeboat did not create. Do not simply delete it there: that can unpair the accessory from this server too"
REASON_CANNOT_SHARE: Final = "Update Lifeboat on this server: it cannot share HomeKit accessories with this Home Assistant"

_NOT_CONNECTED: Final = "This server is not connected to the accessory"
_NO_ANSWER: Final = "The accessory did not answer"
_NO_LIST: Final = "The accessory did not say which controllers it has"
_NOT_ADDED: Final = "The accessory does not list the standby after adding it"
_NOT_REMOVED: Final = "The accessory still lists the standby after removing it"
_OWN_ID: Final = "The standby has the same controller ID as this server"


class HomeKitFailed(Exception):
    """Something about an accessory did not work. The text is for the user."""


class HomeKitRefused(HomeKitFailed):
    """Trying again would not help."""


@dataclass(frozen=True)
class SharedAccessory:
    """How to reach an accessory, and how to know that it is the right one. Nothing of this is secret."""

    # Spelled as the primary has stored it: the unique IDs of the entities start with it, and they have to be the same on both instances.
    accessory_id: str
    # The accessory's own public key.
    accessory_key: str
    hosts: list[str]
    port: int
    title: str

    def as_fields(self) -> dict[str, Any]:
        """As lifeboat/adopt_homekit takes it."""
        return asdict(self)


@callback
def async_why_not_shareable(hass: HomeAssistant, device_id: str) -> str | None:
    """Why an accessory cannot be shared with the standby, or None if nothing speaks against it. Whether this server is connected to it does not matter here."""
    if (entry := _entry(hass, device_id)) is None:
        return None
    # Old entries do not have the field: there was only the network then.
    return None if entry.data.get("Connection", "IP") == "IP" else REASON_TRANSPORT


@callback
def async_standby_unique_id(hass: HomeAssistant, device_id: str) -> str | None:
    """The unique ID of the entry that the standby has or would have for an accessory. This server does not have to be connected to it."""
    entry = _entry(hass, device_id)
    accessory_id = entry.data.get("AccessoryPairingID") if entry else None
    return accessory_id.lower() if accessory_id else None


@callback
def _entry(hass: HomeAssistant, device_id: str) -> ConfigEntry | None:
    """The config entry of an accessory. All devices behind a bridge have the same."""
    device = dr.async_get(hass).async_get(device_id)
    entry = hass.config_entries.async_get_entry(device.config_entry_id) if device else None
    return entry if entry is not None and entry.domain == HOMEKIT else None


# On the primary.


@contextmanager
def _expecting_names() -> Iterator[None]:
    """Refuse if the integration or its library does not have something by the name that is used here. A later Home Assistant may have moved it."""
    try:
        yield
    except (ImportError, KeyError, AttributeError) as err:
        _LOGGER.debug("Cannot share HomeKit accessories with this Home Assistant: %r", err)
        raise HomeKitRefused(REASON_CANNOT_SHARE) from None


@callback
def _find_live(hass: HomeAssistant, device_id: str) -> tuple[ConfigEntry, AbstractPairing] | None:
    """The entry of an accessory and the pairing that Home Assistant itself is using, or None while it is not connected. The library has a call that makes a pairing from the entry, but that would replace this one."""
    entry = _entry(hass, device_id)
    # Otherwise the integration has no pairing for it, or only one that was in use before.
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return None
    with _expecting_names():
        from homeassistant.components.homekit_controller.const import KNOWN_DEVICES  # noqa: PLC0415

        pairing = hass.data[KNOWN_DEVICES][entry.data["AccessoryPairingID"]].pairing
        return (entry, pairing) if pairing.is_connected else None


@callback
def async_shared_accessory(hass: HomeAssistant, device_id: str) -> SharedAccessory | None:
    """How to reach an accessory, or None while this server is not connected to it itself: another device could have its address by now. Raises HomeKitRefused."""
    if (live := _find_live(hass, device_id)) is None:
        return None
    entry = live[0]
    data = entry.data
    with _expecting_names():
        # Whenever Home Assistant discovers the accessory, it updates these. Not every entry has the list, and it can be empty.
        hosts = list(data.get("AccessoryIPs") or [data["AccessoryIP"]])
        return SharedAccessory(data["AccessoryPairingID"], data["AccessoryLTPK"], hosts, data["AccessoryPort"], entry.title)


class _Controllers:
    """The controllers of an accessory, by way of this server's own pairing."""

    def __init__(self, entry: ConfigEntry, pairing: AbstractPairing) -> None:
        with _expecting_names():
            self._own = entry.data["iOSPairingId"]
            # Looked up before any is called: an AttributeError from inside a call says nothing about this Home Assistant. The library raises one if the connection is lost at a bad moment.
            self._list, self._add, self._remove = pairing.list_pairings, pairing.add_pairing, pairing.remove_pairing

    async def read(self) -> dict[str, str]:
        """How the accessory spells the ID of each controller, by that ID in lower case. Accessories differ in that."""
        listed = await self._list()
        with _expecting_names():
            controllers = {known["pairingId"].casefold(): known["pairingId"] for known in listed}
        # The library makes an empty list of an error. That must not pass for an accessory without the standby.
        if self._own.casefold() not in controllers:
            raise HomeKitFailed(_NO_LIST)
        return controllers

    async def add(self, controller_id: str, public_key: str) -> None:
        self._check_not_own(controller_id)
        # The library sends this once and never repeats it, so a refusal from here means that the accessory has not taken the key.
        await self._add(controller_id, public_key, "User")
        try:
            controllers = await self.read()
        except Exception as err:
            # Not one of these may become a refusal: the key is probably on the accessory by now.
            _LOGGER.debug("The list of controllers after adding one ended with %s", type(err).__name__)
            raise HomeKitFailed(_NO_LIST) from None
        if controller_id.casefold() not in controllers:
            raise HomeKitFailed(_NOT_ADDED)

    async def remove(self, controller_id: str) -> None:
        self._check_not_own(controller_id)
        if (spelled := (await self.read()).get(controller_id.casefold())) is None:
            return
        await self._remove(spelled)
        if controller_id.casefold() in await self.read():
            raise HomeKitFailed(_NOT_REMOVED)

    def _check_not_own(self, controller_id: str) -> None:
        """Raise HomeKitFailed for this server's own ID. Removing that, or adding it as a regular controller, would lock this server out until the accessory is reset."""
        if _may_be_same(controller_id, self._own):
            raise HomeKitFailed(_OWN_ID)


def _may_be_same(controller_id: str, other: str) -> bool:
    """Whether an accessory could take two IDs for the same. It may read them as UUIDs, and those have more than one spelling."""
    if _bare(controller_id) == _bare(other):
        return True
    try:
        return UUID(controller_id) == UUID(other)
    except ValueError:
        return False


def _bare(controller_id: str) -> str:
    """A controller ID without dashes, braces and capitals."""
    return "".join(filter(str.isalnum, controller_id.casefold()))


@asynccontextmanager
async def _controllers(hass: HomeAssistant, device_id: str) -> AsyncIterator[_Controllers]:
    """Talk to an accessory about its controllers. Every way in which that can fail becomes HomeKitFailed."""
    if (live := _find_live(hass, device_id)) is None:
        raise HomeKitFailed(_NOT_CONNECTED)
    controllers = _Controllers(*live)
    with _expecting_names():
        from aiohomekit.exceptions import AuthenticationError, MaxPeersError, UnpairedError  # noqa: PLC0415
    try:
        async with asyncio.timeout(CALL_TIMEOUT):
            yield controllers
    except asyncio.CancelledError:
        # The library cancels its attempt to connect again when the entry is unloaded. That is a failure like any other, unless this task is being cancelled too.
        if asyncio.current_task().cancelling():
            raise
        raise HomeKitFailed(_NO_ANSWER) from None
    except HomeKitFailed:
        raise
    # What the library makes of "not an admin": the first for the list, the second for a change.
    except (UnpairedError, AuthenticationError):
        raise HomeKitRefused(REASON_NOT_ADMIN) from None
    except MaxPeersError:
        raise HomeKitRefused(REASON_NO_ROOM) from None
    except Exception as err:
        # Any type, because the library also lets through what its parser raises.
        _LOGGER.debug("The call to the accessory ended with %s", type(err).__name__)
        raise HomeKitFailed(_NO_ANSWER) from None


async def async_controllers(hass: HomeAssistant, device_id: str) -> set[str]:
    """Ask an accessory for the IDs of its controllers, which are returned in lower case. Raises HomeKitFailed."""
    async with _controllers(hass, device_id) as controllers:
        return set(await controllers.read())


async def async_add_controller(hass: HomeAssistant, device_id: str, controller_id: str, public_key: str) -> None:
    """Let the standby read and operate an accessory. It cannot add or remove controllers itself. Raises HomeKitRefused only if this has added nothing. After any other HomeKitFailed, the key may be on the accessory."""
    async with _controllers(hass, device_id) as controllers:
        await controllers.add(controller_id, public_key)


async def async_remove_controller(hass: HomeAssistant, device_id: str, controller_id: str) -> None:
    """Remove the standby from an accessory, if it is there. Raises HomeKitFailed."""
    async with _controllers(hass, device_id) as controllers:
        await controllers.remove(controller_id)
