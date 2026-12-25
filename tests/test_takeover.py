"""Tests for the state machine that decides about the Zigbee radio."""

from itertools import product

from custom_components.lifeboat.takeover import Takeover

FREE = {"down": True, "port_open": False, "router_ok": True}
OPEN = {"down": True, "port_open": True, "router_ok": True}
BLIND = {"down": True, "port_open": False, "router_ok": False}
REASON = "ZHA did not start"


def attempts(minutes: int) -> list[int]:
    """The minutes at which an outage with a radio that never admits the standby gets a try."""
    takeover = Takeover(0)
    tried = []
    for now in range(0, minutes * 60, 5):
        if takeover.may_take(now, **FREE):
            tried.append(now // 60)
            takeover.not_admitted(now, REASON)
    return tried


def lose(takeover: Takeover, now: float, held: float = 10) -> None:
    """Get the radio at a time and lose it some seconds later."""
    takeover.taken(now)
    takeover.lost(now + held, REASON)


def test_it_takes_only_when_down_with_the_port_closed_and_the_router_there() -> None:
    for down, port_open, router_ok in product((True, False), repeat=3):
        may = Takeover(0).may_take(0, down=down, port_open=port_open, router_ok=router_ok)
        assert may is (down and not port_open and router_ok)


def test_it_does_not_take_what_it_holds() -> None:
    takeover = Takeover(0)
    takeover.taken(0)
    assert takeover.holding
    assert not takeover.may_take(5, **FREE)
    takeover.lost(10, REASON)
    assert not takeover.holding


def test_it_retries_after_1_5_and_then_every_15_minutes() -> None:
    assert attempts(minutes=60) == [0, 1, 6, 21, 36, 51]


def test_the_third_failure_in_a_row_warns() -> None:
    takeover = Takeover(0)
    takeover.not_admitted(0, "first")
    lose(takeover, 100)
    # The success in between ended the row.
    takeover.not_admitted(200, "second")
    assert takeover.warning is None
    takeover.not_admitted(300, "third")
    assert takeover.warning == "third"
    takeover.taken(2000)
    assert takeover.warning is None


def test_a_reason_that_lasts_warns_at_once() -> None:
    takeover = Takeover(0)
    takeover.not_admitted(0, "own ZHA", lasting=True)
    assert takeover.warning == "own ZHA"
    # It is tried again as after any other failure.
    assert not takeover.may_take(59, **FREE) and takeover.may_take(60, **FREE)
    # What is said stays true.
    takeover.not_admitted(60, "closed")
    assert takeover.warning == "closed"
    takeover.taken(400)
    takeover.not_admitted(500, "closed")
    assert takeover.warning is None


def test_it_gives_up_after_three_losses() -> None:
    def given_up() -> Takeover:
        takeover = Takeover(0)
        for now in (0, 100, 500):
            lose(takeover, now)
        assert takeover.given_up
        assert takeover.losses == 3
        # The losses were not in a row, but the user has to learn why the standby stopped.
        assert takeover.warning == REASON
        assert not any(takeover.may_take(now, **FREE) for now in range(600, 87000, 60))
        return takeover

    for end in (Takeover.heard, Takeover.try_again):
        takeover = given_up()
        end(takeover, 90000)
        assert (takeover.given_up, takeover.losses, takeover.warning) == (False, 0, None)
        assert takeover.may_take(90000, **FREE)


def test_a_restart_remembers_the_losses() -> None:
    takeover = Takeover(0, losses=2)
    lose(takeover, 0)
    assert takeover.given_up
    assert not Takeover(0, losses=3, given_up=True).may_take(0, **FREE)


def test_30_minutes_with_the_radio_reset_the_count() -> None:
    for held, losses in ((1799, 3), (1800, 1)):
        takeover = Takeover(0, losses=2)
        lose(takeover, 0, held)
        assert takeover.losses == losses
        assert takeover.given_up is (losses == 3)


def test_a_failure_long_after_a_short_hold_resets_nothing() -> None:
    takeover = Takeover(0, losses=2)
    takeover.taken(0)
    takeover.let_go(10)
    takeover.lost(5000, REASON)
    assert takeover.losses == 3


def test_30_minutes_with_the_radio_count_however_the_hold_ends() -> None:
    for held, losses in ((1799, 2), (1800, 0)):
        takeover = Takeover(0, losses=2)
        takeover.taken(0)
        takeover.let_go(held)
        assert takeover.losses == losses


def test_the_count_is_reset_during_the_hold() -> None:
    takeover = Takeover(0, losses=2)
    takeover.taken(0)
    takeover.may_take(1795, **FREE)
    assert takeover.losses == 2
    takeover.may_take(1800, **FREE)
    assert takeover.losses == 0


def test_a_long_hold_forgets_the_losses_before_it() -> None:
    takeover = Takeover(0)
    lose(takeover, 0)
    lose(takeover, 100)
    takeover.taken(500)
    takeover.let_go(5000)
    lose(takeover, 6000)
    assert (takeover.given_up, takeover.losses) == (False, 1)


def test_not_being_admitted_never_makes_it_give_up() -> None:
    takeover = Takeover(0)
    for n in range(100):
        takeover.not_admitted(n * 900, REASON)
    assert (takeover.given_up, takeover.losses) == (False, 0)
    assert takeover.may_take(100 * 900, **FREE)


def first_take(takeover: Takeover, checks: dict[int, dict[str, bool]], until: int = 2000) -> int | None:
    """When a check every 5 s first allows a take, the port being closed unless listed otherwise."""
    return next((now for now in range(0, until, 5) if takeover.may_take(now, **checks.get(now, FREE))), None)


def test_after_letting_go_the_port_has_to_stay_closed_for_3_minutes() -> None:
    takeover = Takeover(0)
    takeover.taken(0)
    takeover.let_go(0)
    assert not takeover.holding
    assert first_take(takeover, {}) == 180
    takeover.taken(180)
    takeover.let_go(180)
    # Open once at 2:50: counts from the next closed check.
    assert first_take(takeover, {170: OPEN}) == 355


def test_after_a_restart_it_waits_like_after_letting_go() -> None:
    assert first_take(Takeover(0, must_wait=True), {0: OPEN, 170: OPEN}) == 355


def test_time_without_the_router_does_not_count_and_does_not_break_the_3_minutes() -> None:
    takeover = Takeover(0, must_wait=True)
    assert first_take(takeover, {now: BLIND for now in range(100, 400, 5)}) == 480
    # A port seen open while the router is away still breaks them.
    seen = {now: BLIND for now in range(100, 400, 5)} | {200: OPEN | {"router_ok": False}}
    assert first_take(Takeover(0, must_wait=True), seen) == 580


def test_try_again_allows_a_take_at_once_but_only_of_a_free_radio() -> None:
    takeover = Takeover(0, must_wait=True)
    takeover.not_admitted(0, REASON)
    takeover.try_again(5)
    for condition in (OPEN, BLIND, FREE | {"down": False}):
        assert not takeover.may_take(5, **condition)
    assert takeover.may_take(5, **FREE)


def test_a_sign_of_life_ends_the_retry_delay_but_not_the_quiet_time() -> None:
    takeover = Takeover(0)
    for now in (0, 100, 500):
        takeover.not_admitted(now, REASON)
    takeover.heard(600)
    assert takeover.warning is None
    assert takeover.may_take(600, **FREE)
    takeover.let_go(600)
    takeover.heard(600)
    assert not takeover.may_take(600, **FREE)
