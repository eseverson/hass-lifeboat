"""What the primary knows about HomeKit accessories in Home Assistant, and what both roles say about them. The standby gets a key of its own on each accessory, next to the primary's."""

from dataclasses import asdict, dataclass
from typing import Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

HOMEKIT: Final = "homekit_controller"

REASON_TRANSPORT: Final = "Only HomeKit accessories on the network can be shared, not those on Bluetooth or Thread"
REASON_NOT_ADMIN: Final = "The accessory does not let this server add another controller"
REASON_NO_ROOM: Final = "The accessory has no room for another controller"
REASON_OWN_ENTRY: Final = "The standby has its own HomeKit entry for this accessory, which Lifeboat did not create"
REASON_CANNOT_SHARE: Final = "Update Lifeboat on this server: it cannot share HomeKit accessories with this Home Assistant"


class HomeKitFailed(Exception):
    """Something about an accessory did not work. The text is for the user."""


@dataclass(frozen=True)
class SharedAccessory:
    """How to reach an accessory, and how to know that it is the right one. Nothing of this is secret."""

    # Spelled as the primary has stored it: the unique IDs of the entities start with it, and they have to be the same on both instances.
    accessory_id: str
    # The accessory's own public key.
    accessory_key: str
    hosts: list[str]
    port: int
    title: str

    def as_fields(self) -> dict[str, Any]:
        """As lifeboat/adopt_homekit takes it."""
        return asdict(self)


@callback
def async_why_not_shareable(hass: HomeAssistant, device_id: str) -> str | None:
    """Why an accessory cannot be shared with the standby, or None if nothing speaks against it. Whether this server is connected to it does not matter here."""
    device = dr.async_get(hass).async_get(device_id)
    entry = hass.config_entries.async_get_entry(device.config_entry_id) if device else None
    if entry is None or entry.domain != HOMEKIT:
        return None
    # Old entries do not have the field: there was only the network then.
    return None if entry.data.get("Connection", "IP") == "IP" else REASON_TRANSPORT
