"""Every call into Home Assistant's ZHA integration and its libraries, for both roles. The standby keeps a copy of the primary's Zigbee network and a ZHA entry that is disabled, because the radio serves only one server."""

import asyncio
import base64
import hashlib
import json
import logging
import os
import sqlite3
import zlib
from collections.abc import Awaitable, Collection, Iterable, Mapping
from contextlib import closing, nullcontext, suppress
from dataclasses import asdict, dataclass, field, replace
from ipaddress import ip_address
from itertools import count
from pathlib import Path
from time import time as wall_time
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import urlsplit

from homeassistant.config_entries import HANDLERS, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry, ConfigEntryDisabler, ConfigEntryState, UnknownEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later
from homeassistant.requirements import async_get_integration_with_requirements
from homeassistant.setup import async_setup_component, async_wait_component
from homeassistant.util.hass_dict import HassKey

from .const import CONF_ADDRESS, DOMAIN, RADIO_FREE_LIMIT, RADIO_PAUSE, RADIO_TAKE_LIMIT, SETUP_TIMEOUT
from .watch import Watcher, ZigbeeRecord, async_get_watcher

# ZHA and its libraries are only installed where Zigbee is used, so everything from them is imported where it is needed.

_LOGGER = logging.getLogger(__name__)

ZHA: Final = "zha"

REASON_OWN_ZHA: Final = "The standby has a Zigbee integration of its own, which Lifeboat leaves alone"
REASON_STUCK: Final = "ZHA could not be stopped on the standby, and may still be using the Zigbee radio: restart Home Assistant there"
# Why the standby may still be using the Zigbee radio, for the user of the primary.
REASON_ZHA_RUNS: Final = "ZHA, Home Assistant's Zigbee integration, could not be stopped on the standby: see the log there, or restart Home Assistant there"
REASON_ZHA_SLOW: Final = f"ZHA, Home Assistant's Zigbee integration, has not stopped on the standby within {RADIO_FREE_LIMIT} seconds"

# Why the primary cannot share its network.
_PLUGGED_IN: Final = "The Zigbee radio is plugged into this server, where the standby cannot reach it"
_RADIO_TYPE: Final = "Zigbee radios of this type are not supported yet"
_NOT_RUNNING: Final = "ZHA, Home Assistant's Zigbee integration, is not running on this server"
_NOT_READ: Final = "The Zigbee database on this server could not be read"

_IN_USE: Final = "The Zigbee integration is enabled on the standby, so its copy of the network cannot be replaced now"
_NO_ZHA: Final = "The standby could not load ZHA, Home Assistant's Zigbee integration: see the log there"
_NOT_STARTED: Final = "ZHA, Home Assistant's Zigbee integration, could not be started on the standby. Its zha: settings in configuration.yaml may be wrong, for example name a folder that is not there. Correct them, and restart the standby"
_NOT_STORED: Final = "The standby could not store the copy of the Zigbee network"
_STILL_THERE: Final = "A copy of the Zigbee network with its network key is still on the standby, because it could not be deleted there"
_RELEASED: Final = "The main server has released its Zigbee network while the standby was preparing for it"
_FAILED: Final = "The standby could not prepare for the Zigbee network: see the log there"

# What can be wrong with a copy.
_MISSING: Final = "There is no copy of the Zigbee network"
_DAMAGED: Final = "The copy of the Zigbee network is damaged"
_TOO_NEW: Final = "The copy of the Zigbee network is from a newer ZHA: update Home Assistant on the standby"
_NOT_COPY: Final = "The database that ZHA would use on the standby is not the copy of the main server's Zigbee network"
_NO_BACKUP: Final = "The copy of the Zigbee network has no backup of the network's settings and key, which ZHA makes on the main server when it starts"

# ZHA's name for its database in the config folder. Its own constant is only there once it is loaded.
_USUAL: Final = "zigbee.db"

# Names by which an address leads to the server itself. The second one is that of the add-on for radios that also do Thread.
_OWN_NAMES: Final = ("localhost", "core-silabs-multiprotocol")

# What SQLite keeps next to a database.
_LOGS: Final = ("-wal", "-shm")

# The states of an entry in which ZHA may use the radio.
_MAY_USE_RADIO: Final = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.UNLOAD_IN_PROGRESS, ConfigEntryState.FAILED_UNLOAD)

# How many devices are asked at the same time.
_ASKED_AT_ONCE: Final = 4

# How often ZHA is disabled in a row, if something enables it again each time while it stops.
_STOP_TRIES: Final = 5

# Held while this standby reads or changes its copy or its entry.
_LOCK: HassKey[asyncio.Lock] = HassKey("lifeboat_zigbee")
# How often the primary has released its network since Home Assistant started.
_RELEASES: HassKey[int] = HassKey("lifeboat_zigbee_releases")
# Whether the log already says why ZHA cannot be loaded.
_REPORTED: HassKey[bool] = HassKey("lifeboat_zigbee_reported")
# What last stopped ZHA, or still does, and whether the log already says that something enables it again and again.
_STOPPING: HassKey[asyncio.Task[bool]] = HassKey("lifeboat_zigbee_stopping")
_ENABLED_AGAIN: HassKey[bool] = HassKey("lifeboat_zigbee_enabled_again")

# This server's ZHA while it is stopped for a test. It outlasts Lifeboat's entry, which can be reloaded meanwhile.
_PAUSED: HassKey[PausedZHA] = HassKey("lifeboat_zigbee_paused")


