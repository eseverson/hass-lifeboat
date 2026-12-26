"""The standby's own connection to HomeKit accessories: one key for all of them, which the primary adds to each, and a config entry for each accessory."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Collection, Coroutine
from contextlib import asynccontextmanager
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
from .storage import async_save

if TYPE_CHECKING:
    from homeassistant.components.homekit_controller.connection import HKDevice

_LOGGER = logging.getLogger(__name__)

_FAILED: Final = "The standby could not set up the accessory"
_NOT_DELETED: Final = "The standby could not delete the accessory"
_NO_KEY: Final = "The standby has no key for HomeKit accessories"
# It was replaced, or Lifeboat was removed from it and added again, after the primary had asked for the key.
_OTHER_KEY: Final = "The standby now has another HomeKit key than the main server knows"

# Where the integration keeps its accessories, the library's controller, and what each accessory consists of. To import these names would load the integration, also for an entry that is disabled. They are internal to Home Assistant, so whatever uses them has to expect any error.
_DEVICES: Final = "homekit_controller-devices"
_LIBRARY: Final = "homekit_controller-controller"
_STRUCTURES: Final = "homekit_controller-entity-map"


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
                await async_save(store, stored)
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
def _device(hass: HomeAssistant, entry: ConfigEntry) -> HKDevice:
    """What the integration has of an accessory. It keeps that if the entry could not be set up, and also when it is unloaded. Can raise anything."""
    return hass.data[_DEVICES][entry.data["AccessoryPairingID"]]


@callback
def _is_connected(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether this standby has a connection to the accessory right now. The entry stays loaded without one."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    try:
        return bool(_device(hass, entry).pairing.is_connected)
    except Exception as err:
        # Otherwise each adoption would end a connection that works. If this one does not, Home Assistant tries again by itself every minute.
        _LOGGER.debug("Cannot tell whether %s is connected: %s", entry.title, type(err).__name__)
        return True


async def _end_connection(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Have the library let go of an accessory, which Home Assistant cannot do alone after the accessory has rejected the key. Never fails.

    The library then raises the rejection once more when it is told to stop, before it has closed the connection. An entry that is running would stay half unloaded until the next restart. If the setup has failed, nobody tells the library to stop: the old connection would stay open next to the new one, and if the accessory closes it, the library would try again and again.
    """
    # The connection of the entry, and the last one that Home Assistant has made. That can be another one: it can still have one from a setup that it wants to try again, and it makes a second one if an accessory announces that it is not paired although it is.
    for find in (lambda: _device(hass, entry).pairing, lambda: hass.data[_LIBRARY].pairings[entry.unique_id]):
        try:
            pairing = find()
            # With another attempt under way, which is cancelled at once, the library has forgotten about the rejection.
            pairing.connection.reconnect_soon()
            await pairing.shutdown()
        except Exception as err:
            # A later version of Home Assistant or of the library may do this differently, and may not need it.
            _LOGGER.debug("Could not end a connection to %s: %s", entry.title, type(err).__name__)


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
    # After the accessory has rejected the key, an entry that could not be set up stays as it is, and one that is running can take a minute to try again. If the accessory was only out of reach, Home Assistant goes on trying to set it up.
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


@callback
def _get_ours(hass: HomeAssistant, entry_id: str) -> ConfigEntry | None:
    entry = hass.config_entries.async_get_entry(entry_id)
    return entry if entry is not None and async_is_ours(entry) else None


async def async_release_accessory(hass: HomeAssistant, entry_id: str) -> None:
    """Delete an entry if Lifeboat created it. Raises HomeKitFailed."""
    # The primary also asks this about its other devices, which must not wait for an accessory.
    if _get_ours(hass, entry_id) is None:
        return

    async def delete() -> None:
        if (entry := _get_ours(hass, entry_id)) is not None:
            await _delete(hass, entry)

    await _uninterrupted(hass, delete)


async def async_release_other_accessories(hass: HomeAssistant, held: Collection[str], wanted: Collection[str]) -> None:
    """Delete what Lifeboat created, unless the primary has it on record, by entry ID, or wants it to be here, by unique ID. It names every accessory that it wants, because its record can be of an older entry."""

    async def delete() -> None:
        for entry in hass.config_entries.async_entries(HOMEKIT):
            if not async_is_ours(entry) or entry.entry_id in held or entry.unique_id in wanted:
                continue
            try:
                await _delete(hass, entry)
            except HomeKitFailed as err:
                _LOGGER.warning("%s: %s", entry.title, err)

    try:
        await _uninterrupted(hass, delete)
    except HomeKitFailed as err:
        # The primary sends the next description soon enough.
        _LOGGER.warning("%s", err)


async def _uninterrupted(hass: HomeAssistant, delete: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Delete entries while nobody else changes any. The time limit is only for the caller. The deletion goes on after it: Home Assistant would otherwise have forgotten the entry, but not its entities. Raises HomeKitFailed."""
    lock = _lock(hass, _ENTRY_LOCK)

    async def finish() -> None:
        try:
            await delete()
        finally:
            lock.release()

    async with _reported(_NOT_DELETED), asyncio.timeout(SETUP_TIMEOUT):
        await lock.acquire()
        # The task starts at once, and from here on, the lock is its to release.
        task = hass.async_create_task(finish(), f"{DOMAIN} delete accessories")
        # If it fails after the time limit, nobody else looks at the reason, and Python would complain about that. It is in the log by then.
        task.add_done_callback(lambda task: task.cancelled() or task.exception())
        await asyncio.shield(task)


async def _delete(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete an entry that Lifeboat created, without a word to the accessory. Raises HomeKitFailed.

    Home Assistant would connect once more and ask the accessory to remove the standby's key. That is up to the primary, which usually does it afterward, but has already done it if this standby was away. The accessory would then reject the key, and the connection could stay open. So the entry gets a kind of connection that the library does not have, and that ends it. Home Assistant logs an error each time, although everything is as it should be.
    """
    async with _reported(_NOT_DELETED):
        # First of all, so that nothing connects again meanwhile. If the deletion fails, the next adoption puts it right.
        hass.config_entries.async_update_entry(entry, data={**entry.data, "Connection": "none"})
        await _end_connection(hass, entry)
        await hass.config_entries.async_remove(entry.entry_id)
        try:
            # Home Assistant would have done this after it had talked to the accessory.
            hass.data[_STRUCTURES].async_delete_map(entry.data["AccessoryPairingID"])
        except Exception as err:
            _LOGGER.debug("Could not delete the structure of %s: %s", entry.title, type(err).__name__)


# Whether an accessory would work in an outage.


async def async_answers(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether an accessory answers this standby right now. Its entities do not tell: Home Assistant goes on showing the last states if the accessory rejects the key. Only reads."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    try:
        device = _device(hass, entry)
        async with asyncio.timeout(TEST_TIMEOUT):
            # One is enough, and any will do. This is one of the accessory itself, not of what is behind a bridge.
            asked = min(device.get_all_pollable_characteristics())
            return "value" in (await device.pairing.get_characteristics({asked})).get(asked, {})
    except asyncio.CancelledError:
        # The library cancels its attempt to connect if the entry is unloaded meanwhile. That is a no like any other, unless this task is being cancelled too.
        if asyncio.current_task().cancelling():
            raise
        return False
    except Exception as err:
        # Any type: the library has several, an answer may not be readable or not what it should be, and a later version of Home Assistant may do this differently. What cannot be asked is not known to work.
        _LOGGER.debug("Could not ask %s: %s", entry.title, type(err).__name__)
        return False
