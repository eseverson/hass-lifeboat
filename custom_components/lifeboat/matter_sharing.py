"""The Matter part of the keeper: pair the standby with the labeled devices, recover lost pairings, and take back the others. This decides who can operate a lock."""

import logging
from abc import ABC, abstractmethod
from asyncio import Lock
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from typing import Any, Final

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later

from .const import CALL_TIMEOUT, DOMAIN, PAIRING_TIMEOUT, QUICK_RETRIES, REASON_NO_MATTER, RELEASE_TIMEOUT, RETRY_AFTER, RUN_INTERVAL
from .homekit import HomeKitFailed, HomeKitRefused
from .link import StandbyError, StandbyLink, StandbyUnavailable, describe_error
from .matter import MatterFailed, MatterNotReady, Pairings, async_fabric_id, async_identity, async_open_window, async_pairings, async_remove_pairing, async_slots
from .plan import Adopted, Changes, Kind, SlotDecision, find_pairing, may_remove, slots, why_kept

_LOGGER = logging.getLogger(__name__)

REPLACED_ISSUE: Final = "standby_replaced"
LAST_SLOT_ISSUE: Final = "last_slot"
NO_SLOT_ISSUE: Final = "no_slot"
MAY_REMAIN_ISSUE: Final = "pairing_may_remain"

REASON_NAME: Final = "Give the standby Home Assistant a unique name (Settings > System > Home information) and restart it"
REASON_NAME_TAKEN: Final = "The device already has a pairing with the standby's name. If that is left over from a standby that no longer exists, remove it under Manage fabrics on the device's page, otherwise give the standby a unique name (Settings > System > Home information) and restart it"
REASON_NO_NAME: Final = "The standby's Matter server has not said its name yet"
REASON_LAST_SLOT: Final = "Only the last pairing slot is free: confirm in Repairs that the standby may take it"
REASON_NO_SLOT: Final = "No pairing slot is free: remove a controller you no longer use from the device"
REASON_REPLACED: Final = "The standby was replaced: confirm it in Repairs"
REASON_OWN_SERVER: Final = "The standby uses this server's Matter server: give it its own"
REASON_UNCLEAR: Final = "The standby paired with the device, but it is not clear which pairing is the standby's"
REASON_NOT_OURS: Final = "The recorded pairing is gone or no longer carries the standby's name, so nothing was removed"
REASON_NOT_REMOVED: Final = "The device kept the standby's pairing"
REASON_UNEXPECTED: Final = "Unexpected error, see the log"


class Refused(Exception):
    """A device must not be paired as things are. Unlike a failure, trying again would not help."""