class ZigbeeFailed(Exception):
    """Something about the Zigbee network could not be done. The text is for the user and never quotes what was sent, which contains the key of the network."""


class RadioInUse(ZigbeeFailed):
    """ZHA could not be stopped on the standby, so the primary may not get the radio."""


class NetworkInUse(ZigbeeFailed):
    """ZHA may be running on the standby, so its database must not be replaced."""


@dataclass(frozen=True)
class SharedNetwork:
    """The primary's Zigbee network, for the standby to run ZHA in its place."""

    # Of the primary's ZHA entry. Zigbee groups have the entry ID in their identifiers, so the standby's gets the same one.
    entry_id: str
    title: str
    unique_id: str | None
    version: int
    minor_version: int
    data: dict[str, Any]
    # They can hold the code of the alarm panel.
    options: dict[str, Any] = field(repr=False)
    # Wall-clock time at which the copy was made.
    made: float
    # The database, as from pack().
    token: str = field(repr=False)

    def as_fields(self) -> dict[str, Any]:
        """As lifeboat/prepare_zigbee takes it. What nobody may see is in the field named token, because Home Assistant logs messages at debug level, and leaves out what has that name."""
        fields = asdict(self)
        secret = {"database": fields.pop("token"), "options": fields.pop("options")}
        return {**fields, "token": secret}


# The copy as a file. All of this blocks, so it belongs in the executor.


def _connect(database: Path, mode: str) -> sqlite3.Connection:
    """Open a database that is there already. SQLite would create a missing one."""
    return sqlite3.connect(f"{database.absolute().as_uri()}?mode={mode}", uri=True)


def pack(database: Path) -> str:
    """Copy a database, which can be in use, into a text. Raises sqlite3.Error.

    SQLite does the copying: what was written last is only in its log next to the file, and closing the file after reading it in any other way would end the locks that ZHA has on it.
    """
    with closing(_connect(database, "ro")) as source, closing(sqlite3.connect(":memory:")) as copy:
        source.backup(copy)
        content = copy.serialize()
    return base64.b64encode(zlib.compress(content)).decode()


def _unpack(token: str) -> bytes:
    try:
        return zlib.decompress(base64.b64decode(token, validate=True))
    except (ValueError, zlib.error):
        raise ZigbeeFailed(_DAMAGED) from None


def store(token: str, database: Path, newest: int) -> None:
    """Replace the copy with a new one, once that has been checked. Whatever goes wrong, also a power cut, the previous one still works. Raises ZigbeeFailed."""
    content = _unpack(token)
    new = _new(database)
    try:
        # What a power cut has left.
        _delete(new)
        with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(content)
            file.flush()
            # Otherwise a power cut after the replacement could leave an empty file.
            os.fsync(file.fileno())
        if reason := why_unusable(new, newest):
            raise ZigbeeFailed(reason)
        _finish_log(database, newest)
        os.replace(new, database)
        _sync_folder(database.parent)
    except (OSError, sqlite3.Error) as err:
        raise ZigbeeFailed(f"{_NOT_STORED}: {_text(err)}") from err
    finally:
        with suppress(OSError):
            _delete(new)


def why_unusable(database: Path, newest: int) -> str | None:
    """Why ZHA must not be started with this database, or None if it can be. Without a backup of the network in it, ZHA would form a new network if the radio does not report one."""
    if not database.exists():
        return _MISSING
    try:
        with closing(_connect(database, "rw")) as connection:
            return _fault(connection, newest)
    except sqlite3.Error:
        return _DAMAGED


def _fault(connection: sqlite3.Connection, newest: int) -> str | None:
    """What is wrong with an open database, or None. Raises sqlite3.Error if it is damaged so badly that SQLite gives up."""
    if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        return _DAMAGED
    [version] = connection.execute("PRAGMA user_version").fetchone()
    if version > newest:
        return _TOO_NEW
    # The names of ZHA's tables end with the version.
    table = f"network_backups_v{version}"
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
        return _NO_BACKUP
    if not connection.execute(f"SELECT 1 FROM {table}").fetchone():
        return _NO_BACKUP
    return None


def _check(token: str, newest: int) -> None:
    """Refuse a copy that is of no use before anything on the disk makes way for it. This is done in memory, because nothing explains a file with the key in it yet. Raises ZigbeeFailed."""
    content = _unpack(token)
    try:
        with closing(sqlite3.connect(":memory:")) as connection:
            # These two bytes say that changes go to a log next to the file. In memory there is none, and SQLite would refuse to read it.
            connection.deserialize(content[:18] + b"\x01\x01" + content[20:])
            reason = _fault(connection, newest)
    except sqlite3.Error:
        reason = _DAMAGED
    if reason:
        raise ZigbeeFailed(reason)


def _finish_log(database: Path, newest: int) -> None:
    """Write what is only in the log of a database into it, and delete the log. One is left if ZHA was cut off, and SQLite would apply it to the next database of that name."""
    if database.exists():
        try:
            with closing(_connect(database, "rw")) as connection:
                busy, *_ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                # SQLite does not raise that by itself.
                raise sqlite3.OperationalError("the database is in use")
        except sqlite3.Error:
            # A database that is of no use anyway must not keep the new one out.
            if why_unusable(database, newest) is None:
                raise
    _delete_logs(database)


