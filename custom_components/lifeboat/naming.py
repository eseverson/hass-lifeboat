"""Make the standby's names, entity IDs and areas match the primary's: describe them there, apply them here."""

import logging
import re
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Final

import probatio as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.hass_dict import HassKey

from .matter import async_fabric_id, async_is_other_device
from .plan import ENTRY_KINDS, Adopted, Kind, Target, effective_class, paired_entities

_LOGGER = logging.getLogger(__name__)

# A Matter unique ID starts with the controller's fabric and its node ID for the device, both of which differ between the two instances.
_MATTER_UNIQUE_ID: Final = re.compile(r"([0-9A-Fa-f]{16})-([0-9A-Fa-f]{16})-(.+)")

_KINDS: Final = frozenset(Kind) - {Kind.UNSUPPORTED}

# What could not be applied and has been logged, so that it is not logged on every description.
_REPORTED: HassKey[set[tuple[str, str]]] = HassKey("lifeboat_reported")


def _optional(kind: Any) -> vol.Any:
    return vol.Any(kind, None)


# An identifier or a connection of a device, which JSON turns into a list.
_PAIR: Final = vol.All([str], vol.Length(min=2, max=2), vol.Coerce(tuple))

# What the registry has about a Zigbee device, for the standby to register it.
_REGISTERED: Final = {
    vol.Optional("identifiers", default=list): [_PAIR],
    vol.Optional("connections", default=list): [_PAIR],
    vol.Optional("manufacturer", default=None): _optional(str),
    vol.Optional("model", default=None): _optional(str),
}

# Unknown fields are ignored and optional ones default: the primary may be months older or newer.
_DEVICE: Final = vol.Schema(
    {
        vol.Required("kind"): str,
        vol.Required("standby_ref"): [str],
        vol.Optional("name", default=None): _optional(str),
        vol.Optional("area", default=None): _optional(str),
        vol.Required("entities"): list,
        # What tells a Matter device from others, as lifeboat/release_matter takes it.
        vol.Optional("vendor_id", default=None): _optional(int),
        vol.Optional("product_id", default=None): _optional(int),
        vol.Optional("serial_number", default=None): _optional(str),
        vol.Optional("unique_id", default=None): _optional(str),
        **_REGISTERED,
        vol.Optional("parent", default=None): _optional(vol.Schema({**_REGISTERED, vol.Optional("name", default=None): _optional(str), vol.Optional("area", default=None): _optional(str)}, extra=vol.ALLOW_EXTRA)),
    },
    extra=vol.ALLOW_EXTRA,
)
_ENTITY: Final = vol.Schema(
    {
        vol.Required("key"): str,
        vol.Required("entity_id"): str,
        vol.Optional("name", default=None): _optional(str),
        vol.Optional("icon", default=None): _optional(str),
        vol.Optional("area", default=None): _optional(str),
        vol.Optional("show", default=False): bool,
        # Only of binary sensors. If it is left out, the primary is too old to say it.
        vol.Optional("device_class"): _optional(str),
        # For the standby to register an entity of a Zigbee device.
        vol.Optional("original_name", default=None): _optional(str),
        vol.Optional("original_device_class", default=None): _optional(str),
        vol.Optional("has_entity_name", default=False): bool,
        vol.Optional("entity_category", default=None): _optional(str),
    },
    extra=vol.ALLOW_EXTRA,
)
_HELD: Final = vol.Schema({vol.Required("kind"): str, vol.Required("standby_ref"): [str]}, extra=vol.ALLOW_EXTRA)


def entity_key(platform: str, unique_id: str) -> str:
    """What identifies an entity of a device on both instances."""
    if platform == Kind.MATTER and (match := _MATTER_UNIQUE_ID.fullmatch(unique_id)):
        return match[3]
    return unique_id


# On the primary.


@callback
def async_name(hass: HomeAssistant, device_id: str) -> str:
    """What the user calls a target, which is a device or an entity without one."""
    if (entry := er.async_get(hass).async_get(device_id)) is not None:
        return er.async_get_full_entity_name(hass, entry) or device_id
    device = dr.async_get(hass).async_get(device_id)
    return (device and (device.name_by_user or device.name)) or device_id


