"""The page the outage alert opens: the essentials, generated from what the primary shares."""

import logging
from typing import Any, override

from homeassistant.components import frontend
from homeassistant.components.lovelace.const import LOVELACE_DATA, MODE_YAML
from homeassistant.components.lovelace.dashboard import LovelaceConfig
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback, split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.json import cached_json_fragment, json_fragment

from .const import DASHBOARD_PATH, PRIMARY_SENSOR
from .watch import LifeboatConfigEntry, Watcher

_LOGGER = logging.getLogger(__name__)

URL_PATH = DASHBOARD_PATH.removeprefix("/")
TITLE = "Lifeboat"
ICON = "mdi:lifebuoy"
EMPTY = 'Nothing is set up yet. Label a device "critical" on the main server.'
TOGGLED = {"fan", "light", "switch"}
PRESSED = {"button", "input_button"}
# Longer than the two seconds after loading in which the frontend ignores an update of a page that cannot be edited.
REFRESH_COOLDOWN = 3


def _tile(entity_id: str, tap: dict[str, Any], **extra: Any) -> dict[str, Any]:
    # The icon has an action of its own, which by default would operate some devices.
    return {"type": "tile", "entity": entity_id, "tap_action": tap, "icon_tap_action": tap, **extra}


def _perform(action: str, entity_id: str, **extra: Any) -> dict[str, Any]:
    return {"action": "perform-action", "perform_action": action, "target": {"entity_id": entity_id}, **extra}


def _cards(entity_id: str) -> list[dict[str, Any]]:
    domain = split_entity_id(entity_id)[0]
    if domain == "lock":
        # A confirmation cannot depend on the state, so each direction has a card that shows only when it applies.
        return [
            _tile(entity_id, _perform("lock.unlock", entity_id, confirmation=True), visibility=[{"condition": "state", "entity": entity_id, "state": "locked"}]),
            _tile(entity_id, _perform("lock.lock", entity_id), visibility=[{"condition": "state", "entity": entity_id, "state_not": "locked"}]),
        ]
    if domain in PRESSED:
        return [_tile(entity_id, _perform(f"{domain}.press", entity_id, confirmation=True))]
    return [_tile(entity_id, {"action": "toggle" if domain in TOGGLED else "more-info"})]


def build(hass: HomeAssistant, shown: list[str], primary_name: str) -> dict[str, Any]:
    """Lay out the primary's state, then the shown entities by area."""
    entities, devices, areas = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    # Keyed by area ID, with None for the entities that have no area.
    groups: dict[str | None, tuple[str, list[dict[str, Any]]]] = {}
    for entity_id in shown:
        entry = entities.async_get(entity_id)
        if entry is None and hass.states.get(entity_id) is None:
            continue
        area_id = entry.area_id if entry else None
        if entry and not area_id and entry.device_id and (device := devices.async_get(entry.device_id)):
            area_id = device.area_id
        area = areas.async_get_area(area_id) if area_id else None
        groups.setdefault(area.id if area else None, (area.name if area else "Other", []))[1].extend(_cards(entity_id))
    ordered = sorted(groups.items(), key=lambda group: (group[0] is None, group[1][0].casefold()))

    primary = _tile(PRIMARY_SENSOR, {"action": "more-info"}, **({"name": primary_name} if primary_name else {}))
    sections = [[primary], *([{"type": "heading", "heading": name}, *cards] for _, (name, cards) in ordered)]
    if not groups:
        sections.append([{"type": "markdown", "content": EMPTY}])
    return {"title": TITLE, "views": [{"title": TITLE, "type": "sections", "sections": [{"type": "grid", "cards": cards} for cards in sections]}]}


class LifeboatDashboard(LovelaceConfig):
    """A dashboard built on demand, which like a YAML one cannot be edited in the UI."""

    def __init__(self, hass: HomeAssistant, watcher: Watcher) -> None:
        super().__init__(hass, URL_PATH, {"mode": MODE_YAML, "title": TITLE, "icon": ICON, "show_in_sidebar": True, "require_admin": False})
        self._watcher = watcher
        # What open browsers were last told about.
        self._built = self._build()

    @property
    @override
    def mode(self) -> str:
        return MODE_YAML

    @override
    async def async_get_info(self) -> dict[str, Any]:
        return {"mode": MODE_YAML, "views": 1}

    @override
    async def async_load(self, force: bool) -> dict[str, Any]:
        return self._build()

    @override
    async def async_json(self, force: bool) -> json_fragment:
        return cached_json_fragment(self._build())

    @callback
    def async_refresh(self) -> None:
        """Make open browsers reload the page if it is no longer what it was."""
        if (config := self._build()) != self._built:
            self._built = config
            self._config_updated()

    def _build(self) -> dict[str, Any]:
        primary = self._watcher.primary
        return build(self.hass, self._watcher.shown, primary.name if primary else "")


@callback
def async_has_dashboard(hass: HomeAssistant) -> bool:
    """Whether the page is there, and not something else in its place."""
    return isinstance(hass.data[LOVELACE_DATA].dashboards.get(URL_PATH), LifeboatDashboard)


@callback
def async_setup_dashboard(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Add the page to the sidebar, and keep it current until the entry is unloaded."""
    dashboards = hass.data[LOVELACE_DATA].dashboards
    if URL_PATH in dashboards or frontend.async_panel_exists(hass, URL_PATH):
        _LOGGER.warning("%s is already in use, so the Lifeboat page is not added", DASHBOARD_PATH)
        return
    watcher = entry.runtime_data
    dashboard = dashboards[URL_PATH] = LifeboatDashboard(hass, watcher)
    frontend.async_register_built_in_panel(hass, "lovelace", sidebar_title=TITLE, sidebar_icon=ICON, frontend_url_path=URL_PATH, config={"mode": MODE_YAML})

    debouncer = Debouncer(hass, _LOGGER, cooldown=REFRESH_COOLDOWN, immediate=False, function=dashboard.async_refresh)

    @callback
    def changed(_event: Event | None = None) -> None:
        debouncer.async_schedule_call()

    @callback
    def appears_or_disappears(data: dict[str, Any]) -> bool:
        # Nearly every state change is neither, so that is ruled out before the list is searched.
        return (data["old_state"] is None or data["new_state"] is None) and data["entity_id"] in watcher.shown

    @callback
    def remove() -> None:
        debouncer.async_shutdown()
        frontend.async_remove_panel(hass, URL_PATH)
        dashboards.pop(URL_PATH)

    entry.async_on_unload(remove)
    entry.async_on_unload(watcher.async_listen(changed))
    for event_type in (ar.EVENT_AREA_REGISTRY_UPDATED, dr.EVENT_DEVICE_REGISTRY_UPDATED, er.EVENT_ENTITY_REGISTRY_UPDATED):
        entry.async_on_unload(hass.bus.async_listen(event_type, changed))
    entry.async_on_unload(hass.bus.async_listen(EVENT_STATE_CHANGED, changed, event_filter=appears_or_disappears))
