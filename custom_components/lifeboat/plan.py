"""Which labeled devices exist, how each can be shared with the standby, and what has to change. Decides only; changes nothing."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum, auto
from typing import Any, Final

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.loader import IntegrationNotLoaded, async_get_loaded_integration

from .const import SAFETY_CLASSES
from .entries import REASON_BLUETOOTH_PROXY, async_why_exclusive
from .homekit import async_why_not_shareable
from .matter import Pairings, async_node_of


class Kind(StrEnum):
    """How a device can be shared, best first."""

    MATTER = auto()
    MQTT = auto()
    WLED = auto()
    ESPHOME = auto()
    HOMEKIT = "homekit_controller"
    ZHA = auto()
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
    # What tells a Matter device from others. The node ID alone can mean another device on a standby that was restored from a backup.
    identity: dict[str, Any] | None = None
    # Set before the standby is told to release the device: from then on it may no longer hold it.
    releasing: bool = False
    # The ID by which a HomeKit accessory knows the standby.
    controller: str | None = None
    # What a later version has stored about it. It would miss that after a rollback to this one and back.
    unknown: dict[str, Any] = field(default_factory=dict)

    @property
    def is_unfinished(self) -> bool:
        """Whether the accessory may know the standby already, while the standby has nothing for it yet."""
        return self.kind is Kind.HOMEKIT and not self.standby_ref


@dataclass(frozen=True)
class Label:
    """The label that marks the devices. One that is created again gets the same ID, but no device has it yet."""

    # The name or ID in the configuration when the label was chosen.
    configured: str
    label_id: str
    created_at: str

    def is_same(self, other: Label | None) -> bool:
        return other is not None and (self.label_id, self.created_at) == (other.label_id, other.created_at)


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

REASON_HELPER: Final = "Helper: label the underlying device instead"
REASON_NO_ENTITIES: Final = "No entity that can be controlled"
REASON_DISABLED: Final = "Disabled on this server"
REASON_PART_MISSING: Final = "A part of it that had the label is missing. If that will not come back, give the device itself the label for a minute"

REASON_UNREADABLE: Final = "Its record is from a version of Lifeboat that this one cannot read: update Lifeboat on this server"

# Why the standby keeps a device that is no target any more.
KEPT_NOT_RUNNING: Final = "Still shared with the standby: its integration is not running on this server"
KEPT_DISABLED: Final = "Still shared with the standby: it is disabled on this server"
KEPT_LABEL_CHANGED: Final = "Still shared with the standby: confirm the new label in Repairs"
KEPT_NO_LABEL: Final = "Still shared with the standby: the label is missing, see Repairs"

# The last part of the identifier of a Matter node's own device.
_MATTER_NODE_PART: Final = "MatterNodeDevice"

_KIND_NAMES: Final = {Kind.MATTER: "Matter", Kind.MQTT: "MQTT", Kind.WLED: "WLED", Kind.ESPHOME: "ESPHome", Kind.HOMEKIT: "HomeKit", Kind.ZHA: "Zigbee"}

# The standby connects to these per config entry, sub-devices and all.
ENTRY_KINDS: Final = frozenset({Kind.ESPHOME, Kind.WLED, Kind.HOMEKIT})

# Those of them that it sets up with the integration's own flow. For HomeKit, that would take the setup code, and an accessory that nobody is paired with.
FLOW_KINDS: Final = frozenset({Kind.ESPHOME, Kind.WLED})


def find_label(hass: HomeAssistant, configured: str) -> str | None:
    """The ID of the configured label. The user enters a name; an ID works too, and still finds a label that was renamed."""
    labels = lr.async_get(hass)
    label = labels.async_get_label_by_name(configured) or labels.async_get_label(configured)
    return label.label_id if label else None


def choose_label(hass: HomeAssistant, configured: str, known: Label | None) -> Label | None:
    """The configured label. The known one stays the one for as long as it exists, whatever it and others are named by now."""
    labels = lr.async_get(hass)
    if known is not None and known.configured == configured:
        entry = labels.async_get_label(known.label_id)
        if entry is not None and entry.created_at.isoformat() == known.created_at:
            return known
    if (label_id := find_label(hass, configured)) is None:
        return None
    return Label(configured, label_id, labels.async_get_label(label_id).created_at.isoformat())


def find_targets(hass: HomeAssistant, label: str) -> list[Target]:
    """Every device carrying the label itself or through an entity, sorted by device ID."""
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    selected: dict[str, dict[str, er.RegistryEntry]] = {}
    without_device: list[er.RegistryEntry] = []
    direct: set[str] = set()

    for labeled in dr.async_entries_for_label(devices, label):
        # As in service calls, a label on a device covers its child devices.
        for device in (labeled, *dr.async_entries_for_parent_device(devices, labeled.id)):
            if labeled.disabled or device.disabled:
                continue
            chosen = selected.setdefault(_paired_device_id(hass, device), {})
            chosen.update((entry.entity_id, entry) for entry in er.async_entries_for_device(entities, device.id) if _is_picked(entry))

    for entry in er.async_entries_for_label(entities, label):
        if entry.disabled:
            continue
        if entry.device_id is None:
            without_device.append(entry)
        elif (device := devices.async_get(entry.device_id)) is not None and not device.disabled:
            direct.add(entry.entity_id)
            selected.setdefault(_paired_device_id(hass, device), {})[entry.entity_id] = entry

    targets = [target for device_id, chosen in selected.items() for target in _classify(hass, device_id, list(chosen.values()), direct, paired_entities(hass, device_id))]
    targets += [_without_device(hass, entry) for entry in without_device]
    return sorted(targets, key=lambda target: target.device_id)


def slots(used: int, supported: int) -> SlotDecision:
    free = supported - used
    if free > 1:
        return SlotDecision.OK
    return SlotDecision.LAST if free == 1 else SlotDecision.FULL


def find_pairing(pairings: Pairings, label: str) -> int | None:
    """The index of the one pairing with this label. None if several have it, or if it is this server's own."""
    found = [index for index, name in pairings.labels.items() if name == label]
    return found[0] if len(found) == 1 and found[0] != pairings.own else None


