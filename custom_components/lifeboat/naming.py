"""Make the standby's names, entity IDs and areas match the primary's: describe them there, apply them here."""

import logging
import re
from typing import Any, Final

import probatio as vol
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.hass_dict import HassKey

from .plan import Adopted, Kind, Target, paired_entities

_LOGGER = logging.getLogger(__name__)

# A Matter unique ID starts with the controller's fabric and its node ID for the device, both of which differ between the two instances.
_MATTER_UNIQUE_ID: Final = re.compile(r"[0-9A-Fa-f]{16}-([0-9A-Fa-f]{16})-(.+)")

# The taken entity IDs already reported.
_REPORTED: HassKey[set[tuple[str, str]]] = HassKey("lifeboat_taken_ids")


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


def entity_key(platform: str, unique_id: str) -> str:
    """What identifies an entity of a device on both instances."""
    if platform == Kind.MATTER and (match := _MATTER_UNIQUE_ID.fullmatch(unique_id)):
        return match[2]
    return unique_id


# On the primary.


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


@callback
def async_apply(hass: HomeAssistant, items: list[Any]) -> tuple[list[str], list[str]]:
    """Name what is here as the primary describes it. Returns the entity IDs to show, and the primary's IDs of the entities that are not here."""
    entities = er.async_get(hass)
    matter = _matter_entities(entities)
    missing: list[str] = []
    # The registry IDs of the entities to show, which renaming does not change.
    shown: list[str] = []
    # The entity ID each entity is to have, by registry ID.
    renames: dict[str, str] = {}
    for item in items:
        try:
            _apply_item(hass, _DEVICE(item), matter, missing, shown, renames)
        # Whatever is wrong with one item must not keep the others from being applied.
        except Exception:
            _LOGGER.exception("Could not apply a device the primary described")
    _rename(hass, renames)
    return [entities.entities.get_entry(registry_id).entity_id for registry_id in shown], missing


def _matter_entities(entities: er.EntityRegistry) -> dict[tuple[str, int, str], er.RegistryEntry]:
    """This instance's Matter entities by domain, node and key."""
    found = {}
    for entry in entities.entities.values():
        if entry.platform == Kind.MATTER and (match := _MATTER_UNIQUE_ID.fullmatch(entry.unique_id)):
            found[entry.domain, int(match[1], 16), match[2]] = entry
    return found


def _apply_item(hass: HomeAssistant, item: dict[str, Any], matter: dict[tuple[str, int, str], er.RegistryEntry], missing: list[str], shown: list[str], renames: dict[str, str]) -> None:
    entities = er.async_get(hass)
    kind = Kind(item["kind"])
    node = int(item["standby_ref"][0]) if kind is Kind.MATTER else None
    device_ids: dict[str, None] = {}
    for described in map(_ENTITY, item["entities"]):
        domain = split_entity_id(described["entity_id"])[0]
        if kind is Kind.MATTER:
            entry = matter.get((domain, node, described["key"]))
        else:
            entry = entities.async_get(entities.async_get_entity_id(domain, kind, described["key"]) or "")
        if entry is None:
            missing.append(described["entity_id"])
            continue
        entities.async_update_entity(entry.entity_id, name=described["name"], icon=described["icon"], area_id=_area_id(hass, described["area"]))
        renames[entry.id] = described["entity_id"]
        if described["show"]:
            shown.append(entry.id)
        if entry.device_id:
            device_ids[entry.device_id] = None
    for device_id in device_ids:
        _apply_device(hass, device_id, item["name"], item["area"])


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
        if (registry_id, wanted) not in reported:
            reported.add((registry_id, wanted))
            _LOGGER.warning("%s cannot be renamed to %s, which is taken here or not a valid ID", entities.entities.get_entry(registry_id).entity_id, wanted)
