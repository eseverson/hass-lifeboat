"""Make the standby's names, entity IDs and areas match the primary's: describe them there, apply them here."""

import logging
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Final

import probatio as vol
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.hass_dict import HassKey

from .matter import async_fabric_id, async_is_other_device
from .plan import ENTRY_KINDS, Adopted, Kind, Target, paired_entities

_LOGGER = logging.getLogger(__name__)

# A Matter unique ID starts with the controller's fabric and its node ID for the device, both of which differ between the two instances.
_MATTER_UNIQUE_ID: Final = re.compile(r"([0-9A-Fa-f]{16})-([0-9A-Fa-f]{16})-(.+)")

_KINDS: Final = frozenset(Kind) - {Kind.UNSUPPORTED}

# What could not be applied and has been logged, so that it is not logged on every description.
_REPORTED: HassKey[set[tuple[str, str]]] = HassKey("lifeboat_reported")


def _optional(kind: Any) -> vol.Any:
    return vol.Any(kind, None)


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
def async_describe(hass: HomeAssistant, targets: list[Target], adopted: dict[str, Adopted]) -> dict[str, list[dict[str, Any]]]:
    """What the standby holds of the targets, as lifeboat/describe takes it: by target, one item for each of its devices."""
    entities, devices, areas = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)

    def area_name(area_id: str | None) -> str | None:
        return areas.async_get_area(area_id).name if area_id else None

    def describe_entity(entry: er.RegistryEntry, shown: tuple[str, ...]) -> dict[str, Any]:
        described = {"key": entity_key(entry.platform, entry.unique_id), "platform": entry.platform, "entity_id": entry.entity_id, "name": entry.name, "icon": entry.icon, "show": entry.entity_id in shown}
        if entry.area_id:
            described["area"] = area_name(entry.area_id)
        return described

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
                    "name": (device.name_by_user or device.name) if device else None,
                    "area": area_name(dr.async_get_effective_area_id(hass, device)) if device else None,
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
def async_apply(hass: HomeAssistant, items: list[Any], shown: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Name what is here as the primary describes it. Returns the entity IDs to show, and the primary's IDs of the entities that are missing, and of those that only stay shown because Matter is still starting."""
    entities, fabric = er.async_get(hass), async_fabric_id(hass)
    matter = _matter_entities(entities, fabric, shown)
    applied = _Applied()
    for item in items:
        try:
            _apply_item(hass, _DEVICE(item), fabric, matter, applied)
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


def _apply_item(hass: HomeAssistant, item: dict[str, Any], fabric: str | None, matter: dict[tuple[str, int, str], er.RegistryEntry], applied: _Applied) -> None:
    if (kind := item["kind"]) not in _KINDS:
        applied.failed += _described_ids(item)
        if _unreported(hass, "kind", kind):
            _LOGGER.warning("The primary describes devices of the kind %s, which this version does not know", kind)
        return
    node = int(item["standby_ref"][0]) if kind == Kind.MATTER else None
    # Another device under that node ID must not get these names. While Matter is starting, nothing gets any.
    if node is not None and fabric is not None and async_is_other_device(hass, node, item["vendor_id"], item["product_id"], item["serial_number"], item["unique_id"]):
        matter = {}
    device_ids: dict[str, None] = {}
    for described in item["entities"]:
        try:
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
