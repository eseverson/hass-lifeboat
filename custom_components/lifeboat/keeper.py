"""Keep what the standby controls in step with the labeled devices on the primary."""

import asyncio
import logging
from collections import deque
from collections.abc import Callable, Collection, Coroutine
from dataclasses import asdict, fields, replace
from datetime import timedelta
from functools import partial
from time import monotonic
from typing import Any, Final

import probatio as vol
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .const import CHANGE_DELAY, CHANGE_LIMIT, CONF_LABEL, DOMAIN, MISSING_QUICK_RETRIES, MISSING_RETRY, RELEASE_REPORTED_AFTER, RETRY_AFTER, RUN_INTERVAL, ZIGBEE_CHANGE_COPIES
from .entries import async_does_harm
from .entry_sharing import EntrySharing
from .homekit import HomeKitFailed
from .homekit_sharing import HomeKitSharing
from .link import StandbyError, StandbyLink, StandbyUnavailable
from .matter import MatterFailed, async_fabric_id
from .matter_sharing import REASON_OWN_SERVER, REASON_REPLACED, REASON_UNEXPECTED, MatterSharing
from .naming import async_describe, async_name
from .plan import (
    FLOW_KINDS,
    KEPT_DISABLED,
    KEPT_LABEL_CHANGED,
    KEPT_NO_LABEL,
    KEPT_NOT_RUNNING,
    REASON_UNREADABLE,
    Adopted,
    Changes,
    Kind,
    Label,
    Target,
    choose_label,
    diff,
    find_carriers,
    find_counted,
    find_missing,
    find_targets,
    is_labeled,
    paired_entities,
    why_kept,
)
from .primary import PrimaryConfigEntry, async_get_primary
from .storage import async_save
from .zigbee import async_why_not_shared
from .zigbee_sharing import NetworkRecord, ZigbeeSharing, load_network

_LOGGER = logging.getLogger(__name__)

LABEL_ISSUE: Final = "label_missing"
LABEL_CHANGED_ISSUE: Final = "label_changed"
REPLACED_ISSUE: Final = "standby_replaced"
UNRELEASED_ISSUE: Final = "devices_not_released"
REMOVE_ORPHANED_PAIRING: Final = "remove_orphaned_pairing"
TEST_ZIGBEE_TAKEOVER: Final = "test_zigbee_takeover"