@callback
def async_area(hass: HomeAssistant, device_id: str) -> str | None:
    """The name of the area where a target is, which is a device or an entity without one."""
    if (entry := er.async_get(hass).async_get(device_id)) is not None:
        area_id = er.async_get_effective_area_id(hass, entry)
    else:
        device = dr.async_get(hass).async_get(device_id)
        area_id = dr.async_get_effective_area_id(hass, device) if device else None
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    return area.name if area else None


def told_apart(devices: Collection[tuple[str, str | None]]) -> list[str]:
    """The names of devices that are listed together, given with their areas. The area is added where a name alone does not tell which device is meant."""
    times = Counter(name for name, _ in devices)
    return [f"{name} ({area})" if area and times[name] > 1 else name for name, area in devices]


@callback
def async_describe(hass: HomeAssistant, targets: list[Target], adopted: dict[str, Adopted]) -> dict[str, list[dict[str, Any]]]:
    """What the standby holds of the targets, as lifeboat/describe takes it: by target, one item for each of its devices."""
    entities, devices, areas = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)

    def area_name(area_id: str | None) -> str | None:
        return areas.async_get_area(area_id).name if area_id else None

    def name_and_area(device: dr.AnyDeviceEntry | None) -> dict[str, str | None]:
        if device is None:
            return {"name": None, "area": None}
        return {"name": device.name_by_user or device.name, "area": area_name(dr.async_get_effective_area_id(hass, device))}

    def describe_entity(entry: er.RegistryEntry, shown: tuple[str, ...]) -> dict[str, Any]:
        described = {"key": entity_key(entry.platform, entry.unique_id), "platform": entry.platform, "entity_id": entry.entity_id, "name": entry.name, "icon": entry.icon, "show": entry.entity_id in shown}
        if entry.area_id:
            described["area"] = area_name(entry.area_id)
        if entry.domain == Platform.BINARY_SENSOR:
            # Whether the standby announces it in an outage depends on this.
            described["device_class"] = effective_class(entry)
        if entry.platform == Kind.ZHA:
            described |= {name: getattr(entry, name) for name in ("original_name", "original_device_class", "has_entity_name", "entity_category")}
        return described

    def describe_device(device: dr.AnyDeviceEntry) -> dict[str, Any]:
        """What else the standby needs to register a Zigbee device."""
        described: dict[str, Any] = {"identifiers": sorted(map(list, device.identifiers))}
        if not isinstance(device, dr.ChildDeviceEntry):
            return {**described, "connections": sorted(map(list, device.connections)), "manufacturer": device.manufacturer, "model": device.model}
        parent = devices.async_get(device.parent_device_id)
        return {**described, "parent": {**name_and_area(parent), **describe_device(parent)}}

    described: dict[str, list[dict[str, Any]]] = {}
    for target in targets:
        if (held := adopted.get(target.device_id)) is None or held.kind is not target.kind:
            continue
        # A target is a device, or an entity without one.
        entries = [entry] if (entry := entities.async_get(target.device_id)) else paired_entities(hass, target.device_id)
        by_device: dict[str | None, list[er.RegistryEntry]] = {}
        for entry in sorted(entries, key=lambda entry: entry.entity_id):
            if entry.platform == held.kind:
                by_device.setdefault(entry.device_id, []).append(entry)
        items = []
        for device_id, members in by_device.items():
            device = devices.async_get(device_id) if device_id else None
            items.append(
                {
                    "kind": held.kind.value,
                    "standby_ref": held.standby_ref,
                    **(held.identity or {}),
                    **name_and_area(device),
                    **(describe_device(device) if device and held.kind is Kind.ZHA else {}),
                    "entities": [describe_entity(entry, target.entity_ids) for entry in members],
                }
            )
        if items:
            described[target.device_id] = sorted(items, key=_order)
    # The page lists the entities in the order sent.
    return dict(sorted(described.items(), key=lambda group: _order(group[1][0])))


