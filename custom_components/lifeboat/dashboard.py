"""The page the outage alert opens: the essentials, generated from what the primary shares."""

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, override

from homeassistant.components import frontend
from homeassistant.components.lovelace.const import LOVELACE_DATA, MODE_YAML
from homeassistant.components.lovelace.dashboard import LovelaceConfig
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry, ConfigEntryChange
from homeassistant.const import ATTR_RESTORED, EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback, split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_time_change
from homeassistant.helpers.json import cached_json_fragment, json_fragment
from homeassistant.util import dt as dt_util

from .const import DASHBOARD_PATH, DOMAIN, PRIMARY_SENSOR, RETRY_ZIGBEE_TAKEOVER
from .naming import async_stays_disabled
from .outage import Status
from .watch import LifeboatConfigEntry, Watcher
from .zigbee import async_is_missing

_LOGGER = logging.getLogger(__name__)

URL_PATH = DASHBOARD_PATH.removeprefix("/")
TITLE = "Lifeboat"
ICON = "mdi:lifebuoy"
EMPTY = 'Nothing is set up yet. On the main server, give your devices the label chosen for Lifeboat, "critical" by default.'
TOGGLED = {"fan", "light", "switch"}
PRESSED = {"button", "input_button"}
ZIGBEE = "zha"
NOT_AVAILABLE_YET = "Not available yet"
NOT_AVAILABLE = "Not available"
# Also true while the standby waits to be sure that the primary is away, and between two attempts.
TAKING_OVER = "The standby is trying to take over the Zigbee radio. That can take a few minutes."
NOT_IN_COPY = "These devices are not in the standby's copy of the Zigbee network."
# ZHA may never have started.
STOPPED_TRYING = "Lifeboat has failed several times to use the Zigbee radio and has stopped trying."
LAST_REASON = "Last reason:"
IN_USE = "Something else may be using it."
BEFORE_RETRY = 'Make sure that the main server is really down, then press "Try again".'
RETRY = f"{DOMAIN}.{RETRY_ZIGBEE_TAKEOVER}"
# A copy of the Zigbee network that is older is given with its day.
OLD_AFTER = timedelta(days=1)
FULL_WIDTH = {"columns": "full"}
# The most columns a sections view has, so that a section spanning them is as wide as the page.
ALL_COLUMNS = 4
# Without a text of its own the frontend adds "Are you sure you want to run action ..." under the question.
NO_TEXT = "\u00a0"
# Longer than the two seconds after loading in which the frontend ignores an update of a page that cannot be edited.
REFRESH_COOLDOWN = 3


@dataclass(frozen=True)
class ZigbeeView:
    """What the page says about the Zigbee network while the primary is down."""

    holding: bool
    warning: str | None  # why the radio cannot be used, without a final period
    given_up: bool
    made: float | None  # when the copy of the network was made, 0 if that is not known, None if there is no copy


def _tile(entity_id: str, tap: dict[str, Any], **extra: Any) -> dict[str, Any]:
    # The icon has an action of its own, which by default would operate some devices.
    return {"type": "tile", "entity": entity_id, "tap_action": tap, "icon_tap_action": tap, "grid_options": FULL_WIDTH, **extra}


def _perform(action: str, entity_id: str, **extra: Any) -> dict[str, Any]:
    return {"action": "perform-action", "perform_action": action, "target": {"entity_id": entity_id}, **extra}


def _asked(action: str, entity_id: str, verb: str, name: str, area: str | None) -> dict[str, Any]:
    # The area tells two devices with similar names apart.
    return _perform(action, entity_id, confirmation={"title": f"{verb} {name}?", "text": area or NO_TEXT, "confirm_text": verb})


def _cards(entity_id: str, name: str, area: str | None) -> list[dict[str, Any]]:
    """The cards for one entity. Those that ask first are given the name they ask about, so that tile and question agree."""
    domain = split_entity_id(entity_id)[0]
    if domain == "lock":
        # A confirmation cannot depend on the state, so each direction has a card that shows only when it applies.
        return [
            _tile(entity_id, _asked("lock.unlock", entity_id, "Unlock", name, area), name=name, visibility=[{"condition": "state", "entity": entity_id, "state": "locked"}]),
            _tile(entity_id, _perform("lock.lock", entity_id), name=name, visibility=[{"condition": "state", "entity": entity_id, "state_not": "locked"}]),
        ]
    if domain in PRESSED:
        return [_tile(entity_id, _asked(f"{domain}.press", entity_id, "Press", name, area), name=name)]
    return [_tile(entity_id, {"action": "toggle" if domain in TOGGLED else "more-info"})]


