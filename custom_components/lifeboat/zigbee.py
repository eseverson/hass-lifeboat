"""Every call into Home Assistant's ZHA integration and its libraries, for both roles. The standby keeps a copy of the primary's Zigbee network and a ZHA entry that is disabled, because the radio serves only one server."""

import asyncio
import base64
import logging
import os
import sqlite3
import zlib
from contextlib import closing, nullcontext, suppress
from dataclasses import asdict, dataclass, field, replace
from itertools import count
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.requirements import async_get_integration_with_requirements
from homeassistant.setup import async_setup_component, async_wait_component
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, SETUP_TIMEOUT
from .watch import Watcher, ZigbeeRecord

# ZHA and its libraries are only installed where Zigbee is used, so everything from them is imported where it is needed.

_LOGGER = logging.getLogger(__name__)

ZHA: Final = "zha"

REASON_OWN_ZHA: Final = "The standby has a Zigbee integration of its own, which Lifeboat leaves alone"

_IN_USE: Final = "The Zigbee integration is enabled on the standby, so its copy of the network cannot be replaced now"
_NO_ZHA: Final = "The standby could not load ZHA, Home Assistant's Zigbee integration: see the log there"
_NOT_STARTED: Final = "ZHA, Home Assistant's Zigbee integration, could not be started on the standby. Its zha: settings in configuration.yaml may be wrong, for example name a folder that is not there. Correct them, and restart the standby"
_NOT_STORED: Final = "The standby could not store the copy of the Zigbee network"
_FAILED: Final = "The standby could not prepare for the Zigbee network: see the log there"

# What can be wrong with a copy.
_MISSING: Final = "There is no copy of the Zigbee network"
_DAMAGED: Final = "The copy of the Zigbee network is damaged"
_TOO_NEW: Final = "The copy of the Zigbee network is from a newer ZHA: update Home Assistant on the standby"
_NO_BACKUP: Final = "The copy of the Zigbee network has no backup of the network's settings and key, which ZHA makes on the main server when it starts"

# What SQLite keeps next to a database.
_LOGS: Final = ("-wal", "-shm")

# Held while this standby reads or changes its copy or its entry.
_LOCK: HassKey[asyncio.Lock] = HassKey("lifeboat_zigbee")
# Whether the log already says why ZHA cannot be loaded.
_REPORTED: HassKey[bool] = HassKey("lifeboat_zigbee_reported")


class ZigbeeFailed(Exception):
    """Something about the Zigbee network could not be done. The text is for the user and never quotes what was sent, which contains the key of the network."""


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
    # The unique IDs of the safety sensors that were on then.
    alarms: list[str]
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
    except sqlite3.Error:
        return _DAMAGED
    return None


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
    for suffix in suffixes:
        os.rename(f"{database}{suffix}", f"{aside}{suffix}")
    _sync_folder(database.parent)
    return aside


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


def _text(err: OSError | sqlite3.Error) -> str:
    """What went wrong, without the path that an OSError quotes."""
    return (err.strerror if isinstance(err, OSError) else str(err)) or type(err).__name__


# On the standby.


@callback
def _lock(hass: HomeAssistant) -> asyncio.Lock:
    return hass.data.setdefault(_LOCK, asyncio.Lock())


async def _async_load(hass: HomeAssistant, *, start: bool) -> tuple[Path, int]:
    """Load ZHA, which may never have run here, and return where it keeps its database and the newest version of one that it can read. Raises ZigbeeFailed.

    The YAML configuration can name another place than the usual one, but ZHA has that only once it is started. That does not contact the radio, unless its entry is enabled: then it lasts until the radio answers.
    """
    started = True
    try:
        async with asyncio.timeout(SETUP_TIMEOUT):
            integration = await async_get_integration_with_requirements(hass, ZHA)
            # This imports it in another thread. It takes seconds on a small computer, and Home Assistant would stand still for as long.
            await integration.async_get_component()
            if start:
                await async_wait_component(hass, ZHA)
        if start:
            # If there are settings for ZHA, Home Assistant has just tried to start it with them, and this only returns how that ended. Without any, this starts it. There is no time limit, because Home Assistant would take an attempt that was cut off for the result until it restarts.
            started = await async_setup_component(hass, ZHA, {})
        from homeassistant.components.zha.const import DEFAULT_DATABASE_NAME  # noqa: PLC0415
        from homeassistant.components.zha.helpers import get_zha_data  # noqa: PLC0415
        from zigpy.appdb import DB_VERSION  # noqa: PLC0415
        from zigpy.config import CONF_DATABASE  # noqa: PLC0415

        database = Path(get_zha_data(hass).yaml_config.get(CONF_DATABASE, hass.config.path(DEFAULT_DATABASE_NAME)))
    except Exception as err:
        # Of any type: a later Home Assistant may keep these things elsewhere. In an outage, this is tried again and again.
        if not hass.data.get(_REPORTED):
            _LOGGER.exception("Could not load ZHA")
        hass.data[_REPORTED] = True
        raise ZigbeeFailed(_NO_ZHA) from err
    hass.data[_REPORTED] = False
    if not started:
        raise ZigbeeFailed(_NOT_STARTED)
    return database, DB_VERSION


