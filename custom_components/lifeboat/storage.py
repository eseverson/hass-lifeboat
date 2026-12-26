"""Saving what has to survive a restart."""

import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)


async def async_save(store: Store[Any], data: Any) -> None:
    """Save data, or log why that is not possible. What is in memory still counts until the next restart, so a full disk must not cost an alert or the connection between the servers. From 2027.1 on, Home Assistant raises an error for the caller to handle. Earlier versions log it themselves."""
    try:
        await store.async_save(data)
    except HomeAssistantError as err:
        _LOGGER.error("Could not save %s, so changes are lost with the next restart: %s", store.key, str(err) or type(err).__name__)  # noqa: TRY400