def _name(hass: HomeAssistant, entity_id: str, entry: er.RegistryEntry | None) -> str:
    if state := hass.states.get(entity_id):
        return state.name
    return (entry and er.async_get_full_entity_name(hass, entry)) or entity_id


def _is_restored(state: State | None) -> bool:
    """Whether a state only stands in for one: Home Assistant writes it for an entity that is registered but that its integration has not added, as while ZHA starts."""
    return state is not None and bool(state.attributes.get(ATTR_RESTORED))


def _is_disabled(entry: ConfigEntry | None) -> bool:
    """Whether an integration has stopped here, or is about to. Until it has, its entities are still there."""
    return entry is not None and entry.disabled_by is not None


def _literal(text: str) -> str:
    """Text for a markdown card to show as it is: the card's content is a template, then markdown, then HTML, and a character reference means nothing to any of them."""
    return "".join(char if char.isalnum() or char == " " else f"&#{ord(char)};" for char in " ".join(text.split()))


def _text(text: str) -> dict[str, Any]:
    # Without the frame, which would make it look like a tile that can be tapped.
    return {"type": "markdown", "content": text, "text_only": True, "grid_options": FULL_WIDTH}


def _alert(kind: str, text: str) -> dict[str, Any]:
    return _text(f'<ha-alert alert-type="{kind}">{text}</ha-alert>')


def _local(timestamp: float) -> datetime:
    return dt_util.as_local(dt_util.utc_from_timestamp(timestamp))


def _written(moment: datetime, dated: bool) -> str:
    return f"{moment:%H:%M}" + (f" on {moment:%B} {moment.day}" if dated else "")


def _down_text(name: str, since: float | None, controls: bool) -> str:
    text = f"{name} is down"
    if since is not None:
        start = _local(since)
        text = f"{name} has been down since {_written(start, start.date() != dt_util.now().date())}"
    text += "."
    if controls:
        text += " These controls still work without it."
    return text


def _primary_section(primary_name: str, status: Status, since: float | None, controls: bool) -> dict[str, Any]:
    if status in (Status.DOWN, Status.LINK_BROKEN):
        name = _literal(primary_name) or "The main server"
        if status is Status.DOWN:
            card = _alert("error", _down_text(name, since, controls))
        else:
            card = _alert("warning", f"{name} still answers, but has stopped reporting to Lifeboat. Outage alerts may not work.")
        return {"type": "grid", "column_span": ALL_COLUMNS, "cards": [card]}
    extra: dict[str, Any] = {"name": primary_name} if primary_name else {}
    if status is Status.UP:
        extra["color"] = "green"
    return {"type": "grid", "cards": [_tile(PRIMARY_SENSOR, {"action": "more-info"}, **extra)]}


def _zigbee_cards(view: ZigbeeView, shown: bool) -> list[dict[str, Any]]:
    """What stands under the alert while the primary is down, with shown telling whether the page has Zigbee devices with a state."""
    cards = []
    if view.given_up:
        # After a restart the reason is not known any more.
        reason = f"{LAST_REASON} {_literal(view.warning)}." if view.warning else IN_USE
        cards.append(_alert("warning", f"{STOPPED_TRYING} {reason} {BEFORE_RETRY}"))
        cards.append({"type": "button", "name": "Try again", "icon": "mdi:refresh", "tap_action": {"action": "perform-action", "perform_action": RETRY}, "grid_options": FULL_WIDTH})
    elif view.warning:
        cards.append(_alert("warning", f"Zigbee devices cannot be controlled: {_literal(view.warning)}."))
    if shown and view.made:
        old = dt_util.utcnow().timestamp() - view.made > OLD_AFTER.total_seconds()
        text = f"Zigbee states are from {_written(_local(view.made), old)} unless the device has reported since."
        cards.append(_alert("warning", text) if old else _text(text))
    return cards


