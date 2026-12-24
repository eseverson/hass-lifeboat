"""Every call into Home Assistant's WLED and ESPHome integrations, for both roles. The standby connects to such a device with a config entry of its own, next to the primary's."""

import asyncio
import logging
from collections.abc import Collection
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Final

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    SOURCE_IGNORE,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util.hass_dict import HassKey

from .const import SETUP_TIMEOUT

if TYPE_CHECKING:
    from homeassistant.components.esphome.encryption_key_storage import ESPHomeEncryptionKeyStorage

    from .watch import Watcher

_LOGGER = logging.getLogger(__name__)

WLED: Final = "wled"
ESPHOME: Final = "esphome"

_PSK: Final = "noise_psk"

# Why a device is not shared: Home Assistant uses these as soon as it is connected, and the device serves only one connection.
REASON_BLUETOOTH_PROXY: Final = "Bluetooth proxy: a second connection could take Bluetooth away from this server"
REASON_VOICE: Final = "Voice assistant: a second connection could take it away from this server"
REASON_ZWAVE: Final = "Z-Wave adapter: a second connection could take it away from this server"
REASON_SERIAL: Final = "Serial adapter: a second connection could take it away from this server"
REASON_CALLS: Final = "The device connects to Home Assistant by itself, and would then call the standby instead of this server"
REASON_NO_KEY: Final = "Give the device an encryption key in ESPHome: without one, the standby could set its own and lock this server out"
REASON_CANNOT_TELL: Final = "Update Lifeboat on this server: it cannot tell with this Home Assistant whether a second connection would do harm"

REASON_IGNORED: Final = "The device is ignored on the standby: stop ignoring it there under Settings > Devices & services"

REASON_OTHER_KEY: Final = "The device and the primary do not agree on the encryption key"
REASON_OWN_KEY: Final = "The standby has set an encryption key on the device and cannot take it back while the device is out of reach. If the device no longer exists, delete it on the standby"

_FAILED: Final = "The standby could not set up the device"

# How the integrations' own flows for changing an entry end if another device answers.
_OTHER_DEVICE: Final = frozenset({"unique_id_mismatch", "reconfigure_unique_id_changed", "reconfigure_already_configured"})

# Held while this standby sets up or deletes an entry.
_LOCK: HassKey[asyncio.Lock] = HassKey("lifeboat_entries")
# What the primary last sent about each device, by unique ID.
_SENT: HassKey[dict[str, SharedEntry]] = HassKey("lifeboat_sent")


class EntryFailed(Exception):
    """A device could not be set up. The text never quotes what was sent, which can be the key of the device."""


@dataclass(frozen=True)
class SharedEntry:
    """How the primary connects to a device, for the standby to do the same."""

    kind: str
    host: str
    # What the integration knows the device by, on both instances.
    unique_id: str
    port: int | None = None
    # The ESPHome key. The field is named token because Home Assistant logs messages at debug level, and leaves out what has that name.
    token: str | None = field(default=None, repr=False)
    options: dict[str, Any] = field(default_factory=dict)

    def as_fields(self) -> dict[str, Any]:
        """As lifeboat/adopt_entry takes it."""
        return {name: value for name, value in asdict(self).items() if value is not None}


@callback
def _is_connected(entry: ConfigEntry) -> bool:
    """Whether this instance has a connection to the device right now. An ESPHome entry is loaded without one too."""
    return entry.state is ConfigEntryState.LOADED and getattr(entry.runtime_data, "last_update_success" if entry.domain == WLED else "available", False)


# On the primary.


@callback
def _entry(hass: HomeAssistant, device_id: str) -> ConfigEntry | None:
    """The config entry of a device, if its integration is running."""
    device = dr.async_get(hass).async_get(device_id)
    entry = hass.config_entries.async_get_entry(device.config_entry_id) if device else None
    return entry if entry is not None and entry.state is ConfigEntryState.LOADED else None


