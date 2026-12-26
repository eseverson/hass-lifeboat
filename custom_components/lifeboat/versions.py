"""Tell the user of the primary when the standby runs older versions, which is otherwise only noticed once something fails."""

import re
from time import time as wall_time
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration

from .const import DOMAIN, HA_BEHIND_REPORTED_AFTER, PROTOCOL, VERSIONS_INTERVAL
from .link import StandbyLink
from .storage import async_save

HA_ISSUE: Final = "standby_home_assistant_outdated"
LIFEBOAT_ISSUE: Final = "standby_lifeboat_outdated"

# What a standby runs that does not say which Lifeboat it has.
_FIRST_LIFEBOAT: Final = "0.1.0"


def versions_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Where the primary keeps since when the standby has been behind."""
    return Store(hass, 1, f"{DOMAIN}.versions")


def _numbers(version: Any) -> tuple[int, ...]:
    """The numbers a version begins with, or nothing if this is not one."""
    found = re.match(r"\d+(\.\d+)+", version) if isinstance(version, str) else None
    return tuple(map(int, found[0].split("."))) if found else ()


def _is_older(version: Any, than: str, parts: int) -> bool:
    """Whether a version is older, as far as these first parts of it tell. Of one that cannot be read, nothing is claimed."""
    numbers = _numbers(version)[:parts]
    return bool(numbers) and numbers < _numbers(than)[:parts]


class Versions:
    """Compares the versions on the standby with those on this server."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, link: StandbyLink) -> None:
        self._hass = hass
        self._entry = entry
        self._link = link
        self._store = versions_store(hass)
        # Wall-clock time since when Home Assistant on the standby has been a release behind, so that it counts across restarts.
        self._behind_since: float | None = None
        self._lifeboat = ""

    async def async_start(self) -> None:
        """Compare after each connection, and from time to time because time counts as well."""
        self._lifeboat = str((await async_get_integration(self._hass, DOMAIN)).version)
        if isinstance(data := await self._store.async_load(), dict) and isinstance(since := data.get("behind_since"), (int, float)):
            self._behind_since = since
        self._entry.async_on_unload(self._link.on_connected(self._async_compare))
        self._entry.async_on_unload(async_track_time_interval(self._hass, self._async_compare, VERSIONS_INTERVAL))
        self._entry.async_on_unload(self._async_clear)

    @callback
    def _async_compare(self, *_: Any) -> None:
        # One that is away may be just being updated.
        if not self._link.connected:
            return
        info = self._link.info
        self._report(HA_ISSUE, info.ha_version, HA_VERSION, self._behind_for_long(_is_older(info.ha_version, HA_VERSION, 2)))
        lifeboat = info.lifeboat_version or _FIRST_LIFEBOAT
        # If the protocol differs, the link says that one of the two has to be updated.
        self._report(LIFEBOAT_ISSUE, lifeboat, self._lifeboat, info.protocol == PROTOCOL and _is_older(lifeboat, self._lifeboat, 3))

    @callback
    def _behind_for_long(self, is_behind: bool) -> bool:
        """Note whether Home Assistant is a release behind, and return whether that has lasted. The user may update one server some days after the other."""
        now = wall_time()
        since = self._behind_since
        if not is_behind:
            since = None
        elif since is None or since > now:
            since = now
        if since != self._behind_since:
            self._behind_since = since
            self._entry.async_create_task(self._hass, async_save(self._store, {"behind_since": since}))
        return since is not None and now - since >= HA_BEHIND_REPORTED_AFTER

    @callback
    def _report(self, issue_id: str, standby: str | None, primary: str, is_outdated: bool) -> None:
        if is_outdated:
            ir.async_create_issue(
                self._hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=issue_id, translation_placeholders={"standby": str(standby), "primary": primary}
            )
        else:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)

    @callback
    def _async_clear(self) -> None:
        for issue_id in (HA_ISSUE, LIFEBOAT_ISSUE):
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