def _waiting_cards(hass: HomeAssistant, devices: list[tuple[er.RegistryEntry, str, str | None]], primary_name: str, status: Status, view: ZigbeeView | None) -> list[dict[str, Any]]:
    """The Zigbee devices without a state, given with an entity, their names and areas, under what that means now."""
    times = Counter(name for _, name, _ in devices)
    names = _text(", ".join(_literal(f"{name} ({area})" if area and times[name] > 1 else name) for _, name, area in devices))
    if status is not Status.DOWN:
        return [{"type": "heading", "heading": f"Also available while {primary_name or 'the main server'} is down"}, names]
    if view and not (view.holding or view.warning or view.given_up):
        return [{"type": "heading", "heading": NOT_AVAILABLE_YET}, _text(TAKING_OVER), names]
    # ZHA runs here without them. If it does have one of them, that is not why.
    are_missing = view and view.holding and all(async_is_missing(hass, entry) for entry, _, _ in devices)
    return [{"type": "heading", "heading": NOT_AVAILABLE}, *([_text(NOT_IN_COPY)] if are_missing else []), names]


def build(hass: HomeAssistant, shown: list[str], primary_name: str, *, status: Status = Status.UNKNOWN, since: float | None = None, zigbee: ZigbeeView | None = None) -> dict[str, Any]:
    """Lay out the primary's state, then the shown entities by area."""
    entities, devices, areas = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    # Keyed by area ID, with None for the entities that have no area.
    groups: dict[str | None, tuple[str, list[dict[str, Any]]]] = {}
    # An entity, the name and the area of the Zigbee devices that wait for the radio, keyed by device ID so that each is named once.
    waiting: dict[str, tuple[er.RegistryEntry, str, str | None]] = {}
    zigbee_shown = False
    for entity_id in shown:
        entry = entities.async_get(entity_id)
        if entry is None and hass.states.get(entity_id) is None:
            continue
        device = devices.async_get(entry.device_id) if entry and entry.device_id else None
        area_id = (entry.area_id if entry else None) or (device.area_id if device else None)
        area = areas.async_get_area(area_id) if area_id else None
        if entry and entry.platform == ZIGBEE:
            if (state := hass.states.get(entity_id)) is None or _is_restored(state) or _is_disabled(hass.config_entries.async_get_entry(entry.config_entry_id or "")):
                if not async_stays_disabled(hass, entry):
                    name = (device and (device.name_by_user or device.name)) or _name(hass, entity_id, entry)
                    waiting.setdefault(device.id if device else entity_id, (entry, name, area.name if area else None))
                continue
            zigbee_shown = True
        groups.setdefault(area.id if area else None, (area.name if area else "Other", []))[1].extend(_cards(entity_id, _name(hass, entity_id, entry), area.name if area else None))
    ordered = sorted(groups.items(), key=lambda group: (group[0] is None, group[1][0].casefold()))

    sections = [[{"type": "heading", "heading": name}, *cards] for _, (name, cards) in ordered]
    if waiting:
        sections.append(_waiting_cards(hass, [*waiting.values()], primary_name, status, zigbee))
    elif not groups:
        sections.append([{"type": "markdown", "content": EMPTY}])
    primary = _primary_section(primary_name, status, since, bool(groups))
    # Without a copy there is nothing to say about Zigbee, unless there still are devices.
    if zigbee and status is Status.DOWN and (waiting or zigbee.made is not None):
        primary["cards"].extend(_zigbee_cards(zigbee, zigbee_shown))
    return {"title": TITLE, "views": [{"title": TITLE, "type": "sections", "sections": [primary, *({"type": "grid", "cards": cards} for cards in sections)]}]}


class LifeboatDashboard(LovelaceConfig):
    """A dashboard built on demand, which like a YAML one cannot be edited in the UI."""

    def __init__(self, hass: HomeAssistant, watcher: Watcher) -> None:
        super().__init__(hass, URL_PATH, {"mode": MODE_YAML, "title": TITLE, "icon": ICON, "show_in_sidebar": True, "require_admin": False})
        self._watcher = watcher
        # What open browsers were last told about, or None if not all of them have listened, and when that was.
        self._built: dict[str, Any] | None = self._build()
        self._told = float("-inf")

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
            self._tell()

    @callback
    def async_refresh_now(self) -> bool:
        """The same without a delay, if that is of use: not if the browsers have only just been told of another change. Returns whether they were told of this one. Those that have loaded the page a moment ago ignore it, so async_refresh() has to follow."""
        if self.hass.loop.time() - self._told < REFRESH_COOLDOWN or self._build() == self._built:
            return False
        self._built = None
        self._tell()
        return True

    @callback
    def _tell(self) -> None:
        self._told = self.hass.loop.time()
        self._config_updated()

    def _build(self) -> dict[str, Any]:
        primary, radio, copy = self._watcher.primary, self._watcher.radio, self._watcher.zigbee
        zigbee = ZigbeeView(bool(radio and radio.holding), self._watcher.zigbee_problem, bool(radio and radio.given_up), copy.made if copy else None)
        return build(self.hass, self._watcher.shown, primary.name if primary else "", status=self._watcher.visible_status, since=self._watcher.since, zigbee=zigbee)


