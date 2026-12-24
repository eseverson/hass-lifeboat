"""Every call into Home Assistant's WLED and ESPHome integrations, for both roles. The standby connects to such a device with a config entry of its own, next to the primary's."""

import asyncio
import logging
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Final

from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_USER, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.helpers import device_registry as dr
from homeassistant.util.hass_dict import HassKey

from .const import SETUP_TIMEOUT

if TYPE_CHECKING:
    from .watch import Watcher

_LOGGER = logging.getLogger(__name__)

WLED: Final = "wled"
ESPHOME: Final = "esphome"

_PSK: Final = "noise_psk"

# Why a device is not shared: Home Assistant uses these as soon as it is connected, and the device serves only one connection.
REASON_VOICE: Final = "Voice assistant: a second connection could take it away from this server"
REASON_ZWAVE: Final = "Z-Wave adapter: a second connection could take it away from this server"
REASON_SERIAL: Final = "Serial adapter: a second connection could take it away from this server"
REASON_CALLS: Final = "The device connects to Home Assistant by itself, and would then call the standby instead of this server"
REASON_NO_KEY: Final = "The device has no encryption key yet: a second connection would set one, which would lock this server out"
REASON_CANNOT_TELL: Final = "Update Lifeboat on this server: it cannot tell with this Home Assistant whether a second connection would do harm"

REASON_IGNORED: Final = "The device is ignored on the standby: stop ignoring it there under Settings > Devices & services"

_FAILED: Final = "The standby could not set up the device"

# Held while this standby sets up or deletes an entry.
_LOCK: HassKey[asyncio.Lock] = HassKey("lifeboat_entries")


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
        if info.voice_assistant_feature_flags or info.legacy_voice_assistant_version:
            return REASON_VOICE
        if info.zwave_proxy_feature_flags:
            return REASON_ZWAVE
        if info.serial_proxies:
            return REASON_SERIAL
        if info.api_outgoing_connection_supported:
            return REASON_CALLS
        if info.api_encryption_supported and not entry.data.get(_PSK):
            return REASON_NO_KEY
    except AttributeError:
        # A later Home Assistant may keep this elsewhere. The other devices are still to be shared.
        return REASON_CANNOT_TELL
    return None


@callback
def async_shared_entry(hass: HomeAssistant, device_id: str) -> SharedEntry | None:
    """How to connect to a device, or None as long as this server has not been connected to it itself."""
    if (entry := _entry(hass, device_id)) is None:
        return None
    if entry.domain == WLED:
        from homeassistant.components.wled.const import CONF_KEEP_MAIN_LIGHT, DEFAULT_KEEP_MAIN_LIGHT  # noqa: PLC0415

        # Without it, the light that has the label may not exist on the standby.
        options = {"keep_main_light": entry.options.get(CONF_KEEP_MAIN_LIGHT, DEFAULT_KEEP_MAIN_LIGHT)}
        return SharedEntry(WLED, entry.data["host"], entry.unique_id, options=options)
    # What a second connection would do is not known before.
    if entry.runtime_data.device_info is None:
        return None
    return SharedEntry(ESPHOME, entry.data["host"], entry.unique_id, entry.data["port"], entry.data.get(_PSK) or None)


# On the standby.


async def async_set_up(hass: HomeAssistant, watcher: Watcher, shared: SharedEntry) -> ConfigEntry:
    """Set up a device that the primary shares, or bring its entry up to date. Raises EntryFailed."""
    try:
        async with asyncio.timeout(SETUP_TIMEOUT), hass.data.setdefault(_LOCK, asyncio.Lock()):
            return await _set_up(hass, watcher, shared)
    except EntryFailed:
        raise
    except TimeoutError:
        raise EntryFailed(f"{_FAILED}: it took too long") from None
    except Exception as err:
        # Any type, because it can come from the integration or its library. The text could quote the key.
        _LOGGER.error("Could not set up the %s device at %s: %s", shared.kind, shared.host, type(err).__name__)  # noqa: TRY400
        raise EntryFailed(f"{_FAILED}: see the log there") from None


