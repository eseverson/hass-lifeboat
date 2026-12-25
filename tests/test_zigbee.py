"""Tests for the standby's copy of the primary's Zigbee network. ZHA is Home Assistant's own; there is no radio."""

import asyncio
import base64
import errno
import json
import logging
import os
import resource
import socket
import sqlite3
import stat
import zlib
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.requirements import RequirementsNotFound
from homeassistant.setup import async_set_domains_to_be_loaded, async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.watch import ZigbeeRecord
from custom_components.lifeboat.zigbee import REASON_OWN_ZHA, SharedNetwork, ZigbeeFailed, async_why_unusable, pack, store, why_unusable

STORE = "lifeboat.standby"
ENTRY_ID = "01PRIMARYSZHAENTRY"
RADIO = "192.0.2.9"
DATA = {"device": {"path": f"socket://{RADIO}:6638", "baudrate": 115200, "flow_control": None}, "radio_type": "ezsp"}
# Nothing may log these.
ALARM_CODE = "code-4711"
OPTIONS = {"custom_configuration": {"zha_options": {"default_light_transition": 1}, "zha_alarm_options": {"alarm_master_code": ALARM_CODE}}}
NETWORK_KEY = "13:37:c0:de:42:42:42:42:42:42:42:42:42:42:42:42"
LOGS = ("-wal", "-shm")
# The copies that the primary has sent in this test.
SENT: set[str] = set()


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """A folder of its own for each test, because the database goes there."""
    return hass_tmp_config_dir