@callback
def async_setup_dashboard(hass: HomeAssistant, entry: LifeboatConfigEntry) -> None:
    """Add the page to the sidebar, and keep it current until the entry is unloaded."""
    dashboards = hass.data[LOVELACE_DATA].dashboards
    if URL_PATH in dashboards or frontend.async_panel_exists(hass, URL_PATH):
        _LOGGER.warning("%s is already in use, so the Lifeboat page is not added", DASHBOARD_PATH)
        return
    watcher = entry.runtime_data
    dashboard = LifeboatDashboard(hass, watcher)
    debouncer = Debouncer(hass, _LOGGER, cooldown=REFRESH_COOLDOWN, immediate=False, function=dashboard.async_refresh)
    entry.async_on_unload(debouncer.async_shutdown)

    @callback
    def changed(_event: Event | None = None) -> None:
        debouncer.async_schedule_call()

    @callback
    def entry_changed(_change: ConfigEntryChange, changed_entry: ConfigEntry) -> None:
        """List the Zigbee devices instead of offering them as soon as ZHA begins to stop. A second later they are gone, and a tile would only say that there is no such entity."""
        if changed_entry.domain == ZIGBEE and _is_disabled(changed_entry):
            if dashboard.async_refresh_now():
                # The next one has to come after the time in which browsers ignore it.
                debouncer.async_cancel()
            debouncer.async_schedule_call()

    @callback
    def appears_or_disappears(data: dict[str, Any]) -> bool:
        # Nearly every state change is neither, so that is ruled out before the list is searched. For ZHA, a restored state is none.
        old, new = data["old_state"], data["new_state"]
        return (old is None or new is None or _is_restored(old) is not _is_restored(new)) and data["entity_id"] in watcher.shown

    @callback
    def renamed(data: dict[str, Any]) -> bool:
        # A confirmation carries the name, which some entities have only in their state.
        old, new = data["old_state"], data["new_state"]
        return old is not None and new is not None and old.name != new.name and data["entity_id"] in watcher.shown

    for listen in (watcher.async_listen, watcher.async_listen_zigbee):
        entry.async_on_unload(listen(changed))
    for event_type in (ar.EVENT_AREA_REGISTRY_UPDATED, dr.EVENT_DEVICE_REGISTRY_UPDATED, er.EVENT_ENTITY_REGISTRY_UPDATED):
        entry.async_on_unload(hass.bus.async_listen(event_type, changed))
    for event_filter in (appears_or_disappears, renamed):
        entry.async_on_unload(hass.bus.async_listen(EVENT_STATE_CHANGED, changed, event_filter=event_filter))
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, entry_changed))
    # From midnight on, an outage that began before it is given with its day.
    entry.async_on_unload(async_track_time_change(hass, changed, hour=0, minute=0, second=0))

    stop_waiting: CALLBACK_TYPE | None = None

    @callback
    def wait_for_old_copy() -> None:
        """Rebuild the page when the copy of the Zigbee network that is here now has become old."""
        nonlocal stop_waiting
        if stop_waiting is not None:
            stop_waiting()
            stop_waiting = None
        if (copy := watcher.zigbee) is not None and (when := dt_util.utc_from_timestamp(copy.made) + OLD_AFTER) > dt_util.utcnow():
            stop_waiting = async_track_point_in_utc_time(hass, changed, when)

    wait_for_old_copy()
    entry.async_on_unload(watcher.async_listen_zigbee(wait_for_old_copy))
    entry.async_on_unload(lambda: stop_waiting and stop_waiting())

    # Last, so that there is no half of a page if anything fails.
    frontend.async_register_built_in_panel(hass, "lovelace", sidebar_title=TITLE, sidebar_icon=ICON, frontend_url_path=URL_PATH, config={"mode": MODE_YAML})
    dashboards[URL_PATH] = dashboard
    # Something else can take its place.
    watcher.has_page = lambda: dashboards.get(URL_PATH) is dashboard

    @callback
    def remove() -> None:
        frontend.async_remove_panel(hass, URL_PATH)
        dashboards.pop(URL_PATH)

    entry.async_on_unload(remove)