async def _set_up(hass: HomeAssistant, watcher: Watcher, shared: SharedEntry) -> ConfigEntry:
    entries = hass.config_entries
    entry = known = entries.async_entry_for_domain_unique_id(shared.kind, shared.unique_id)
    # The flow would replace it, against the wish of whoever ignored it.
    if known is not None and known.source == SOURCE_IGNORE:
        raise EntryFailed(REASON_IGNORED)
    if known is None or (known.data.get("host"), known.data.get("port"), known.data.get(_PSK) or None) != (shared.host, shared.port, shared.token):
        try:
            made = await _run_flow(hass, shared)
        finally:
            # An entry exists before its setup is done, so also if that was cut off.
            entry = entries.async_entry_for_domain_unique_id(shared.kind, shared.unique_id)
            if known is None and entry is not None:
                await watcher.async_set_created([*(entry_id for entry_id in watcher.created if entries.async_get_entry(entry_id)), entry.entry_id])
        if entry is None:
            if made is not None:
                await _delete(hass, made)
            raise EntryFailed(f"The standby found another device at {shared.host}")
    if entry.entry_id in watcher.created:
        await _maintain(hass, entry, shared)
    return entry


async def _run_flow(hass: HomeAssistant, shared: SharedEntry) -> ConfigEntry | None:
    """Go through the integration's own setup, as a user would. Returns the entry it made, or None if there was one, which it has brought up to date."""
    answers: dict[str, dict[str, Any]] = {"user": {"host": shared.host}}
    if shared.port is not None:
        answers["user"]["port"] = shared.port
    if shared.token is not None:
        answers["encryption_key"] = {_PSK: shared.token}
    flows = hass.config_entries.flow
    result = await flows.async_init(shared.kind, context={"source": SOURCE_USER})
    try:
        # Each question is answered once: it comes again if the answer was no good.
        while result["type"] is FlowResultType.FORM and (answer := answers.pop(result["step_id"], None)) is not None:
            result = await flows.async_configure(result["flow_id"], answer)
    finally:
        # It is gone already if it has ended.
        with suppress(UnknownFlow):
            flows.async_abort(result["flow_id"])
    if result["type"] is FlowResultType.CREATE_ENTRY:
        return result["result"]
    if result["type"] is FlowResultType.ABORT:
        if result["reason"].startswith("already_configured"):
            return None
        raise EntryFailed(f"{_FAILED}: its setup ended with {result['reason']}")
    step = f'step "{result.get("step_id")}"'
    if errors := result.get("errors"):
        raise EntryFailed(f"{_FAILED} ({step}: {', '.join(errors.values())})")
    raise EntryFailed(f"{_FAILED}: its setup asks for something else ({step})")


async def _maintain(hass: HomeAssistant, entry: ConfigEntry, shared: SharedEntry) -> None:
    """Keep an entry that Lifeboat created the way it has to be."""
    await _forget_key(hass, entry)
    # Home Assistant does not try again by itself after an error, or after a setup that was cut off.
    reload = entry.state is ConfigEntryState.SETUP_ERROR
    if shared.kind == WLED and isinstance(keep := shared.options.get("keep_main_light"), bool):
        from homeassistant.components.wled.const import CONF_KEEP_MAIN_LIGHT, DEFAULT_KEEP_MAIN_LIGHT  # noqa: PLC0415

        if entry.options.get(CONF_KEEP_MAIN_LIGHT, DEFAULT_KEEP_MAIN_LIGHT) != keep:
            hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_KEEP_MAIN_LIGHT: keep})
            reload = True
    if reload:
        await hass.config_entries.async_reload(entry.entry_id)


async def _forget_key(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Make sure that deleting the entry leaves the device alone. Home Assistant clears the key on a device if it believes to have made it, as after restoring a backup of the primary. That would lock the primary out."""
    if entry.domain != ESPHOME:
        return
    from homeassistant.components.esphome.encryption_key_storage import async_get_encryption_key_storage  # noqa: PLC0415

    await (await async_get_encryption_key_storage(hass)).async_remove_key(entry.unique_id)


async def async_release(hass: HomeAssistant, watcher: Watcher, entry_id: str) -> None:
    """Delete an entry that Lifeboat created. Any other is the user's business."""
    async with hass.data.setdefault(_LOCK, asyncio.Lock()):
        if entry_id not in watcher.created:
            return
        if (entry := hass.config_entries.async_get_entry(entry_id)) is not None:
            await _delete(hass, entry)
        await watcher.async_set_created([known for known in watcher.created if known != entry_id])


async def _delete(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await _forget_key(hass, entry)
    await hass.config_entries.async_remove(entry.entry_id)
