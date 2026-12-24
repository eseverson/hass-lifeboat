"""Every call into Home Assistant's Matter integration."""

import asyncio

from homeassistant.core import HomeAssistant


async def async_fabric(hass: HomeAssistant) -> tuple[str | None, str | None]:
    """The identity and label of this instance's Matter controller, as far as they can be read."""
    if not hass.config_entries.async_loaded_entries("matter"):
        return None, None
    # Imported here: the Matter client library is only installed where Matter is used.
    from homeassistant.components.matter.helpers import get_matter  # noqa: PLC0415
    from matter_server.client.exceptions import MatterClientException  # noqa: PLC0415
    from matter_server.common.errors import MatterError  # noqa: PLC0415

    client = get_matter(hass).matter_client
    if (info := client.server_info) is None:
        return None, None
    fabric = f"{info.compressed_fabric_id:016X}"
    try:
        async with asyncio.timeout(10):
            label = await client.get_fabric_label()
    except (MatterClientException, MatterError, TimeoutError):
        # An old or busy Matter server; the primary refuses to pair while the label is unknown.
        label = None
    return fabric, label