def _set_aside(database: Path) -> Path | None:
    """Rename a database that is not Lifeboat's, and what belongs to it, and return its new name. It can hold the only backup of another network."""
    if not database.exists():
        return None
    # The database comes last. If the power goes in between, the next attempt moves the rest to the same name.
    suffixes = [suffix for suffix in (*_LOGS, "") if Path(f"{database}{suffix}").exists()]
    for number in count(1):
        aside = database.with_name(f"{database.name}.before_lifeboat{f'_{number}' if number > 1 else ''}")
        if not any(Path(f"{aside}{suffix}").exists() for suffix in suffixes):
            break
    _rename(database, aside, suffixes)
    return aside


def _put_back(aside: Path, database: Path) -> bool:
    """Undo _set_aside(), and return whether that was possible. Nothing that is there by now is replaced."""
    # The database comes first. If the power goes in between, the next attempt moves it back to the rest.
    suffixes = [suffix for suffix in ("", *_LOGS) if Path(f"{aside}{suffix}").exists()]
    if any(Path(f"{database}{suffix}").exists() for suffix in ("", *_LOGS)):
        return False
    try:
        _rename(aside, database, suffixes)
    except OSError:
        return False
    return True


def _rename(database: Path, name: Path, suffixes: list[str]) -> None:
    """Rename a database and what belongs to it, or nothing: without its log, it would lack the last changes."""
    renamed: list[str] = []
    try:
        for suffix in suffixes:
            os.rename(f"{database}{suffix}", f"{name}{suffix}")
            renamed.append(suffix)
    except OSError:
        for suffix in reversed(renamed):
            with suppress(OSError):
                os.rename(f"{name}{suffix}", f"{database}{suffix}")
        raise
    _sync_folder(database.parent)


def _sync_folder(folder: Path) -> None:
    """Make sure that files keep their new names after a power cut. Not every file system can do that, and without it, the old names are back at worst."""
    with suppress(OSError):
        descriptor = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _new(database: Path) -> Path:
    """Where a new copy is until it has been checked."""
    return database.with_name(f"{database.name}.new")


def _delete_logs(database: Path) -> None:
    for suffix in _LOGS:
        Path(f"{database}{suffix}").unlink(missing_ok=True)


def _delete(database: Path) -> None:
    """Delete a database and what belongs to it."""
    database.unlink(missing_ok=True)
    _delete_logs(database)


def _delete_copy(database: Path) -> None:
    """Delete the copy, and a new one that a power cut has left behind."""
    _delete(database)
    _delete(_new(database))


def _same(one: Path, other: Path) -> bool:
    """Whether two paths lead to the same file, also by way of a link. If one of them leads nowhere, there is nothing to mix up."""
    try:
        return one.samefile(other)
    except OSError:
        return False


def _among(database: Path, copies: list[Path]) -> bool:
    return any(_same(database, copy) for copy in copies)


def _why_not_copy(database: Path, newest: int, copies: list[Path]) -> str | None:
    """Why ZHA must not be started with what is at its place, or None if that is one of these copies and can be used."""
    if database.exists() and not _among(database, copies):
        return _NOT_COPY
    return why_unusable(database, newest)


def _delete_copies(copies: list[Path], keep: Path | None) -> dict[Path, str]:
    """Delete copies, except the file to keep, and return what went wrong for each one that is still there."""
    left: dict[Path, str] = {}
    for copy in copies:
        if keep is not None and _same(copy, keep):
            continue
        try:
            _delete_copy(copy)
        except OSError as err:
            left[copy] = f"{err.filename or copy}: {_text(err)}"
    return left


def _text(err: OSError | sqlite3.Error) -> str:
    """What went wrong, without the path that an OSError quotes."""
    return (err.strerror if isinstance(err, OSError) else str(err)) or type(err).__name__


# On both.


@callback
def _zhas_database(hass: HomeAssistant) -> Path | None:
    """Where ZHA keeps its database here, or None as long as it is not started. The YAML configuration can name another place than the usual one, but ZHA has that only once it is started."""
    if ZHA not in hass.config.components:
        return None
    from homeassistant.components.zha.const import DEFAULT_DATABASE_NAME  # noqa: PLC0415
    from homeassistant.components.zha.helpers import get_zha_data  # noqa: PLC0415
    from zigpy.config import CONF_DATABASE  # noqa: PLC0415

    return Path(get_zha_data(hass).yaml_config.get(CONF_DATABASE, hass.config.path(DEFAULT_DATABASE_NAME))).absolute()


# On the primary.


@callback
def async_why_not_shared(hass: HomeAssistant) -> str | None:
    """Why the standby could not use this server's Zigbee radio, or None if nothing speaks against it."""
    entries = hass.config_entries.async_entries(ZHA, include_ignore=False, include_disabled=False)
    if not entries:
        return None
    data = entries[0].data
    try:
        address = urlsplit(data["device"]["path"])
        if not address.scheme or (address.scheme == "socket" and _is_own(hass, address.hostname or "")):
            return _PLUGGED_IN
        return None if (address.scheme, data["radio_type"]) == ("socket", "ezsp") else _RADIO_TYPE
    except (KeyError, TypeError, ValueError):
        # Not an address, or kept elsewhere by a later Home Assistant.
        return _RADIO_TYPE


@callback
def _is_own(hass: HomeAssistant, host: str) -> bool:
    """Whether an address leads to this server itself, as far as that can be told without asking the network."""
    with suppress(ValueError):
        if ip_address(host).is_loopback:
            return True
    known_as = [urlsplit(entry.data.get(CONF_ADDRESS, "")).hostname for entry in hass.config_entries.async_entries(DOMAIN)]
    return host in (*_OWN_NAMES, *known_as, hass.config.api and hass.config.api.local_ip)


@callback
def _running_entry(hass: HomeAssistant) -> ConfigEntry | None:
    return next(iter(hass.config_entries.async_loaded_entries(ZHA)), None)