def may_remove(pairings: Pairings, held: Adopted) -> bool:
    """Whether the recorded pairing is still the standby's. Nothing is ever removed from a device without this: an index is reused, and removing the wrong one locks another controller out."""
    return bool(held.fabric_label) and held.fabric_index in pairings.labels and pairings.labels[held.fabric_index] == held.fabric_label and held.fabric_index != pairings.own


def diff(targets: list[Target], adopted: Mapping[str, Adopted]) -> Changes:
    """What to adopt, and what no target stands for any more. A device whose release has begun is both, whatever the label says by now."""
    wanted = {target.device_id: target for target in targets if target.kind is not Kind.UNSUPPORTED}
    return Changes(
        adopt=[target for device_id, target in wanted.items() if device_id not in adopted or adopted[device_id].releasing],
        release=sorted(device_id for device_id, held in adopted.items() if device_id not in wanted or held.releasing),
    )


def find_carriers(hass: HomeAssistant, label: str, device_id: str) -> set[str]:
    """The registry IDs of what has the label among everything paired together under this device. What is disabled counts: it is no target, but nobody took the label off."""
    entities = er.async_get(hass)
    if (entry := entities.async_get(device_id)) is not None:
        return {entry.id} if label in entry.labels else set()
    if (top := dr.async_get(hass).async_get(device_id)) is None:
        return set()
    devices = _paired_devices(hass, top)
    members = [entry for device in devices for entry in er.async_entries_for_device(entities, device.id, include_disabled_entities=True)]
    return {member.id for member in (*devices, *members) if label in member.labels}


def is_labeled(hass: HomeAssistant, label: str, device_id: str) -> bool:
    return bool(find_carriers(hass, label, device_id))


def find_missing(hass: HomeAssistant, carriers: Iterable[str]) -> set[str]:
    """Which of those registry IDs are gone. A part of a Matter bridge that drops out for a while takes its label along, and brings it back."""
    devices, entities = dr.async_get(hass), er.async_get(hass).entities
    return {carrier for carrier in carriers if devices.async_get(carrier) is None and entities.get_entry(carrier) is None}


def why_kept(hass: HomeAssistant, kind: Kind, device_id: str, carriers: Iterable[str] = ()) -> str | None:
    """Why a missing label does not mean that somebody took it off, given what used to have it. None if it does. Disabling an integration disables its devices and removing it removes them, and neither is a wish to unpair them. HomeKit is different: each accessory is an entry of its own, which unpairs it when it is deleted. So without any entry the user has deleted them all. An accessory that could be reached then has forgotten the standby too, and from any other this server can no longer remove it."""
    entries = hass.config_entries
    if not entries.async_loaded_entries(kind) and (kind is not Kind.HOMEKIT or entries.async_entries(kind, include_ignore=False)):
        return KEPT_NOT_RUNNING
    entry = er.async_get(hass).async_get(device_id) or dr.async_get(hass).async_get(device_id)
    # Gone as a whole.
    if entry is None:
        return None
    if entry.disabled:
        return KEPT_DISABLED
    return REASON_PART_MISSING if find_missing(hass, carriers) else None


