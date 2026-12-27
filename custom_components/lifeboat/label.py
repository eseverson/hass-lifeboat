"""Find the label that the user has configured."""

from homeassistant.core import HomeAssistant
from homeassistant.helpers import label_registry as lr


def find_label(hass: HomeAssistant, configured: str) -> str | None:
    """The ID of the configured label. The user enters a name; an ID works too, and still finds a label that was renamed."""
    labels = lr.async_get(hass)
    label = labels.async_get_label_by_name(configured) or labels.async_get_label(configured)
    return label.label_id if label else None
