"""Tests for the outage state machine."""

from custom_components.lifeboat.outage import Event, OutageDetector, Probe, Status

OPEN = Probe(primary_port_open=True, router_ok=True)
CLOSED = Probe(primary_port_open=False, router_ok=True)
NO_ROUTER = Probe(primary_port_open=False, router_ok=False)


def paired() -> OutageDetector:
    """A detector that heard one heartbeat at time 0."""
    detector = OutageDetector(0)
    detector.heartbeat(0)
    return detector


def test_never_paired_never_alerts() -> None:
    detector = OutageDetector(0)
    assert detector.evaluate(99999, CLOSED) is None
    assert detector.status is Status.UNKNOWN


def test_down_at_180s_not_before() -> None:
    detector = paired()
    assert detector.evaluate(179, CLOSED) is None
    assert detector.status is Status.UP
    assert detector.evaluate(180, CLOSED) is Event.WENT_DOWN
    assert detector.status is Status.DOWN
    assert detector.down_since == 0


def test_alerts_once() -> None:
    detector = paired()
    assert detector.evaluate(180, CLOSED) is Event.WENT_DOWN
    assert detector.evaluate(400, CLOSED) is None


def test_open_port_is_not_an_outage() -> None:
    detector = paired()
    assert detector.evaluate(180, OPEN) is None
    assert detector.status is Status.WAITING


def test_link_broken_at_900s_with_open_port() -> None:
    detector = paired()
    assert detector.evaluate(899, OPEN) is None
    assert detector.evaluate(900, OPEN) is Event.LINK_BROKE
    assert detector.status is Status.LINK_BROKEN
    assert detector.evaluate(930, OPEN) is None
    assert detector.heartbeat(960) is Event.LINK_RESTORED
    assert detector.status is Status.UP


def test_no_router_means_no_alert() -> None:
    detector = paired()
    assert detector.evaluate(5000, NO_ROUTER) is None
    assert detector.status is Status.UP
    assert detector.evaluate(5001, CLOSED) is Event.WENT_DOWN


def test_goodbye_extends_to_600s() -> None:
    detector = paired()
    detector.goodbye(0)
    assert detector.evaluate(599, CLOSED) is None
    assert detector.evaluate(600, CLOSED) is Event.WENT_DOWN


def test_heartbeat_cancels_goodbye() -> None:
    detector = paired()
    detector.goodbye(0)
    detector.heartbeat(10)
    assert detector.evaluate(190, CLOSED) is Event.WENT_DOWN


def test_back_after_down() -> None:
    detector = paired()
    detector.evaluate(180, CLOSED)
    assert detector.heartbeat(500) is Event.CAME_BACK
    assert detector.status is Status.UP
    assert detector.down_since is None


def test_outage_after_link_broken() -> None:
    detector = paired()
    assert detector.evaluate(900, OPEN) is Event.LINK_BROKE
    assert detector.evaluate(1000, CLOSED) is Event.WENT_DOWN
    assert detector.down_since == 0
    assert detector.heartbeat(1100) is Event.CAME_BACK
    assert detector.status is Status.UP


def test_restart_while_up_waits_600s() -> None:
    detector = OutageDetector(1000, Status.UP)
    assert detector.evaluate(1599, CLOSED) is None
    assert detector.evaluate(1600, CLOSED) is Event.WENT_DOWN
    # No heartbeat since the restart, so the start is the best known time.
    assert detector.down_since == 1000


def test_restart_while_down_stays_quiet() -> None:
    detector = OutageDetector(1000, Status.DOWN, 50)
    assert detector.evaluate(9999, CLOSED) is None
    assert detector.down_since == 50
    assert detector.heartbeat(10000) is Event.CAME_BACK


def test_restored_down_since_never_affects_timing() -> None:
    # down_since comes from the wall clock, not the detector's monotonic one.
    stale = OutageDetector(1000, Status.UP, down_since=9_999_999)
    assert stale.evaluate(1600, OPEN) is None
    assert stale.evaluate(1899, OPEN) is None
    assert stale.evaluate(1900, OPEN) is Event.LINK_BROKE

    down = OutageDetector(1000, Status.DOWN, down_since=9_999_999)
    assert down.down_since == 9_999_999
    assert down.evaluate(1000, OPEN) is None
    assert down.evaluate(1899, OPEN) is None
    assert down.evaluate(1900, OPEN) is Event.LINK_BROKE
    assert down.down_since is None