def _order(item: dict[str, Any]) -> tuple[str, str]:
    return (item["name"] or "").casefold(), item["entities"][0]["entity_id"]


# On the standby.


@dataclass
class _Applied:
    """What has come of a description so far."""

    # The registry IDs of the entities to show, which renaming does not change.
    shown: list[str] = field(default_factory=list)
    # The entity ID each entity is to have, by registry ID.
    renames: dict[str, str] = field(default_factory=dict)
    # The primary's IDs of the entities that are not here.
    missing: list[str] = field(default_factory=list)
    # Those of the entities that stay shown although it cannot be told whether they are still here.
    unchecked: list[str] = field(default_factory=list)
    # Those of the entities that could not be applied.
    failed: list[str] = field(default_factory=list)


@callback
def async_apply(hass: HomeAssistant, items: list[Any], shown: list[str], zigbee: ConfigEntry | None = None) -> tuple[list[str], list[str], list[str]]:
    """Name what is here as the primary describes it. What is not here yet of the Zigbee devices is registered for the given entry. Returns the entity IDs to show, and the primary's IDs of the entities that are missing, and of those that only stay shown because Matter is still starting."""
    entities, fabric = er.async_get(hass), async_fabric_id(hass)
    matter = _matter_entities(entities, fabric, shown)
    applied = _Applied()
    for item in items:
        try:
            _apply_item(hass, _DEVICE(item), fabric, matter, applied, zigbee)
        # Whatever is wrong with one item must not keep the others from being applied.
        except Exception:
            applied.failed += _described_ids(item)
            if _unreported(hass, "device", repr(item)):
                _LOGGER.exception("Could not apply a device the primary described")
    _rename(hass, applied.renames)
    # A device can fail after its entities have been applied.
    done = {*applied.renames.values(), *applied.unchecked, *applied.missing}
    missing = [*applied.missing, *(entity_id for entity_id in applied.failed if entity_id not in done)]
    return [entities.entities.get_entry(registry_id).entity_id for registry_id in applied.shown], missing, applied.unchecked


def _described_ids(item: Any) -> list[str]:
    """The entity IDs in something the primary described, as far as they can be read."""
    entities = item.get("entities") if isinstance(item, dict) else None
    if not isinstance(entities, list):
        return []
    return [entity["entity_id"] for entity in entities if isinstance(entity, dict) and isinstance(entity.get("entity_id"), str)]


@callback
def async_still_shown(hass: HomeAssistant, held: list[Any], shown: list[str]) -> list[str]:
    """Those of the shown entities that belong to a device the primary did not describe but has not taken back either."""
    refs: dict[str, set[str]] = {}
    for item in held:
        try:
            found = _HELD(item)
        except vol.Invalid:
            if _unreported(hass, "held", repr(item)):
                _LOGGER.warning("The primary holds on to a device in a form that this version does not know")
            continue
        refs.setdefault(found["kind"], set()).update(found["standby_ref"])
    entities, fabric = er.async_get(hass), async_fabric_id(hass)
    return [entity_id for entity_id in shown if (entry := entities.async_get(entity_id)) and _belongs(entry, refs.get(entry.platform, set()), fabric)]


@callback
def async_entities_of(hass: HomeAssistant, kind: str, refs: Collection[str]) -> list[er.RegistryEntry]:
    """What this instance has of a device that the primary refers to like this."""
    fabric = async_fabric_id(hass)
    return sorted((entry for entry in er.async_get(hass).entities.values() if entry.platform == kind and _belongs(entry, refs, fabric)), key=lambda entry: entry.entity_id)


@callback
def async_stays_disabled(hass: HomeAssistant, entry: er.RegistryEntry) -> bool:
    """Whether an entity would not work either once its config entry is enabled, because it or its device is disabled for another reason."""
    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id else None
    return entry.disabled_by not in (None, er.RegistryEntryDisabler.CONFIG_ENTRY) or (device is not None and device.disabled_by not in (None, dr.DeviceEntryDisabler.CONFIG_ENTRY))


