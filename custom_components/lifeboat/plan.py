"""Which labeled devices exist, how each can be shared with the standby, and what has to change. Decides only; changes nothing."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import IntegrationNotLoaded, async_get_loaded_integration


class Kind(StrEnum):
    """How a device can be shared, best first."""

    MATTER = auto()
    MQTT = auto()
    WLED = auto()
    ESPHOME = auto()
    UNSUPPORTED = auto()


@dataclass(frozen=True)
class Target:
    """A labeled device. For a labeled entity that has no device, device_id holds the entity ID."""

    device_id: str
    kind: Kind
    entity_ids: tuple[str, ...]
    reason: str | None


@dataclass(frozen=True)
class Adopted:
    """What the standby already holds for a device."""

    kind: Kind
    standby_ref: list[str]
    fabric_index: int | None = None
    fabric_label: str | None = None


class SlotDecision(StrEnum):
    """Whether a Matter device has room for another controller."""

    OK = auto()
    LAST = auto()
    FULL = auto()


@dataclass(frozen=True)
class Changes:
    adopt: list[Target]
    release: list[str]


CONTROL_DOMAINS: Final = frozenset({"light", "lock", "switch", "cover", "fan", "climate", "button", "valve"})

REASON_BLUETOOTH_PROXY: Final = "Bluetooth proxy: a second connection could take Bluetooth away from this server"
REASON_HELPER: Final = "Helper: label the underlying device instead"
REASON_NO_ENTITIES: Final = "No entity that can be controlled"

# The Matter integration identifies a device as deviceid_<fabric>-<node>-<part>, and a node's own device has this part.
_MATTER_PREFIX: Final = "deviceid_"
_MATTER_NODE_PART: Final = "MatterNodeDevice"

# The standby connects to these per config entry, sub-devices and all.
_PAIRED_PER_ENTRY: Final = frozenset({"esphome", "wled"})


def find_targets(hass: HomeAssistant, label: str) -> list[Target]:
    """Every device carrying the label itself or through an entity, sorted by device ID."""
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    selected: dict[str, dict[str, er.RegistryEntry]] = {}
    without_device: list[er.RegistryEntry] = []

    for labeled in dr.async_entries_for_label(devices, label):
        # As in service calls, a label on a device covers its child devices.
        for device in (labeled, *dr.async_entries_for_parent_device(devices, labeled.id)):
            if labeled.disabled or device.disabled:
                continue
            chosen = selected.setdefault(_paired_device_id(hass, device), {})
            chosen.update((entry.entity_id, entry) for entry in er.async_entries_for_device(entities, device.id) if _is_control(entry))

    for entry in er.async_entries_for_label(entities, label):
        if entry.disabled:
            continue
        if entry.device_id is None:
            without_device.append(entry)
        elif (device := devices.async_get(entry.device_id)) is not None and not device.disabled:
            selected.setdefault(_paired_device_id(hass, device), {})[entry.entity_id] = entry

    targets = [_classify(hass, device_id, list(chosen.values()), _paired_entities(hass, device_id)) for device_id, chosen in selected.items()]
    targets += [_without_device(hass, entry) for entry in without_device]
    return sorted(targets, key=lambda target: target.device_id)


def slots(used: int, supported: int) -> SlotDecision:
    free = supported - used
    if free > 1:
        return SlotDecision.OK
    return SlotDecision.LAST if free == 1 else SlotDecision.FULL


def diff(targets: list[Target], adopted: Mapping[str, Adopted]) -> Changes:
    """What to adopt and release. A device whose kind changed is both."""
    wanted = {target.device_id: target for target in targets if target.kind is not Kind.UNSUPPORTED}
    return Changes(
        adopt=[target for device_id, target in wanted.items() if device_id not in adopted or adopted[device_id].kind is not target.kind],
        release=sorted(device_id for device_id, held in adopted.items() if device_id not in wanted or wanted[device_id].kind is not held.kind),
    )


def _is_control(entry: er.RegistryEntry) -> bool:
    """Whether labeling the device is enough to pick this entity."""
    return entry.entity_category is None and entry.domain in CONTROL_DOMAINS


def _matter_node(device: dr.AnyDeviceEntry) -> str | None:
    """The identifier prefix shared by every device of the Matter node this device is part of."""
    for domain, value in device.identifiers:
        if domain == "matter" and value.startswith(_MATTER_PREFIX):
            fabric, node, *_ = value.split("-")
            return f"{fabric}-{node}-"
    return None


def _paired_per_entry(hass: HomeAssistant, device: dr.AnyDeviceEntry) -> bool:
    entry = hass.config_entries.async_get_entry(device.config_entry_id)
    return entry is not None and entry.domain in _PAIRED_PER_ENTRY


def _main_device_id(devices: dr.DeviceRegistry, config_entry_id: str) -> str:
    """The device of a config entry that is not linked via another device of the same entry."""
    members = dr.async_entries_for_config_entry(devices, config_entry_id)
    ids = {device.id for device in members}
    return min(device.id for device in members if device.via_device_id not in ids)


def _paired_device_id(hass: HomeAssistant, device: dr.AnyDeviceEntry) -> str:
    """The device that stands for everything paired together with this one."""
    devices = dr.async_get(hass)
    if isinstance(device, dr.ChildDeviceEntry):
        device = devices.async_get(device.parent_device_id)
    if _paired_per_entry(hass, device):
        return _main_device_id(devices, device.config_entry_id)
    if (node := _matter_node(device)) is not None:
        top = devices.async_get_device_by_identifier(("matter", f"{node}{_MATTER_NODE_PART}"), device.config_entry_id)
        if top is not None:
            return top.id
    return device.id


def _paired_entities(hass: HomeAssistant, device_id: str) -> list[er.RegistryEntry]:
    """Every enabled entity of everything paired together under this device."""
    devices = dr.async_get(hass)
    top = devices.async_get(device_id)
    members = [top]
    if _paired_per_entry(hass, top):
        members = dr.async_entries_for_config_entry(devices, top.config_entry_id)
    elif (node := _matter_node(top)) is not None:
        members = [device for device in dr.async_entries_for_config_entry(devices, top.config_entry_id) if _matter_node(device) == node]
    ids = [device.id for member in members for device in (member, *dr.async_entries_for_parent_device(devices, member.id))]
    return [entry for member_id in ids for entry in er.async_entries_for_device(er.async_get(hass), member_id)]


def _is_helper(hass: HomeAssistant, platform: str) -> bool:
    """Whether the integration declares itself a helper, which covers both config entry and YAML helpers."""
    try:
        return async_get_loaded_integration(hass, platform).integration_type == "helper"
    except IntegrationNotLoaded:
        return False


def _best_kind(entries: Iterable[er.RegistryEntry]) -> Kind | None:
    platforms = {entry.platform for entry in entries}
    return next((kind for kind in Kind if kind in platforms), None)


def _classify(hass: HomeAssistant, device_id: str, selected: list[er.RegistryEntry], paired: list[er.RegistryEntry]) -> Target:
    """Pick the kind for a device from its selected entities, falling back to all it has."""

    def unsupported(entries: list[er.RegistryEntry], reason: str) -> Target:
        return Target(device_id, Kind.UNSUPPORTED, _entity_ids(entries), reason)

    if not selected:
        return unsupported([], REASON_NO_ENTITIES)
    if not (real := [entry for entry in selected if not _is_helper(hass, entry.platform)]):
        return unsupported(selected, REASON_HELPER)

    usable = real
    if (kind := _best_kind(real)) is None and (kind := _best_kind(paired)) is not None:
        # Only the kind's own entities will exist on the standby, so take the ones that do the same job there.
        wanted = {(entry.device_id, entry.domain) for entry in real}
        usable = [entry for entry in paired if _is_control(entry) and (entry.device_id, entry.domain) in wanted]
    if not (provided := [entry for entry in usable if entry.platform == kind]):
        return unsupported(real, f"{min(entry.platform for entry in real)} devices are not supported")

    if kind is Kind.ESPHOME and _is_bluetooth_proxy(hass, provided):
        return unsupported(provided, REASON_BLUETOOTH_PROXY)
    return Target(device_id, kind, _entity_ids(provided), None)


def _without_device(hass: HomeAssistant, entry: er.RegistryEntry) -> Target:
    # Discovery creates it on the standby too, and the coverage test reports it if not.
    if entry.platform == "mqtt":
        return Target(entry.entity_id, Kind.MQTT, (entry.entity_id,), None)
    reason = REASON_HELPER if _is_helper(hass, entry.platform) else f"{entry.platform} devices are not supported"
    return Target(entry.entity_id, Kind.UNSUPPORTED, (entry.entity_id,), reason)


def _is_bluetooth_proxy(hass: HomeAssistant, entries: list[er.RegistryEntry]) -> bool:
    sources = {entry.data.get("source_config_entry_id") for entry in hass.config_entries.async_entries("bluetooth")}
    return any(entry.config_entry_id in sources for entry in entries)


def _entity_ids(entries: list[er.RegistryEntry]) -> tuple[str, ...]:
    return tuple(sorted(entry.entity_id for entry in entries))
