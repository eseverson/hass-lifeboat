"""Keep what the standby controls in step with the labeled devices on the primary."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from typing import Any, Final

import probatio as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant, ServiceCall, callback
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

from .const import (
    CALL_TIMEOUT,
    CHANGE_DELAY,
    CONF_LABEL,
    DOMAIN,
    MISSING_QUICK_RETRIES,
    MISSING_RETRY,
    PAIRING_TIMEOUT,
    QUICK_RETRIES,
    RELEASE_TIMEOUT,
    RETRY_AFTER,
    RUN_INTERVAL,
)
from .link import StandbyError, StandbyLink, StandbyUnavailable
from .matter import MatterFailed, MatterNotReady, async_identity, async_open_window, async_pairings, async_remove_pairing, async_slots
from .naming import async_describe
from .plan import Adopted, Changes, Kind, Label, Pairings, SlotDecision, Target, can_tell, choose_label, diff, find_pairing, find_targets, is_labeled, may_remove, paired_entities, slots

_LOGGER = logging.getLogger(__name__)

LABEL_ISSUE: Final = "label_missing"
LABEL_CHANGED_ISSUE: Final = "label_changed"
REPLACED_ISSUE: Final = "standby_replaced"
LAST_SLOT_ISSUE: Final = "last_slot"
NO_SLOT_ISSUE: Final = "no_slot"
REMOVE_ORPHANED_PAIRING: Final = "remove_orphaned_pairing"

REASON_NAME: Final = "Give the standby Home Assistant a unique name (Settings > System > General) and restart it"
REASON_NO_NAME: Final = "The standby's Matter server has not said its name yet"
REASON_LAST_SLOT: Final = "Only the last pairing slot is free: confirm in Repairs that the standby may take it"
REASON_NO_SLOT: Final = "No pairing slot is free: remove a controller you no longer use from the device"
REASON_NO_MATTER: Final = "Matter is not running on the standby"
REASON_REPLACED: Final = "The standby was replaced: confirm it in Repairs"
REASON_UNCLEAR: Final = "The standby paired with the device, but it is not clear which pairing is the standby's"
REASON_NOT_OURS: Final = "The recorded pairing is gone or no longer carries the standby's name, so nothing was removed"
REASON_NOT_REMOVED: Final = "The device kept the standby's pairing"
REASON_UNEXPECTED: Final = "Unexpected error, see the log"


class Refused(Exception):
    """A device must not be paired as things are. Unlike a failure, trying again would not help."""


def keeper_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Where the primary keeps what the standby holds."""
    return Store(hass, 1, f"{DOMAIN}.primary")


def _load(records: dict[str, dict[str, Any]]) -> dict[str, Adopted]:
    return {device_id: Adopted(**{**record, "kind": Kind(record["kind"])}) for device_id, record in records.items()}