def find_counted(hass: HomeAssistant, label: str, targets: list[Target], kept: Mapping[str, str], carriers: Mapping[str, list[str]], *, is_other_label: bool) -> list[Target]:
    """What the user counts on: the targets, and whatever else has the label, or had it and is not known to have lost it. The latter cannot be tested, so the reason says what is wrong with it."""
    missing = {device_id for device_id, noted in carriers.items() if find_missing(hass, noted)}
    counted = {target.device_id: target for target in _find_disabled(hass, label, {target.device_id for target in targets})}
    for device_id, reason in kept.items():
        # Nobody takes the label off by choosing another one.
        if is_other_label or device_id in missing or is_labeled(hass, label, device_id):
            counted[device_id] = Target(device_id, Kind.UNSUPPORTED, (), reason)
    for target in targets:
        # A test of its other parts would hide that this one is not on the standby's page any more.
        is_incomplete = target.kind is not Kind.UNSUPPORTED and target.device_id in missing
        counted[target.device_id] = replace(target, kind=Kind.UNSUPPORTED, reason=REASON_PART_MISSING) if is_incomplete else target
    return list(counted.values())


def _find_disabled(hass: HomeAssistant, label: str, targets: set[str]) -> list[Target]:
    """What has the label but is no target because it is disabled: the device that stands for it, or only the part if that device is a target because of others."""
    devices, entities = dr.async_get(hass), er.async_get(hass)
    disabled: dict[str, dr.AnyDeviceEntry | None] = {device.id: device for device in dr.async_entries_for_label(devices, label) if device.disabled}
    for entry in er.async_entries_for_label(entities, label):
        device = devices.async_get(entry.device_id) if entry.device_id else None
        if device is not None and device.disabled:
            disabled[device.id] = device
        elif entry.disabled:
            disabled[entry.entity_id] = device
    found = set()
    for part, device in disabled.items():
        whole = _paired_device_id(hass, device) if device else part
        found.add(part if whole in targets else whole)
    return [Target(device_id, Kind.UNSUPPORTED, (), REASON_DISABLED) for device_id in found]


def effective_class(entry: er.RegistryEntry) -> str | None:
    """The device class of an entity. What the user has chosen under "Show as" counts before what its integration says."""
    return entry.device_class or entry.original_device_class


def safety_class(entry: er.RegistryEntry) -> str | None:
    """The device class of a sensor that is announced in an outage, or None if this is none."""
    device_class = effective_class(entry)
    return device_class if entry.domain == Platform.BINARY_SENSOR and device_class in SAFETY_CLASSES else None


def _is_picked(entry: er.RegistryEntry) -> bool:
    """Whether labeling the device is enough to pick this entity: what controls something, and what warns of a danger."""
    return entry.entity_category is None and (entry.domain in CONTROL_DOMAINS or safety_class(entry) is not None)


def _paired_per_entry(hass: HomeAssistant, device: dr.AnyDeviceEntry) -> bool:
    entry = hass.config_entries.async_get_entry(device.config_entry_id)
    return entry is not None and entry.domain in ENTRY_KINDS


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
    if (node := async_node_of(hass, device)) is not None:
        top = devices.async_get_device_by_identifier(("matter", f"{node}{_MATTER_NODE_PART}"), device.config_entry_id)
        if top is not None:
            return top.id
    return device.id


def paired_entities(hass: HomeAssistant, device_id: str) -> list[er.RegistryEntry]:
    """Every enabled entity of everything paired together under this device."""
    devices = dr.async_get(hass)
    return [entry for device in _paired_devices(hass, devices.async_get(device_id)) for entry in er.async_entries_for_device(er.async_get(hass), device.id)]


def _paired_devices(hass: HomeAssistant, top: dr.AnyDeviceEntry) -> list[dr.AnyDeviceEntry]:
    """Every device paired together under this one, itself included."""
    devices = dr.async_get(hass)
    members = [top]
    if _paired_per_entry(hass, top):
        members = dr.async_entries_for_config_entry(devices, top.config_entry_id)
    elif (node := async_node_of(hass, top)) is not None:
        members = [device for device in dr.async_entries_for_config_entry(devices, top.config_entry_id) if async_node_of(hass, device) == node]
    return [device for member in members for device in (member, *dr.async_entries_for_parent_device(devices, member.id))]


