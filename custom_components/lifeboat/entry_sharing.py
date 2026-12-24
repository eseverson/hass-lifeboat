"""The keeper's part for WLED and ESPHome: have the standby connect to the labeled devices too, and disconnect from the others."""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, Final

from homeassistant.core import HomeAssistant

from .const import ENTRY_TIMEOUT, REASON_UPDATE, RELEASE_TIMEOUT
from .entries import async_does_harm, async_reconnect, async_shared_entry, async_unique_id, async_why_exclusive
from .link import StandbyError, StandbyLink
from .matter_sharing import Refused
from .plan import ENTRY_KINDS, Adopted, Kind, Target

REASON_NOT_CONNECTED: Final = "Not connected to the standby"
REASON_NOT_SEEN: Final = "This server has no connection to the device yet"


class EntrySharing(ABC):
    """Everything the keeper does with devices that the standby gets a config entry for. The keeper has the state and the methods declared first, and is the only subclass."""

    hass: HomeAssistant
    link: StandbyLink
    adopted: dict[str, Adopted]
    problems: dict[str, str]

    @abstractmethod
    def _follow_up(self) -> None: ...

    @abstractmethod
    async def _failed(self, device_id: str, step: Callable[[str], Awaitable[None]]) -> bool: ...

    @abstractmethod
    async def _async_record(self, device_id: str, held: Adopted) -> None: ...

    @abstractmethod
    async def _async_save(self) -> None: ...

    async def _share_entries(self, targets: list[Target], release: list[str]) -> None:
        """Release first, then go through all others. The standby has nothing to do for a device it has already, unless something about it has changed, so it is simply told again in every run."""
        for device_id in release:
            if device_id in self.adopted and self.adopted[device_id].kind in ENTRY_KINDS:
                await self._try(device_id, self._release_entry)
        for target in targets:
            held = self.adopted.get(target.device_id)
            # A record of another kind stays as it is, and what is left of an old one has to go first.
            if target.kind in ENTRY_KINDS and (held is None or (held.kind is target.kind and not held.releasing)):
                await self._try(target.device_id, self._adopt_entry)

    async def _try(self, device_id: str, step: Callable[[str], Awaitable[None]]) -> None:
        if not self.link.connected:
            # Connecting starts another run.
            self.problems[device_id] = REASON_NOT_CONNECTED
        elif await self._failed(device_id, step):
            self._follow_up()

    async def _adopt_entry(self, device_id: str) -> None:
        # Minutes can have passed since the targets were looked up, and a device may only have connected to this server since.
        if (reason := async_why_exclusive(self.hass, device_id)) is not None:
            raise Refused(reason)
        held = self.adopted.get(device_id)
        if (shared := async_shared_entry(self.hass, device_id)) is None:
            if held is not None:
                return
            self._follow_up()
            raise Refused(REASON_NOT_SEEN)
        # The device can have moved to new hardware, and what the standby has for the old one is in the way.
        recorded = {"entry_id": held.standby_ref[0]} if held is not None else {}
        reply = await self._call_entry("lifeboat/adopt_entry", ENTRY_TIMEOUT, **shared.as_fields(), **recorded)
        # Another one than before if the standby was replaced or has lost it.
        await self._async_record(device_id, Adopted(Kind(shared.kind), [reply["entry_id"]]))

    async def _release_entry(self, device_id: str) -> None:
        held = self.adopted[device_id]
        await self._async_record(device_id, replace(held, releasing=True))
        await self._call_entry("lifeboat/release_entry", RELEASE_TIMEOUT, entry_id=held.standby_ref[0])
        del self.adopted[device_id]
        await self._async_save()
        if async_does_harm(self.hass, device_id):
            async_reconnect(self.hass, device_id)

    def _wanted(self, targets: list[Target]) -> list[str]:
        """The unique IDs of the devices to be shared that have no record yet. The standby may have one of them already, if its reply was lost."""
        missing = [target.device_id for target in targets if target.kind in ENTRY_KINDS and target.device_id not in self.adopted]
        return [unique_id for device_id in missing if (unique_id := async_unique_id(self.hass, device_id))]

    async def _call_entry(self, command: str, timeout: float, **fields: Any) -> dict[str, Any]:
        try:
            return await self.link.call(command, timeout=timeout, **fields)
        except StandbyError as err:
            if err.code == "unknown_command":
                raise Refused(REASON_UPDATE) from None
            raise