@pytest.fixture(autouse=True)
def no_key_in_the_log(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Whatever happens, no log has a copy, the key or the code of the alarm panel in it, at any level."""
    SENT.clear()
    # Before the primary connects, because that is when Home Assistant decides whether to log messages.
    caplog.set_level(logging.DEBUG)
    yield
    for when in ("setup", "call"):
        assert not [record for record in caplog.get_records(when) if quotes_a_secret(caplog.handler.format(record))]


@pytest.fixture(autouse=True)
def usb() -> Iterator[None]:
    """Keep ZHA from looking at what is plugged into the computer that runs the tests."""
    with patch("homeassistant.components.usb.scan_serial_ports", return_value=[]), patch("homeassistant.components.usb.utils.scan_serial_ports", return_value=[]):
        yield


@pytest.fixture
def opened_sockets(monkeypatch: pytest.MonkeyPatch, socket_enabled: None) -> list[tuple[str, int]]:
    """Where something tried to connect to, other than the test's own connection to Home Assistant."""
    opened: list[tuple[str, int]] = []
    connect = socket.socket.connect

    def note(self: socket.socket, address: Any) -> None:
        if isinstance(address, tuple) and address[0] != "127.0.0.1":
            opened.append(address[:2])
            raise ConnectionRefusedError
        connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", note)
    return opened


@pytest.fixture
def database(hass: HomeAssistant) -> Path:
    """Where ZHA on the standby keeps its database, unless it is told otherwise."""
    return Path(hass.config.path("zigbee.db"))


def db(folder: Path, version: int = 17, backups: int = 1, *, mark: str = "new", tables: int | None = None) -> Path:
    """A small database that looks to Lifeboat like one of ZHA's."""
    folder.mkdir(exist_ok=True)
    path = folder / f"{mark}.db"
    path.unlink(missing_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(f"PRAGMA user_version = {version}")
        table = f"network_backups_v{tables or version}"
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, backup_json TEXT NOT NULL)")
        connection.executemany(f"INSERT INTO {table} (backup_json) VALUES (?)", [(f'{{"network_key": "{NETWORK_KEY}"}}',)] * backups)
        connection.execute("CREATE TABLE marker (value TEXT)")
        connection.execute("INSERT INTO marker VALUES (?)", (mark,))
    return path


def marker(path: Path) -> str:
    """Which copy this is."""
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT value FROM marker").fetchone()[0]


def as_token(content: bytes) -> str:
    return base64.b64encode(zlib.compress(content)).decode()


# What is wrong with a copy, and what the user gets to read about it.
FAULTS = {
    "missing": "damaged",
    "cut_off": "damaged",
    "empty": "no backup",
    "truncated": "damaged",
    "overwritten": "damaged",
    "not_a_database": "damaged",
    "too_new": "newer ZHA",
    "no_network_backup": "no backup",
    # ZHA reads only the table of the version it finds.
    "backup_of_another_version": "no backup",
}


def faulty(folder: Path, fault: str) -> str:
    """A copy that the standby must not accept."""
    match fault:
        case "missing":
            return ""
        case "cut_off":
            return pack(db(folder))[:-40]
        case "empty":
            return as_token(b"")
        case "truncated":
            content = db(folder).read_bytes()
            return as_token(content[: len(content) // 2])
        case "overwritten":
            # The last page, which is that of the marker. Nothing else is stored there.
            return as_token(db(folder).read_bytes()[:-4096] + b"?" * 4096)
        case "not_a_database":
            return as_token(b"This is a text. " * 1000)
        case "too_new":
            return pack(db(folder, version=18))
        case "no_network_backup":
            return pack(db(folder, backups=0))
        case "backup_of_another_version":
            return pack(db(folder, tables=16))
    raise AssertionError(fault)


def network(tmp_path: Path, **changes: Any) -> SharedNetwork:
    """What the primary shares."""
    fields = {"entry_id": ENTRY_ID, "title": "SLZB-06M", "unique_id": "epid=aa:bb", "version": 5, "minor_version": 2, "data": DATA, "options": OPTIONS, "made": 1766585100.5, "alarms": ["aa:bb-1-1280"]}
    shared = SharedNetwork(**{**fields, "token": pack(db(tmp_path / "primary")), **changes})
    SENT.add(shared.token)
    return shared


def prepare(tmp_path: Path, **changes: Any) -> dict[str, Any]:
    """The command with which the primary shares it."""
    return {"type": "lifeboat/prepare_zigbee", **network(tmp_path, **changes).as_fields()}


def quotes_a_secret(text: str) -> bool:
    """Whether a text has the network key in it, the code of the alarm panel, or a part of a copy."""
    return NETWORK_KEY in text or ALARM_CODE in text or any(token[start : start + 24] in text for token in SENT for start in range(0, len(token) - 24, 24))


def leftovers(path: Path) -> list[str]:
    """The files next to a database that belong to it."""
    return sorted(file.name for file in path.parent.glob(f"{path.name}?*"))


# The copy as a file.


def test_a_copy_includes_what_is_only_in_the_log(tmp_path: Path) -> None:
    source = db(tmp_path)
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("UPDATE marker SET value = 'only in the log'")
        writer.commit()
        before = source.read_bytes()
        assert b"only in the log" not in before
        token = pack(source)
        # It is the primary's, and in use there.
        assert source.read_bytes() == before
        writer.execute("UPDATE marker SET value = 'later'")
        writer.commit()
    target = tmp_path / "zigbee.db"
    store(token, target, 17)
    assert marker(target) == "only in the log"


def test_a_copy_of_a_missing_database_creates_none(tmp_path: Path) -> None:
    with pytest.raises(sqlite3.Error):
        pack(tmp_path / "zigbee.db")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("fault", FAULTS)
def test_an_unusable_copy_is_refused_and_the_previous_one_stays(tmp_path: Path, fault: str) -> None:
    database = tmp_path / "zigbee.db"
    store(pack(db(tmp_path / "primary", mark="previous")), database, 17)
    with pytest.raises(ZigbeeFailed, match=FAULTS[fault]):
        store(faulty(tmp_path / "primary", fault), database, 17)
    assert why_unusable(database, 17) is None and marker(database) == "previous"
    assert leftovers(database) == []


@pytest.mark.parametrize("fault", [fault for fault in FAULTS if fault not in ("missing", "cut_off")])
def test_a_database_that_is_there_is_judged_like_a_copy(tmp_path: Path, fault: str) -> None:
    database = tmp_path / "zigbee.db"
    database.write_bytes(zlib.decompress(base64.b64decode(faulty(tmp_path / "primary", fault))))
    assert FAULTS[fault] in why_unusable(database, 17)


def test_a_missing_database_is_not_created(tmp_path: Path) -> None:
    assert why_unusable(tmp_path / "zigbee.db", 17) == "There is no copy of the Zigbee network"
    assert list(tmp_path.iterdir()) == []


def test_an_older_database_can_be_used(tmp_path: Path) -> None:
    """ZHA brings it up to date."""
    assert why_unusable(db(tmp_path), 18) is None


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_a_failed_write_leaves_the_previous_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    database = tmp_path / "zigbee.db"
    store(pack(db(tmp_path / "primary", mark="previous")), database, 17)
    token = pack(db(tmp_path / "primary"))

    def full(*_: Any) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    with monkeypatch.context() as patched:
        patched.setattr(os, step, full)
        with pytest.raises(ZigbeeFailed, match="No space left on device"):
            store(token, database, 17)
    assert why_unusable(database, 17) is None and marker(database) == "previous"
    assert leftovers(database) == []
    store(token, database, 17)
    assert marker(database) == "new"


def test_a_write_that_ends_halfway_leaves_the_previous_copy(tmp_path: Path) -> None:
    database = tmp_path / "zigbee.db"
    store(pack(db(tmp_path / "primary", mark="previous")), database, 17)
    token = pack(db(tmp_path / "primary"))
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (5000, limits[1]))
    try:
        with pytest.raises(ZigbeeFailed):
            store(token, database, 17)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    assert why_unusable(database, 17) is None and marker(database) == "previous"
    assert leftovers(database) == []


def test_what_a_power_cut_left_is_in_nobodys_way(tmp_path: Path) -> None:
    """The power went while a copy was written, checked and not yet in its place."""
    database = tmp_path / "zigbee.db"
    with patch("custom_components.lifeboat.zigbee.os.replace", side_effect=KeyboardInterrupt), patch("custom_components.lifeboat.zigbee._delete"), pytest.raises(KeyboardInterrupt):
        store(pack(db(tmp_path / "primary", mark="lost")), database, 17)
    [left] = leftovers(database)
    (tmp_path / f"{left}-wal").write_bytes(b"old")
    store(pack(db(tmp_path / "primary")), database, 17)
    assert marker(database) == "new"
    assert leftovers(database) == []


def test_a_new_copy_removes_the_old_log(tmp_path: Path) -> None:
    database = db(tmp_path, mark="zigbee")
    database.chmod(0o644)
    for suffix in LOGS:
        Path(f"{database}{suffix}").write_bytes(b"old")
    store(pack(db(tmp_path / "primary")), database, 17)
    assert marker(database) == "new"
    assert leftovers(database) == []
    assert stat.S_IMODE(database.stat().st_mode) == 0o600


@pytest.fixture
def cut_off(tmp_path: Path) -> Path:
    """A database as ZHA leaves it when the power goes: the last changes are only in the log."""
    source = db(tmp_path / "primary", mark="previous")
    database = tmp_path / "zigbee.db"
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("UPDATE marker SET value = 'only in the log'")
        writer.commit()
        for suffix in ("", "-wal"):
            Path(f"{database}{suffix}").write_bytes(Path(f"{source}{suffix}").read_bytes())
    return database


def test_the_log_of_the_previous_copy_is_not_applied_to_the_new_one(tmp_path: Path, cut_off: Path) -> None:
    store(pack(db(tmp_path / "primary")), cut_off, 17)
    assert why_unusable(cut_off, 17) is None and marker(cut_off) == "new"


def test_a_failed_write_leaves_the_previous_copy_with_what_was_in_its_log(tmp_path: Path, cut_off: Path) -> None:
    with patch("custom_components.lifeboat.zigbee.os.replace", side_effect=OSError(errno.ENOSPC, "full")), pytest.raises(ZigbeeFailed):
        store(pack(db(tmp_path / "primary")), cut_off, 17)
    assert why_unusable(cut_off, 17) is None and marker(cut_off) == "only in the log"


def test_a_log_that_cannot_be_written_back_is_not_deleted(tmp_path: Path, cut_off: Path) -> None:
    """Something else is reading the database, as a tool of the user's."""
    with closing(sqlite3.connect(cut_off)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM marker").fetchone()
        with closing(sqlite3.connect(cut_off)) as writer:
            writer.execute("UPDATE marker SET value = 'later'")
            writer.commit()
            # Without waiting for the reader, which takes 5 seconds otherwise.
            with patch("custom_components.lifeboat.zigbee._connect", lambda database, _: sqlite3.connect(database, timeout=0)), pytest.raises(ZigbeeFailed, match="in use"):
                store(pack(db(tmp_path / "primary")), cut_off, 17)
            assert Path(f"{cut_off}-wal").stat().st_size
    assert why_unusable(cut_off, 17) is None and marker(cut_off) == "later"


def test_a_new_copy_is_there_to_stay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a power cut, the record must not be about a copy that is gone."""
    database = tmp_path / "zigbee.db"
    steps: list[str] = []
    fsync, replace_file = os.fsync, os.replace

    def note_sync(descriptor: int) -> None:
        steps.append("sync the folder" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "sync the file")
        fsync(descriptor)

    def note_replace(source: Any, target: Any) -> None:
        steps.append("replace")
        replace_file(source, target)

    monkeypatch.setattr(os, "fsync", note_sync)
    monkeypatch.setattr(os, "replace", note_replace)
    store(pack(db(tmp_path / "primary")), database, 17)
    assert steps == ["sync the file", "replace", "sync the folder"]


def test_a_damaged_previous_copy_is_replaced(tmp_path: Path) -> None:
    database = tmp_path / "zigbee.db"
    database.write_bytes(b"This is a text. " * 1000)
    Path(f"{database}-wal").write_bytes(b"old")
    store(pack(db(tmp_path / "primary")), database, 17)
    assert why_unusable(database, 17) is None and marker(database) == "new"
    assert leftovers(database) == []


# The entry.


async def test_prepare_creates_a_disabled_entry(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path, opened_sockets: list[tuple[str, int]]) -> None:
    message = prepare(tmp_path)
    message["token"]["added_later"] = 1
    assert (await primary(message, added_later=1))["success"]
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    assert (entry.domain, entry.disabled_by, entry.data, entry.options) == ("zha", ConfigEntryDisabler.USER, DATA, OPTIONS)
    assert (entry.title, entry.unique_id, entry.version, entry.minor_version, entry.state) == ("SLZB-06M", "epid=aa:bb", 5, 2, ConfigEntryState.NOT_LOADED)
    # Tells it from one of the user's.
    assert entry.source == "lifeboat"
    assert marker(database) == "new"
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    assert await async_why_unusable(hass) is None
    assert standby.runtime_data.zigbee == ZigbeeRecord(ENTRY_ID, 1766585100.5, ["aa:bb-1-1280"], {}, 0, False)
    assert opened_sockets == []


async def test_zha_starts_from_the_copy_once_the_entry_is_enabled(hass: HomeAssistant, primary, database: Path, tmp_path: Path, opened_sockets: list[tuple[str, int]]) -> None:
    """Also shows that a connection to the radio would be noticed in the other tests."""
    from zigpy.appdb_schemas import SCHEMAS  # noqa: PLC0415
    from zigpy.backups import NetworkBackup  # noqa: PLC0415

    source = tmp_path / "real.db"
    with closing(sqlite3.connect(source)) as connection:
        connection.executescript(SCHEMAS[17])
        connection.execute("INSERT INTO network_backups_v17 (backup_json) VALUES (?)", (json.dumps(NetworkBackup().as_dict()),))
        connection.commit()
    assert (await primary(prepare(tmp_path, token=pack(source))))["success"]
    assert opened_sockets == []
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    await hass.config_entries.async_set_disabled_by(ENTRY_ID, None)
    assert set(opened_sockets) == {(RADIO, 6638)}
    assert entry.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)


async def test_prepare_again_updates_data_and_options(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path, opened_sockets: list[tuple[str, int]]) -> None:
    await primary(prepare(tmp_path))
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    # What the standby has noted in the meantime.
    await standby.runtime_data.async_set_zigbee(replace(standby.runtime_data.zigbee, proven={"aa:bb-1": 5.0}, losses=2, given_up=True))
    data = {**DATA, "device": {**DATA["device"], "path": "socket://192.0.2.10:6638"}}
    changes = {"title": "Radio", "unique_id": None, "version": 6, "minor_version": 1, "data": data, "options": {}, "made": 1766588700.0, "alarms": []}
    assert (await primary(prepare(tmp_path, **changes, token=pack(db(tmp_path / "primary", mark="newer")))))["success"]
    assert hass.config_entries.async_entries("zha") == [entry]
    assert (entry.title, entry.unique_id, entry.version, entry.minor_version, entry.data, entry.options) == ("Radio", None, 6, 1, data, {})
    assert entry.disabled_by is ConfigEntryDisabler.USER
    assert marker(database) == "newer"
    assert standby.runtime_data.zigbee == ZigbeeRecord(ENTRY_ID, 1766588700.0, [], {"aa:bb-1": 5.0}, 2, True)
    assert opened_sockets == []


@pytest.mark.parametrize("deleted", [False, True], ids=["still there", "deleted by hand"])
async def test_a_new_zha_entry_on_the_primary_replaces_the_old_one(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path, deleted: bool) -> None:
    """The user has set ZHA up again there. The groups are identified by the entry ID, and what worked with the old network says nothing about this one."""
    await primary(prepare(tmp_path))
    await standby.runtime_data.async_set_zigbee(replace(standby.runtime_data.zigbee, proven={"aa:bb-1": 5.0}))
    if deleted:
        await hass.config_entries.async_remove(ENTRY_ID)
    assert (await primary(prepare(tmp_path, entry_id="01ANOTHERZHAENTRY", token=pack(db(tmp_path / "primary", mark="newer")))))["success"]
    [entry] = hass.config_entries.async_entries("zha")
    assert (entry.entry_id, entry.disabled_by) == ("01ANOTHERZHAENTRY", ConfigEntryDisabler.USER)
    assert marker(database) == "newer"
    assert (standby.runtime_data.zigbee.entry_id, standby.runtime_data.zigbee.proven) == ("01ANOTHERZHAENTRY", {})


async def test_what_the_standby_notes_while_a_copy_is_stored_is_kept(hass: HomeAssistant, primary, standby: MockConfigEntry, tmp_path: Path) -> None:
    await primary(prepare(tmp_path))
    watcher = standby.runtime_data

    def slowly(*args: Any) -> None:
        asyncio.run_coroutine_threadsafe(watcher.async_set_zigbee(replace(watcher.zigbee, losses=1)), hass.loop).result()
        store(*args)

    with patch("custom_components.lifeboat.zigbee.store", slowly):
        assert (await primary(prepare(tmp_path, made=5.0)))["success"]
    assert (watcher.zigbee.made, watcher.zigbee.losses) == (5.0, 1)


async def test_an_entry_deleted_by_hand_is_created_again(hass: HomeAssistant, primary, tmp_path: Path) -> None:
    await primary(prepare(tmp_path))
    await hass.config_entries.async_remove(ENTRY_ID)
    assert (await primary(prepare(tmp_path)))["success"]
    assert hass.config_entries.async_get_entry(ENTRY_ID).disabled_by is ConfigEntryDisabler.USER


@pytest.mark.parametrize(
    "theirs",
    [{}, {"disabled_by": ConfigEntryDisabler.USER}, {"entry_id": ENTRY_ID}, {"entry_id": ENTRY_ID, "disabled_by": ConfigEntryDisabler.USER}],
    # The last two are on a standby that was set up from a backup of the primary.
    ids=["enabled", "disabled", "the primary's", "the primary's, disabled"],
)
async def test_a_zha_entry_of_the_users_is_left_alone(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path, theirs: dict[str, Any]) -> None:
    entry = MockConfigEntry(domain="zha", data=DATA, **theirs)
    entry.add_to_hass(hass)
    reply = await primary(prepare(tmp_path))
    assert reply["error"] == {"code": "zigbee_failed", "message": REASON_OWN_ZHA} and not database.exists()
    db(tmp_path / "theirs", mark="theirs").rename(database)
    assert (await primary(prepare(tmp_path)))["error"]["message"] == REASON_OWN_ZHA
    assert (await primary("lifeboat/release_zigbee"))["success"]
    assert hass.config_entries.async_entries("zha") == [entry]
    assert marker(database) == "theirs" and leftovers(database) == []
    assert standby.runtime_data.zigbee is None


async def test_a_database_of_the_users_is_left_alone(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path) -> None:
    """The user deletes Lifeboat's entry and sets up Zigbee on the standby, in the same file."""
    await primary(prepare(tmp_path))
    await hass.config_entries.async_remove(ENTRY_ID)
    entry = MockConfigEntry(domain="zha", data=DATA)
    entry.add_to_hass(hass)
    db(tmp_path / "theirs", mark="theirs").rename(database)
    assert (await primary(prepare(tmp_path)))["error"]["message"] == REASON_OWN_ZHA
    assert (await primary("lifeboat/release_zigbee"))["success"]
    assert marker(database) == "theirs"
    assert hass.config_entries.async_entries("zha") == [entry]
    assert standby.runtime_data.zigbee is None


async def test_a_database_that_the_user_left_behind_is_kept(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """It can hold the only backup of another network."""
    aside = Path(f"{database}.before_lifeboat")
    for number, name in enumerate((aside, Path(f"{aside}_2"), Path(f"{aside}_3"))):
        db(tmp_path / "theirs", mark=f"theirs {number}").rename(database)
        for suffix in LOGS:
            Path(f"{database}{suffix}").write_bytes(b"theirs")
        assert (await primary(prepare(tmp_path)))["success"]
        assert marker(database) == "new"
        assert Path(f"{name}-wal").read_bytes() == b"theirs"
        assert [record for record in caplog.records if record.levelno == logging.WARNING and str(name) in record.getMessage()]
        # The next copy finds one that is Lifeboat's.
        assert (await primary(prepare(tmp_path)))["success"]
        assert (await primary("lifeboat/release_zigbee"))["success"]
        assert not database.exists()
    assert [marker(name) for name in (aside, Path(f"{aside}_2"), Path(f"{aside}_3"))] == ["theirs 0", "theirs 1", "theirs 2"]
    assert not Path(f"{aside}_4").exists()


async def test_a_database_that_the_user_left_behind_is_kept_whole_after_a_power_cut(hass: HomeAssistant, primary, database: Path, tmp_path: Path) -> None:
    """The power goes between the files that belong together, and before anything says that the database is Lifeboat's."""
    db(tmp_path / "theirs", mark="theirs").rename(database)
    for suffix in LOGS:
        Path(f"{database}{suffix}").write_bytes(b"theirs")
    rename, renamed = os.rename, []

    def once(source: Any, target: Any) -> None:
        if renamed:
            raise ValueError
        renamed.append(source)
        rename(source, target)

    with patch("custom_components.lifeboat.zigbee.os.rename", once):
        assert not (await primary(prepare(tmp_path)))["success"]
    assert renamed
    assert (await primary(prepare(tmp_path)))["success"]
    aside = Path(f"{database}.before_lifeboat")
    assert [Path(f"{aside}{suffix}").read_bytes() for suffix in LOGS] == [b"theirs"] * 2
    assert marker(aside) == "theirs" and marker(database) == "new"


async def test_a_database_that_cannot_be_kept_is_not_replaced(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path) -> None:
    db(tmp_path / "theirs", mark="theirs").rename(database)
    with patch("custom_components.lifeboat.zigbee.os.rename", side_effect=OSError(errno.EROFS, os.strerror(errno.EROFS))):
        reply = await primary(prepare(tmp_path))
    assert reply["error"]["code"] == "zigbee_failed"
    assert "Read-only file system" in reply["error"]["message"]
    assert (marker(database), standby.runtime_data.zigbee, hass.config_entries.async_entries("zha")) == ("theirs", None, [])


async def test_an_ignored_radio_is_no_zigbee_integration(hass: HomeAssistant, primary, tmp_path: Path) -> None:
    """Home Assistant discovers the radio on the standby too, and ignoring it there is the right answer."""
    MockConfigEntry(domain="zha", source=SOURCE_IGNORE, unique_id="epid=aa:bb").add_to_hass(hass)
    assert (await primary(prepare(tmp_path)))["success"]
    assert hass.config_entries.async_get_entry(ENTRY_ID) is not None


async def test_prepare_is_refused_while_the_entry_is_enabled(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path) -> None:
    await primary(prepare(tmp_path))
    before = (database.read_bytes(), standby.runtime_data.zigbee)
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    newer = prepare(tmp_path, made=2.0, options={}, token=pack(db(tmp_path / "primary", mark="newer")))
    with patch("homeassistant.components.zha.async_setup_entry", return_value=None), patch("homeassistant.components.zha.async_unload_entry", return_value=None):
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, None)
        assert entry.state is ConfigEntryState.LOADED
        assert (await primary(newer))["error"]["code"] == "busy"
        assert (database.read_bytes(), standby.runtime_data.zigbee, entry.options) == (*before, OPTIONS)
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)
    assert (await primary(newer))["success"]
    assert marker(database) == "newer"


async def test_prepare_does_not_wait_for_a_zha_that_is_starting(hass: HomeAssistant, primary, hass_ws_client, tmp_path: Path) -> None:
    """It can take minutes if the radio does not answer."""
    await primary(prepare(tmp_path))
    connected = asyncio.Event()

    async def connect(*_: Any) -> None:
        await connected.wait()

    client = await hass_ws_client(hass)
    with patch("homeassistant.components.zha.async_setup_entry", connect), patch("homeassistant.components.zha.async_unload_entry", return_value=None):
        enabling = hass.async_create_task(hass.config_entries.async_set_disabled_by(ENTRY_ID, None))
        await client.send_json_auto_id(prepare(tmp_path))
        async with asyncio.timeout(10):
            assert (await client.receive_json())["error"]["code"] == "busy"
        connected.set()
        assert await enabling
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)


async def test_prepare_is_refused_if_the_entry_is_enabled_just_before(hass: HomeAssistant, primary, database: Path, tmp_path: Path) -> None:
    """ZHA is still stopping when the copy arrives, and somebody enables it again."""
    await primary(prepare(tmp_path))
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    with patch("homeassistant.components.zha.async_setup_entry", return_value=None), patch("homeassistant.components.zha.async_unload_entry", return_value=None):
        async with entry.setup_lock:
            reply = asyncio.create_task(primary(prepare(tmp_path, token=pack(db(tmp_path / "primary", mark="newer")))))
            async with asyncio.timeout(10):
                while not entry.setup_lock._waiters:
                    await asyncio.sleep(0)
            enabling = hass.async_create_task(hass.config_entries.async_set_disabled_by(ENTRY_ID, None))
        assert (await reply)["error"]["code"] == "busy"
        assert await enabling
        assert marker(database) == "new"
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)