@callback
def async_why_exclusive(hass: HomeAssistant, device_id: str) -> str | None:
    """What a second connection could take away from this server, or None if nothing is known. This is about ESPHome: WLED treats all connections alike."""
    if (entry := _entry(hass, device_id)) is None or entry.domain != ESPHOME:
        return None
    try:
        if (info := entry.runtime_data.device_info) is None:
            return None
        if info.bluetooth_proxy_feature_flags or info.legacy_bluetooth_proxy_version:
            return REASON_BLUETOOTH_PROXY
        if info.voice_assistant_feature_flags or info.legacy_voice_assistant_version:
            return REASON_VOICE
        if info.zwave_proxy_feature_flags:
            return REASON_ZWAVE
        if info.serial_proxies:
            return REASON_SERIAL
        if info.api_outgoing_connection_supported:
            return REASON_CALLS
        # Also if it does not take one now: that can change with the next update, and then whoever connects first sets one.
        if not entry.data.get(_PSK):
            return REASON_NO_KEY
    except AttributeError:
        # A later Home Assistant may keep this elsewhere. The other devices are still to be shared.
        return REASON_CANNOT_TELL
    return None


@callback
def async_does_harm(hass: HomeAssistant, device_id: str) -> bool:
    """Whether the standby has to let go of a device it has. Only what the device itself says now is a reason: Home Assistant also remembers what it said before a restart."""
    entry = _entry(hass, device_id)
    return entry is not None and _is_connected(entry) and async_why_exclusive(hass, device_id) not in (None, REASON_CANNOT_TELL)


@callback
def async_take_back(hass: HomeAssistant, device_id: str) -> None:
    """Connect to a device anew if the standby had to let go of it. What another connection has taken over, a device gives back to nobody when that ends."""
    # Without a key, nothing was taken over. And Home Assistant may be setting one right now, which would be lost.
    if (entry := _entry(hass, device_id)) is not None and async_does_harm(hass, device_id) and async_why_exclusive(hass, device_id) != REASON_NO_KEY:
        hass.config_entries.async_schedule_reload(entry.entry_id)


@callback
def async_unique_id(hass: HomeAssistant, device_id: str) -> str | None:
    """What the integration knows a device by, running or not."""
    device = dr.async_get(hass).async_get(device_id)
    entry = hass.config_entries.async_get_entry(device.config_entry_id) if device else None
    return entry.unique_id if entry else None


@callback
def async_shared_entry(hass: HomeAssistant, device_id: str) -> SharedEntry | None:
    """How to connect to a device, or None while this server is not connected to it itself: another device could have its address by now."""
    if (entry := _entry(hass, device_id)) is None or not _is_connected(entry):
        return None
    if entry.domain == WLED:
        from homeassistant.components.wled.const import CONF_KEEP_MAIN_LIGHT, DEFAULT_KEEP_MAIN_LIGHT  # noqa: PLC0415

        # Without it, the light that has the label may not exist on the standby.
        options = {"keep_main_light": entry.options.get(CONF_KEEP_MAIN_LIGHT, DEFAULT_KEEP_MAIN_LIGHT)}
        return SharedEntry(WLED, entry.data["host"], entry.unique_id, options=options)
    return SharedEntry(ESPHOME, entry.data["host"], entry.unique_id, entry.data["port"], entry.data.get(_PSK))


# On the standby.


@callback
def _lock(hass: HomeAssistant) -> asyncio.Lock:
    return hass.data.setdefault(_LOCK, asyncio.Lock())


@callback
def _key(entry: ConfigEntry) -> str | None:
    return entry.data.get(_PSK) or None