@callback
def async_fingerprint(hass: HomeAssistant) -> str | None:
    """A text that changes with the settings of the Zigbee network or of ZHA and tells nothing about them, or None if ZHA is not running."""
    if (entry := _running_entry(hass)) is None:
        return None
    try:
        from homeassistant.components.zha.helpers import get_zha_gateway  # noqa: PLC0415

        network = get_zha_gateway(hass).state.network_info
        settings = [str(setting) for setting in (network.channel, network.pan_id, network.extended_pan_id, network.network_key.seq)]
    except Exception:
        # Of any type: a later Home Assistant may keep this elsewhere. A change is then in the next hourly copy.
        settings = []
    return hashlib.sha256(json.dumps([entry.entry_id, settings, dict(entry.data), dict(entry.options)], sort_keys=True, default=str).encode()).hexdigest()


async def async_make_copy(hass: HomeAssistant) -> SharedNetwork:
    """The Zigbee network as it is now. Raises ZigbeeFailed."""
    if (entry := _running_entry(hass)) is None or (database := _zhas_database(hass)) is None:
        raise ZigbeeFailed(_NOT_RUNNING)
    made = wall_time()
    try:
        token = await hass.async_add_executor_job(pack, database)
    except sqlite3.Error as err:
        raise ZigbeeFailed(f"{_NOT_READ}: {_text(err)}") from err
    return SharedNetwork(
        entry_id=entry.entry_id,
        title=entry.title,
        unique_id=entry.unique_id,
        version=entry.version,
        minor_version=entry.minor_version,
        data=dict(entry.data),
        options=dict(entry.options),
        made=made,
        token=token,
    )


@callback
def async_reload_if_waiting(hass: HomeAssistant) -> bool:
    """Start ZHA again now if it is waiting to do that by itself, which can take it minutes. Returns whether it was."""
    waiting = (entry for entry in hass.config_entries.async_entries(ZHA) if entry.state is ConfigEntryState.SETUP_RETRY)
    if (entry := next(waiting, None)) is None:
        return False
    _LOGGER.info("Starting ZHA again, because the standby is not using the Zigbee radio")
    hass.config_entries.async_schedule_reload(entry.entry_id)
    return True


@callback
def async_reload_once_waiting(hass: HomeAssistant, limit: float) -> CALLBACK_TYPE:
    """Start ZHA again if it is waiting, or as soon as it does within the limit: it may still be trying to get the radio. Only once, because Home Assistant tries again soon enough after that. Returns what ends this."""
    removers: list[CALLBACK_TYPE] = []

    @callback
    def stop(*_: Any) -> None:
        while removers:
            removers.pop()()

    @callback
    def changed(*_: Any) -> None:
        if async_reload_if_waiting(hass):
            stop()

    if not async_reload_if_waiting(hass):
        removers += [async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, changed), async_call_later(hass, limit, stop)]
    return stop


@callback
def async_why_not_handed_over(hass: HomeAssistant) -> str | None:
    """Why the standby cannot have this server's Zigbee radio for a while, or None if nothing speaks against it."""
    return async_why_not_shared(hass) or (_NOT_RUNNING if _running_entry(hass) is None else None)


class PausedZHA:
    """This server's ZHA, stopped so that the standby can have the radio. It is only unloaded, not disabled, so that Home Assistant starts it as usual after a restart. When the time is up it is set up again, whatever has become of the standby and of Lifeboat by then."""

    def __init__(self, hass: HomeAssistant, limit: float) -> None:
        """Start the clock. ZHA has to be running."""
        # The pause before it starts again is part of the limit.
        limit -= RADIO_PAUSE
        self._hass = hass
        self._entry = _running_entry(hass)
        self._until = hass.loop.time() + limit
        # Whether ZHA is being started again, or has been.
        self.is_over = False
        self._is_back = asyncio.Event()
        # Before ZHA is stopped, so that nothing can keep it from coming back.
        self._cancel = async_call_later(hass, limit, self.start)
        hass.data[_PAUSED] = self

    @property
    def left(self) -> float:
        """How long it can stay stopped, in seconds."""
        return max(0, self._until - self._hass.loop.time())

    async def async_stop(self) -> bool:
        """Unload ZHA, and return whether it has stopped. If it has not, Home Assistant cannot start it again either. Whoever stops waiting for this does not end it."""
        return await asyncio.shield(self._hass.async_create_task(self._hass.config_entries.async_unload(self._entry.entry_id), f"{DOMAIN} stop ZHA"))

    @callback
    def start(self, *_: Any) -> None:
        """Start ZHA again, but only once: what becomes of it after that is up to the user."""
        if not self.is_over:
            self.is_over = True
            self._cancel()
            self._hass.async_create_task(self._async_start(), f"{DOMAIN} start ZHA")

    async def _async_start(self) -> None:
        try:
            # It may not have stopped yet.
            async with self._entry.setup_lock:
                pass
            # A gate in front of the radio can still take the standby for connected.
            await asyncio.sleep(RADIO_PAUSE)
        finally:
            # Also if the wait was cut off, because nobody else would start ZHA.
            try:
                await self._async_set_up()
            finally:
                self._is_back.set()

    async def _async_set_up(self) -> None:
        entry = self._entry
        # The user may be starting it at this moment.
        async with entry.setup_lock:
            pass
        is_there = self._hass.config_entries.async_get_entry(entry.entry_id) is entry
        # The user may have deleted it in the meantime, or started it already. If it is disabled by now, Home Assistant leaves it alone.
        if is_there and entry.state is ConfigEntryState.NOT_LOADED and self._hass.is_running:
            await self._hass.config_entries.async_setup(entry.entry_id)
        elif self._hass.is_running and async_reload_if_waiting(self._hass):
            # The radio has refused it as long as the standby had it.
            async with entry.setup_lock:
                pass

    async def async_wait(self) -> bool:
        """Wait until ZHA has started again, or has at least tried, and return whether it runs."""
        with suppress(TimeoutError):
            async with asyncio.timeout(self.left + RADIO_PAUSE + RADIO_TAKE_LIMIT):
                await self._is_back.wait()
        return _running_entry(self._hass) is not None