async def test_prepare_is_refused_if_zha_could_not_be_stopped(hass: HomeAssistant, primary, database: Path, tmp_path: Path) -> None:
    """It may still have the database open, until Home Assistant restarts."""
    await primary(prepare(tmp_path))
    with patch("homeassistant.components.zha.async_setup_entry", return_value=None), patch("homeassistant.components.zha.async_unload_entry", side_effect=ValueError):
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, None)
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    assert (entry.state, entry.disabled_by) == (ConfigEntryState.FAILED_UNLOAD, ConfigEntryDisabler.USER)
    assert (await primary(prepare(tmp_path, token=pack(db(tmp_path / "primary", mark="newer")))))["error"]["code"] == "busy"
    assert marker(database) == "new"


async def test_zha_does_not_start_while_the_copy_is_replaced(hass: HomeAssistant, primary, database: Path, tmp_path: Path) -> None:
    """Somebody enables the entry at that moment: ZHA has to open the new file, not one that is gone a moment later."""
    await primary(prepare(tmp_path))
    found: list[str] = []
    enabling: list[asyncio.Task[bool]] = []

    async def start(*_: Any) -> None:
        found.append(marker(database))

    def slowly(*args: Any) -> None:
        hass.loop.call_soon_threadsafe(lambda: enabling.append(hass.async_create_task(hass.config_entries.async_set_disabled_by(ENTRY_ID, None))))
        while not enabling:
            pass
        store(*args)

    with patch("homeassistant.components.zha.async_setup_entry", start), patch("homeassistant.components.zha.async_unload_entry", return_value=None), patch("custom_components.lifeboat.zigbee.store", slowly):
        assert (await primary(prepare(tmp_path, token=pack(db(tmp_path / "primary", mark="newer")))))["success"]
        assert await enabling[0]
        assert found == ["newer"]
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_copy_that_is_refused_changes_nothing(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path, fault: str) -> None:
    token = faulty(tmp_path / "primary", fault)
    assert (await primary(prepare(tmp_path, token=token)))["error"]["code"] == "zigbee_failed"
    assert (hass.config_entries.async_entries("zha"), standby.runtime_data.zigbee, database.exists()) == ([], None, False)
    await primary(prepare(tmp_path))
    record = standby.runtime_data.zigbee
    reply = await primary(prepare(tmp_path, made=2.0, options={}, token=token))
    assert reply["error"]["code"] == "zigbee_failed"
    assert (marker(database), hass.config_entries.async_get_entry(ENTRY_ID).options, standby.runtime_data.zigbee) == ("new", OPTIONS, record)