async def async_set_up(hass: HomeAssistant, watcher: Watcher, shared: SharedEntry, recorded: str | None = None) -> ConfigEntry:
    """Set up a device that the primary shares, or bring its entry up to date. The primary may have an entry on record for it. Raises EntryFailed."""
    try:
        async with asyncio.timeout(SETUP_TIMEOUT), _lock(hass):
            return await _set_up(hass, watcher, shared, recorded)
    except EntryFailed:
        raise
    except TimeoutError:
        raise EntryFailed(f"{_FAILED}: it took too long") from None
    except Exception as err:
        # Any type, because it can come from the integration or its library. The text could quote the key.
        _LOGGER.error("Could not set up the %s device at %s: %s", shared.kind, shared.host, type(err).__name__)  # noqa: TRY400
        raise EntryFailed(f"{_FAILED}: see the log there") from None


async def _set_up(hass: HomeAssistant, watcher: Watcher, shared: SharedEntry, recorded: str | None) -> ConfigEntry:
    # An entry without a key would set one of its own as soon as the device takes it.
    if shared.kind == ESPHOME and not shared.token:
        raise EntryFailed(REASON_NO_KEY)
    entries = hass.config_entries
    if recorded in watcher.created and (old := entries.async_get_entry(recorded)) is not None and old.unique_id != shared.unique_id:
        # The device has moved to new hardware on the primary, and ESPHome does not take a second one with the same name.
        await _delete(hass, watcher, old)
    entry = entries.async_entry_for_domain_unique_id(shared.kind, shared.unique_id)
    # The flow would replace it, against the wish of whoever ignored it.
    if entry is not None and entry.source == SOURCE_IGNORE:
        raise EntryFailed(REASON_IGNORED)
    sent = hass.data.setdefault(_SENT, {})
    address = (shared.host, shared.port)
    last = sent.get(shared.unique_id, shared)
    moved = (last.host, last.port) != address
    sent[shared.unique_id] = shared
    if entry is None:
        # Before the entry has the same key: should this be cut off, the primary's would pass for one that this standby has set.
        await _forget_key(hass, shared.kind, shared.unique_id)
        entry = await _create(hass, watcher, shared)
    # An address that works may be another one than the primary's: that can be a name, and discovery here finds the number.
    elif _key(entry) != shared.token or ((entry.data.get("host"), entry.data.get("port")) != address and (moved or not _is_connected(entry))):
        await _reconfigure(hass, entry, shared)
    if _key(entry) != shared.token:
        raise EntryFailed(REASON_OTHER_KEY)
    await _forget_key(hass, shared.kind, shared.unique_id)
    if entry.entry_id in watcher.created:
        await _maintain(hass, entry, shared)
    return entry


async def _create(hass: HomeAssistant, watcher: Watcher, shared: SharedEntry) -> ConfigEntry:
    """Have the integration set up a device that is new here."""
    entries = hass.config_entries
    made: ConfigEntry | None = None
    task = asyncio.current_task()

    @callback
    def note(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        nonlocal made
        # Discovery or the user can add another entry meanwhile.
        if change is not ConfigEntryChange.ADDED or asyncio.current_task() is not task:
            return
        made = entry
        if (entry.unique_id, _key(entry)) != (shared.unique_id, shared.token):
            # This comes before the setup, which is left out then. To connect can be enough to take a device over or to set a key on it.
            entry.disabled_by = ConfigEntryDisabler.USER

    stop = async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, note)
    try:
        result = await _run_flow(hass, shared, SOURCE_USER)
    finally:
        stop()
        # Also if it was cut off: the entry exists before its setup is done.
        if made is not None and made.disabled_by is not None:
            if made.domain == ESPHOME:
                # Home Assistant may have a key stored for that device from before, and would clear the one on the device.
                entries.async_update_entry(made, data={**made.data, _PSK: None})
            await entries.async_remove(made.entry_id)
        elif made is not None:
            await watcher.async_set_created([*(entry_id for entry_id in watcher.created if entries.async_get_entry(entry_id)), made.entry_id])
    if made is not None:
        if made.disabled_by is None:
            return made
        if made.unique_id == shared.unique_id:
            raise EntryFailed(REASON_OTHER_KEY)
    elif not result["reason"].startswith("already_configured"):
        raise EntryFailed(f"{_FAILED}: its setup ended with {result['reason']}")
    # Somebody else may just have added it.
    elif (entry := entries.async_entry_for_domain_unique_id(shared.kind, shared.unique_id)) is not None:
        return entry
    raise EntryFailed(f"The standby found another device at {shared.host}")