class Keeper:
    """Share the labeled devices with the standby, take back the others, and remember what the standby holds."""

    def __init__(self, hass: HomeAssistant, entry: PrimaryConfigEntry, link: StandbyLink) -> None:
        self.hass = hass
        self.entry = entry
        self.link = link
        # What the standby holds, by device ID. Without a fabric index, it is paired but the pairing could not be told apart.
        self.adopted: dict[str, Adopted] = {}
        # Why a device could not be shared or released, by device ID.
        self.problems: dict[str, str] = {}
        # The entities the standby has not created yet, by device ID.
        self.missing: dict[str, list[str]] = {}
        # What the standby last accepted, how often it has been asked again for what was missing, and what cancels the next time.
        self._described: list[dict[str, Any]] | None = None
        self._asked_again = 0
        self._cancel_describe: CALLBACK_TYPE | None = None
        # The standby's Matter controller, which the node IDs in the records belong to.
        self._fabric: str | None = None
        # The pairings of a replaced standby that are still on their devices.
        self._replaced: dict[str, Adopted] = {}
        # The label whose absence releases a device, and one that is to take its place if the user agrees.
        self._label: Label | None = None
        self._offered: Label | None = None
        # The devices whose last free slot the user lets the standby take.
        self._last_slot: set[str] = set()
        self._store = keeper_store(hass)
        self._saved = self._records()
        # Held by whatever changes pairings or records.
        self._lock = asyncio.Lock()
        self._due = False
        self._tasks: set[asyncio.Task[None]] = set()
        self._failures: dict[str, int] = {}
        # Devices waiting to be paired again after a failure, with what cancels the wait.
        self._waiting: dict[str, CALLBACK_TYPE] = {}
        # The issues shown, with the device each one is about.
        self._issues: dict[str, str | None] = {}
        self._cancel_change: CALLBACK_TYPE | None = None
        self._cancel_follow_up: CALLBACK_TYPE | None = None
        self._stopped = False

    async def async_start(self) -> None:
        """Load the records and run whenever there can be something to do."""
        if data := await self._store.async_load():
            self._saved = data
            self._fabric = data["matter_fabric"]
            self.adopted = _load(data["adopted"])
            self._replaced = _load(data["replaced"])
            self._last_slot = set(data["last_slot"])
            self._label = Label(**data["label"]) if data.get("label") else None
        self.entry.async_on_unload(self.link.on_connected(self._async_describe_anew))
        for event_type in (ar.EVENT_AREA_REGISTRY_UPDATED, dr.EVENT_DEVICE_REGISTRY_UPDATED, er.EVENT_ENTITY_REGISTRY_UPDATED, lr.EVENT_LABEL_REGISTRY_UPDATED):
            self.entry.async_on_unload(self.hass.bus.async_listen(event_type, self._async_changed))
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._async_describe_anew, timedelta(seconds=RUN_INTERVAL)))
        self.entry.async_on_unload(async_at_started(self.hass, self.async_request))

    async def stop(self) -> None:
        """End everything. A pairing in flight goes on at the standby, and is found there the next time."""
        if self._stopped:
            return
        self._stopped = True
        for cancel in (*self._waiting.values(), self._cancel_change, self._cancel_follow_up, self._cancel_describe):
            if cancel is not None:
                cancel()
        if tasks := list(self._tasks):
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks)
        for issue_id in list(self._issues):
            self._clear_issue(issue_id)
        # Again, in case that interrupted it.
        await self._async_save()

    @callback
    def async_request(self, *_: Any) -> None:
        """Run in the background."""
        if not self._stopped:
            self._run_in_background(self.reconcile())

    @callback
    def _run_in_background(self, job: Coroutine[Any, Any, None]) -> None:
        task = self.entry.async_create_background_task(self.hass, job, f"{DOMAIN} keeper")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @callback
    def _async_describe_anew(self, *_: Any) -> None:
        """Run, and send the description even if it is unchanged."""
        # After connecting, the standby may be another one or have lost what it was told. And once a day, what was blocked there or edited there is put right.
        self._described = None
        self.async_request()

    @callback
    def _async_changed(self, _event: Any) -> None:
        """Wait for the last of a series of changes."""
        if self._stopped:
            return
        if self._cancel_change is not None:
            self._cancel_change()
        self._cancel_change = async_call_later(self.hass, CHANGE_DELAY, self._async_settled)

    @callback
    def _async_settled(self, _now: Any) -> None:
        self._cancel_change = None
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

    async def _run(self) -> None:
        configured = self.entry.data[CONF_LABEL]
        if (label := choose_label(self.hass, configured, self._label)) is None:
            # Nothing is released: a label deleted by mistake would unpair everything. Only what has been begun is finished.
            self._raise_issue(LABEL_ISSUE, LABEL_ISSUE, {"label": configured})
            self._offered = None
            self._clear_issue(LABEL_CHANGED_ISSUE)
            self._forget_others(set())
            await self._share_matter(Changes([], [device_id for device_id, held in self.adopted.items() if held.releasing]))
            return
        self._clear_issue(LABEL_ISSUE)
        targets = find_targets(self.hass, label.label_id)
        self._forget_others({target.device_id for target in targets if target.kind is not Kind.UNSUPPORTED})
        changes = self._check_releases(label, diff(targets, self.adopted))
        await self._async_save()
        await self._share_matter(changes)
        await self._share_mqtt(targets, changes.release)
        await self._describe(targets)

    @callback
    def _check_releases(self, label: Label, changes: Changes) -> Changes:
        """Leave only the releases that somebody asked for by taking the label off."""
        begun = [device_id for device_id in changes.release if self.adopted[device_id].releasing]
        unlabeled = [device_id for device_id in changes.release if device_id not in begun and not is_labeled(self.hass, label.label_id, device_id)]
        release = [device_id for device_id in unlabeled if can_tell(self.hass, self.adopted[device_id].kind, device_id)]
        entries = self.hass.config_entries
        if any(not entries.async_loaded_entries(kind) and entries.async_entries(kind, include_disabled=False) for kind in {self.adopted[device_id].kind for device_id in unlabeled}):
            # The integration will be back, and nothing says when.
            self._follow_up()
        self._offered = None
        if label.is_same(self._label) or not unlabeled:
            self._label = label
        elif release:
            # Nobody took anything off: the label is another one, which these devices never had. Accepting it settles it for all of them, also for those that cannot be released yet.
            self._offered = label
            name = lr.async_get(self.hass).async_get_label(label.label_id).name
            self._raise_issue(LABEL_CHANGED_ISSUE, LABEL_CHANGED_ISSUE, {"label": name, "devices": self._names(unlabeled)}, fixable=True)
            release = []
        if self._offered is None:
            self._clear_issue(LABEL_CHANGED_ISSUE)
        return Changes(changes.adopt, [*begun, *release])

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
        self.adopted = {device_id: held for device_id, held in self.adopted.items() if held.kind is not Kind.MQTT or device_id not in release}
        entities = er.async_get(self.hass)
        for target in targets:
            device_id = target.device_id
            # A record of another kind stays as it is.
            if target.kind is not Kind.MQTT or (device_id in self.adopted and self.adopted[device_id].kind is not Kind.MQTT):
                continue
            entries = [entry] if (entry := entities.async_get(device_id)) else paired_entities(self.hass, device_id)
            self.adopted[device_id] = Adopted(Kind.MQTT, sorted(entry.unique_id for entry in entries if entry.platform == Kind.MQTT))
        await self._async_save()

    # Names and areas.

    async def _describe(self, targets: list[Target], *, again: bool = False) -> None:
        """Tell the standby the names and areas of what it holds, if they are news to it or some of it was missing."""
        if not self.link.connected:
            return
        records = self.adopted
        if self.link.info.matter_fabric not in (None, self._fabric):
            # The node IDs can belong to other devices on a replaced standby.
            records = {device_id: held for device_id, held in records.items() if held.kind is not Kind.MATTER}
        described = async_describe(self.hass, targets, records)
        items = [item for group in described.values() for item in group]
        if items != self._described:
            self._asked_again = 0
        elif not again:
            return
        if self._cancel_describe is not None:
            self._cancel_describe()
            self._cancel_describe = None
        self._described = None
        try:
            reply = await self.link.call("lifeboat/describe", devices=items)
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
        self._described = items
        absent = set(reply.get("missing", ()))
        self.missing = {device_id: found for device_id, group in described.items() if (found := [entity["entity_id"] for item in group for entity in item["entities"] if entity["entity_id"] in absent])}
        if self.missing and not self._stopped:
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
                    await self._describe(find_targets(self.hass, label.label_id), again=True)
            except Exception:
                _LOGGER.exception("Could not describe the devices to the standby")

    # Matter.

    async def _share_matter(self, changes: Changes) -> None:
        held = [device_id for device_id, record in self.adopted.items() if record.kind is Kind.MATTER]
        release = [device_id for device_id in changes.release if device_id in held]
        adopt = [target.device_id for target in changes.adopt if target.kind is Kind.MATTER]
        # Paired, but the pairing could not be told apart yet.
        adopt += [device_id for device_id in held if self.adopted[device_id].fabric_index is None and device_id not in release]
        if not held:
            self._clear_issue(REPLACED_ISSUE)
            if not adopt and not self._replaced:
                return
        if (problem := await self._matter_problem(held)) is not None:
            # A device waiting to be paired again keeps the reason for that.
            self.problems.update({device_id: problem for device_id in (*release, *adopt) if device_id not in self._waiting})
            return
        for device_id in held:
            if (label := self.link.info.matter_label) and self.adopted[device_id].fabric_label not in (None, label):
                with suppress(MatterFailed):
                    await self._read_pairings(device_id)
                if self.adopted[device_id].fabric_label != label:
                    # The new name reaches a device some time after hello.
                    self._follow_up()
        for device_id in list(self._replaced):
            if await self._failed(device_id, self._remove_replaced):
                self._follow_up()
        for device_id in release:
            if await self._failed(device_id, self._release_matter):
                self._follow_up()
        for device_id in adopt:
            # Opening a device to pairing would be in vain, and connecting again starts another run.
            if not self.link.connected:
                return
            # What is left of an old pairing has to go first.
            if device_id in self._waiting or device_id in self._replaced or (device_id in self.adopted and self.adopted[device_id].releasing):
                continue
            if await self._failed(device_id, self._adopt_matter):
                self._retry_later(device_id)

    async def _matter_problem(self, held: list[str]) -> str | None:
        """Why nothing at all can be paired or released right now, if so."""
        try:
            info = await self.link.refresh()
        except (StandbyUnavailable, StandbyError) as err:
            return str(err)
        if info.matter_fabric is None:
            # Not a replaced standby: its Matter server may still be starting.
            self._follow_up()
            return REASON_NO_MATTER
        if info.matter_fabric != self._fabric:
            if held:
                # The recorded node IDs can belong to other devices there.
                self._raise_issue(REPLACED_ISSUE, REPLACED_ISSUE, {"devices": self._names(held)}, fixable=True)
                return REASON_REPLACED
            self._fabric = info.matter_fabric
        self._clear_issue(REPLACED_ISSUE)
        return None

    async def _failed(self, device_id: str, step: Callable[[str], Awaitable[None]]) -> bool:
        """Do one step for one device and note how it went. Whether it failed, which being refused or not possible right now is not."""
        failed = True
        try:
            await step(device_id)
        except MatterNotReady as err:
            self.problems[device_id] = str(err)
            self._follow_up()
            failed = False
        except Refused as err:
            self.problems[device_id] = str(err)
            failed = False
        except (MatterFailed, StandbyUnavailable, StandbyError) as err:
            # A release is tried every ten minutes for as long as it takes.
            if self.problems.get(device_id) != str(err):
                _LOGGER.warning("%s: %s", self._name(device_id), err)
            self.problems[device_id] = str(err)
        # One device must not keep the others from being shared.
        except Exception:
            self.problems[device_id] = REASON_UNEXPECTED
            _LOGGER.exception("Unexpected error with %s", self._name(device_id))
        else:
            self.problems.pop(device_id, None)
            self._failures.pop(device_id, None)
            failed = False
        return failed

    @callback
    def _retry_later(self, device_id: str) -> None:
        """Leave a device alone for a while after a failed pairing: the standby may even still be pairing it."""
        failures = self._failures[device_id] = self._failures.get(device_id, 0) + 1

        @callback
        def retry(_now: Any) -> None:
            del self._waiting[device_id]
            self.async_request()

        self._waiting[device_id] = async_call_later(self.hass, RETRY_AFTER if failures <= QUICK_RETRIES else RUN_INTERVAL, retry)

    async def _call_matter(self, command: str, timeout: float = CALL_TIMEOUT, **fields: Any) -> dict[str, Any]:
        """Run a Matter command on the standby that the records are about, and on no other."""
        if self.link.info.matter_fabric != self._fabric:
            raise StandbyUnavailable("The standby has changed")
        return await self.link.call(command, timeout=timeout, **fields)

    async def _adopt_matter(self, device_id: str) -> None:
        if (label := self.link.info.matter_label) is None:
            raise MatterNotReady(REASON_NO_NAME)
        if not label:
            raise Refused(REASON_NAME)
        pairings = await async_pairings(self.hass, device_id)
        if device_id not in self.adopted and label not in pairings.labels.values():
            index = await self._pair(device_id, label, pairings)
        else:
            index = await self._recover(device_id, label, pairings)
        if index is None:
            raise MatterFailed(REASON_UNCLEAR)
        self._show_slots(device_id, SlotDecision.OK)
        await self._async_record(device_id, replace(self.adopted[device_id], fabric_index=index, fabric_label=label))

    async def _recover(self, device_id: str, label: str, pairings: Pairings) -> int | None:
        """Find the pairing made when a reply was lost, before this server lost its records, or without learning its index. Pairing again would take another slot."""
        if (identity := async_identity(self.hass, device_id)) is None:
            raise MatterFailed("The device did not say what it is")
        reply = await self._call_matter("lifeboat/find_matter", **identity)
        index = self._standby_index(reply, pairings, label)
        if device_id not in self.adopted:
            # A standby that does not tell its index leaves only the label to go by, which has to be unmistakable.
            if (node_id := reply.get("node_id")) is None or (index is None and "fabric_index" not in reply):
                raise Refused(REASON_NAME)
            await self._async_record(device_id, Adopted(Kind.MATTER, [str(node_id)], identity=identity))
        return index

    @staticmethod
    def _standby_index(reply: dict[str, Any], pairings: Pairings, label: str) -> int | None:
        """Which pairing is the standby's. Its own word counts, if the device agrees; another controller can have the same name."""
        if "fabric_index" not in reply:
            return find_pairing(pairings, label)
        index = reply["fabric_index"]
        return index if may_remove(pairings, Adopted(Kind.MATTER, [], index, label)) else None

    async def _pair(self, device_id: str, label: str, before: Pairings) -> int | None:
        """Pair the standby with a device that has room for it."""
        decision = slots(*await async_slots(self.hass, device_id))
        if decision is SlotDecision.LAST and device_id in self._last_slot:
            decision = SlotDecision.OK
        self._show_slots(device_id, decision)
        if decision is not SlotDecision.OK:
            raise Refused(REASON_LAST_SLOT if decision is SlotDecision.LAST else REASON_NO_SLOT)

        identity = async_identity(self.hass, device_id)
        code = await async_open_window(self.hass, device_id)
        reply = await self._call_matter("lifeboat/adopt_matter", timeout=PAIRING_TIMEOUT, token=code)
        if (node_id := reply.get("node_id")) is None:
            raise MatterFailed(REASON_UNCLEAR)
        # Before anything else can go wrong, so that a later release can clean up.
        await self._async_record(device_id, Adopted(Kind.MATTER, [str(node_id)], identity=identity))
        index = self._standby_index(reply, await async_pairings(self.hass, device_id), label)
        return None if "fabric_index" not in reply and index in before.labels else index

    async def _release_matter(self, device_id: str) -> None:
        held = self.adopted[device_id]
        await self._async_record(device_id, replace(held, releasing=True))
        try:
            await self._call_matter("lifeboat/release_matter", timeout=RELEASE_TIMEOUT, node_id=int(held.standby_ref[0]), **(held.identity or {}))
        except StandbyError as err:
            # It has given the ID to another device, so it no longer has this one, as when it does not know the ID.
            if err.code != "other_device":
                raise
        # The standby also forgets a device it could not reach.
        await self._ensure_removed(device_id, self.adopted)
        del self.adopted[device_id]
        await self._async_save()

    async def _remove_replaced(self, device_id: str) -> None:
        await self._ensure_removed(device_id, self._replaced)
        del self._replaced[device_id]
        await self._async_save()

    async def _read_pairings(self, device_id: str) -> Pairings:
        """Read the device's pairings. If the standby has been renamed and its pairing carries the new name, the record follows."""
        pairings = await async_pairings(self.hass, device_id)
        held, info = self.adopted.get(device_id), self.link.info
        # Another standby's name says nothing about this one's pairings.
        if held is not None and info is not None and info.matter_fabric == self._fabric:
            renamed = replace(held, fabric_label=info.matter_label)
            if renamed != held and may_remove(pairings, renamed):
                await self._async_record(device_id, renamed)
        return pairings

    async def _ensure_removed(self, device_id: str, records: dict[str, Adopted]) -> None:
        """Raise unless the recorded pairing is off the device, removing it if necessary."""
        if records[device_id].fabric_index is None:
            _LOGGER.warning("%s: a pairing of the standby may remain on the device, because it was never clear which one it is", self._name(device_id))
            return
        # Without Matter running, the device may only be out of sight.
        if dr.async_get(self.hass).async_get(device_id) is None and can_tell(self.hass, Kind.MATTER, device_id):
            return
        pairings = await self._read_pairings(device_id)
        held = records[device_id]
        if pairings.labels.get(held.fabric_index) == held.fabric_label:
            await self._remove(device_id, held, pairings)

    async def _remove(self, device_id: str, held: Adopted, pairings: Pairings) -> None:
        """Remove the recorded pairing from the device, and check that it is gone."""
        if not may_remove(pairings, held):
            raise MatterFailed(REASON_NOT_OURS)
        await async_remove_pairing(self.hass, device_id, held.fabric_index)
        if (await async_pairings(self.hass, device_id)).labels.get(held.fabric_index) == held.fabric_label:
            raise MatterFailed(REASON_NOT_REMOVED)

    # What the user decides.

    async def async_confirm_last_slot(self, device_id: str) -> None:
        """Let the standby take the last free slot of a device."""
        self._last_slot.add(device_id)
        await self._async_save()
        self.async_request()

    async def async_confirm_label(self) -> bool:
        """Go by the new label, which releases the devices that do not have it. False if there is no question any more."""
        if self._offered is None:
            return False
        self._label, self._offered = self._offered, None
        await self._async_save()
        self.async_request()
        return True

    async def async_confirm_replaced(self) -> bool:
        """Remove the pairings of the previous standby and share everything with the new one. False if there is no new one."""
        async with self._lock:
            if self.link.info is None or self.link.info.matter_fabric in (None, self._fabric):
                return False
            self._replaced |= {device_id: held for device_id, held in self.adopted.items() if held.kind is Kind.MATTER}
            self.adopted = {device_id: held for device_id, held in self.adopted.items() if held.kind is not Kind.MATTER}
            self._fabric = self.link.info.matter_fabric
            await self._async_save()
        self.async_request()
        return True

    async def async_remove_orphaned_pairing(self, device_id: str) -> None:
        """Remove the standby's pairing from a device without the standby, which may be gone for good."""
        name = self._name(device_id)
        async with self._lock:
            records = self._replaced if device_id in self._replaced else self.adopted
            if (held := records.get(device_id)) is None or held.kind is not Kind.MATTER:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_pairing", translation_placeholders={"device": name})
            try:
                pairings = await self._read_pairings(device_id)
                await self._remove(device_id, records[device_id], pairings)
            except MatterFailed as err:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="pairing_not_removed", translation_placeholders={"device": name, "reason": str(err)}) from err
            del records[device_id]
            await self._async_save()

    # Records and issues.

    async def _async_record(self, device_id: str, held: Adopted) -> None:
        self.adopted[device_id] = held
        # Sharing the device anew would be another decision.
        self._last_slot.discard(device_id)
        await self._async_save()

    def _records(self) -> dict[str, Any]:
        return {
            "matter_fabric": self._fabric,
            "adopted": {device_id: asdict(held) for device_id, held in self.adopted.items()},
            "replaced": {device_id: asdict(held) for device_id, held in self._replaced.items()},
            "last_slot": sorted(self._last_slot),
            "label": self._label and asdict(self._label),
        }

    async def _async_save(self) -> None:
        if (data := self._records()) != self._saved:
            await self._store.async_save(data)
            self._saved = data

    def _name(self, device_id: str) -> str:
        device = dr.async_get(self.hass).async_get(device_id)
        return (device and (device.name_by_user or device.name)) or device_id

    def _names(self, device_ids: list[str]) -> str:
        return ", ".join(sorted(self._name(device_id) for device_id in device_ids))

    @callback
    def _show_slots(self, device_id: str, decision: SlotDecision) -> None:
        """Raise the issue about the device's free slots, if any, and clear the other."""
        for issue, wanted in ((LAST_SLOT_ISSUE, SlotDecision.LAST), (NO_SLOT_ISSUE, SlotDecision.FULL)):
            if decision is wanted:
                self._raise_issue(f"{issue}_{device_id}", issue, {"device": self._name(device_id)}, fixable=issue == LAST_SLOT_ISSUE, device_id=device_id)
            else:
                self._clear_issue(f"{issue}_{device_id}")

    @callback
    def _raise_issue(self, issue_id: str, translation_key: str, placeholders: dict[str, str], *, fixable: bool = False, device_id: str | None = None) -> None:
        self._issues[issue_id] = device_id
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            data={ATTR_DEVICE_ID: device_id},
            is_fixable=fixable,
            severity=ir.IssueSeverity.WARNING,
            translation_key=translation_key,
            translation_placeholders=placeholders,
        )

    @callback
    def _clear_issue(self, issue_id: str) -> None:
        self._issues.pop(issue_id, None)
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)


@dataclass
class PrimaryData:
    """What runs on the primary."""

    link: StandbyLink
    keeper: Keeper

    async def stop(self) -> None:
        """Stop sharing, then say goodbye."""
        try:
            await self.keeper.stop()
        finally:
            await self.link.stop()


type PrimaryConfigEntry = ConfigEntry[PrimaryData]


@callback
def async_get_keeper(hass: HomeAssistant) -> Keeper | None:
    """The keeper of the running primary role, if this instance has it."""
    data = next((entry.runtime_data for entry in hass.config_entries.async_loaded_entries(DOMAIN)), None)
    return data.keeper if isinstance(data, PrimaryData) else None


@callback
def async_register_actions(hass: HomeAssistant) -> None:
    async def remove_orphaned_pairing(call: ServiceCall) -> None:
        if (keeper := async_get_keeper(hass)) is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_primary")
        await keeper.async_remove_orphaned_pairing(call.data[ATTR_DEVICE_ID])

    async_register_admin_service(hass, DOMAIN, REMOVE_ORPHANED_PAIRING, remove_orphaned_pairing, vol.Schema({vol.Required(ATTR_DEVICE_ID): cv.string}))
