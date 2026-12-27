"""Which of the labeled devices would really work from the standby in an outage, found out by having the standby test them."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from functools import partial
from time import time as wall_time
from typing import Any, Final

import probatio as vol
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, ERROR_NOT_STARTED, LOSS_REPORTED_AFTER, REASON_NO_TEST, REASON_UPDATE, RETRY_AFTER, RUN_INTERVAL, TEST_FAILED_RETRY, TEST_VALID_FOR, ZIGBEE_COPY_VALID_FOR
from .keeper import Keeper
from .link import StandbyError, StandbyLink, StandbyUnavailable, describe_error
from .naming import async_name, entity_key
from .plan import ENTRY_KINDS, Adopted, Kind, Target
from .primary import PrimaryConfigEntry
from .storage import async_save

_LOGGER = logging.getLogger(__name__)

COVERAGE_LOST_ISSUE: Final = "coverage_lost"

REASON_WAITING: Final = "Waiting to be paired"
REASON_WAITING_FOR_COPY: Final = "Waiting for the standby to get a copy of the Zigbee network"
REASON_OTHER_KIND: Final = "The standby has this device through another integration: take the label off, wait until it is released, and label it again"
REASON_UNTESTED: Final = "Not tested yet"
REASON_CHANGED: Final = "Changed since the last successful test"
REASON_OLD: Final = "The last successful test is more than 48 hours old"
REASON_OLD_COPY: Final = "The standby's copy of the Zigbee network is out of date"

# What a test can be based on: the device has answered it, the broker repeats what the device last said, or the standby is prepared to take over what the device is connected to, which has worked before.
_EVIDENCE: Final = ("live", "mirrored", "prepared")
# Errors that say something about the standby, but nothing about the device.
_NO_ANSWER: Final = frozenset({"protocol", "not_standby", "not_ready"})
# In seconds. Several results in a row are written once.
_SAVE_DELAY: Final = 10


def coverage_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Where the primary keeps what the tests found."""
    return Store(hass, 1, f"{DOMAIN}.coverage")


@dataclass(frozen=True)
class Subject:
    """What is tested: how the standby knows the device, and the keys of the entities it is to show, by entity ID."""

    standby_ref: list[str]
    entities: dict[str, str]


@dataclass(frozen=True)
class Result:
    """What the last test that the standby answered found."""

    # As in Subject. If the test succeeded, the standby has confirmed every one of these entities.
    standby_ref: list[str]
    entities: dict[str, str]
    # Wall-clock time, so that it means something after a restart.
    tested: float
    evidence: str | None
    # Why the device would not work. None if it would.
    reason: str | None
    # How many tests in a row have failed.
    failures: int

    @property
    def interval(self) -> float:
        """How long until the next test."""
        if self.failures == 0:
            return RUN_INTERVAL
        return RETRY_AFTER if self.failures == 1 else TEST_FAILED_RETRY

    def is_about(self, subject: Subject) -> bool:
        return (self.standby_ref, self.entities) == (subject.standby_ref, subject.entities)

    def confirms(self, subject: Subject) -> bool:
        """Whether the test succeeded with everything that would be tested now."""
        return self.reason is None and self.standby_ref == subject.standby_ref and subject.entities.items() <= self.entities.items()


_RESULT: Final = vol.Schema(
    {
        vol.Required("standby_ref"): [str],
        vol.Required("entities"): {str: str},
        vol.Required("tested"): vol.All(vol.Any(int, float), vol.Range(min=0)),
        vol.Required("evidence"): vol.Any(*_EVIDENCE, None),
        vol.Required("reason"): vol.Any(str, None),
        vol.Required("failures"): vol.All(int, vol.Range(min=0)),
    }
)
_DEVICE_IDS: Final = vol.Schema([str])
_NAMES: Final = vol.Schema({str: str})
_TIME: Final = vol.Schema(vol.All(vol.Any(int, float), vol.Range(min=0)))


def _valid(schema: vol.Schema, stored: Any) -> Any:
    """What was stored, or None if this version cannot use it. That costs a test, whereas an error would keep everything else from starting."""
    try:
        return schema(stored)
    except vol.Invalid:
        return None