@pytest.mark.parametrize("command", ["prepare", "release"])
async def test_a_standby_that_cannot_load_zha_says_so(hass: HomeAssistant, primary, tmp_path: Path, command: str) -> None:
    message = prepare(tmp_path)
    if command == "release":
        await primary(message)
        message = {"type": "lifeboat/release_zigbee"}
    with patch("custom_components.lifeboat.zigbee.async_get_integration_with_requirements", side_effect=RequirementsNotFound("zha", ["zha==2.5.2"])):
        reply = await primary(message)
        assert "ZHA" in await async_why_unusable(hass)
    assert reply["error"]["code"] == "zigbee_failed"
    assert (await primary(message))["success"]


async def test_a_standby_whose_zha_settings_are_wrong_says_so(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path) -> None:
    """The user copies the folder with the quirks by hand, and can forget it."""
    async_set_domains_to_be_loaded(hass, {"zha"})
    reply = asyncio.create_task(primary(prepare(tmp_path)))
    await asyncio.sleep(0)
    # As when Home Assistant starts.
    assert not await async_setup_component(hass, "zha", {"zha": {"custom_quirks_path": str(tmp_path / "forgotten")}})
    for error in ((await reply)["error"], (await primary(prepare(tmp_path)))["error"]):
        assert error["code"] == "zigbee_failed"
        assert "could not be started on the standby" in error["message"] and "configuration.yaml" in error["message"]
    assert (hass.config_entries.async_entries("zha"), standby.runtime_data.zigbee, database.exists()) == ([], None, False)