def _belongs(entry: er.RegistryEntry, refs: Collection[str], fabric: str | None) -> bool:
    """Whether an entity of this instance is of a device that the primary refers to like this. Without a fabric, Matter is not running and only the node counts."""
    if entry.platform in ENTRY_KINDS:
        return entry.config_entry_id in refs
    if entry.platform != Kind.MATTER:
        return entry.unique_id in refs
    match = _MATTER_UNIQUE_ID.fullmatch(entry.unique_id)
    return match is not None and str(int(match[2], 16)) in refs and fabric in (None, match[1].upper())


def _unreported(hass: HomeAssistant, what: str, which: str) -> bool:
    """Whether this has not been logged yet. From now on it counts as logged."""
    reported = hass.data.setdefault(_REPORTED, set())
    if (what, which) in reported:
        return False
    reported.add((what, which))
    return True


def _matter_entities(entities: er.EntityRegistry, fabric: str | None, shown: list[str]) -> dict[tuple[str, int, str], er.RegistryEntry]:
    """This instance's Matter entities by domain, node and key. The registry can still hold those of an earlier fabric, with the same node IDs. While the current one is unknown, only what is shown counts."""
    found = {}
    for entry in entities.entities.values():
        if entry.platform != Kind.MATTER or (match := _MATTER_UNIQUE_ID.fullmatch(entry.unique_id)) is None:
            continue
        if match[1].upper() == fabric or (fabric is None and entry.entity_id in shown):
            found[entry.domain, int(match[2], 16), match[3]] = entry
    return found


def _apply_item(hass: HomeAssistant, item: dict[str, Any], fabric: str | None, matter: dict[tuple[str, int, str], er.RegistryEntry], applied: _Applied, zigbee: ConfigEntry | None) -> None:
    if (kind := item["kind"]) not in _KINDS:
        applied.failed += _described_ids(item)
        if _unreported(hass, "kind", kind):
            _LOGGER.warning("The primary describes devices of the kind %s, which this version does not know", kind)
        return
    node = int(item["standby_ref"][0]) if kind == Kind.MATTER else None
    # Another device under that node ID must not get these names. While Matter is starting, nothing gets any.
    if node is not None and fabric is not None and async_is_other_device(hass, node, item["vendor_id"], item["product_id"], item["serial_number"], item["unique_id"]):
        matter = {}
    registered_id = _register_device(hass, zigbee, item) if kind == Kind.ZHA and zigbee is not None else None
    device_ids: dict[str, None] = {}
    for described in item["entities"]:
        try:
            if registered_id is not None:
                _register_entity(hass, zigbee, registered_id, _ENTITY(described))
            entry = _apply_entity(hass, kind, node, _ENTITY(described), fabric, matter, applied)
        # One entity must not cost its device the name, the area and the other entities.
        except Exception:
            applied.failed += _described_ids({"entities": [described]})
            if _unreported(hass, "entity", repr(described)):
                _LOGGER.exception("Could not apply an entity the primary described")
            continue
        if entry and entry.device_id:
            device_ids[entry.device_id] = None
    for device_id in device_ids:
        _apply_device(hass, device_id, item["name"], item["area"])


def _register_device(hass: HomeAssistant, entry: ConfigEntry, described: dict[str, Any]) -> str:
    """The ID of a device of an integration that does not run here, registered if it is new. The integration goes on with it once it does run."""
    devices, identifiers = dr.async_get(hass), set(described["identifiers"])
    is_child = described.get("parent") is not None
    find = devices.async_get_child_device_by_identifier if is_child else devices.async_get_device_by_identifier
    # What is here already may be newer.
    if (device := next((device for identifier in identifiers if (device := find(identifier, entry.entry_id))), None)) is not None:
        return device.id
    if is_child:
        parent = described["parent"]
        parent_id = _register_device(hass, entry, parent)
        # It may have no entity, and then nothing else names it.
        _apply_device(hass, parent_id, parent["name"], parent["area"])
        return devices.async_get_or_create_child(config_entry_id=entry.entry_id, identifiers=identifiers, parent_device_id=parent_id).id
    device = devices.async_get_or_create(config_entry_id=entry.entry_id, identifiers=identifiers, connections=set(described["connections"]), manufacturer=described["manufacturer"], model=described["model"])
    return device.id