@dataclass(eq=False)
class Plan:
    """The next test of a device. Another plan in its place means that this one's answer no longer matters."""

    subject: Subject
    # How long the test was put off, and what cancels that. It is due without the latter.
    delay: float
    cancel: CALLBACK_TYPE | None = None
    # Whether the standby has yet to be told about the device or to create its entities, so that a test sooner than planned can be worth it.
    waits: bool = False


def _absent(entity_ids: list[str]) -> str:
    return f"The standby does not have {', '.join(entity_ids)}"


class Coverage:
    """Have the standby test the labeled devices one by one, and tell which of them it covers."""

    def __init__(self, hass: HomeAssistant, entry: PrimaryConfigEntry, link: StandbyLink, keeper: Keeper) -> None:
        self.hass = hass
        self.entry = entry
        self.link = link
        self.keeper = keeper
        # What the sensor shows of each labeled device. None until the labels have been looked at.
        self.devices: list[dict[str, Any]] | None = None
        # By device ID, as everything here.
        self._results: dict[str, Result] = {}
        # Those covered at some time since they were labeled. For them, not being covered is a loss.
        self._covered_before: set[str] = set()
        # Those of them that have not been covered for so long that the user is told, and what cancels the wait for that.
        self._lost: set[str] = set()
        self._losses: dict[str, CALLBACK_TYPE] = {}
        # What the user called the devices. One that is gone with its integration would otherwise be listed by its ID.
        self._names: dict[str, str] = {}
        # When the standby's copy of the Zigbee network was made, on the wall clock. The keeper does not know that after a restart, until the standby has the next one.
        self._copied: float = 0
        self._plans: dict[str, Plan] = {}
        # How many takeover tests there had been when the tests were last planned.
        self._takeover_tests = 0
        self._store = coverage_store(hass)
        self._saved = self._data()
        self._cancel_expiry: CALLBACK_TYPE | None = None
        self._task: asyncio.Task[None] | None = None
        self._issues: set[str] = set()
        self._listeners: list[Callable[[], None]] = []
        self._stopped = False

    async def async_start(self) -> None:
        """Load the results, and follow what the keeper does."""
        if isinstance(data := await self._store.async_load(), dict):
            self._saved = data
            results = found if isinstance(found := data.get("results"), dict) else {}
            self._results = {device_id: Result(**result) for device_id, stored in results.items() if (result := _valid(_RESULT, stored))}
            self._covered_before = set(_valid(_DEVICE_IDS, data.get("covered_before")) or ())
            self._lost = set(_valid(_DEVICE_IDS, data.get("lost")) or ())
            self._names = _valid(_NAMES, data.get("names")) or {}
            self._copied = _valid(_TIME, data.get("zigbee_copied")) or 0
        self.entry.async_on_unload(self.keeper.async_listen(self._async_keeper_changed))

    @callback
    def halt(self) -> None:
        """Start nothing any more, and cancel a running test."""
        self._stopped = True
        for cancel in (self._cancel_expiry, *self._losses.values(), *(plan.cancel for plan in self._plans.values())):
            if cancel is not None:
                cancel()
        if self._task is not None:
            self._task.cancel()

    async def stop(self) -> None:
        """Wait until everything has ended, and save. The results stay valid for as long as they are."""
        self.halt()
        if self._task is not None:
            await asyncio.wait([self._task])
        for issue_id in self._issues:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        # This also cancels a delayed one.
        await async_save(self._store, self._data())

    @callback
    def async_listen(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call the listener whenever the devices have changed."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def _async_keeper_changed(self, done: bool) -> None:
        """Follow the keeper. What is new is only tested once the standby has been told everything about it."""
        if self._stopped:
            return
        self._update()
        if done:
            self._plan_tests()

    # What is covered.

    @callback
    def _update(self) -> None:
        """Judge every labeled device anew."""
        if (targets := self.keeper.targets) is None:
            return
        now = wall_time()
        # A result from the future, after the clock was set back, would count for longer than it may.
        self._results = {device_id: replace(result, tested=min(result.tested, now)) for device_id, result in self._results.items()}
        self._copied = min(self.keeper.zigbee_copied or self._copied, now)
        self._forget_others(targets)
        devices, expiries, names = [], [], {}
        for target in targets:
            device_id = target.device_id
            if (name := async_name(self.hass, device_id)) == device_id:
                name = self._names.get(device_id, device_id)
            names[device_id] = name
            result = self._results.get(device_id)
            if result is not None and result.reason is None and (missing := self._missing(target)):
                # The standby said so after the test. Unlike what the keeper knows, that has to outlast a restart.
                result = self._results[device_id] = replace(result, reason=_absent(missing), failures=1)
            reason = self._why_not(target, result, now)
            if reason is None:
                self._covered_before.add(device_id)
                expiries.append(result.tested + TEST_VALID_FOR - now)
                if target.kind is Kind.ZHA:
                    expiries.append(self._copied + ZIGBEE_COPY_VALID_FOR - now)
            self._show_loss(device_id, name, reason)
            tested = dt_util.utc_from_timestamp(result.tested).isoformat() if result else None
            devices.append({"name": name, "covered": reason is None, "evidence": result.evidence if result else None, "reason": reason, "tested": tested})
        self._names = names
        if self._cancel_expiry is not None:
            self._cancel_expiry()
        # The two clocks run apart a little, hence at least a second.
        self._cancel_expiry = async_call_later(self.hass, max(1, min(expiries)), self._async_expired) if expiries else None
        if (data := self._data()) != self._saved:
            self._saved = data
            self._store.async_delay_save(self._data, _SAVE_DELAY)
        devices.sort(key=lambda device: device["name"].casefold())
        if devices != self.devices:
            self.devices = devices
            for listener in self._listeners:
                listener()

    @callback
    def _async_expired(self, _now: Any) -> None:
        self._cancel_expiry = None
        self._update()

    @callback
    def _forget_others(self, targets: list[Target]) -> None:
        """Drop what is about devices that no longer have the label, or that this standby does not have. A replaced one can be offline the next time, and then looks like the old one."""
        labeled = {target.device_id for target in targets}
        testable = {target.device_id for target in targets if self._is_testable(target)}
        for device_id in self._covered_before - labeled:
            self._show_loss(device_id, "", None)
        self._covered_before &= labeled
        self._results = {device_id: result for device_id, result in self._results.items() if device_id in testable}
        for device_id in self._plans.keys() - testable:
            if (plan := self._plans.pop(device_id)).cancel is not None:
                plan.cancel()

    def _held(self, target: Target) -> Adopted | None:
        """The standby's side of a device, if it is there to stay."""
        held = self.keeper.adopted.get(target.device_id)
        return held if held is not None and held.kind is target.kind and not held.releasing and not held.is_unfinished else None

    def _mismatch(self, target: Target) -> str | None:
        """Why the record is not about this standby, if so."""
        return self.keeper.matter_mismatch if target.kind is Kind.MATTER else self.keeper.homekit_mismatch(target.device_id)

    def _is_testable(self, target: Target) -> bool:
        """Whether the standby can be asked about a device. On a new one, the node ID can be another device's, and accessories do not know it."""
        return self._held(target) is not None and self._mismatch(target) is None

    def _missing(self, target: Target) -> list[str]:
        """The entities that the standby is to show and has not created."""
        missing = self.keeper.missing.get(target.device_id, ())
        return [entity_id for entity_id in target.entity_ids if entity_id in missing]

    def _subject(self, target: Target) -> Subject:
        """What there is to test about a device the standby holds."""
        registry = er.async_get(self.hass)
        # An entity that is gone since the keeper looked gets no key, so that nothing the standby has said counts for it.
        entities = {entity_id: entity_key(entry.platform, entry.unique_id) if (entry := registry.async_get(entity_id)) else "" for entity_id in target.entity_ids}
        return Subject(self.keeper.adopted[target.device_id].standby_ref, entities)

    def _why_not(self, target: Target, result: Result | None, now: float) -> str | None:
        """Why the standby does not cover a device, or None if it does."""
        if target.kind is Kind.UNSUPPORTED:
            return target.reason
        if self._held(target) is None:
            held = self.keeper.adopted.get(target.device_id)
            if held is not None and held.kind is not target.kind:
                return REASON_OTHER_KIND
            return self.keeper.problems.get(target.device_id, REASON_WAITING_FOR_COPY if target.kind is Kind.ZHA else REASON_WAITING)
        if (mismatch := self._mismatch(target)) is not None:
            return mismatch
        if result is None:
            return _absent(missing) if (missing := self._missing(target)) else REASON_UNTESTED
        if result.reason is not None:
            return result.reason
        if not result.confirms(self._subject(target)):
            return REASON_CHANGED
        if target.kind is Kind.ZHA and now - self._copied >= ZIGBEE_COPY_VALID_FOR:
            # The states of the sensors come from there, and the network may have changed since.
            return REASON_OLD_COPY
        return REASON_OLD if now - result.tested >= TEST_VALID_FOR else None

    @callback
    def _show_loss(self, device_id: str, name: str, reason: str | None) -> None:
        """Raise the issue about a device that was covered and has not been for a while, or clear it."""
        issue_id = f"{COVERAGE_LOST_ISSUE}_{device_id}"
        if reason is None or device_id not in self._covered_before:
            if (cancel := self._losses.pop(device_id, None)) is not None:
                cancel()
            self._lost.discard(device_id)
            self._issues.discard(issue_id)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        if device_id not in self._lost:
            if device_id not in self._losses:
                self._losses[device_id] = async_call_later(self.hass, LOSS_REPORTED_AFTER, partial(self._async_lost, device_id))
            return
        self._issues.add(issue_id)
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=COVERAGE_LOST_ISSUE, translation_placeholders={"device": name, "reason": reason}
        )

    @callback
    def _async_lost(self, device_id: str, _now: Any) -> None:
        del self._losses[device_id]
        self._lost.add(device_id)
        self._update()

    def _data(self) -> dict[str, Any]:
        return {
            "results": {device_id: asdict(result) for device_id, result in self._results.items()},
            "covered_before": sorted(self._covered_before),
            "lost": sorted(self._lost),
            "names": self._names,
            "zigbee_copied": self._copied,
        }

    # When to test.

    @callback
    def _plan_tests(self) -> None:
        """Plan a test of whatever is new, has changed or was planned before a restart."""
        now = wall_time()
        # The takeover test has just shown whether a takeover works, so nobody has to wait for the next day to see it.
        takeover_tested, self._takeover_tests = self._takeover_tests != self.keeper.takeover_tests, self.keeper.takeover_tests
        for target in self.keeper.targets or ():
            if not self._is_testable(target):
                continue
            device_id, subject = target.device_id, self._subject(target)
            plan, result = self._plans.get(device_id), self._results.get(device_id)
            waits = bool(self._missing(target)) or self.keeper.is_refused
            if plan is None and result is not None and result.is_about(subject):
                self._plan(device_id, subject, max(0, result.tested + result.interval - now))
            elif plan is None or plan.subject != subject:
                self._plan(device_id, subject, RETRY_AFTER if waits else 0)
            elif plan.waits and not waits and not (result and result.confirms(subject)):
                self._plan(device_id, subject, 0)
            plan = self._plans[device_id]
            # A success that is out of date, or that the standby cannot vouch for right now, is not left alone until the next day.
            is_doubtful = device_id in self.keeper.unchecked or (result is not None and now - result.tested >= TEST_VALID_FOR)
            if takeover_tested and target.kind is Kind.ZHA:
                self._plan(device_id, subject, 0)
            elif is_doubtful and plan.cancel is not None and plan.delay > RETRY_AFTER:
                self._plan(device_id, subject, RETRY_AFTER)
            self._plans[device_id].waits = waits
        self._test_due()

    @callback
    def _plan(self, device_id: str, subject: Subject, delay: float, *, waits: bool = False) -> None:
        """Test a device after a while, instead of when it was planned."""
        if (before := self._plans.get(device_id)) is not None and before.cancel is not None:
            before.cancel()
        plan = self._plans[device_id] = Plan(subject, delay, waits=waits)

        @callback
        def due(_now: Any) -> None:
            plan.cancel = None
            self._test_due()

        if delay > 0:
            plan.cancel = async_call_later(self.hass, delay, due)

    @callback
    def _test_due(self) -> None:
        """Test in the background what is due. Without the standby that stays due, and the keeper's run after connecting leads here again."""
        if (self._task is None or self._task.done()) and self._next() is not None:
            self._task = self.entry.async_create_background_task(self.hass, self._test_all(), f"{DOMAIN} coverage")

    def _next(self) -> tuple[str, Plan] | None:
        # During the takeover test, the standby has other things to do. A hello, which some tests need first, would even end it.
        if not self.link.connected or self.keeper.is_testing:
            return None
        return next(((device_id, plan) for device_id, plan in self._plans.items() if plan.cancel is None), None)

    async def _test_all(self) -> None:
        """One device after the other: they can share a slow radio network, which is not to be flooded."""
        while (found := self._next()) is not None:
            device_id, plan = found
            try:
                await self._test(device_id, plan)
            except Exception:
                _LOGGER.exception("Could not test %s", async_name(self.hass, device_id))
                self._put_off(device_id, plan)

    @callback
    def _put_off(self, device_id: str, plan: Plan) -> None:
        """Try again later, unless something else has been planned."""
        if self._plans.get(device_id) is plan:
            self._plan(device_id, plan.subject, RETRY_AFTER, waits=plan.waits)

    async def _test(self, device_id: str, plan: Plan) -> None:
        """Have the standby test one device. Without an answer there is no result."""
        try:
            reply = await self._ask(device_id, plan)
        except StandbyUnavailable as err:
            _LOGGER.debug("%s was not tested: %s", async_name(self.hass, device_id), err)
            # Otherwise it stays due until the standby is back.
            if self.link.connected:
                self._put_off(device_id, plan)
            return
        except StandbyError as err:
            _LOGGER.debug("%s was not tested: %s", async_name(self.hass, device_id), err)
            if err.code in _NO_ANSWER:
                self._put_off(device_id, plan)
                return
            reply = {"reason": describe_error(err)} if err.code in ("unknown_command", ERROR_NOT_STARTED) else {}
        # The device may have been released meanwhile, or paired anew.
        if reply is not None and self._is_current(device_id, plan):
            self._record(device_id, plan, reply)

    @callback
    def _is_current(self, device_id: str, plan: Plan) -> bool:
        """Whether the test is still wanted, as things are now."""
        self._update()
        return self._plans.get(device_id) is plan

    async def _ask(self, device_id: str, plan: Plan) -> dict[str, Any] | None:
        """The standby's answer, or None if there is nothing to ask any more."""
        if self._is_current(device_id, plan) and self.keeper.adopted[device_id].kind is Kind.MATTER and self.link.info.matter_fabric is None:
            # Matter may be running by now, and as another controller, for which the node ID means nothing.
            await self.link.refresh()
        if not self._is_current(device_id, plan):
            return None
        held = self.keeper.adopted[device_id]
        entities = [{"key": key, "entity_id": entity_id} for entity_id, key in plan.subject.entities.items()]
        return await self.link.call("lifeboat/test", kind=held.kind.value, standby_ref=held.standby_ref, entities=entities, **(held.identity or {}))

    @callback
    def _record(self, device_id: str, plan: Plan, reply: dict[str, Any]) -> None:
        before, subject = self._results.get(device_id), plan.subject
        evidence, confirmed = reply.get("evidence"), reply.get("confirmed")
        reason, failures = None, 0
        if reply.get("ok") is not True:
            reason = found if isinstance(found := reply.get("reason"), str) and found else REASON_NO_TEST
        elif not isinstance(confirmed, list) or not all(entity_id in confirmed for entity_id in subject.entities):
            # An older version answers for the device, and knows nothing of the entities.
            reason = REASON_UPDATE
        if reason is not None:
            failures = (before.failures if before else 0) + 1
        result = self._results[device_id] = Result(subject.standby_ref, subject.entities, wall_time(), evidence if evidence in _EVIDENCE else None, reason, failures)
        self._plan(device_id, subject, result.interval, waits=plan.waits)
        self._update()
        if reason is not None and self.keeper.adopted[device_id].kind in ENTRY_KINDS:
            # The standby may have lost the device or have an old address of it. A run puts both right.
            self.keeper.async_request()