@callback
def async_resume_zha(hass: HomeAssistant) -> None:
    """Start this server's ZHA if it is stopped for the standby, which does not need the radio any more."""
    if (paused := hass.data.get(_PAUSED)) is not None:
        paused.start()


# On the standby.


@callback
def async_prepared_entry(hass: HomeAssistant, watcher: Watcher) -> ConfigEntry | None:
    """The ZHA entry that stands in for the primary's, or None if there is none."""
    entry = hass.config_entries.async_get_entry(watcher.zigbee.entry_id) if watcher.zigbee else None
    return entry if entry is not None and entry.source == DOMAIN else None


@callback
def _lock(hass: HomeAssistant) -> asyncio.Lock:
    return hass.data.setdefault(_LOCK, asyncio.Lock())


@callback
def _likely_database(hass: HomeAssistant) -> Path:
    """Where ZHA keeps its database here, as far as that is known."""
    return _zhas_database(hass) or Path(hass.config.path(_USUAL))


async def async_load_zha(hass: HomeAssistant, *, start: bool) -> tuple[Path, int, int]:
    """Load ZHA, which may never have run here, and return where it keeps its database, and the newest versions of a database and of an entry that it can read. Raises ZigbeeFailed.

    To be sure about the place, ZHA has to be started. That does not contact the radio, unless its entry is enabled: then it lasts until the radio answers.
    """
    started = True
    try:
        async with asyncio.timeout(SETUP_TIMEOUT):
            integration = await async_get_integration_with_requirements(hass, ZHA)
            # This imports it in another thread. It takes seconds on a small computer, and Home Assistant would stand still for as long.
            await integration.async_get_component()
            await integration.async_get_platform("config_flow")
            if start:
                await async_wait_component(hass, ZHA)
        if start:
            # If there are settings for ZHA, Home Assistant has just tried to start it with them, and this only returns how that ended. Without any, this starts it. There is no time limit, because Home Assistant would take an attempt that was cut off for the result until it restarts.
            started = await async_setup_component(hass, ZHA, {})
        from zigpy.appdb import DB_VERSION  # noqa: PLC0415

        database = _likely_database(hass)
        # Home Assistant does not start an entry with a higher one. A higher minor version is fine.
        newest_entry = HANDLERS[ZHA].VERSION
    except Exception as err:
        # Of any type: a later Home Assistant may keep these things elsewhere. In an outage, this is tried again and again.
        if not hass.data.get(_REPORTED):
            _LOGGER.exception("Could not load ZHA")
        hass.data[_REPORTED] = True
        raise ZigbeeFailed(_NO_ZHA) from err
    hass.data[_REPORTED] = False
    if not started:
        raise ZigbeeFailed(_NOT_STARTED)
    return database, DB_VERSION, newest_entry


@callback
def async_zha_entries(hass: HomeAssistant) -> tuple[ConfigEntry | None, bool]:
    """Lifeboat's ZHA entry, and whether the user has one. One that is ignored is only a radio that Home Assistant has discovered."""
    entries = hass.config_entries.async_entries(ZHA, include_ignore=False)
    # The ID does not tell: on a standby that was set up from a backup of the primary, the user's entry has the same one.
    return next((entry for entry in entries if entry.source == DOMAIN), None), any(entry.source != DOMAIN for entry in entries)


@callback
def async_uses_radio(hass: HomeAssistant) -> bool:
    """Whether Lifeboat's ZHA may be using the radio here."""
    entry, _ = async_zha_entries(hass)
    return entry is not None and entry.state in _MAY_USE_RADIO


@callback
def async_is_stopping(hass: HomeAssistant) -> bool:
    """Whether Lifeboat is stopping ZHA here, which can take long."""
    stopping = hass.data.get(_STOPPING)
    return stopping is not None and not stopping.done()


@callback
def async_stop_zha(hass: HomeAssistant) -> asyncio.Task[bool]:
    """Begin to stop Lifeboat's ZHA for good, whoever has started it, unless that is going on already. The result is whether it has stopped, with its entry disabled. Whoever stops waiting for that must not end it. A ZHA of the user's is left alone."""
    if not async_is_stopping(hass):
        hass.data[_STOPPING] = hass.async_create_task(_async_stop_zha(hass), f"{DOMAIN} stop ZHA")
    return hass.data[_STOPPING]


async def async_why_in_use(stopping: Awaitable[bool]) -> str | None:
    """Wait until ZHA has stopped, which goes on if that takes too long, and return why it may still be using the radio, or None."""
    try:
        async with asyncio.timeout(RADIO_FREE_LIMIT):
            return None if await asyncio.shield(stopping) else REASON_ZHA_RUNS
    except TimeoutError:
        return REASON_ZHA_SLOW