class MatterSharing(ABC):
    """Everything the keeper does with Matter devices. The keeper has the state and the methods declared first, and is the only subclass."""

    hass: HomeAssistant
    link: StandbyLink
    adopted: dict[str, Adopted]
    problems: dict[str, str]
    _fabric: str | None
    _replaced: dict[str, Adopted]
    _unreadable: dict[str, Any]
    _unreadable_replaced: dict[str, Any]
    _last_slot: set[str]
    _lock: Lock
    _failures: dict[str, int]
    _waiting: dict[str, CALLBACK_TYPE]

    @abstractmethod
    def async_request(self, *_: Any) -> None: ...

    @abstractmethod
    def _follow_up(self) -> None: ...

    @abstractmethod
    async def _async_record(self, device_id: str, held: Adopted) -> None: ...

    @abstractmethod
    async def _async_save(self) -> None: ...

    @abstractmethod
    def _name(self, device_id: str) -> str: ...

    @abstractmethod
    def _names(self, device_ids: list[str]) -> str: ...

    @abstractmethod
    def _raise_issue(self, issue_id: str, translation_key: str, placeholders: dict[str, str], *, fixable: bool = False, lasting: bool = False, device_id: str | None = None, data: dict[str, str] | None = None) -> None: ...

    @abstractmethod
    def _clear_issue(self, issue_id: str) -> None: ...

    async def _share_matter(self, changes: Changes) -> None:
        held = [device_id for device_id, record in self.adopted.items() if record.kind is Kind.MATTER]
        release = [device_id for device_id in changes.release if device_id in held]
        adopt = [target.device_id for target in changes.adopt if target.kind is Kind.MATTER]
        # Paired, but the pairing could not be told apart yet.
        adopt += [device_id for device_id in held if self.adopted[device_id].fabric_index is None and device_id not in release]
        # The node ID in a record that cannot be read is another device's on another standby all the same.
        bound = [*held, *self._unreadable_matter()]
        if not bound:
            self._clear_issue(REPLACED_ISSUE)
            if not adopt and not self._replaced:
                return
        if (problem := await self._matter_problem(bound)) is not None:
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

    def _unreadable_matter(self) -> list[str]:
        return [device_id for device_id, record in self._unreadable.items() if isinstance(record, dict) and record.get("kind") == Kind.MATTER]

    async def _matter_problem(self, held: list[str]) -> str | None:
        """Why nothing at all can be paired or released right now, if so."""
        try:
            info = await self.link.refresh()
        except (StandbyUnavailable, StandbyError) as err:
            return describe_error(err)
        if info.matter_fabric is None:
            # Not a replaced standby: its Matter server may still be starting.
            self._follow_up()
            return REASON_NO_MATTER
        if info.matter_fabric == async_fabric_id(self.hass):
            # Taking a device back from there would unpair this server.
            self._clear_issue(REPLACED_ISSUE)
            return REASON_OWN_SERVER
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
        except (Refused, HomeKitRefused) as err:
            self.problems[device_id] = str(err)
            failed = False
        except (MatterFailed, HomeKitFailed, StandbyUnavailable, StandbyError) as err:
            # A release is tried every ten minutes for as long as it takes.
            if self.problems.get(device_id) != describe_error(err):
                _LOGGER.warning("%s: %s", self._name(device_id), err)
            self.problems[device_id] = describe_error(err)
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
        if (identity := async_identity(self.hass, device_id)) is None:
            raise MatterFailed("The device did not say what it is")
        # The label alone does not tell: it reaches the device some time after the pairing, and another controller can have the same.
        found = await self._call_matter("lifeboat/find_matter", **identity)
        # Only now, so that a pairing which has just ended is seen on both sides.
        pairings = await async_pairings(self.hass, device_id)
        if self._is_other_node(device_id, found, pairings):
            found = dict.fromkeys(found)
        # What a device that was reset had before does not count.
        is_there = found.get("node_id") is not None and pairings.labels.keys() != {pairings.own}
        if device_id in self.adopted or is_there:
            index = await self._recover(device_id, label, pairings, identity, found)
        elif label in pairings.labels.values():
            raise Refused(REASON_NAME_TAKEN)
        else:
            index = await self._pair(device_id, label, pairings, identity)
        if index is None:
            raise MatterFailed(REASON_UNCLEAR)
        self._show_slots(device_id, SlotDecision.OK)
        await self._async_record(device_id, replace(self.adopted[device_id], fabric_index=index, fabric_label=label))
        if all(other == index for other, name in pairings.labels.items() if name == label):
            # Nothing else had the name when that was read, before a new pairing. Whoever still followed the issue would remove the one in use.
            self._clear_issue(f"{MAY_REMAIN_ISSUE}_{device_id}")

    def _is_other_node(self, device_id: str, found: dict[str, Any], pairings: Pairings) -> bool:
        """Whether the node that the standby found is certainly not its pairing with this device. It can be another device's, because not every maker gives its devices IDs of their own, or a pairing that was removed."""
        records = [held.standby_ref for other, held in self.adopted.items() if other != device_id and held.kind is Kind.MATTER]
        records += [self._unreadable[other].get("standby_ref") for other in self._unreadable_matter()]
        index = found.get("fabric_index")
        return [str(found.get("node_id"))] in records or (index is not None and index not in pairings.labels)

    async def _recover(self, device_id: str, label: str, pairings: Pairings, identity: dict[str, Any], found: dict[str, Any]) -> int | None:
        """Take over the pairing made when a reply was lost, before this server lost its records, or without learning its index. Pairing again would take another slot."""
        index = self._standby_index(found, pairings, label)
        node_id = found.get("node_id")
        if device_id not in self.adopted:
            # A standby that does not tell its index leaves only the label to go by, which has to be unmistakable.
            if index is None and "fabric_index" not in found and label in pairings.labels.values():
                raise Refused(REASON_NAME_TAKEN)
            await self._async_record(device_id, Adopted(Kind.MATTER, [str(node_id)], identity=identity))
        elif node_id is not None:
            # The index belongs to the node the standby has now, so a release has to name that one.
            await self._async_record(device_id, replace(self.adopted[device_id], standby_ref=[str(node_id)], identity=identity))
        return index

    @staticmethod
    def _standby_index(reply: dict[str, Any], pairings: Pairings, label: str) -> int | None:
        """Which pairing is the standby's. Its own word counts, if the device agrees; another controller can have the same name."""
        if "fabric_index" not in reply:
            return find_pairing(pairings, label)
        index = reply["fabric_index"]
        return index if may_remove(pairings, Adopted(Kind.MATTER, [], index, label)) else None

    async def _pair(self, device_id: str, label: str, before: Pairings, identity: dict[str, Any]) -> int | None:
        """Pair the standby with a device that has room for it."""
        decision = slots(*await async_slots(self.hass, device_id))
        if decision is SlotDecision.LAST and device_id in self._last_slot:
            decision = SlotDecision.OK
        self._show_slots(device_id, decision)
        if decision is not SlotDecision.OK:
            raise Refused(REASON_LAST_SLOT if decision is SlotDecision.LAST else REASON_NO_SLOT)

        code = await async_open_window(self.hass, device_id)
        reply = await self._call_matter("lifeboat/adopt_matter", timeout=PAIRING_TIMEOUT, token=code)
        if (node_id := reply.get("node_id")) is None:
            raise MatterFailed(REASON_UNCLEAR)
        # Before anything else can go wrong, so that a later release can clean up.
        await self._async_record(device_id, Adopted(Kind.MATTER, [str(node_id)], identity=identity))
        index = self._standby_index(reply, await async_pairings(self.hass, device_id), label)
        return None if "fabric_index" not in reply and index in before.labels else index

    async def _release_matter(self, device_id: str) -> None:
        if async_fabric_id(self.hass) is None:
            # The standby could be using this server's Matter server.
            raise MatterNotReady("Matter is not running")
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
        """Raise unless the recorded pairing is off the device, removing it if necessary. One that was never told apart is left to the user."""
        # Without Matter running, the device may only be out of sight.
        if dr.async_get(self.hass).async_get(device_id) is None and why_kept(self.hass, Kind.MATTER, device_id) is None:
            return
        if records[device_id].fabric_index is None:
            with suppress(MatterFailed):
                pairings = await async_pairings(self.hass, device_id)
                if pairings.labels.keys() == {pairings.own}:
                    return
            self._raise_issue(f"{MAY_REMAIN_ISSUE}_{device_id}", MAY_REMAIN_ISSUE, {"device": self._name(device_id)}, fixable=True, lasting=True)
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

    @callback
    def _show_slots(self, device_id: str, decision: SlotDecision) -> None:
        """Raise the issue about the device's free slots, if any, and clear the other."""
        for issue, wanted in ((LAST_SLOT_ISSUE, SlotDecision.LAST), (NO_SLOT_ISSUE, SlotDecision.FULL)):
            if decision is wanted:
                self._raise_issue(f"{issue}_{device_id}", issue, {"device": self._name(device_id)}, fixable=issue == LAST_SLOT_ISSUE, device_id=device_id)
            else:
                self._clear_issue(f"{issue}_{device_id}")

    # What the user decides.

    async def async_confirm_last_slot(self, device_id: str) -> None:
        """Let the standby take the last free slot of a device."""
        self._last_slot.add(device_id)
        await self._async_save()
        self.async_request()

    async def async_confirm_replaced(self) -> bool:
        """Remove the pairings of the previous standby and share everything with the new one. False if there is no new one."""
        async with self._lock:
            if self.link.info is None or self.link.info.matter_fabric in (None, self._fabric, async_fabric_id(self.hass)):
                return False
            self._replaced |= {device_id: held for device_id, held in self.adopted.items() if held.kind is Kind.MATTER}
            self.adopted = {device_id: held for device_id, held in self.adopted.items() if held.kind is not Kind.MATTER}
            self._unreadable_replaced |= {device_id: self._unreadable.pop(device_id) for device_id in self._unreadable_matter()}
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