def keeper_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Where the primary keeps what the standby holds."""
    return Store(hass, 1, f"{DOMAIN}.primary")


_RECORD: Final = vol.Schema(
    {
        vol.Required("kind"): vol.Coerce(Kind),
        vol.Required("standby_ref"): [str],
        vol.Optional("fabric_index"): vol.Any(int, None),
        vol.Optional("fabric_label"): vol.Any(str, None),
        vol.Optional("identity"): vol.Any(dict, None),
        vol.Optional("releasing"): bool,
        vol.Optional("controller"): vol.Any(str, None),
    },
    extra=vol.ALLOW_EXTRA,
)
_LABEL: Final = vol.Schema({vol.Required("configured"): str, vol.Required("label_id"): str, vol.Required("created_at"): str}, extra=vol.REMOVE_EXTRA)


def _load(record: Any) -> Adopted:
    """A stored record. Raises vol.Invalid if this version cannot read it."""
    names = {field.name for field in fields(Adopted)} - {"unknown"}
    known, unknown = {}, {}
    for key, value in _RECORD(record).items():
        (known if key in names else unknown)[key] = value
    return Adopted(**known, unknown=unknown)


def _dump(held: Adopted) -> dict[str, Any]:
    known = asdict(held)
    return {**known.pop("unknown"), **known}


def _mention(record: Any) -> dict[str, Any]:
    """A record that cannot be read, as lifeboat/describe takes what is held. The standby lets go of nothing while it does not understand one."""
    return {key: record[key] for key in ("kind", "standby_ref") if key in record} if isinstance(record, dict) else {}


def _pick(described: dict[str, list[dict[str, Any]]], entity_ids: Collection[str]) -> dict[str, list[str]]:
    """Those of the entities, by the device they were described for."""
    return {device_id: found for device_id, group in described.items() if (found := [entity["entity_id"] for item in group for entity in item["entities"] if entity["entity_id"] in entity_ids])}


class Keeper(MatterSharing, EntrySharing, HomeKitSharing, ZigbeeSharing):
    """Share the labeled devices with the standby, take back the others, and remember what the standby holds."""

    def __init__(self, hass: HomeAssistant, entry: PrimaryConfigEntry, link: StandbyLink) -> None:
        self.hass = hass
        self.entry = entry
        self.link = link
        # What the user counts on, shared or not. None until that has been looked at.
        self.targets: list[Target] | None = None
        # What the standby holds, by device ID. Without a fabric index, it is paired but the pairing could not be told apart.
        self.adopted: dict[str, Adopted] = {}
        # Why a device could not be shared or released, by device ID.
        self.problems: dict[str, str] = {}
        # The entities the standby has not created yet, by device ID.
        self.missing: dict[str, list[str]] = {}
        # The devices the standby still shows without knowing whether it has them, because Matter is starting there.
        self.unchecked: set[str] = set()
        # What the standby last accepted, how often it has been asked again for what was missing, and what cancels the next time.
        self._described: dict[str, list[dict[str, Any]]] | None = None
        self._asked_again = 0
        self._cancel_describe: CALLBACK_TYPE | None = None
        # The standby's Matter controller, which the node IDs in the records belong to.
        self._fabric: str | None = None
        # The pairings of a replaced standby that are still on their devices, and its keys that are still on accessories.
        self._replaced: dict[str, Adopted] = {}
        # For the question whether the standby was replaced: what it says it is now, or None if that is no news, and the devices on record with another one.
        self._replacements: dict[Kind, tuple[str | None, list[str]]] = {Kind.MATTER: (None, []), Kind.HOMEKIT: (None, [])}
        # The records of both that this version cannot read, as they were stored. These devices are left alone.
        self._unreadable: dict[str, Any] = {}
        self._unreadable_replaced: dict[str, Any] = {}
        # When the last copy of the Zigbee network that the standby has accepted was made, on the wall clock. None if there is none since the start.
        self.zigbee_copied: float | None = None
        # That the standby has a copy, or may have one, which is stored.
        self._network: NetworkRecord | None = None
        # Whether a Zigbee device is shared or to be shared, as far as the last run knows, and why the standby has no copy for it or still has one.
        self._network_wanted = False
        self._network_problem: str | None = None
        # Whether the next run makes a copy, and whether that is because of a change.
        self._copy_due = True
        self._change_due = False
        # When the last copy was sent, whatever became of it, and the last ones that were sent because of a change. On the monotonic clock.
        self._copy_sent: float | None = None
        self._change_copies: deque[float] = deque(maxlen=ZIGBEE_CHANGE_COPIES)
        # What cancels the wait for a copy after a change, and after a failure.
        self._cancel_copy: CALLBACK_TYPE | None = None
        self._cancel_retry: CALLBACK_TYPE | None = None
        # What the settings of the network were like when that was last looked at. Empty if ZHA was not running, and None before a copy was made or ZHA was seen running.
        self._fingerprint: str | None = None
        # The unique IDs of the labeled Zigbee safety sensors by entity ID, and those that were on in the last copy.
        self._safety_sensors: dict[str, str] = {}
        self._alarms_sent: list[str] = []
        # Held during a command to the standby about the Zigbee network or its radio.
        self._zigbee_call = asyncio.Lock()
        # Why the standby may still be using the radio, and what cancels the next question about that, and the wait for this server's ZHA.
        self._radio_problem: str | None = None
        self._cancel_ask: CALLBACK_TYPE | None = None
        self._cancel_reload: CALLBACK_TYPE | None = None
        # Whether the takeover test is running or waiting for its turn, and how many there have been.
        self.is_testing = False
        self.takeover_tests = 0
        # The label whose absence releases a device.
        self._label: Label | None = None
        # What had that label, as registry IDs by device ID. It tells a part that is missing from one whose label was taken off.
        self._carriers: dict[str, list[str]] = {}
        # Those of the problems that say why a device is not released.
        self._kept: dict[str, str] = {}
        # The devices to be released, begun or not. The standby is to stop showing them.
        self._leaving: list[str] = []
        # The devices that could not be released yet, with what cancels the wait until the user is told, or None once that is over.
        self._unreleased: dict[str, CALLBACK_TYPE | None] = {}
        # The devices whose last free slot the user lets the standby take.
        self._last_slot: set[str] = set()
        self._store = keeper_store(hass)
        self._saved = self._records()
        # Held by whatever changes pairings or records.
        self._lock = asyncio.Lock()
        self._due = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._failures: dict[str, int] = {}
        # Devices waiting to be paired again after a failure, with what cancels the wait.
        self._waiting: dict[str, CALLBACK_TYPE] = {}
        # The issues shown, with the device each one is about.
        self._issues: dict[str, str | None] = {}
        self._cancel_change: CALLBACK_TYPE | None = None
        # When the first change came that no run has been requested for, on the monotonic clock.
        self._changed: float | None = None
        self._cancel_follow_up: CALLBACK_TYPE | None = None
        self._listeners: list[Callable[[bool], None]] = []
        self._stopped = False

    async def async_start(self) -> None:
        """Load the records and run whenever there can be something to do."""
        if data := await self._store.async_load():
            self._saved = data
            self._fabric = data["matter_fabric"]
            self.adopted, self._unreadable = self._read(data["adopted"])
            self._replaced, self._unreadable_replaced = self._read(data["replaced"])
            self._last_slot = set(data["last_slot"])
            self._label = self._read_label(data.get("label"))
            self._carriers = data.get("carriers", {})
            self._network = load_network(data.get("zigbee"))
        # Before the run that a connection starts, because that can send a copy, which takes the standby minutes.
        self.entry.async_on_unload(self.link.on_connected(self._async_ask_for_radio))
        self.entry.async_on_unload(self.link.on_connected(self._async_describe_anew))
        for event_type in (ar.EVENT_AREA_REGISTRY_UPDATED, dr.EVENT_DEVICE_REGISTRY_UPDATED, er.EVENT_ENTITY_REGISTRY_UPDATED, lr.EVENT_LABEL_REGISTRY_UPDATED):
            self.entry.async_on_unload(self.hass.bus.async_listen(event_type, self._async_changed))
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._async_describe_anew, timedelta(seconds=RUN_INTERVAL)))
        self._follow_network()
        self.entry.async_on_unload(async_at_started(self.hass, self.async_request))

    def _read(self, stored: dict[str, Any]) -> tuple[dict[str, Adopted], dict[str, Any]]:
        """The records by device ID, and apart from them those that cannot be read."""
        records, unreadable = {}, {}
        for device_id, record in stored.items():
            try:
                records[device_id] = _load(record)
            except vol.Invalid as err:
                unreadable[device_id] = record
                _LOGGER.warning("The record of what the standby holds of %s cannot be read, probably because a later version of Lifeboat wrote it. It is kept, and the device is neither paired nor released until Lifeboat is updated: %s", self._name(device_id), err)
        return records, unreadable

    def _read_label(self, stored: Any) -> Label | None:
        if stored is None:
            return None
        try:
            return Label(**_LABEL(stored))
        except vol.Invalid as err:
            _LOGGER.warning("The record of the label cannot be read, so devices without the configured one are only released after a confirmation: %s", err)
            return None

    @callback
    def halt(self) -> None:
        """Start nothing any more, and cancel what is running. A pairing in flight goes on at the standby, and is found there the next time."""
        self._stopped = True
        for cancel in (*self._waiting.values(), *self._unreleased.values(), self._cancel_change, self._cancel_follow_up, self._cancel_describe, self._cancel_copy, self._cancel_retry, self._cancel_ask, self._cancel_reload):
            if cancel is not None:
                cancel()
        for task in self._tasks:
            task.cancel()

    async def stop(self) -> None:
        """Wait until everything has ended, and save."""
        self.halt()
        if self._tasks:
            await asyncio.wait(self._tasks)
        for issue_id in list(self._issues):
            self._clear_issue(issue_id)
        # Again, in case that interrupted it.
        await self._async_save()

    @property
    def matter_mismatch(self) -> str | None:
        """Why the records of Matter devices do not apply to this standby, or None if they do, also if Matter is not running there."""
        if self.link.info is None or (fabric := self.link.info.matter_fabric) is None:
            return None
        if fabric == async_fabric_id(self.hass):
            return REASON_OWN_SERVER
        return None if fabric == self._fabric else REASON_REPLACED

    @property
    def is_refused(self) -> bool:
        """Whether the standby is there but did not take the last description, as far as a finished run can tell."""
        return self.link.connected and self._described is None

    @callback
    def async_listen(self, listener: Callable[[bool], None]) -> CALLBACK_TYPE:
        """Call the listener whenever the targets or the records may have changed, with whether the standby has been told everything about them."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def _notify(self, done: bool) -> None:
        for listener in list(self._listeners):
            # Whatever is wrong there must not keep a device from being shared or released.
            try:
                listener(done)
            except Exception:
                _LOGGER.exception("Error in a callback for the shared devices")

    @callback
    def async_request(self, *_: Any) -> None:
        """Run in the background."""
        if not self._stopped:
            self._run_in_background(self.reconcile())

    @callback
    def _run_in_background[T](self, job: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task = self.entry.async_create_background_task(self.hass, job, f"{DOMAIN} keeper")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @callback
    def _async_describe_anew(self, *_: Any) -> None:
        """Run, and send the description even if it is unchanged."""
        # After connecting, the standby may be another one or have lost what it was told. And once a day, what was blocked there or edited there is put right.
        self._described = None
        self._copy_for_connection()
        self.async_request()

    @callback
    def _async_changed(self, _event: Any) -> None:
        """Wait for the last of a series of changes, but not forever."""
        if self._stopped:
            return
        if self._cancel_change is not None:
            self._cancel_change()
        now = monotonic()
        if self._changed is None:
            self._changed = now
        self._cancel_change = async_call_later(self.hass, max(0, min(CHANGE_DELAY, self._changed + CHANGE_LIMIT - now)), self._async_settled)

    @callback
    def _async_settled(self, _now: Any) -> None:
        self._cancel_change = self._changed = None
        self.async_request()

    @callback
    def _follow_up(self) -> None:
        """Run again before the next change or day, because something could not be done yet."""
        if self._cancel_follow_up is None and not self._stopped:
            self._cancel_follow_up = async_call_later(self.hass, RETRY_AFTER, self._async_follow_up)

    @callback
    def _async_follow_up(self, _now: Any) -> None:
        self._cancel_follow_up = None
        self.async_request()

    async def reconcile(self) -> None:
        """Share what is labeled and release what no longer is. Returns when that is done or has failed, and never raises. Calls made during a run share one further run."""
        # Until everything is loaded, a labeled helper looks like the device behind it.
        if self._stopped or self.hass.state is not CoreState.running:
            return
        self._due = True
        async with self._lock:
            if not self._due:
                return
            self._due = False
            try:
                await self._run()
            except Exception:
                _LOGGER.exception("Could not bring the standby up to date")
            self._watch_releases()
            self._notify(True)

    async def _run(self) -> None:
        # The accessories come last, and pairing the other devices can take minutes. The question must not be out of date for as long.
        self._ask_about_accessories()
        configured = self.entry.data[CONF_LABEL]
        if (label := choose_label(self.hass, configured, self._label)) is None:
            # Nothing is released: a label deleted by mistake would unpair everything. Only what has been begun is finished.
            self._raise_issue(LABEL_ISSUE, LABEL_ISSUE, {"label": configured})
            self._clear_issue(LABEL_CHANGED_ISSUE)
            self._forget_others(set())
            self._explain_kept({})
            self.targets = [Target(device_id, Kind.UNSUPPORTED, (), KEPT_NO_LABEL) for device_id, held in self.adopted.items() if not held.releasing]
            self._notify(False)
            begun = [device_id for device_id, held in self.adopted.items() if held.releasing]
            await self._share_matter(Changes([], begun))
            await self._share_entries([], begun)
            await self._share_homekit([], begun)
            await self._share_zigbee([], begun, may_release=False)
            await self._update_network([])
            return
        self._clear_issue(LABEL_ISSUE)
        targets = self._find_targets(label)
        self._forget_others({target.device_id for target in targets if target.kind is not Kind.UNSUPPORTED})
        changes = self._check_releases(label, targets)
        self._leaving = changes.release
        self._note_carriers(label, targets)
        self.targets = find_counted(self.hass, label.label_id, targets, self._kept, self._carriers, is_other_label=not label.is_same(self._label))
        # Sharing can take minutes for each device.
        self._notify(False)
        await self._async_save()
        await self._share_matter(changes)
        await self._share_mqtt(targets, changes.release)
        await self._share_entries(targets, changes.release)
        await self._share_homekit(targets, changes.release)
        await self._describe_and_copy(targets, changes.release)

    @callback
    def _find_labeled(self) -> list[Target]:
        """The labeled devices as things are now. Empty if the label is missing."""
        label = choose_label(self.hass, self.entry.data[CONF_LABEL], self._label)
        return [] if label is None else self._find_targets(label)

    @callback
    def _find_targets(self, label: Label) -> list[Target]:
        """The labeled devices. The standby may have those whose record cannot be read, so they are not to be shared again, and it cannot use every Zigbee radio."""
        reasons = dict.fromkeys(self._unreadable.keys() | self._unreadable_replaced.keys(), REASON_UNREADABLE)
        targets = find_targets(self.hass, label.label_id)
        if (reason := async_why_not_shared(self.hass)) is not None:
            reasons = dict.fromkeys((target.device_id for target in targets if target.kind is Kind.ZHA), reason) | reasons
        return [replace(target, kind=Kind.UNSUPPORTED, reason=reasons[target.device_id]) if target.device_id in reasons else target for target in targets]

    @callback
    def _check_releases(self, label: Label, targets: list[Target]) -> Changes:
        """What to share and to release. Of the releases, only those that somebody asked for by taking the label off."""
        changes = diff(targets, self.adopted)
        begun = [device_id for device_id in changes.release if self.adopted[device_id].releasing]
        unlabeled = [device_id for device_id in changes.release if device_id not in begun and not is_labeled(self.hass, label.label_id, device_id)]
        # Unlike a pairing, an entry on the standby is easy to make again, so what does harm by now does not wait for the user.
        harmful = [device_id for device_id in changes.release if device_id not in begun and device_id not in unlabeled and self.adopted[device_id].kind in FLOW_KINDS and async_does_harm(self.hass, device_id)]
        # What has the label without being shared is disabled, or cannot be shared any more.
        unsupported = {target.device_id: target.reason for target in targets if target.kind is Kind.UNSUPPORTED}
        kept = {device_id: unsupported.get(device_id) or KEPT_DISABLED for device_id in changes.release if device_id not in (*begun, *harmful, *unlabeled)}
        kept |= {device_id: reason for device_id in unlabeled if (reason := why_kept(self.hass, self.adopted[device_id].kind, device_id, self._carriers.get(device_id, [])))}
        release = [device_id for device_id in unlabeled if device_id not in kept]
        waiting = {self.adopted[device_id].kind for device_id in unlabeled if kept.get(device_id) == KEPT_NOT_RUNNING}
        if any(self.hass.config_entries.async_entries(kind, include_ignore=False, include_disabled=False) for kind in waiting):
            # The integration will be back, and nothing says when.
            self._follow_up()
        # What cannot be read may lack the label too.
        if label.is_same(self._label) or not (unlabeled or self._unreadable):
            self._label = label
            self._clear_issue(LABEL_CHANGED_ISSUE)
        elif release:
            # Nobody took anything off: the label is another one, which these devices never had. Accepting it settles it for all of them, also for those that cannot be released yet.
            name = lr.async_get(self.hass).async_get_label(label.label_id).name
            question = {"label_id": label.label_id, "created_at": label.created_at, "devices": ",".join(unlabeled)}
            self._raise_issue(LABEL_CHANGED_ISSUE, LABEL_CHANGED_ISSUE, {"label": name, "devices": self._names(unlabeled)}, fixable=True, data=question)
            kept |= dict.fromkeys(release, KEPT_LABEL_CHANGED)
            release = []
        else:
            self._clear_issue(LABEL_CHANGED_ISSUE)
        self._explain_kept(kept)
        return Changes(changes.adopt, [*begun, *harmful, *release])

    @callback
    def _explain_kept(self, kept: dict[str, str]) -> None:
        """Say why these devices are not released, and no longer why others were not."""
        for device_id, reason in self._kept.items():
            if self.problems.get(device_id) == reason:
                del self.problems[device_id]
        self._kept = kept
        self.problems |= kept

    @callback
    def _watch_releases(self) -> None:
        """Tell the user what could not be released for a while. These devices have no label any more, so nothing else shows them."""
        counted = {target.device_id for target in self.targets or ()}
        pending = {device_id for device_id, held in self.adopted.items() if held.releasing or (device_id in self._leaving and device_id not in counted)} | self._replaced.keys()
        # The user is being asked about these already.
        pending -= {device_id for device_id in pending if self.problems.get(device_id) == REASON_REPLACED}
        for device_id in self._unreleased.keys() - pending:
            if (cancel := self._unreleased.pop(device_id)) is not None:
                cancel()
        if not self._stopped:
            for device_id in pending - self._unreleased.keys():
                self._unreleased[device_id] = async_call_later(self.hass, RELEASE_REPORTED_AFTER, partial(self._async_overdue, device_id))
        self._show_unreleased()

    @callback
    def _async_overdue(self, device_id: str, _now: Any) -> None:
        self._unreleased[device_id] = None
        self._show_unreleased()

    @callback
    def _show_unreleased(self) -> None:
        if overdue := [device_id for device_id, cancel in self._unreleased.items() if cancel is None]:
            lines = sorted(f"- {self._name(device_id)}: {self.problems.get(device_id, REASON_UNEXPECTED)}" for device_id in overdue)
            self._raise_issue(UNRELEASED_ISSUE, UNRELEASED_ISSUE, {"devices": "\n".join(lines)})
        else:
            self._clear_issue(UNRELEASED_ISSUE)

    @callback
    def _note_carriers(self, label: Label, targets: list[Target]) -> None:
        """Remember what has the label now, and what had it and is missing."""
        # While the user is asked about another label, what had the old one still matters.
        if not label.is_same(self._label):
            return
        noted: dict[str, list[str]] = {}
        for device_id in sorted({*self.adopted, *self._unreadable, *(target.device_id for target in targets)}):
            carriers = find_carriers(self.hass, label.label_id, device_id)
            # A label on the device itself stands for all of its parts, missing ones included.
            if device_id not in carriers:
                carriers |= find_missing(self.hass, self._carriers.get(device_id, []))
            if carriers:
                noted[device_id] = sorted(carriers)
        self._carriers = noted

    @callback
    def _forget_others(self, wanted: set[str]) -> None:
        """Drop what was noted about devices that are no longer to be shared."""
        for device_id in self._waiting.keys() - wanted:
            self._waiting.pop(device_id)()
        for issue_id, device_id in list(self._issues.items()):
            if device_id is not None and device_id not in wanted:
                self._clear_issue(issue_id)
        self._last_slot &= wanted
        self._failures = {device_id: count for device_id, count in self._failures.items() if device_id in wanted}
        self.problems = {device_id: problem for device_id, problem in self.problems.items() if device_id in wanted or device_id in self.adopted or device_id in self._replaced}

    # MQTT.

    async def _share_mqtt(self, targets: list[Target], release: list[str]) -> None:
        """Record the MQTT devices. The standby gets them from the broker by itself, so nothing is paired or released: a release only drops the record."""
        self._drop_records(Kind.MQTT, release)
        self._record_by_entities(targets, Kind.MQTT)
        await self._async_save()

    # MQTT and Zigbee, of which the standby has no more than the entities.

    @callback
    def _drop_records(self, kind: Kind, device_ids: Collection[str]) -> None:
        """Forget those of the devices that are of this kind."""
        for device_id in device_ids:
            if device_id in self.adopted and self.adopted[device_id].kind is kind:
                del self.adopted[device_id]
                self.problems.pop(device_id, None)

    @callback
    def _record_by_entities(self, targets: list[Target], kind: Kind) -> None:
        """Record the devices of this kind with the unique IDs of their entities, which are the same on the standby."""
        entities = er.async_get(self.hass)
        for target in targets:
            device_id = target.device_id
            # A record of another kind stays as it is.
            if target.kind is not kind or (device_id in self.adopted and self.adopted[device_id].kind is not kind):
                continue
            entries = [entry] if (entry := entities.async_get(device_id)) else paired_entities(self.hass, device_id)
            held = self.adopted.get(device_id) or Adopted(kind, [])
            self.adopted[device_id] = replace(held, standby_ref=sorted(entry.unique_id for entry in entries if entry.platform == kind))

    # Zigbee.

    async def _describe_and_copy(self, targets: list[Target], release: list[str]) -> bool:
        """Share the Zigbee devices, and describe all devices before the standby gets a copy of the network: it can take minutes for that. Returns whether it has a new copy."""
        await self._share_zigbee(targets, release)
        await self._describe(targets)
        if copied := await self._update_network(targets):
            # The standby may have created its ZHA entry anew, without any devices.
            await self._describe(targets, again=True)
        return copied

    async def _copy_again(self) -> None:
        """Only the Zigbee network: a whole run would also retry releases ahead of their time."""
        async with self._lock:
            try:
                label = choose_label(self.hass, self.entry.data[CONF_LABEL], self._label)
                if label is None:
                    # The network stays as up to date as before.
                    await self._update_network([])
                else:
                    await self._describe_and_copy(self._find_targets(label), [])
            except Exception:
                _LOGGER.exception("Could not copy the Zigbee network to the standby")
            self._notify(True)

    # Names and areas.

    async def _describe(self, targets: list[Target], *, again: bool = False) -> None:
        """Tell the standby the names and areas of what it holds, if they are news to it or some of it was missing."""
        if not self.link.connected:
            return
        # The standby has nothing for an unfinished accessory that this server knows of, and a replaced one nothing at all.
        records = {device_id: held for device_id, held in self.adopted.items() if not held.is_unfinished and self.homekit_mismatch(device_id) is None}
        unreadable = [_mention(record) for record in self._unreadable.values()]
        if self.matter_mismatch:
            # The node IDs can belong to other devices there.
            records = {device_id: held for device_id, held in records.items() if held.kind is not Kind.MATTER}
            unreadable = [item for item in unreadable if item.get("kind") != Kind.MATTER]
        described = async_describe(self.hass, targets, records)
        # What nobody wants to be taken back stays on the standby's page as it is, whatever keeps it from being a target.
        others = [held for device_id, held in records.items() if device_id not in described and device_id not in self._leaving]
        message = {
            "devices": [item for group in described.values() for item in group],
            "held": [*({"kind": held.kind.value, "standby_ref": held.standby_ref} for held in others), *unreadable],
            "wanted": [*self._wanted(targets), *self._wanted_accessories(targets)],
        }
        if message != self._described:
            self._asked_again = 0
        elif not again:
            return
        if self._cancel_describe is not None:
            self._cancel_describe()
            self._cancel_describe = None
        self._described = None
        try:
            reply = await self.link.call("lifeboat/describe", **message)
        except StandbyUnavailable as err:
            # Connecting again sends it again.
            _LOGGER.debug("Could not describe the devices to the standby: %s", err)
            self._follow_up()
            return
        except StandbyError as err:
            _LOGGER.debug("The standby did not take the description: %s", err)
            # An older standby never will, so only a change is worth another try.
            if err.code != "unknown_command":
                self._follow_up()
                return
            reply = {}
        self._described = message
        self.missing = _pick(described, reply.get("missing", ()))
        self.unchecked = set(_pick(described, reply.get("unchecked", ())))
        if (self.missing or self.unchecked) and not self._stopped:
            delay = MISSING_RETRY if self._asked_again < MISSING_QUICK_RETRIES else RETRY_AFTER
            self._cancel_describe = async_call_later(self.hass, delay, self._async_ask_again)

    @callback
    def _async_ask_again(self, _now: Any) -> None:
        self._cancel_describe = None
        self._asked_again += 1
        self._run_in_background(self._describe_again())

    async def _describe_again(self) -> None:
        """Only the description: a whole run would also retry releases ahead of their time."""
        async with self._lock:
            try:
                if (label := choose_label(self.hass, self.entry.data[CONF_LABEL], self._label)) is not None:
                    await self._describe(self._find_targets(label), again=True)
            except Exception:
                _LOGGER.exception("Could not describe the devices to the standby")
            self._notify(True)

    # Another standby.

    def _unreadable_of(self, kind: Kind) -> list[str]:
        """The devices of this kind whose record cannot be read otherwise."""
        return [device_id for device_id, record in self._unreadable.items() if isinstance(record, dict) and record.get("kind") == kind]

    @callback
    def _note_replaced(self, kind: Kind, now: str | None, device_ids: list[str]) -> None:
        """Ask the user whether this standby, which now says that it is this one, may take over these devices from another. Without an identity, there is nothing to ask about this kind any more. Both kinds are one question."""
        self._replacements[kind] = (now, device_ids)
        (fabric, nodes), (controller, accessories) = self._replacements[Kind.MATTER], self._replacements[Kind.HOMEKIT]
        if fabric is None and controller is None:
            self._clear_issue(REPLACED_ISSUE)
        else:
            self._raise_issue(REPLACED_ISSUE, REPLACED_ISSUE, {"devices": self._names([*nodes, *accessories])}, fixable=True, data={"fabric": fabric, "controller": controller})

    @callback
    def _set_aside(self, device_ids: list[str]) -> None:
        """Treat these records as those of a previous standby: what they are about has to go from the devices before those are shared again."""
        for device_id in device_ids:
            if device_id in self.adopted:
                self._replaced[device_id] = self.adopted.pop(device_id)
            else:
                self._unreadable_replaced[device_id] = self._unreadable.pop(device_id)

    # What the user decides.

    async def async_confirm_replaced(self, fabric: str | None, controller: str | None) -> bool:
        """Remove what the previous standby has on the devices, and share them with the new one. The user was asked about this Matter fabric and this controller ID, None standing for what the question did not name. Each counts only if the standby still says it. False if neither does."""
        async with self._lock:
            has_changed = [self._replace_matter(fabric), self._replace_homekit(controller)]
            if not any(has_changed):
                return False
            await self._async_save()
        # Not at once: a run starts right away, and can raise the question about the rest before Home Assistant deletes the issue, which it does when the form is done.
        self.hass.loop.call_soon(self.async_request)
        return True

    async def async_remove_orphaned_pairing(self, device_id: str) -> None:
        """Remove the standby's pairing from a device without the standby, which may be gone for good."""
        name = self._name(device_id)
        steps = {Kind.MATTER: self._remove_orphaned_matter, Kind.HOMEKIT: self._remove_orphaned_accessory}
        async with self._lock:
            records = self._replaced if device_id in self._replaced else self.adopted
            if (held := records.get(device_id)) is None or held.kind not in steps:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_pairing", translation_placeholders={"device": name})
            try:
                await steps[held.kind](device_id, records)
            except (MatterFailed, HomeKitFailed) as err:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="pairing_not_removed", translation_placeholders={"device": name, "reason": str(err)}) from err
            del records[device_id]
            self._watch_releases()
            await self._async_save()

    async def async_confirm_label(self, label_id: str, created_at: str, devices: str) -> bool:
        """Go by the new label, which releases the devices that do not have it. False if that is not what the user was asked: there is no question any more, the label is yet another one, or it would release more devices."""
        label = choose_label(self.hass, self.entry.data[CONF_LABEL], self._label)
        if label is None or label.is_same(self._label) or (label.label_id, label.created_at) != (label_id, created_at):
            return False
        unlabeled = {device_id for device_id, held in self.adopted.items() if not held.releasing and not is_labeled(self.hass, label_id, device_id)}
        if not unlabeled <= set(devices.split(",")):
            return False
        self._label = label
        await self._async_save()
        self.async_request()
        return True

    # Records and issues.

    async def _async_record(self, device_id: str, held: Adopted) -> None:
        self.adopted[device_id] = held
        # Sharing the device anew would be another decision.
        self._last_slot.discard(device_id)
        await self._async_save()

    def _records(self) -> dict[str, Any]:
        return {
            "matter_fabric": self._fabric,
            "adopted": {**self._unreadable, **{device_id: _dump(held) for device_id, held in self.adopted.items()}},
            "replaced": {**self._unreadable_replaced, **{device_id: _dump(held) for device_id, held in self._replaced.items()}},
            "last_slot": sorted(self._last_slot),
            "label": self._label and asdict(self._label),
            "carriers": self._carriers,
            "zigbee": self._network and asdict(self._network),
        }

    async def _async_save(self) -> None:
        if (data := self._records()) != self._saved:
            await async_save(self._store, data)
            self._saved = data
            self._notify(False)

    def _name(self, device_id: str) -> str:
        return async_name(self.hass, device_id)

    def _names(self, device_ids: list[str]) -> str:
        return ", ".join(sorted(self._name(device_id) for device_id in device_ids))

    @callback
    def _raise_issue(self, issue_id: str, translation_key: str, placeholders: dict[str, str], *, fixable: bool = False, lasting: bool = False, device_id: str | None = None, data: dict[str, str | None] | None = None) -> None:
        """Show an issue until it is cleared. A lasting one is about something that nothing here remembers, so it stays until the user confirms it or removes the entry."""
        if not lasting:
            self._issues[issue_id] = device_id
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            data={ATTR_DEVICE_ID: device_id, **(data or {})},
            config_entry_id=self.entry.entry_id,
            is_fixable=fixable,
            is_persistent=lasting,
            severity=ir.IssueSeverity.WARNING,
            translation_key=translation_key,
            translation_placeholders=placeholders,
        )

    @callback
    def _clear_issue(self, issue_id: str) -> None:
        self._issues.pop(issue_id, None)
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)


@callback
def async_get_keeper(hass: HomeAssistant) -> Keeper | None:
    """The keeper of the running primary role, if this instance has it and could start it."""
    return primary.keeper if (primary := async_get_primary(hass)) else None


@callback
def async_register_actions(hass: HomeAssistant) -> None:
    def running_keeper() -> Keeper:
        if (keeper := async_get_keeper(hass)) is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_primary")
        return keeper

    async def remove_orphaned_pairing(call: ServiceCall) -> None:
        await running_keeper().async_remove_orphaned_pairing(call.data[ATTR_DEVICE_ID])

    async def test_zigbee_takeover(_call: ServiceCall) -> ServiceResponse:
        return await running_keeper().async_test_takeover()

    async_register_admin_service(hass, DOMAIN, REMOVE_ORPHANED_PAIRING, remove_orphaned_pairing, vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string}))
    async_register_admin_service(hass, DOMAIN, TEST_ZIGBEE_TAKEOVER, test_zigbee_takeover, vol.Schema({}), SupportsResponse.OPTIONAL)