async def _async_stop_zha(hass: HomeAssistant) -> bool:
    """Disable the entry, and return whether ZHA has stopped. If somebody enables it while it stops, Home Assistant starts it again as part of the same reload, so one try may not be enough."""
    for _ in range(_STOP_TRIES):
        entry, _ = async_zha_entries(hass)
        if entry is None:
            return True
        was_enabled = entry.disabled_by is None
        try:
            await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
            if entry.disabled_by is not None:
                # If something else had just disabled it, that returned at once, but ZHA may still be stopping.
                async with entry.setup_lock:
                    pass
        except UnknownEntry:
            # Deleted in the meantime.
            continue
        except Exception:
            _LOGGER.exception("Could not disable ZHA")
        if entry.disabled_by is not None:
            hass.data[_ENABLED_AGAIN] = False
            is_stuck = entry.state in _MAY_USE_RADIO
            if is_stuck and was_enabled:
                _LOGGER.error(REASON_STUCK)
            return not is_stuck
    if not hass.data.get(_ENABLED_AGAIN):
        _LOGGER.warning("ZHA is enabled again each time that Lifeboat disables it, so it may still be using the Zigbee radio")
    hass.data[_ENABLED_AGAIN] = True
    return False


@callback
def _unused_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Lifeboat's ZHA entry, if there is one. Raises ZigbeeFailed if the user has one, and NetworkInUse if ZHA may have the database open."""
    entry, users = async_zha_entries(hass)
    if users:
        raise ZigbeeFailed(REASON_OWN_ZHA)
    if entry is not None and (entry.disabled_by is None or entry.state is ConfigEntryState.FAILED_UNLOAD):
        raise NetworkInUse(_IN_USE)
    return entry


@callback
def _copies(hass: HomeAssistant, watcher: Watcher) -> list[Path]:
    """Where there is a copy, or may be one. Whatever is anywhere else is not Lifeboat's."""
    if watcher.zigbee is not None and watcher.zigbee.copies is not None:
        return [Path(hass.config.path(copy)) for copy in watcher.zigbee.copies]
    if watcher.zigbee is None and async_zha_entries(hass)[0] is None:
        return []
    # The record has been lost.
    return [_likely_database(hass)]


@callback
def _recorded(hass: HomeAssistant, copies: Iterable[Path]) -> list[str]:
    """These paths as the record has them: relative to the config folder if they are inside, because a backup can be restored into another one."""
    folder = Path(hass.config.config_dir).absolute()
    return [str(copy.relative_to(folder) if copy.is_relative_to(folder) else copy) for copy in copies]


async def _async_delete_copies(hass: HomeAssistant, copies: list[Path], keep: Path | None = None) -> dict[Path, str]:
    """Delete copies, except the file to keep and the database of a ZHA of the user's. Logs and returns what went wrong for each one that is still there."""
    if copies and async_zha_entries(hass)[1]:
        if (keep := _zhas_database(hass)) is None:
            _LOGGER.warning(
                "There may still be a copy of the main server's Zigbee network with its network key at %s. Lifeboat leaves it alone, because it may be the database of the ZHA that was set up here, which is not running. If it is not, delete it",
                ", ".join(map(str, copies)),
            )
            return {}
        if await hass.async_add_executor_job(_among, keep, copies):
            _LOGGER.warning("The network key of the main server's Zigbee network may still be in %s, where Lifeboat had its copy. Lifeboat leaves that file alone, because the ZHA that was set up here uses it now", keep)
    left = await hass.async_add_executor_job(_delete_copies, copies, keep)
    if left:
        _log_left(left)
    return left


@callback
def _log_left(left: dict[Path, str]) -> None:
    _LOGGER.warning("A copy of the main server's Zigbee network with its network key is still here, because it could not be deleted: %s", "; ".join(left.values()))


async def _async_make_way(hass: HomeAssistant, watcher: Watcher) -> None:
    """Forget the copy once the user has set up a ZHA of their own, which has taken its place. Otherwise the next one would replace the user's database after they have removed that ZHA again."""
    # While Home Assistant starts, it is not known yet which database theirs uses. The next copy is early enough.
    if hass.state is not CoreState.running:
        return
    async with _lock(hass):
        entry, users = async_zha_entries(hass)
        if not users or watcher.zigbee is None:
            return
        left = await _async_delete_copies(hass, _copies(hass, watcher))
        await watcher.async_set_zigbee(replace(watcher.zigbee, copies=_recorded(hass, left)) if entry or left else None)


async def async_prepare(hass: HomeAssistant, watcher: Watcher, shared: SharedNetwork) -> None:
    """Keep the primary's network ready for an outage: its database, and a ZHA entry that is disabled. Raises ZigbeeFailed. A copy that is refused leaves the previous one, if any."""
    releases = hass.data.get(_RELEASES, 0)
    await _async_make_way(hass, watcher)
    # Already here, because to load ZHA can take minutes, or fail, which is then not the point.
    _unused_entry(hass)
    database, newest, newest_entry = await async_load_zha(hass, start=True)
    if shared.version > newest_entry:
        raise ZigbeeFailed(_TOO_NEW)
    async with _lock(hass):
        if hass.data.get(_RELEASES, 0) != releases:
            # The primary does one thing after the other, so it has given up on this copy, and nothing would delete it any more.
            raise ZigbeeFailed(_RELEASED)
        try:
            await _prepare(hass, watcher, shared, database, newest)
        except ZigbeeFailed:
            raise
        except Exception as err:
            # Of any type: creating an entry without ZHA's flow is internal to Home Assistant, and a later one may want it done differently. The text could quote what was sent.
            _LOGGER.error("Could not prepare for the Zigbee network: %s", type(err).__name__)  # noqa: TRY400
            raise ZigbeeFailed(_FAILED) from None


