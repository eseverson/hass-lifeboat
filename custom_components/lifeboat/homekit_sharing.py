"""The keeper's part for HomeKit: add the standby's key to the labeled accessories and have it connect with that, and remove the key from the others. Like Matter, this can decide who operates a lock."""

import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import ENTRY_TIMEOUT, REASON_UPDATE, RELEASE_TIMEOUT
from .entry_sharing import REASON_NOT_CONNECTED, REASON_NOT_SEEN
from .homekit import HomeKitRefused, async_add_controller, async_controllers, async_remove_controller, async_shared_accessory, async_standby_unique_id
from .link import StandbyError, StandbyLink, StandbyUnavailable
from .matter_sharing import REASON_REPLACED, Refused
from .plan import Adopted, Kind, Target

_LOGGER = logging.getLogger(__name__)


class HomeKitSharing(ABC):
    """Everything the keeper does with HomeKit accessories. The keeper has the state and the methods declared first, and is the only subclass."""

    hass: HomeAssistant
    link: StandbyLink
    adopted: dict[str, Adopted]
    problems: dict[str, str]
    _leaving: list[str]

    @abstractmethod
    def _follow_up(self) -> None: ...

    @abstractmethod
    async def _failed(self, device_id: str, step: Callable[[str], Awaitable[None]]) -> bool: ...

    @abstractmethod
    async def _async_record(self, device_id: str, held: Adopted) -> None: ...

    @abstractmethod
    async def _async_save(self) -> None: ...

    @abstractmethod
    async def _call_entry(self, command: str, timeout: float, **fields: Any) -> dict[str, Any]: ...

    def homekit_mismatch(self, device_id: str) -> str | None:
        """Why the record of an accessory does not apply to this standby, or None if it does, also if there is none, or if the standby does not say what accessories know it by."""
        if self.link.info is None or (controller := self.link.info.homekit_controller) is None:
            return None
        held = self.adopted.get(device_id)
        return REASON_REPLACED if held is not None and held.kind is Kind.HOMEKIT and held.controller != controller else None

    async def _share_homekit(self, targets: list[Target], release: list[str]) -> None:
        """Release first, then go through all others in every run: an accessory can have lost the key, and its address can be new to the standby."""
        wanted = [target.device_id for target in targets if target.kind is Kind.HOMEKIT]
        leaving = [device_id for device_id in release if device_id in self.adopted and self.adopted[device_id].kind is Kind.HOMEKIT]
        if wanted and self.link.connected and self.link.info.homekit_error is not None:
            # Whoever puts that right does not have to restart the standby, and nothing announces it.
            self._follow_up()
            # Without an answer, what it said before still holds.
            with suppress(StandbyUnavailable, StandbyError):
                await self.link.refresh()
        # The standby may have an entry for these whose ID was lost, and hears only from the description after this that nobody wants it. It would try the rejected key for as long as the others take.
        last = [device_id for device_id in leaving if self.adopted[device_id].is_unfinished and device_id not in wanted]
        await self._release_accessories([device_id for device_id in leaving if device_id not in last])
        for device_id in wanted:
            held = self.adopted.get(device_id)
            # A record of another kind stays as it is, and what is left of an old one has to go first.
            if held is not None and (held.kind is not Kind.HOMEKIT or held.releasing):
                continue
            if not self.link.connected:
                # Connecting starts another run.
                self.problems[device_id] = REASON_NOT_CONNECTED
            elif await self._failed(device_id, self._adopt_accessory):
                self._follow_up()
        await self._release_accessories(last)

    async def _release_accessories(self, device_ids: list[str]) -> None:
        """This does not wait for the standby: this server can remove the keys alone."""
        for device_id in device_ids:
            if await self._failed(device_id, self._release_accessory):
                self._follow_up()

    def _refuse_if_replaced(self) -> None:
        """Raise Refused if any accessory is on record with another standby. One that is new gets no key then either: that can open a lock."""
        if any(self.homekit_mismatch(device_id) for device_id in self.adopted):
            raise Refused(REASON_REPLACED)

    async def _adopt_accessory(self, device_id: str) -> None:
        # The command after adding the key would find out too late.
        self.link.check_protocol()
        self._refuse_if_replaced()
        info = self.link.info
        if (controller := info.homekit_controller) is None:
            raise Refused(info.homekit_error or REASON_UPDATE)
        held = self.adopted.get(device_id)
        if (shared := async_shared_accessory(self.hass, device_id)) is None:
            if held is not None and not held.is_unfinished:
                return
            self._follow_up()
            raise Refused(REASON_NOT_SEEN)
        known = await async_controllers(self.hass, device_id)
        if held is None:
            # Before anything is added, so that this server knows what to remove whatever happens then.
            await self._async_record(device_id, Adopted(Kind.HOMEKIT, [], controller=controller))
        if controller.casefold() not in known:
            try:
                await async_add_controller(self.hass, device_id, controller, info.homekit_key)
            except HomeKitRefused:
                # This has added nothing. An earlier attempt may have, so an earlier record stays.
                if held is None:
                    del self.adopted[device_id]
                    await self._async_save()
                raise
        reply = await self._call_entry("lifeboat/adopt_homekit", ENTRY_TIMEOUT, controller=controller, **shared.as_fields())
        # Another one than before if somebody has deleted that on the standby.
        await self._async_record(device_id, replace(self.adopted[device_id], standby_ref=[reply["entry_id"]]))

    async def _release_accessory(self, device_id: str) -> None:
        """Have the standby let go of an accessory, then remove its key. The other way around, Home Assistant there would connect again and again with a key that the accessory rejects."""
        self._refuse_if_replaced()
        held = self.adopted[device_id]
        await self._async_record(device_id, replace(held, releasing=True))
        failure = await self._release_there(device_id, held)
        # The key must not stay valid because of the standby. An accessory that was deleted here has forgotten the standby too, unless it was off. Then nobody can remove the key any more.
        if dr.async_get(self.hass).async_get(device_id) is not None:
            await async_remove_controller(self.hass, device_id, held.controller)
        if failure is not None:
            raise failure
        del self.adopted[device_id]
        await self._async_save()

    async def _release_there(self, device_id: str, held: Adopted) -> Exception | None:
        """Have the standby delete its entry, and return what went wrong. If this server cannot remove the key either, the user hears of that instead: the standby still has access then."""
        if not held.standby_ref:
            # The standby may still have an entry whose ID was lost. It deletes that once it is told that nobody wants it.
            return None
        if not self.link.connected:
            # Connecting starts another run.
            return Refused(REASON_NOT_CONNECTED)
        try:
            await self._call_entry("lifeboat/release_entry", RELEASE_TIMEOUT, entry_id=held.standby_ref[0])
        except (Refused, StandbyUnavailable, StandbyError) as err:
            _LOGGER.debug("The standby did not let go of %s: %r", device_id, err)
            # This is tried again even if the accessory refuses, which alone would not be.
            self._follow_up()
            return err
        return None

    def _wanted_accessories(self, targets: list[Target]) -> list[str]:
        """The unique IDs of all accessories that the standby is to have or keep. The entry ID on record is not enough: it can be the one of an older entry, if the standby has a new one and this server never heard of it."""
        wanted = {target.device_id for target in targets if target.kind is Kind.HOMEKIT}
        wanted |= {device_id for device_id, held in self.adopted.items() if held.kind is Kind.HOMEKIT and device_id not in self._leaving}
        return [unique_id for device_id in sorted(wanted) if (unique_id := async_standby_unique_id(self.hass, device_id))]
