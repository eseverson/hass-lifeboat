"""Decide from missed heartbeats whether the primary is down.

This is a pure state machine: the caller supplies the time and the network probe results. Times are seconds on a monotonic clock: a Raspberry Pi has no hardware clock, so a time sync after boot must not pass a deadline. The caller converts to wall-clock time and stores that itself, so a restored down_since is only carried and cleared, never compared.
"""

from dataclasses import dataclass
from enum import StrEnum

from .const import DOWN_AFTER, GRACE_AFTER_GOODBYE, LINK_BROKEN_AFTER, STARTUP_GRACE


class Status(StrEnum):
    """What the standby believes about the primary."""

    UNKNOWN = "unknown"  # Never paired, so it never alerts.
    UP = "up"
    WAITING = "waiting"  # Heartbeats are overdue, but the primary still answers.
    DOWN = "down"
    LINK_BROKEN = "link_broken"  # The primary answers but has not sent heartbeats for a long time.


class Event(StrEnum):
    """A change worth telling the user about."""

    WENT_DOWN = "went_down"
    CAME_BACK = "came_back"
    LINK_BROKE = "link_broke"
    LINK_RESTORED = "link_restored"


@dataclass(frozen=True)
class Probe:
    """What the network looks like from the standby right now."""

    primary_port_open: bool
    router_ok: bool


class OutageDetector:
    """Track heartbeats and report outages, each one once."""

    def __init__(
        self,
        started: float,
        status: Status = Status.UNKNOWN,
        down_since: float | None = None,
    ) -> None:
        """Start fresh, or resume the status saved before a restart."""
        self.status = status
        self.down_since = down_since
        # Heartbeats sent while the standby was off were lost, so count from the start.
        self._last_heartbeat = started
        self._deadline = started + STARTUP_GRACE
        # While down: when the primary's port was first seen open, and since when the router has hidden it.
        self._open_since: float | None = None
        self._blind_since: float | None = None
        # Time without the router says nothing about the primary, so the link count restarts when it returns.
        self._router_lost = False
        self._router_back = started

    def heartbeat(self, now: float) -> Event | None:
        """Record a heartbeat from the primary."""
        previous = self.status
        self.status = Status.UP
        self.down_since = None
        self._last_heartbeat = now
        self._deadline = now + DOWN_AFTER
        self._open_since = self._blind_since = None
        self._router_lost = False
        if previous is Status.DOWN:
            return Event.CAME_BACK
        if previous is Status.LINK_BROKEN:
            return Event.LINK_RESTORED
        return None

    def goodbye(self, now: float) -> None:
        """Allow longer for a primary that announced it is shutting down."""
        self._deadline = now + GRACE_AFTER_GOODBYE

    def evaluate(self, now: float, probe: Probe) -> Event | None:
        """Update the status once heartbeats are overdue."""
        if not probe.router_ok:
            self._router_lost = True
        elif self._router_lost:
            self._router_lost = False
            self._router_back = now
        if self.status is Status.DOWN:
            return self._evaluate_down(now, probe)
        if self.status is Status.UNKNOWN or now < self._deadline:
            return None
        # Without the router the fault may be on the standby's side, so conclude nothing.
        if not probe.router_ok:
            return None
        if not probe.primary_port_open:
            self.status = Status.DOWN
            self.down_since = self._last_heartbeat
            return Event.WENT_DOWN
        if self.status is Status.LINK_BROKEN:
            return None
        if now - max(self._last_heartbeat, self._router_back) >= LINK_BROKEN_AFTER:
            self.status = Status.LINK_BROKEN
            return Event.LINK_BROKE
        self.status = Status.WAITING
        return None

    def _evaluate_down(self, now: float, probe: Probe) -> Event | None:
        """Notice a primary that is back but not sending heartbeats."""
        if not probe.router_ok:
            if self._blind_since is None:
                self._blind_since = now
            return None
        if self._open_since is not None and self._blind_since is not None:
            self._open_since += now - self._blind_since
        self._blind_since = None
        if not probe.primary_port_open:
            self._open_since = None
            return None
        if self._open_since is None:
            self._open_since = now
        if now - self._open_since < LINK_BROKEN_AFTER:
            return None
        self.status = Status.LINK_BROKEN
        self.down_since = None
        self._open_since = None
        return Event.LINK_BROKE