async def _prepare(hass: HomeAssistant, watcher: Watcher, shared: SharedNetwork, database: Path, newest: int) -> None:
    entry = _unused_entry(hass)
    copies = _copies(hass, watcher)
    # Home Assistant needs this lock to set an entry up, so ZHA cannot open the database while it is replaced.
    async with entry.setup_lock if entry else nullcontext():
        # The entry may have been enabled while this waited for the lock.
        _unused_entry(hass)
        before, aside = watcher.zigbee, None
        if new_place := not await hass.async_add_executor_job(_among, database, copies):
            await hass.async_add_executor_job(_check, shared.token, newest)
            aside = await _async_set_aside(hass, database)
            # Before there is a file, so that it is always known to be Lifeboat's, and to have the key of the network in it.
            await watcher.async_set_zigbee(replace(watcher.zigbee or ZigbeeRecord(shared.entry_id, 0), copies=_recorded(hass, [*copies, database])))
        try:
            await hass.async_add_executor_job(store, shared.token, database, newest)
        except ZigbeeFailed:
            # If it cannot be deleted, the record has to stay as it is.
            if new_place and not await _async_delete_copies(hass, [database]):
                await watcher.async_set_zigbee(before and replace(watcher.zigbee, copies=before.copies))
                await _async_put_back(hass, aside, database)
            raise
        # The devices have been paired with this network, and what stands before the radio has let the standby in.
        is_same = entry is not None and entry.entry_id == shared.entry_id and (entry.unique_id, _radio(entry.data)) == (shared.unique_id, _radio(shared.data))
        if entry is not None and entry.entry_id == shared.entry_id:
            hass.config_entries.async_update_entry(
                entry, title=shared.title, unique_id=shared.unique_id, version=shared.version, minor_version=shared.minor_version, data=shared.data, options=shared.options
            )
    if entry is not None and entry.entry_id != shared.entry_id:
        # ZHA was set up anew on the primary.
        await hass.config_entries.async_remove(entry.entry_id)
        entry = None
    # The YAML configuration has named another place before.
    left = await _async_delete_copies(hass, copies, database)
    # Read again, because it can have changed meanwhile. What it says about another network does not apply to this one.
    if (record := watcher.zigbee) is None or record.entry_id != shared.entry_id:
        record = ZigbeeRecord(shared.entry_id, shared.made)
    await watcher.async_set_zigbee(replace(record, made=shared.made, proven=record.proven if is_same else {}, copies=_recorded(hass, [database, *left])))
    if entry is None:
        await hass.config_entries.async_add(
            ConfigEntry(
                domain=ZHA,
                entry_id=shared.entry_id,
                title=shared.title,
                unique_id=shared.unique_id,
                version=shared.version,
                minor_version=shared.minor_version,
                data=shared.data,
                options=shared.options,
                # Tells it from an entry of the user's, also without the record.
                source=DOMAIN,
                # ZHA's own flow would contact the radio, which resets it. With this, nothing does.
                disabled_by=ConfigEntryDisabler.USER,
                discovery_keys=MappingProxyType({}),
                subentries_data=(),
            )
        )


def _radio(data: Mapping[str, Any]) -> tuple[Any, ...]:
    """Which radio an entry of ZHA's is for."""
    device = data.get("device")
    return data.get("radio_type"), device.get("path") if isinstance(device, Mapping) else device


async def _async_set_aside(hass: HomeAssistant, database: Path) -> Path | None:
    """Keep the database of a ZHA that the user has removed from this standby, and return its new name if there is one. Raises ZigbeeFailed."""
    try:
        aside = await hass.async_add_executor_job(_set_aside, database)
    except OSError as err:
        raise ZigbeeFailed(f"{_NOT_STORED}: {_text(err)}") from err
    if aside is not None:
        _LOGGER.warning("There was a Zigbee database of an earlier ZHA at %s. It is now at %s, because the copy of the main server's takes its place", database, aside)
    return aside


async def _async_put_back(hass: HomeAssistant, aside: Path | None, database: Path) -> None:
    """Give the user's database its name back, because there is no copy in its place after all. If they have set up ZHA meanwhile, that is about to use the name."""
    if aside is not None and not async_zha_entries(hass)[1] and await hass.async_add_executor_job(_put_back, aside, database):
        _LOGGER.warning("The Zigbee database of an earlier ZHA is back at %s, because the copy of the main server's could not be stored", database)


async def async_why_unusable(hass: HomeAssistant) -> str | None:
    """Why ZHA must not be started here with the copy of the primary's network, or None if it can be.

    There are two cases in which the answer cannot be relied on. As long as ZHA's component is not set up, as while Home Assistant starts, it is about the database in the usual place, but the YAML configuration may name another one. And if the user has set up a ZHA of their own with the file that was the copy, it is about the database of that.
    """
    try:
        database, newest, newest_entry = await async_load_zha(hass, start=False)
    except ZigbeeFailed as err:
        return str(err)
    entry, _ = async_zha_entries(hass)
    if entry is not None and entry.version > newest_entry:
        # As after a downgrade of Home Assistant.
        return _TOO_NEW
    async with _lock(hass):
        watcher = async_get_watcher(hass, starting=True)
        copies = _copies(hass, watcher) if watcher is not None and watcher.zigbee is not None else []
        return await hass.async_add_executor_job(_why_not_copy, database, newest, copies)