def _is_helper(hass: HomeAssistant, platform: str) -> bool:
    """Whether the integration declares itself a helper, which covers both config entry and YAML helpers."""
    try:
        return async_get_loaded_integration(hass, platform).integration_type == "helper"
    except IntegrationNotLoaded:
        return False


def _best_kind(entries: Iterable[er.RegistryEntry]) -> Kind | None:
    platforms = {entry.platform for entry in entries}
    return next((kind for kind in Kind if kind in platforms), None)


def _reason(hass: HomeAssistant, entries: list[er.RegistryEntry]) -> str:
    platforms = [entry.platform for entry in entries if not _is_helper(hass, entry.platform)]
    return f"{min(platforms)} devices are not supported" if platforms else REASON_HELPER


def _unsupported(hass: HomeAssistant, target_id: str, entries: list[er.RegistryEntry]) -> Target:
    return Target(target_id, Kind.UNSUPPORTED, _entity_ids(entries), _reason(hass, entries))


def _classify(hass: HomeAssistant, device_id: str, selected: list[er.RegistryEntry], direct: set[str], paired: list[er.RegistryEntry]) -> list[Target]:
    """The target for a device, plus one for each directly labeled entity that it cannot cover."""
    if not selected:
        return [Target(device_id, Kind.UNSUPPORTED, (), REASON_NO_ENTITIES)]
    # A labeled helper is never swapped for another entity, which need not do what it does: the reason says what to label instead.
    helpers = [entry for entry in selected if entry.entity_id in direct and _is_helper(hass, entry.platform)]
    targets = [_unsupported(hass, entry.entity_id, [entry]) for entry in helpers]
    if not (selected := [entry for entry in selected if entry not in helpers]):
        return targets
    real = [entry for entry in selected if not _is_helper(hass, entry.platform)]
    if (kind := _best_kind(real) or _best_kind(paired)) is None:
        return [*targets, _unsupported(hass, device_id, real or selected)]

    provided = {entry.entity_id: entry for entry in selected if entry.platform == kind}
    for entry in selected:
        if entry.platform == kind or entry.entity_id not in direct:
            continue
        # Only the kind's own entities will exist on the standby, so take the ones that do the same job there.
        counterparts = [other for other in paired if other.platform == kind and _is_picked(other) and (other.device_id, other.domain, safety_class(other)) == (entry.device_id, entry.domain, safety_class(entry))]
        provided.update((other.entity_id, other) for other in counterparts)
        if not counterparts:
            reason = f"No counterpart on the standby: it gets this device through {_KIND_NAMES[kind]}, which has no such entity"
            targets.append(Target(entry.entity_id, Kind.UNSUPPORTED, (entry.entity_id,), reason))

    if not provided:
        # What only the device label picked has no target of its own, so the device reports it.
        if rest := [entry for entry in selected if entry.entity_id not in direct]:
            targets.append(_unsupported(hass, device_id, rest))
    elif kind is Kind.ESPHOME and _is_bluetooth_proxy(hass, list(provided.values())):
        targets.append(Target(device_id, Kind.UNSUPPORTED, _entity_ids(provided.values()), REASON_BLUETOOTH_PROXY))
    elif kind is Kind.HOMEKIT and (reason := async_why_not_shareable(hass, device_id)) is not None:
        targets.append(Target(device_id, Kind.UNSUPPORTED, _entity_ids(provided.values()), reason))
    elif (reason := async_why_exclusive(hass, device_id)) is not None:
        targets.append(Target(device_id, Kind.UNSUPPORTED, _entity_ids(provided.values()), reason))
    else:
        targets.append(Target(device_id, kind, _entity_ids(provided.values()), None))
    return targets


def _without_device(hass: HomeAssistant, entry: er.RegistryEntry) -> Target:
    # Discovery creates it on the standby too, and the coverage test reports it if not.
    if entry.platform == "mqtt":
        return Target(entry.entity_id, Kind.MQTT, (entry.entity_id,), None)
    return _unsupported(hass, entry.entity_id, [entry])


def _is_bluetooth_proxy(hass: HomeAssistant, entries: list[er.RegistryEntry]) -> bool:
    sources = {entry.data.get("source_config_entry_id") for entry in hass.config_entries.async_entries("bluetooth")}
    return any(entry.config_entry_id in sources for entry in entries)


def _entity_ids(entries: Iterable[er.RegistryEntry]) -> tuple[str, ...]:
    return tuple(sorted(entry.entity_id for entry in entries))