async def test_a_zha_of_the_users_is_the_first_reason(hass: HomeAssistant, primary) -> None:
    """Whether that one starts does not matter."""
    MockConfigEntry(domain="zha", data=DATA).add_to_hass(hass)
    assert not await async_setup_component(hass, "zha", {"zha": {"custom_quirks_path": "/forgotten"}})
    message = {"type": "lifeboat/prepare_zigbee", "entry_id": ENTRY_ID, "title": "", "version": 5, "minor_version": 2, "data": DATA, "made": 1.0, "token": {"database": "", "options": {}}}
    assert (await primary(message))["error"]["message"] == REASON_OWN_ZHA


async def test_prepare_does_not_wait_for_a_zha_that_starts_for_the_first_time(hass: HomeAssistant, primary, hass_ws_client, tmp_path: Path) -> None:
    """After a restart of the standby, ZHA is not even loaded until its entry is enabled."""
    MockConfigEntry(domain="zha", source="lifeboat", data=DATA, entry_id=ENTRY_ID, version=5, minor_version=2, disabled_by=ConfigEntryDisabler.USER).add_to_hass(hass)
    connected = asyncio.Event()

    async def connect(*_: Any) -> None:
        await connected.wait()

    client = await hass_ws_client(hass)
    with patch("homeassistant.components.zha.async_setup_entry", connect), patch("homeassistant.components.zha.async_unload_entry", return_value=None):
        enabling = hass.async_create_task(hass.config_entries.async_set_disabled_by(ENTRY_ID, None))
        await client.send_json_auto_id(prepare(tmp_path))
        async with asyncio.timeout(10):
            assert (await client.receive_json())["error"]["code"] == "busy"
        connected.set()
        assert await enabling
        await hass.config_entries.async_set_disabled_by(ENTRY_ID, ConfigEntryDisabler.USER)