async def _reconfigure(hass: HomeAssistant, entry: ConfigEntry, shared: SharedEntry) -> None:
    """Have the integration connect an entry as the primary does. Its flow for that changes nothing if another device answers."""
    data = entry.data
    if _key(entry) != shared.token:
        # The flow takes the key from the entry and never asks for another one.
        hass.config_entries.async_update_entry(entry, data={**data, _PSK: shared.token})
    reason = None
    try:
        reason = (await _run_flow(hass, shared, SOURCE_RECONFIGURE, entry.entry_id))["reason"]
    finally:
        if reason != "reconfigure_successful":
            hass.config_entries.async_update_entry(entry, data=data)
    if reason in _OTHER_DEVICE:
        raise EntryFailed(f"The standby found another device at {shared.host}")
    if reason != "reconfigure_successful":
        raise EntryFailed(f"{_FAILED}: its setup ended with {reason}")


async def _run_flow(hass: HomeAssistant, shared: SharedEntry, source: str, entry_id: str | None = None) -> ConfigFlowResult:
    """Go through one of the integration's own flows, as a user would, and return how it ended. Raises EntryFailed if it does not end."""
    answers: dict[str, dict[str, Any]] = {"user": {"host": shared.host}, "encryption_key": {_PSK: shared.token}}
    if shared.port is not None:
        answers["user"]["port"] = shared.port
    flows = hass.config_entries.flow
    result = await flows.async_init(shared.kind, context={"source": source, **({"entry_id": entry_id} if entry_id else {})})
    try:
        # Each question is answered once: it comes again if the answer was no good.
        while result["type"] is FlowResultType.FORM and (answer := answers.pop(result["step_id"], None)) is not None:
            result = await flows.async_configure(result["flow_id"], answer)
    finally:
        # It is gone already if it has ended.
        with suppress(UnknownFlow):
            flows.async_abort(result["flow_id"])
    if result["type"] in (FlowResultType.CREATE_ENTRY, FlowResultType.ABORT):
        return result
    step = f'step "{result.get("step_id")}"'
    if errors := result.get("errors"):
        raise EntryFailed(f"{_FAILED} ({step}: {', '.join(errors.values())})")
    raise EntryFailed(f"{_FAILED}: its setup asks for something else ({step})")


async def _maintain(hass: HomeAssistant, entry: ConfigEntry, shared: SharedEntry) -> None:
    """Keep an entry that Lifeboat created the way it has to be."""
    # Home Assistant does not try again by itself after an error, or after a setup that was cut off.
    reload = entry.state is ConfigEntryState.SETUP_ERROR
    if shared.kind == WLED and isinstance(keep := shared.options.get("keep_main_light"), bool):
        from homeassistant.components.wled.const import CONF_KEEP_MAIN_LIGHT, DEFAULT_KEEP_MAIN_LIGHT  # noqa: PLC0415

        if entry.options.get(CONF_KEEP_MAIN_LIGHT, DEFAULT_KEEP_MAIN_LIGHT) != keep:
            hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_KEEP_MAIN_LIGHT: keep})
            reload = True
    if reload:
        await hass.config_entries.async_reload(entry.entry_id)


# Home Assistant sets a key on an ESPHome device that takes one and has none, as soon as it connects without one. It remembers that key, and clears the one on the device when the entry is deleted. Lifeboat gives every entry the primary's key, but a device can lose that when it is flashed anew. This Home Assistant then asks whether to connect without a key, and somebody can say yes.