@callback
def _entries(hass: HomeAssistant) -> tuple[ConfigEntry | None, bool]:
    """Lifeboat's ZHA entry, and whether the user has one. One that is ignored is only a radio that Home Assistant has discovered."""
    entries = hass.config_entries.async_entries(ZHA, include_ignore=False)
    # The ID does not tell: on a standby that was set up from a backup of the primary, the user's entry has the same one.
    return next((entry for entry in entries if entry.source == DOMAIN), None), any(entry.source != DOMAIN for entry in entries)


@callback
def _unused_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Lifeboat's ZHA entry, if there is one. Raises ZigbeeFailed if the user has one, and NetworkInUse if ZHA may have the database open."""
    entry, users = _entries(hass)
    if users:
        raise ZigbeeFailed(REASON_OWN_ZHA)
    if entry is not None and (entry.disabled_by is None or entry.state is ConfigEntryState.FAILED_UNLOAD):
        raise NetworkInUse(_IN_USE)
    return entry


async def async_prepare(hass: HomeAssistant, watcher: Watcher, shared: SharedNetwork) -> None:
    """Keep the primary's network ready for an outage: its database, and a ZHA entry that is disabled. Raises ZigbeeFailed. A copy that is refused leaves the previous one, if any."""
    # Already here, because to load ZHA can take minutes, or fail, which is then not the point.
    _unused_entry(hass)
    database, newest = await _async_load(hass, start=True)
    async with _lock(hass):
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
    if first := entry is None and watcher.zigbee is None:
        await _async_set_aside(hass, database)
        # Before there is a file, so that it is always known to be Lifeboat's, and to have the key of the network in it.
        await watcher.async_set_zigbee(ZigbeeRecord(shared.entry_id, 0))
    # Home Assistant needs this lock to set an entry up, so ZHA cannot open the database while it is replaced.
    async with entry.setup_lock if entry else nullcontext():
        # The entry may have been enabled while this waited for the lock.
        _unused_entry(hass)
        try:
            await hass.async_add_executor_job(store, shared.token, database, newest)
        except ZigbeeFailed:
            if first:
                with suppress(OSError):
                    await hass.async_add_executor_job(_delete_copy, database)
                    await watcher.async_set_zigbee(None)
            raise
        if entry is not None and entry.entry_id == shared.entry_id:
            hass.config_entries.async_update_entry(
                entry, title=shared.title, unique_id=shared.unique_id, version=shared.version, minor_version=shared.minor_version, data=shared.data, options=shared.options
            )
    if entry is not None and entry.entry_id != shared.entry_id:
        # ZHA was set up anew on the primary.
        await hass.config_entries.async_remove(entry.entry_id)
        entry = None
    # Read again, because it can have changed meanwhile. What it says about another network does not apply to this one.
    if (record := watcher.zigbee) is None or record.entry_id != shared.entry_id:
        record = ZigbeeRecord(shared.entry_id, shared.made)
    await watcher.async_set_zigbee(replace(record, made=shared.made, alarms=shared.alarms))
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


async def _async_set_aside(hass: HomeAssistant, database: Path) -> None:
    """Keep the database of a ZHA that the user has removed from this standby. Raises ZigbeeFailed."""
    try:
        aside = await hass.async_add_executor_job(_set_aside, database)
    except OSError as err:
        raise ZigbeeFailed(f"{_NOT_STORED}: {_text(err)}") from err
    if aside is not None:
        _LOGGER.warning("There was a Zigbee database of an earlier ZHA at %s. It is now at %s, because the copy of the main server's takes its place", database, aside)


async def async_why_unusable(hass: HomeAssistant) -> str | None:
    """Why ZHA must not be started here with the copy of the primary's network, or None if it can be.

    There are two cases in which the answer cannot be relied on. As long as ZHA's component is not set up, as while Home Assistant starts, it is about the database in the usual place, but the YAML configuration may name another one. And once the user has set up a ZHA of their own, it is about the database of that.
    """
    try:
        database, newest = await _async_load(hass, start=False)
    except ZigbeeFailed as err:
        return str(err)
    async with _lock(hass):
        return await hass.async_add_executor_job(why_unusable, database, newest)


async def async_release_network(hass: HomeAssistant, watcher: Watcher) -> None:
    """Delete the entry that Lifeboat created and the copy. What the user has set up stays. Raises ZigbeeFailed."""
    if watcher.zigbee is None and _entries(hass)[0] is None:
        return
    database, _ = await _async_load(hass, start=True)
    async with _lock(hass):
        entry, users = _entries(hass)
        if entry is not None:
            await hass.config_entries.async_remove(entry.entry_id)
        # With an entry of the user's, the file belongs to that.
        if not users:
            try:
                await hass.async_add_executor_job(_delete_copy, database)
            except OSError as err:
                raise ZigbeeFailed(f"The standby could not delete its copy of the Zigbee network: {_text(err)}") from err
        await watcher.async_set_zigbee(None)
