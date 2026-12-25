"""Decide whether the standby may have the Zigbee radio.

This is a pure state machine: the caller supplies the time and what it sees of the primary and the router, and does everything that touches the radio. Times are seconds on a monotonic clock.
"""

from .const import QUIET_BEFORE_RETAKE, RADIO_LOSSES, RADIO_RETRIES, RADIO_SETTLED_AFTER


class Takeover:
    """Allow a take only when it is safe, and less and less often when it fails.

    Call may_take on every check, also while the port is open, because that is the only way it sees the primary's port open and close. down is whether the detector says the primary is down.

    When it returns True, try to take the radio and report the result: taken once ZHA runs with it, not_admitted if there never was a connection, or lost if there was one or the attempt got far enough to disturb somebody. Call lost as well when the radio is lost later, and let_go when the standby gives it up on purpose. holding is True from taken until lost or let_go. It only becomes True with taken, so after a True from may_take do not start a second take before the first one is reported.

    After let_go, and from the start with must_wait (for a standby that restarted), the port has to stay closed for a while before the next take. After a failure there is a delay that grows, and warning is the reason from the third failure in a row on, or from the first one that lasts until somebody does something about it. losses counts how often the radio was lost, starting again once it has been held for long enough, and after too many given_up stays True, with warning set, until heard or try_again. Store losses and given_up and pass them back after a restart; the reason is not restored.
    """

    def __init__(self, now: float, *, losses: int = 0, given_up: bool = False, must_wait: bool = False) -> None:
        """Start without the radio, resuming the counts saved before a restart."""
        self.holding = False
        self.losses = losses
        self.given_up = given_up
        self.warning: str | None = None
        self._failures = 0
        self._retry_at = now
        self._held_since = now
        self._must_wait = must_wait
        # Since when the port has been closed, and since when the router has been away.
        self._quiet_since: float | None = None
        self._blind_since: float | None = None

    def may_take(self, now: float, *, down: bool, port_open: bool, router_ok: bool) -> bool:
        """Note what the primary looks like, and return whether to take the radio now."""
        self._watch(now, port_open, router_ok)
        self._settle(now)
        if self.holding or self.given_up or not down or port_open or not router_ok or now < self._retry_at:
            return False
        return not self._must_wait or (self._quiet_since is not None and now - self._quiet_since >= QUIET_BEFORE_RETAKE)

    def taken(self, now: float) -> None:
        """Record that ZHA runs with the radio."""
        self.holding = True
        self._held_since = now
        self._must_wait = False
        self._failures = 0
        self.warning = None

    def lost(self, now: float, reason: str) -> None:
        """Count a loss, which may mean somebody else is using the radio."""
        self._settle(now)
        self.losses += 1
        self.given_up = self.losses >= RADIO_LOSSES
        self._failed(now, reason)

    def not_admitted(self, now: float, reason: str, *, lasting: bool = False) -> None:
        """Record an attempt that disturbed nobody, so it never leads to giving up. A lasting reason will not go away by itself."""
        self._failed(now, reason, lasting=lasting)

    def let_go(self, now: float) -> None:
        """Require a new stretch of silence, because the primary may be coming back."""
        self._settle(now)
        self.holding = False
        self._must_wait = True
        self._quiet_since = self._blind_since = None

    def heard(self, now: float) -> None:
        """Start over after a sign of life by the primary: the next outage is a new one."""
        self.losses = 0
        self.given_up = False
        self.warning = None
        self._failures = 0
        self._retry_at = now

    def try_again(self, now: float) -> None:
        """Start over because the user asked, without waiting."""
        self.heard(now)
        self._must_wait = False

    def _settle(self, now: float) -> None:
        """Forget the losses once the radio has stayed long enough to show that nobody else is using it."""
        if self.holding and now - self._held_since >= RADIO_SETTLED_AFTER:
            self.losses = 0

    def _failed(self, now: float, reason: str, *, lasting: bool = False) -> None:
        self.holding = False
        self._failures += 1
        self._retry_at = now + RADIO_RETRIES[min(self._failures, len(RADIO_RETRIES)) - 1]
        # Once it has given up, the user needs the reason however the losses were spread. And one that is shown already must not outlive its cause.
        if self._failures >= 3 or self.given_up or lasting or self.warning:
            self.warning = reason

    def _watch(self, now: float, port_open: bool, router_ok: bool) -> None:
        """Track how long the port has been closed, not counting time without the router, which hides the primary."""
        if port_open:
            self._quiet_since = None
        if not router_ok:
            if self._blind_since is None:
                self._blind_since = now
            return
        if self._quiet_since is not None and self._blind_since is not None:
            self._quiet_since += now - self._blind_since
        self._blind_since = None
        if not port_open and self._quiet_since is None:
            self._quiet_since = now
