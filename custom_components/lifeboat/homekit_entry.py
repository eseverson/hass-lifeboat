"""The standby's own connection to HomeKit accessories: one key for all of them, which the primary adds to each, and a config entry for each accessory."""

import asyncio
import logging
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, SETUP_TIMEOUT, TEST_TIMEOUT
from .entries import REASON_IGNORED
from .homekit import HOMEKIT, REASON_OWN_ENTRY, HomeKitFailed, SharedAccessory

if TYPE_CHECKING:
    from homeassistant.components.homekit_controller.connection import HKDevice

_LOGGER = logging.getLogger(__name__)

_FAILED: Final = "The standby could not set up the accessory"
_NOT_DELETED: Final = "The standby could not delete the accessory"
_NO_KEY: Final = "The standby has no key for HomeKit accessories"
# It was replaced, or Lifeboat was removed from it and added again, after the primary had asked for the key.
_OTHER_KEY: Final = "The standby now has another HomeKit key than the main server knows"


@dataclass(frozen=True)
class Controller:
    """What accessories know this standby by. Both keys are the raw 32 bytes in hex, as the library takes them."""

    controller_id: str
    public_key: str
    # Never leaves the standby.
    private_key: str = field(repr=False)


_CONTROLLER: HassKey[Controller] = HassKey("lifeboat_controller")
# Held while that is read, made or deleted.
_CONTROLLER_LOCK: HassKey[asyncio.Lock] = HassKey("lifeboat_controller_lock")
# Held while an entry is created, changed or deleted. It is not the same lock, because the primary does not wait long for the answer to its greeting, and an accessory can take minutes.
_ENTRY_LOCK: HassKey[asyncio.Lock] = HassKey("lifeboat_accessories")


@callback
def _lock(hass: HomeAssistant, key: HassKey[asyncio.Lock]) -> asyncio.Lock:
    return hass.data.setdefault(key, asyncio.Lock())


@asynccontextmanager
async def _reported(failed: str) -> AsyncIterator[None]:
    """Turn everything that can go wrong into HomeKitFailed."""
    try:
        yield
    except HomeKitFailed:
        raise
    except TimeoutError:
        raise HomeKitFailed(f"{failed}: it took too long") from None
    except Exception as err:
        # Any type, because it can come from the integration or its library, and to create an entry without the integration's flow is internal to Home Assistant. The text could quote the key.
        _LOGGER.error("%s: %s", failed, type(err).__name__)  # noqa: TRY400
        raise HomeKitFailed(f"{failed}: see the log there") from None


# The standby's identity.


def controller_store(hass: HomeAssistant) -> Store[dict[str, str]]:
    """Where the standby keeps its identity. It is not with the rest, so that an older version of Lifeboat does not lose it."""
    return Store(hass, 1, f"{DOMAIN}.homekit", private=True)


async def async_controller(hass: HomeAssistant) -> Controller:
    """The identity of this standby, which is made when it is first needed. Raises HomeKitFailed."""
    async with _reported(_NO_KEY), _lock(hass, _CONTROLLER_LOCK):
        if (controller := hass.data.get(_CONTROLLER)) is None:
            store = controller_store(hass)
            if (stored := await store.async_load()) is None:
                key = Ed25519PrivateKey.generate()
                stored = {"controller_id": str(uuid4()), "public_key": key.public_key().public_bytes_raw().hex(), "private_key": key.private_bytes_raw().hex()}
                await store.async_save(stored)
                # If it could not be written, Home Assistant only logs that. After the next restart, this would be another standby to the primary.
                if await store.async_load() is None:
                    raise HomeKitFailed(f"{_NO_KEY}: it could not be stored")
            controller = hass.data[_CONTROLLER] = Controller(stored["controller_id"], stored["public_key"], stored["private_key"])
        return controller


async def async_forget_controller(hass: HomeAssistant) -> None:
    """Delete the identity of this standby. If Lifeboat is added again, it gets another one."""
    async with _lock(hass, _CONTROLLER_LOCK):
        hass.data.pop(_CONTROLLER, None)
        await controller_store(hass).async_remove()


# Connecting to accessories.


@callback
def async_is_ours(entry: ConfigEntry) -> bool:
    """Whether Lifeboat created an entry. Any other is the user's business. It can even be a copy of the primary's, and to delete that would unpair the accessory from the primary."""
    return entry.domain == HOMEKIT and entry.source == DOMAIN


@callback
def _device(hass: HomeAssistant, entry: ConfigEntry) -> HKDevice | None:
    """What the integration has of an accessory. It keeps that if the entry could not be set up, and also when it is unloaded."""
    if HOMEKIT not in hass.config.components:
        return None
    from homeassistant.components.homekit_controller.const import KNOWN_DEVICES  # noqa: PLC0415

    return hass.data[KNOWN_DEVICES].get(entry.data["AccessoryPairingID"])


@callback
def _is_connected(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether this standby has a connection to the accessory right now. The entry stays loaded without one."""
    return entry.state is ConfigEntryState.LOADED and (device := _device(hass, entry)) is not None and bool(device.pairing.is_connected)


async def _end_connection(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Get an entry ready to be unloaded, in case the accessory has rejected the key.

    Home Assistant cannot do that alone. If the entry is running, the library raises the rejection once more when it is told to stop, and the entry stays half unloaded until the next restart. If the entry could not be set up, nobody tells the library to stop, and it connects as soon as the accessory accepts the key, in addition to the new connection.
    """
    if entry.state not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_ERROR) or (device := _device(hass, entry)) is None:
        return
    # A later library may do this differently, and may not need it.
    with suppress(AttributeError):
        # With another attempt under way, which is cancelled at once, the library has forgotten about the rejection.
        device.pairing.connection.reconnect_soon()
        await device.pairing.shutdown()