@callback
def async_zigbee_id(hass: HomeAssistant, entry: er.RegistryEntry) -> str:
    """What identifies the device or the group of an entity in the Zigbee network, also after the device has left it and come back."""
    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id else None
    return next((identifier for domain, identifier in sorted(device.identifiers) if domain == ZHA), entry.unique_id) if device else entry.unique_id


@callback
def async_answered(hass: HomeAssistant, unique_id: str, since: float) -> bool:
    """Whether ZHA has heard from what is behind an entity since that time, on the wall clock. An entity alone does not tell: ZHA takes a device for available for hours after it last spoke, and a group always. What runs on a battery sleeps, so that has to do for it."""
    entries = _entries(hass, unique_id)
    if not entries or any((state := hass.states.get(entry.entity_id)) is None or state.state == STATE_UNAVAILABLE for entry in entries):
        return False
    behind = [_mains_devices(hass, entry.entity_id) for entry in entries]
    return None not in behind and all((device.last_seen or 0) > since for devices in behind for device in devices)


@callback
def async_is_missing(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
    """Whether the device or the group of an entity is not in the network with which ZHA runs here. False if that cannot be told."""
    devices = dr.async_get(hass)
    device = devices.async_get(entry.device_id) if entry.device_id else None
    if isinstance(device, dr.ChildDeviceEntry):
        # ZHA knows the whole of which this is a part.
        device = devices.async_get(device.parent_device_id)
    try:
        from homeassistant.components.zha.helpers import get_zha_data  # noqa: PLC0415

        if device is None or (gateway := get_zha_data(hass).gateway_proxy) is None:
            return False
        known = {*map(str, gateway.device_proxies), *(group.device_identifier for group in gateway.group_proxies.values())}
    except Exception:
        # Of any type: a later ZHA may have these things elsewhere, and the page has to work without them.
        return False
    return known.isdisjoint(identifier for domain, identifier in device.identifiers if domain == ZHA)


async def async_ask_silent(hass: HomeAssistant, unique_ids: Collection[str], since: float) -> None:
    """Ask the devices behind these entities for their manufacturer if they are always awake and ZHA has not heard from them since that time. ZHA only does that once, after its start, and the user can have turned it off. Nothing is written or switched. Who answers shows in async_answered()."""
    from zha.application.helpers import safe_read  # noqa: PLC0415

    devices = {device.ieee: device for unique_id in unique_ids for entry in _entries(hass, unique_id) for device in _mains_devices(hass, entry.entity_id) or ()}
    # Each question waits for many seconds if there is no answer, and too many at once would keep the network busy.
    limit = asyncio.Semaphore(_ASKED_AT_ONCE)

    async def ask(device: Any) -> None:
        async with limit:
            await safe_read(device.basic_cluster, ["manufacturer"], allow_cache=False)

    await asyncio.gather(*(ask(device) for device in devices.values() if (device.last_seen or 0) <= since))


@callback
def _entries(hass: HomeAssistant, unique_id: str) -> list[er.RegistryEntry]:
    """The entities with a unique ID. It is only unique within each domain."""
    return [entry for entry in er.async_get(hass).entities.values() if entry.platform == ZHA and entry.unique_id == unique_id and not entry.disabled]


@callback
def _mains_devices(hass: HomeAssistant, entity_id: str) -> list[Any] | None:
    """The devices behind an entity that are always awake: its own, or the members of its group. None if ZHA does not have the entity, or does not run."""
    from homeassistant.components.zha.helpers import get_zha_data  # noqa: PLC0415

    if (gateway := get_zha_data(hass).gateway_proxy) is None or (reference := gateway.get_entity_reference(entity_id)) is None:
        return None
    data = reference.entity_data
    devices = [member.device for member in data.group_proxy.group.members] if data.is_group_entity else [data.device_proxy.device]
    return [device for device in devices if device.is_mains_powered and not device.is_active_coordinator]


async def async_release_network(hass: HomeAssistant, watcher: Watcher) -> None:
    """Delete the entry that Lifeboat created and the copy. What the user has set up stays. Raises ZigbeeFailed. This does not need ZHA to start, which it may no longer do."""
    # Before anything else, for a copy that is still waiting for ZHA to be loaded.
    hass.data[_RELEASES] = hass.data.get(_RELEASES, 0) + 1
    async with _lock(hass):
        entry, _ = async_zha_entries(hass)
        if watcher.zigbee is None and entry is None:
            return
        copies = _copies(hass, watcher)
        if entry is not None:
            try:
                await hass.config_entries.async_remove(entry.entry_id)
            except Exception as err:
                # Of any type: Home Assistant loads ZHA for this. The text could quote what is in the entry.
                if hass.config_entries.async_get_entry(entry.entry_id) is not None:
                    # Without a database, ZHA would form a new network if somebody enabled the entry.
                    left = {copy: f"{copy}: Its ZHA entry could not be deleted ({type(err).__name__})" for copy in copies}
                    _log_left(left)
                    raise ZigbeeFailed(f"{_STILL_THERE}: {'; '.join(left.values())}") from None
                _LOGGER.warning("Home Assistant did not finish deleting the disabled ZHA entry of Lifeboat's (%s). If it is back after a restart, delete it", type(err).__name__)
        if left := await _async_delete_copies(hass, copies):
            await watcher.async_set_zigbee(replace(watcher.zigbee or ZigbeeRecord(entry.entry_id, 0), copies=_recorded(hass, left)))
            raise ZigbeeFailed(f"{_STILL_THERE}: {'; '.join(left.values())}")
        await watcher.async_set_zigbee(None)