async def test_why_zha_cannot_be_loaded_is_logged_once(hass: HomeAssistant, primary, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """In an outage, the standby tries again and again."""

    def logged() -> int:
        return len([record for record in caplog.records if record.name == "custom_components.lifeboat.zigbee" and record.exc_info])

    broken = patch("custom_components.lifeboat.zigbee.async_get_integration_with_requirements", side_effect=RequirementsNotFound("zha", ["zha==2.5.2"]))
    with broken:
        for _ in range(3):
            assert "ZHA" in await async_why_unusable(hass)
    assert logged() == 1
    assert (await primary(prepare(tmp_path)))["success"]
    with broken:
        for _ in range(3):
            assert not (await primary(prepare(tmp_path)))["success"]
    assert logged() == 2


async def test_a_home_assistant_that_creates_entries_differently_says_so(hass: HomeAssistant, primary, tmp_path: Path) -> None:
    """The class for entries is internal to Home Assistant, and the standby can be months ahead."""
    with patch("custom_components.lifeboat.zigbee.ConfigEntry", side_effect=TypeError):
        assert (await primary(prepare(tmp_path)))["error"]["code"] == "zigbee_failed"
    assert (await primary(prepare(tmp_path)))["success"]


# Where the database is.


async def test_the_database_is_where_zha_looks_for_it(hass: HomeAssistant, primary, database: Path, tmp_path: Path) -> None:
    theirs = tmp_path / "elsewhere.db"
    assert await async_setup_component(hass, "zha", {"zha": {"database_path": str(theirs)}})
    assert (await primary(prepare(tmp_path)))["success"]
    assert marker(theirs) == "new" and not database.exists()
    assert await async_why_unusable(hass) is None
    assert (await primary("lifeboat/release_zigbee"))["success"]
    assert not theirs.exists()


async def test_a_copy_that_arrives_while_the_standby_starts_goes_there_too(hass: HomeAssistant, primary, database: Path, tmp_path: Path) -> None:
    theirs = tmp_path / "elsewhere.db"
    async_set_domains_to_be_loaded(hass, {"zha"})
    reply = asyncio.create_task(primary(prepare(tmp_path)))
    await asyncio.sleep(0.2)
    # Nobody may have to wait for ZHA to learn whether it may start: an entry that is enabled is trying to reach the radio meanwhile.
    async with asyncio.timeout(10):
        assert await async_why_unusable(hass) is not None
    assert await async_setup_component(hass, "zha", {"zha": {"database_path": str(theirs)}})
    assert (await reply)["success"]
    assert marker(theirs) == "new" and not database.exists()


# The record.


async def test_the_record_survives_a_restart(hass: HomeAssistant, primary, standby: MockConfigEntry, tmp_path: Path) -> None:
    await primary(prepare(tmp_path))
    record = replace(standby.runtime_data.zigbee, proven={"aa:bb-1": 5.0}, losses=2, given_up=True)
    await standby.runtime_data.async_set_zigbee(record)
    assert await hass.config_entries.async_reload(standby.entry_id)
    assert standby.runtime_data.zigbee == record


async def start_with_record(hass: HomeAssistant, hass_storage: dict[str, Any], zigbee: Any) -> ZigbeeRecord | None:
    """What a standby makes of this in its store."""
    data = {"status": "up", "down_since": None, "since": 1.0, "primary": None, "pending": None, "zigbee": zigbee}
    hass_storage[STORE] = {"version": 1, "minor_version": 1, "key": STORE, "data": data}
    entry = MockConfigEntry(domain="lifeboat", data={"role": "standby"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry.runtime_data.zigbee


async def test_a_record_of_another_version_is_read(hass: HomeAssistant, world, hass_storage: dict[str, Any]) -> None:
    assert await start_with_record(hass, hass_storage, {"entry_id": ENTRY_ID, "made": 5.0, "added_later": 1}) == ZigbeeRecord(ENTRY_ID, 5.0, [], {}, 0, False)


@pytest.mark.parametrize("zigbee", [{"made": 5.0}, {"entry_id": 5, "made": 5.0}, {"entry_id": ENTRY_ID, "made": "today"}, "zigbee"], ids=["missing field", "another type", "another format", "another form"])
async def test_a_record_that_cannot_be_read_does_not_end_the_watch(hass: HomeAssistant, world, hass_storage: dict[str, Any], caplog: pytest.LogCaptureFixture, zigbee: Any) -> None:
    assert await start_with_record(hass, hass_storage, zigbee) is None
    assert [record for record in caplog.records if record.levelno == logging.WARNING and "Zigbee" in record.getMessage()]


async def test_lifeboats_entry_is_recognized_without_a_record(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path) -> None:
    """The record is gone if Lifeboat was removed and added again, or if its store could not be read."""
    await primary(prepare(tmp_path))
    entry = hass.config_entries.async_get_entry(ENTRY_ID)
    await standby.runtime_data.async_set_zigbee(None)
    assert (await primary(prepare(tmp_path, token=pack(db(tmp_path / "primary", mark="newer")))))["success"]
    assert hass.config_entries.async_entries("zha") == [entry]
    assert marker(database) == "newer"
    assert standby.runtime_data.zigbee.entry_id == ENTRY_ID


# Letting go of it.


async def test_release_deletes_entry_and_files(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path, hass_storage: dict[str, Any]) -> None:
    await primary(prepare(tmp_path))
    # The last one is from a power cut while a copy was written.
    for suffix in (*LOGS, ".new"):
        Path(f"{database}{suffix}").write_bytes(b"old")
    for _ in range(2):
        assert (await primary("lifeboat/release_zigbee"))["result"] == {}
        assert hass.config_entries.async_entries("zha") == []
        assert not database.exists() and leftovers(database) == []
        assert standby.runtime_data.zigbee is None
        assert hass_storage[STORE]["data"]["zigbee"] is None


async def test_release_without_a_record_deletes_them_too(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path) -> None:
    await primary(prepare(tmp_path))
    await standby.runtime_data.async_set_zigbee(None)
    assert (await primary("lifeboat/release_zigbee"))["result"] == {}
    assert hass.config_entries.async_entries("zha") == []
    assert not database.exists() and leftovers(database) == []


async def test_release_after_a_reload_during_the_first_copy(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path) -> None:
    def slowly(*args: Any) -> None:
        asyncio.run_coroutine_threadsafe(hass.config_entries.async_reload(standby.entry_id), hass.loop).result()
        store(*args)

    with patch("custom_components.lifeboat.zigbee.store", slowly):
        assert (await primary(prepare(tmp_path)))["success"]
    assert database.exists()
    assert (await primary("lifeboat/release_zigbee"))["result"] == {}
    assert hass.config_entries.async_entries("zha") == []
    assert not database.exists() and leftovers(database) == []


async def test_a_copy_is_never_there_without_a_record(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path, hass_storage: dict[str, Any]) -> None:
    """After a power cut, the record is all that tells whose the file is, and that it has the network key in it."""
    stored: list[dict[str, Any]] = []

    def note(*args: Any) -> None:
        stored.append(hass_storage[STORE]["data"]["zigbee"])
        store(*args)
        # As good as a power cut: nothing after this happens.
        raise ValueError

    with patch("custom_components.lifeboat.zigbee.store", note):
        assert not (await primary(prepare(tmp_path)))["success"]
    assert [(record["entry_id"], record["made"]) for record in stored] == [(ENTRY_ID, 0)]
    assert database.exists() and hass.config_entries.async_entries("zha") == []
    assert (await primary("lifeboat/release_zigbee"))["result"] == {}
    assert not database.exists()


async def test_release_without_a_copy_does_not_need_zha(primary) -> None:
    """Installing it can take minutes."""
    with patch("custom_components.lifeboat.zigbee.async_get_integration_with_requirements", side_effect=AssertionError):
        assert (await primary("lifeboat/release_zigbee"))["result"] == {}


async def test_a_release_that_fails_can_be_repeated(hass: HomeAssistant, primary, standby: MockConfigEntry, database: Path, tmp_path: Path) -> None:
    await primary(prepare(tmp_path))
    with patch("custom_components.lifeboat.zigbee.Path.unlink", side_effect=OSError(errno.EROFS, os.strerror(errno.EROFS))):
        reply = await primary("lifeboat/release_zigbee")
    assert reply["error"]["code"] == "zigbee_failed"
    assert "Read-only file system" in reply["error"]["message"]
    assert standby.runtime_data.zigbee is not None
    assert (await primary("lifeboat/release_zigbee"))["result"] == {}
    assert not database.exists()


# What nobody may see.


def test_what_nobody_may_see_travels_in_one_field(tmp_path: Path) -> None:
    """Home Assistant leaves out the whole value of a field with this name when it logs a message."""
    shared = network(tmp_path)
    message = shared.as_fields()
    assert message["token"] == {"database": shared.token, "options": OPTIONS}
    assert not quotes_a_secret(str({**message, "token": None}))


async def test_the_copy_is_in_no_log(hass: HomeAssistant, primary, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    good = prepare(tmp_path)
    replies = [
        await primary(good),
        await primary(prepare(tmp_path, token=pack(db(tmp_path / "primary", version=18)))),
        await primary(prepare(tmp_path, token=faulty(tmp_path / "primary", "cut_off"))),
        # These do not fit the command, so Home Assistant refuses them itself.
        await primary({**good, "made": None}),
        await primary({**good, "token": [good["token"]]}),
        await primary({**good, "token": {"database": [good["token"]["database"]], "options": OPTIONS}}),
        await primary({**good, "token": {"database": good["token"]["database"], "options": ALARM_CODE}}),
    ]
    await primary("lifeboat/release_zigbee")
    with patch("custom_components.lifeboat.zigbee.ConfigEntry", side_effect=ValueError(good["token"])):
        replies.append(await primary(good))
    assert [reply["success"] for reply in replies] == [True, *[False] * 7]
    assert "Received {'type': 'lifeboat/prepare_zigbee'" in caplog.text
    assert quotes_a_secret(str(good["token"]["database"])) and quotes_a_secret(str(good["token"]["options"]))
    assert not quotes_a_secret(caplog.text)
    assert not quotes_a_secret(str(replies))
    assert not quotes_a_secret(repr(network(tmp_path)))