async def async_set_up_accessory(hass: HomeAssistant, shared: SharedAccessory, controller_id: str) -> ConfigEntry:
    """Connect to an accessory that the primary shares, or bring its entry up to date. The primary has added this controller ID to the accessory. An entry is returned even if it could not connect, for the primary to know what to release. Raises HomeKitFailed."""
    async with _reported(_FAILED), asyncio.timeout(SETUP_TIMEOUT), _lock(hass, _ENTRY_LOCK):
        return await _set_up(hass, shared, controller_id)


async def _set_up(hass: HomeAssistant, shared: SharedAccessory, controller_id: str) -> ConfigEntry:
    controller = await async_controller(hass)
    if controller_id != controller.controller_id:
        raise HomeKitFailed(_OTHER_KEY)
    entries = hass.config_entries
    unique_id = shared.accessory_id.lower()
    entry = entries.async_entry_for_domain_unique_id(HOMEKIT, unique_id)
    if entry is not None and not async_is_ours(entry):
        raise HomeKitFailed(REASON_IGNORED if entry.source == SOURCE_IGNORE else REASON_OWN_ENTRY)
    # As the integration's own flow stores them.
    keys = {
        "AccessoryPairingID": shared.accessory_id,
        "AccessoryLTPK": shared.accessory_key,
        "iOSPairingId": controller.controller_id,
        "iOSDeviceLTSK": controller.private_key,
        "iOSDeviceLTPK": controller.public_key,
        "Connection": "IP",
    }
    address = {"AccessoryIP": shared.hosts[0], "AccessoryIPs": shared.hosts, "AccessoryPort": shared.port}
    if entry is None:
        # The integration's flow only knows pairing by code, and refuses an accessory that is paired already.
        entry = _new_entry(shared.title, unique_id, {**keys, **address})
        await entries.async_add(entry)
        return entry
    is_connected = _is_connected(hass, entry)
    # An address that works may be another one than the primary's, because discovery here finds it too.
    has_changed = entries.async_update_entry(entry, data={**entry.data, **keys, **({} if is_connected else address)})
    # The integration does not connect again by itself after the accessory has rejected the key, neither at the start nor later. While it still tries, Home Assistant goes on with that.
    has_given_up = entry.state is ConfigEntryState.SETUP_ERROR or (entry.state is ConfigEntryState.LOADED and not is_connected)
    if has_changed or has_given_up:
        await _end_connection(hass, entry)
        # This leaves an entry alone that the user has disabled.
        await entries.async_reload(entry.entry_id)
    return entry


def _new_entry(title: str, unique_id: str, data: dict[str, Any]) -> ConfigEntry:
    return ConfigEntry(
        domain=HOMEKIT,
        title=title,
        unique_id=unique_id,
        version=1,
        minor_version=1,
        data=data,
        options={},
        # Tells it from an entry of the user's.
        source=DOMAIN,
        discovery_keys=MappingProxyType({}),
        subentries_data=(),
    )


# Letting go of accessories.


async def async_release_accessory(hass: HomeAssistant, entry_id: str) -> None:
    """Delete an entry if Lifeboat created it. Raises HomeKitFailed."""
    async with _reported(_NOT_DELETED), asyncio.timeout(SETUP_TIMEOUT), _lock(hass, _ENTRY_LOCK):
        if (entry := hass.config_entries.async_get_entry(entry_id)) is not None and async_is_ours(entry):
            await _delete(hass, entry)


async def async_release_other_accessories(hass: HomeAssistant, held: Collection[str], wanted: Collection[str]) -> None:
    """Delete what Lifeboat created and the primary neither has on record, by entry ID, nor is still trying to share, by unique ID."""
    try:
        async with _reported(_NOT_DELETED), asyncio.timeout(SETUP_TIMEOUT), _lock(hass, _ENTRY_LOCK):
            for entry in hass.config_entries.async_entries(HOMEKIT):
                if async_is_ours(entry) and entry.entry_id not in held and entry.unique_id not in wanted:
                    await _delete(hass, entry)
    except HomeKitFailed as err:
        # The primary sends the next description soon enough.
        _LOGGER.warning("%s", err)


async def _delete(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete an entry that Lifeboat created.

    Home Assistant then tries to remove the standby's key from the accessory. That fails, because the primary has already done it, and the key has no right to do it either. So Home Assistant logs an error each time, although everything is as it should be. If the accessory is off, it takes ten seconds.
    """
    await _end_connection(hass, entry)
    # Not to be cut off by the time limit: Home Assistant would have forgotten the entry, but not its entities.
    await asyncio.shield(hass.async_create_task(hass.config_entries.async_remove(entry.entry_id), f"{DOMAIN} delete {entry.title}"))


# Whether an accessory would work in an outage.


async def async_answers(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether an accessory answers this standby right now. Its entities do not tell: Home Assistant goes on showing the last states if the accessory rejects the key. Only reads."""
    if entry.state is not ConfigEntryState.LOADED or (device := _device(hass, entry)) is None:
        return False
    from aiohomekit.exceptions import HomeKitException  # noqa: PLC0415

    try:
        async with asyncio.timeout(TEST_TIMEOUT):
            # One is enough, and any will do. This is one of the accessory itself, not of what is behind a bridge.
            asked = min(device.get_all_pollable_characteristics())
            answer = await device.pairing.get_characteristics({asked})
    except asyncio.CancelledError:
        # The library cancels its attempt to connect if the entry is unloaded meanwhile. That is a no like any other, unless this task is being cancelled too.
        if asyncio.current_task().cancelling():
            raise
        return False
    except (HomeKitException, TimeoutError, ValueError):
        # The last one is an answer that cannot be read.
        return False
    return "value" in answer.get(asked, {})