async def _stored_keys(hass: HomeAssistant) -> ESPHomeEncryptionKeyStorage:
    """The keys that this Home Assistant believes to have set."""
    from homeassistant.components.esphome.encryption_key_storage import async_get_encryption_key_storage  # noqa: PLC0415

    return await async_get_encryption_key_storage(hass)


async def _forget_key(hass: HomeAssistant, kind: str, unique_id: str) -> None:
    """Have Home Assistant leave the key on the device alone when the entry is deleted, even by hand. After restoring a backup of the primary, it believes to have set the primary's, and any other key it remembers has the same effect."""
    if kind == ESPHOME:
        await (await _stored_keys(hass)).async_remove_key(unique_id)


async def _has_set_key(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Whether it was this standby that set the key on the device. Nobody else knows that key."""
    return entry.domain == ESPHOME and (key := _key(entry)) is not None and await (await _stored_keys(hass)).async_get_key(entry.unique_id) == key


async def _take_back_key(entry: ConfigEntry) -> None:
    """Clear the key on the device. Home Assistant would do that too, but if the device does not answer just then, it deletes the entry all the same, and the device keeps a key that nobody has."""
    from aioesphomeapi import APIConnectionError  # noqa: PLC0415

    try:
        cleared = _is_connected(entry) and await entry.runtime_data.client.noise_encryption_set_key(b"")
    except APIConnectionError:
        cleared = False
    if not cleared:
        raise EntryFailed(REASON_OWN_KEY)


# Letting go of devices.


async def async_release(hass: HomeAssistant, watcher: Watcher, entry_id: str) -> None:
    """Delete an entry that Lifeboat created. Any other is the user's business. Raises EntryFailed."""
    async with _lock(hass):
        if entry_id in watcher.created and (entry := hass.config_entries.async_get_entry(entry_id)) is not None:
            await _delete(hass, watcher, entry)


async def async_release_others(hass: HomeAssistant, watcher: Watcher, held: Collection[str], wanted: Collection[str]) -> None:
    """Delete what Lifeboat created and the primary neither has on record nor is still trying to share. It has no record if a reply was lost, or if this standby was restored from a backup."""
    async with _lock(hass):
        for entry in _created(hass, watcher):
            if entry.entry_id not in held and entry.unique_id not in wanted:
                await _try_delete(hass, watcher, entry)


async def async_hand_back(hass: HomeAssistant, watcher: Watcher) -> None:
    """Let go of every device that this standby has set a key on: that locks the primary out. To be called while the primary is there: in an outage, the standby has to keep the device."""
    # Something else is going on. This is called again soon.
    if _lock(hass).locked():
        return
    async with _lock(hass):
        for entry in _created(hass, watcher):
            if _is_connected(entry) and await _has_set_key(hass, entry):
                _LOGGER.warning("This standby had set an encryption key on %s, which locks the primary out: clearing it", entry.title)
                await _try_delete(hass, watcher, entry)


@callback
def _created(hass: HomeAssistant, watcher: Watcher) -> list[ConfigEntry]:
    return [entry for entry_id in watcher.created if (entry := hass.config_entries.async_get_entry(entry_id)) is not None]


async def _try_delete(hass: HomeAssistant, watcher: Watcher, entry: ConfigEntry) -> None:
    try:
        await _delete(hass, watcher, entry)
    except EntryFailed as err:
        _LOGGER.warning("Could not delete %s: %s", entry.title, err)


async def _delete(hass: HomeAssistant, watcher: Watcher, entry: ConfigEntry) -> None:
    """Delete an entry that Lifeboat created, and leave the device as it was without this standby. Raises EntryFailed if that is not possible now."""
    if await _has_set_key(hass, entry):
        await _take_back_key(entry)
    await _forget_key(hass, entry.domain, entry.unique_id)
    await hass.config_entries.async_remove(entry.entry_id)
    await watcher.async_set_created([entry_id for entry_id in watcher.created if entry_id != entry.entry_id])