def _register_entity(hass: HomeAssistant, entry: ConfigEntry, device_id: str, described: dict[str, Any]) -> None:
    """Register an entity of an integration that does not run here, unless it is here already."""
    entities = er.async_get(hass)
    domain, object_id = split_entity_id(described["entity_id"])
    if entities.async_get_entity_id(domain, entry.domain, described["key"]) is not None:
        return
    entities.async_get_or_create(
        domain,
        entry.domain,
        described["key"],
        suggested_object_id=object_id,
        config_entry=entry,
        device_id=device_id,
        original_name=described["original_name"],
        original_device_class=described["original_device_class"],
        has_entity_name=described["has_entity_name"],
        entity_category=next((category for category in EntityCategory if category == described["entity_category"]), None),
    )


def _apply_entity(
    hass: HomeAssistant, kind: str, node: int | None, described: dict[str, Any], fabric: str | None, matter: dict[tuple[str, int, str], er.RegistryEntry], applied: _Applied
) -> er.RegistryEntry | None:
    """Name one entity and note what else is to happen with it. None if it is not here, or stays as it is."""
    entities = er.async_get(hass)
    domain = split_entity_id(described["entity_id"])[0]
    if kind == Kind.MATTER:
        entry = matter.get((domain, node, described["key"]))
    else:
        entry = entities.async_get(entities.async_get_entity_id(domain, kind, described["key"]) or "")
    if entry is None:
        applied.missing.append(described["entity_id"])
        return None
    if kind == Kind.MATTER and fabric is None:
        # The primary may be gone before Matter is up, so the page must not lose the device over that.
        if described["show"]:
            applied.shown.append(entry.id)
            applied.unchecked.append(described["entity_id"])
        return None
    changes: dict[str, Any] = {"name": described["name"], "icon": described["icon"], "area_id": _area_id(hass, described["area"])}
    if "device_class" in described and described["device_class"] != effective_class(entry):
        changes["device_class"] = None if described["device_class"] == entry.original_device_class else described["device_class"]
    # The page is to offer it. Home Assistant then reloads the config entry by itself; what a user disabled stays that way.
    if described["show"] and entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION:
        changes["disabled_by"] = None
    entities.async_update_entity(entry.entity_id, **changes)
    applied.renames[entry.id] = described["entity_id"]
    if described["show"]:
        applied.shown.append(entry.id)
    return entry


def _apply_device(hass: HomeAssistant, device_id: str, name: str | None, area: str | None) -> None:
    devices = dr.async_get(hass)
    device = devices.async_get(device_id)
    changes: dict[str, Any] = {"area_id": _area_id(hass, area)}
    if name is not None and name != (device.name_by_user or device.name):
        changes["name_by_user"] = name
    update = devices.async_update_child_device if isinstance(device, dr.ChildDeviceEntry) else devices.async_update_device
    update(device_id, **changes)


def _area_id(hass: HomeAssistant, name: str | None) -> str | None:
    """The area of that name, created if there is none."""
    return ar.async_get(hass).async_get_or_create(name).id if name else None


def _rename(hass: HomeAssistant, renames: dict[str, str]) -> None:
    """Give the entities their IDs, repeating while one frees the ID another is to have."""
    entities = er.async_get(hass)
    reported = hass.data.setdefault(_REPORTED, set())
    pending = dict(renames)
    progressed = True
    while progressed:
        progressed = False
        for registry_id, wanted in list(pending.items()):
            entity_id = entities.entities.get_entry(registry_id).entity_id
            if entity_id != wanted:
                try:
                    entities.async_update_entity(entity_id, new_entity_id=wanted)
                # Another entity has the ID.
                except ValueError:
                    continue
            del pending[registry_id]
            reported.discard((registry_id, wanted))
            progressed = True
    for registry_id, wanted in pending.items():
        if _unreported(hass, registry_id, wanted):
            _LOGGER.warning("%s cannot be renamed to %s, which is taken here or not a valid ID", entities.entities.get_entry(registry_id).entity_id, wanted)
