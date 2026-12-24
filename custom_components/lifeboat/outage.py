"""Decide from missed heartbeats whether the primary is down.

This is a pure state machine: the caller supplies the time and the network probe results. Times are seconds on a clock that survives restarts, because down_since is restored after one.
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
        self._last_heartbeat = started if down_since is None else down_since
        self._deadline = started + STARTUP_GRACE

    def heartbeat(self, now: float) -> Event | None:
        """Record a heartbeat from the primary."""
        previous = self.status
        self.status = Status.UP
        self.down_since = None
        self._last_heartbeat = now
        self._deadline = now + DOWN_AFTER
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
        if self.status in (Status.UNKNOWN, Status.DOWN) or now < self._deadline:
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
        if now - self._last_heartbeat >= LINK_BROKEN_AFTER:
            self.status = Status.LINK_BROKEN
            return Event.LINK_BROKE
        self.status = Status.WAITING
        return None