def test_restored_waiting_starts_over() -> None:
    detector = OutageDetector(1000, Status.WAITING)
    assert detector.evaluate(1599, CLOSED) is None
    assert detector.status is Status.WAITING
    assert detector.evaluate(1600, CLOSED) is Event.WENT_DOWN
    assert detector.down_since == 1000


def test_restored_link_broken_does_not_alert_again() -> None:
    detector = OutageDetector(1000, Status.LINK_BROKEN)
    assert detector.evaluate(9999, OPEN) is None
    assert detector.status is Status.LINK_BROKEN
    assert detector.heartbeat(10000) is Event.LINK_RESTORED


def test_router_returning_restarts_the_link_count() -> None:
    detector = paired()
    # The standby's own network was gone for longer than the link limit.
    for now in (30, 500, 1000):
        assert detector.evaluate(now, NO_ROUTER) is None
    assert detector.evaluate(1015, OPEN) is None
    assert detector.status is Status.WAITING
    assert detector.evaluate(1914, OPEN) is None
    assert detector.evaluate(1915, OPEN) is Event.LINK_BROKE


def test_heartbeat_after_router_return_sets_the_link_count() -> None:
    detector = paired()
    detector.evaluate(30, NO_ROUTER)
    detector.evaluate(45, OPEN)
    detector.heartbeat(100)
    assert detector.evaluate(999, OPEN) is None
    assert detector.evaluate(1000, OPEN) is Event.LINK_BROKE


def went_down() -> OutageDetector:
    """A paired detector that declared the primary down at time 180."""
    detector = paired()
    detector.evaluate(180, CLOSED)
    return detector


def test_down_with_open_port_breaks_link_after_900s() -> None:
    detector = went_down()
    assert detector.evaluate(1000, OPEN) is None
    assert detector.evaluate(1899, OPEN) is None
    assert detector.status is Status.DOWN
    assert detector.evaluate(1900, OPEN) is Event.LINK_BROKE
    assert detector.status is Status.LINK_BROKEN
    assert detector.down_since is None
    assert detector.evaluate(1930, OPEN) is None
    assert detector.heartbeat(1960) is Event.LINK_RESTORED


def test_heartbeat_before_link_broke_is_came_back() -> None:
    detector = went_down()
    detector.evaluate(1000, OPEN)
    detector.evaluate(1899, OPEN)
    assert detector.heartbeat(1899) is Event.CAME_BACK


def test_closed_port_restarts_the_count() -> None:
    detector = went_down()
    detector.evaluate(1000, OPEN)
    detector.evaluate(1500, CLOSED)
    assert detector.evaluate(1600, OPEN) is None
    assert detector.evaluate(2499, OPEN) is None
    assert detector.evaluate(2500, OPEN) is Event.LINK_BROKE


def test_no_router_pauses_the_count() -> None:
    detector = went_down()
    # Without a router, a sighting cannot start the count.
    detector.evaluate(900, Probe(primary_port_open=True, router_ok=False))
    detector.evaluate(1000, OPEN)
    assert detector.evaluate(1300, NO_ROUTER) is None
    assert detector.evaluate(1400, NO_ROUTER) is None
    # The 200 s without a router do not count, so 900 s of open port is reached at 2100.
    assert detector.evaluate(1500, OPEN) is None
    assert detector.evaluate(2099, OPEN) is None
    assert detector.evaluate(2100, OPEN) is Event.LINK_BROKE


def test_count_does_not_carry_into_the_next_outage() -> None:
    detector = went_down()
    detector.evaluate(1000, OPEN)
    detector.heartbeat(1100)
    assert detector.evaluate(1280, CLOSED) is Event.WENT_DOWN
    assert detector.evaluate(2000, OPEN) is None
    assert detector.status is Status.DOWN
