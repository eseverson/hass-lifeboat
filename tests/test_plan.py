"""Tests for deciding what to do with each labeled device."""

import pytest
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.loader import async_get_integration
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lifeboat.homekit import REASON_TRANSPORT
from custom_components.lifeboat.matter import Pairings
from custom_components.lifeboat.plan import KEPT_DISABLED, KEPT_NOT_RUNNING, Adopted, Changes, Kind, SlotDecision, Target, choose_label, diff, find_label, find_pairing, is_labeled, may_remove, slots, why_kept

from .home import Home

PROXY = "Bluetooth proxy: a second connection could take Bluetooth away from this server"
HELPER = "Helper: label the underlying device instead"
NOTHING = "No entity that can be controlled"
NODE = "deviceid_00000000000000AA-0000000000000001"


def test_labeled_device_yields_its_controllable_entities(home: Home) -> None:
    device = home.device("mqtt", "plug", labeled=True)
    for domain in ("light", "lock", "switch", "cover", "fan", "climate", "button", "valve"):
        home.entity(f"{domain}.plug", "mqtt", device)
    home.entity("sensor.power", "mqtt", device)
    home.entity("switch.child_lock", "mqtt", device, entity_category=EntityCategory.CONFIG)
    home.entity("button.identify", "mqtt", device, entity_category=EntityCategory.DIAGNOSTIC)

    expected = ("button.plug", "climate.plug", "cover.plug", "fan.plug", "light.plug", "lock.plug", "switch.plug", "valve.plug")
    assert home.targets() == [Target(device, Kind.MQTT, expected, None)]


@pytest.mark.parametrize("platform", [kind.value for kind in Kind if kind is not Kind.UNSUPPORTED])
def test_a_labeled_device_includes_its_safety_sensors(home: Home, platform: str) -> None:
    device = home.device(platform, "sink", labeled=True)
    for device_class in ("moisture", "smoke", "gas", "carbon_monoxide", "heat"):
        home.entity(f"binary_sensor.{device_class}", platform, device, original_device_class=device_class)
    # What the user says about a sensor counts before what its integration says.
    for name, says, is_shown_as in (("cable", "problem", "moisture"), ("window", "smoke", "window")):
        home.entity(f"binary_sensor.{name}", platform, device, original_device_class=says)
        home.entities.async_update_entity(f"binary_sensor.{name}", device_class=is_shown_as)
    home.entity("binary_sensor.door", platform, device, original_device_class="door")
    home.entity("binary_sensor.battery", platform, device, original_device_class="battery")
    home.entity("binary_sensor.overheating", platform, device, original_device_class="heat", entity_category=EntityCategory.DIAGNOSTIC)
    home.entity("binary_sensor.other", platform, device)
    home.entity("sensor.temperature", platform, device, original_device_class="temperature")
    home.entity("sensor.gas", platform, device, original_device_class="gas")

    [target] = home.targets()
    assert (target.device_id, target.kind.value) == (device, platform)
    assert [entity_id.removeprefix("binary_sensor.") for entity_id in target.entity_ids] == ["cable", "carbon_monoxide", "gas", "heat", "moisture", "smoke"]


def test_labeled_entity_yields_only_itself(home: Home) -> None:
    device = home.device("mqtt", "plug")
    home.entity("switch.plug", "mqtt", device)
    home.entity("sensor.power", "mqtt", device, labeled=True)

    assert home.targets() == [Target(device, Kind.MQTT, ("sensor.power",), None)]


def test_both_labels_on_one_device_merge(home: Home) -> None:
    device = home.device("mqtt", "plug", labeled=True)
    home.entity("switch.plug", "mqtt", device, labeled=True)
    home.entity("sensor.power", "mqtt", device, labeled=True)

    assert home.targets() == [Target(device, Kind.MQTT, ("sensor.power", "switch.plug"), None)]


def test_hidden_entities_stay_and_disabled_ones_are_left_out(home: Home) -> None:
    device = home.device("mqtt", "plug", labeled=True)
    home.entity("switch.hidden", "mqtt", device, hidden_by=er.RegistryEntryHider.USER)
    home.entity("switch.off", "mqtt", device, disabled_by=er.RegistryEntryDisabler.USER, labeled=True)

    assert home.targets() == [Target(device, Kind.MQTT, ("switch.hidden",), None)]


def test_disabled_devices_and_entities_alone_are_left_out(home: Home) -> None:
    device = home.device("mqtt", "plug", labeled=True, disabled_by=dr.DeviceEntryDisabler.USER)
    home.entity("switch.plug", "mqtt", device, labeled=True)
    home.entity("switch.off", "mqtt", home.device("mqtt", "other"), disabled_by=er.RegistryEntryDisabler.USER, labeled=True)

    assert home.targets() == []


def test_labeled_device_with_nothing_usable_is_reported(home: Home) -> None:
    device = home.device("mqtt", "meter", labeled=True)
    home.entity("sensor.power", "mqtt", device)

    assert home.targets() == [Target(device, Kind.UNSUPPORTED, (), NOTHING)]


def test_targets_are_sorted_by_device_id(home: Home) -> None:
    for number in range(5):
        home.entity(f"switch.plug_{number}", "mqtt", home.device("mqtt", f"plug {number}", labeled=True))

    ids = [target.device_id for target in home.targets()]
    assert len(ids) == 5
    assert ids == sorted(ids)


@pytest.mark.parametrize(
    ("platforms", "kind"),
    [
        (("zha", "esphome", "wled", "mqtt", "matter"), Kind.MATTER),
        (("esphome", "wled", "mqtt"), Kind.MQTT),
        (("esphome", "wled"), Kind.WLED),
        (("zha", "homekit_controller", "esphome"), Kind.ESPHOME),
        (("zha", "homekit_controller"), Kind.HOMEKIT),
        (("zha",), Kind.ZHA),
    ],
)
def test_kind_priority(home: Home, platforms: tuple[str, ...], kind: Kind) -> None:
    device = home.device(platforms[-1], "lamp", labeled=True)
    for platform in platforms:
        home.entity(f"light.{platform}", platform, device)

    assert home.targets() == [Target(device, kind, (f"light.{kind}",), None)]


def test_unsupported_integration(home: Home) -> None:
    device = home.device("tplink", "plug", labeled=True)
    home.entity("switch.plug", "tplink", device)

    assert home.targets() == [Target(device, Kind.UNSUPPORTED, ("switch.plug",), "tplink devices are not supported")]


def test_matter_and_tplink_on_one_device_are_one_matter_target(home: Home) -> None:
    device = home.device("matter", "plug", labeled=True, identifier=f"{NODE}-MatterNodeDevice")
    home.entity("switch.matter", "matter", device)
    home.entity("switch.tplink", "tplink", device)

    assert home.targets() == [Target(device, Kind.MATTER, ("switch.matter",), None)]


def test_matter_and_tplink_on_separate_devices_are_two_targets(home: Home) -> None:
    matter = home.device("matter", "plug", labeled=True, identifier=f"{NODE}-MatterNodeDevice")
    tplink = home.device("tplink", "same plug", labeled=True)
    home.entity("switch.matter", "matter", matter)
    home.entity("switch.tplink", "tplink", tplink)

    assert {(target.device_id, target.kind) for target in home.targets()} == {(matter, Kind.MATTER), (tplink, Kind.UNSUPPORTED)}


def test_labeled_entity_of_an_unsupported_platform_stands_for_the_matter_one(home: Home) -> None:
    device = home.device("matter", "plug", identifier=f"{NODE}-MatterNodeDevice")
    home.entity("switch.matter", "matter", device)
    home.entity("light.matter", "matter", device)
    home.entity("switch.tplink", "tplink", device, labeled=True)

    assert home.targets() == [Target(device, Kind.MATTER, ("switch.matter",), None)]


def test_labeled_entity_without_a_counterpart_is_unsupported(home: Home) -> None:
    device = home.device("matter", "plug", identifier=f"{NODE}-MatterNodeDevice")
    home.entity("light.matter", "matter", device)
    home.entity("switch.tplink", "tplink", device, labeled=True)

    assert home.targets() == [Target("switch.tplink", Kind.UNSUPPORTED, ("switch.tplink",), "No counterpart on the standby: it gets this device through Matter, which has no such entity")]


def test_only_a_sensor_of_the_same_danger_is_a_counterpart(home: Home) -> None:
    """A label on something that is no safety sensor must not put one on the standby's page in its place."""
    device = home.device("matter", "sink", identifier=f"{NODE}-MatterNodeDevice")
    home.entity("binary_sensor.leak", "matter", device, original_device_class="moisture")
    home.entity("binary_sensor.leak_2", "tplink", device, labeled=True, original_device_class="moisture")
    door = home.entity("binary_sensor.door", "tplink", device, labeled=True, original_device_class="door")
    unsupported, matter = sorted(home.targets(), key=lambda target: target.kind is Kind.MATTER)
    assert (matter.device_id, matter.entity_ids) == (device, ("binary_sensor.leak",))
    assert (unsupported.device_id, unsupported.kind) == (door, Kind.UNSUPPORTED)


def test_a_labeled_entity_of_a_supported_platform_without_a_counterpart(home: Home) -> None:
    device = home.device("matter", "plug", identifier=f"{NODE}-MatterNodeDevice")
    home.entity("switch.matter", "matter", device, labeled=True)
    home.entity("light.mqtt", "mqtt", device, labeled=True)

    assert {target.device_id: target.reason for target in home.targets()} == {device: None, "light.mqtt": "No counterpart on the standby: it gets this device through Matter, which has no such entity"}


def test_labeled_entity_of_a_lower_kind_keeps_that_kind(home: Home) -> None:
    device = home.device("matter", "plug", identifier=f"{NODE}-MatterNodeDevice")
    home.entity("switch.matter", "matter", device)
    home.entity("switch.mqtt", "mqtt", device, labeled=True)

    assert home.targets() == [Target(device, Kind.MQTT, ("switch.mqtt",), None)]


def test_a_matter_bridge_is_one_target(home: Home) -> None:
    bridge = home.device("matter", "bridge", identifier=f"{NODE}-MatterNodeDevice")
    first = home.device("matter", "first", labeled=True, identifier=f"{NODE}-2", via_device_id=bridge)
    second = home.device("matter", "second", identifier=f"{NODE}-3", via_device_id=bridge)
    home.entity("light.first", "matter", first)
    home.entity("light.second", "matter", second, labeled=True)
    home.entity("light.third", "matter", home.device("matter", "third", identifier=f"{NODE}-4", via_device_id=bridge))
    other = home.device("matter", "other node", labeled=True, identifier="deviceid_00000000000000AA-0000000000000002-MatterNodeDevice")
    home.entity("light.other", "matter", other)

    assert sorted(home.targets(), key=lambda target: target.entity_ids) == [
        Target(bridge, Kind.MATTER, ("light.first", "light.second"), None),
        Target(other, Kind.MATTER, ("light.other",), None),
    ]


def test_child_devices_belong_to_their_parent(home: Home) -> None:
    strip = home.device("matter", "strip", identifier=f"{NODE}-MatterNodeDevice")
    left = home.child("matter", strip, "left", labeled=True, identifier=f"{NODE}-MatterNodeDevice-1")
    right = home.child("matter", strip, "right", identifier=f"{NODE}-MatterNodeDevice-2")
    home.entity("switch.left", "matter", left)
    home.entity("switch.right", "matter", right)
    assert home.targets() == [Target(strip, Kind.MATTER, ("switch.left",), None)]

    # A label on the parent covers its children, as it does in service calls.
    home.devices.async_update_child_device(left, labels=set())
    home.devices.async_update_device(strip, labels={home.label})
    assert home.targets() == [Target(strip, Kind.MATTER, ("switch.left", "switch.right"), None)]


def bluetooth_proxy(home: Home, source: str) -> None:
    MockConfigEntry(domain="bluetooth", data={"source_config_entry_id": home.entry(source).entry_id}).add_to_hass(home.hass)


def test_esphome_bluetooth_proxy_is_unsupported(home: Home) -> None:
    device = home.device("esphome", "proxy", labeled=True)
    home.entity("switch.relay", "esphome", device)
    bluetooth_proxy(home, "esphome")

    assert home.targets() == [Target(device, Kind.UNSUPPORTED, ("switch.relay",), PROXY)]


def test_another_bluetooth_source_does_not_matter(home: Home) -> None:
    device = home.device("esphome", "plug", labeled=True)
    home.entity("switch.relay", "esphome", device)
    bluetooth_proxy(home, "shelly")

    assert home.targets() == [Target(device, Kind.ESPHOME, ("switch.relay",), None)]


@pytest.mark.parametrize("platform", ["switch_as_x", "input_boolean", "template", "group"])
async def test_helper_without_a_device(hass: HomeAssistant, home: Home, platform: str) -> None:
    await async_get_integration(hass, platform)
    home.entity("switch.helper", platform, labeled=True)

    assert home.targets() == [Target("switch.helper", Kind.UNSUPPORTED, ("switch.helper",), HELPER)]


async def test_helper_without_a_counterpart_is_reported_by_itself(hass: HomeAssistant, home: Home) -> None:
    await async_get_integration(hass, "switch_as_x")
    device = home.device("matter", "plug", identifier=f"{NODE}-MatterNodeDevice")
    home.entity("switch.plug", "matter", device)
    home.entity("light.plug", "switch_as_x", device, labeled=True)

    assert home.targets() == [Target("light.plug", Kind.UNSUPPORTED, ("light.plug",), HELPER)]


async def test_helper_beside_a_labeled_device_is_dropped(hass: HomeAssistant, home: Home) -> None:
    await async_get_integration(hass, "switch_as_x")
    device = home.device("mqtt", "plug", labeled=True)
    home.entity("switch.plug", "mqtt", device, hidden_by=er.RegistryEntryHider.INTEGRATION)
    home.entity("light.plug", "switch_as_x", device)

    assert home.targets() == [Target(device, Kind.MQTT, ("switch.plug",), None)]


def test_other_entity_without_a_device(home: Home) -> None:
    home.entity("switch.cloud", "tuya", labeled=True)

    assert home.targets() == [Target("switch.cloud", Kind.UNSUPPORTED, ("switch.cloud",), "tuya devices are not supported")]


@pytest.mark.parametrize(
    ("used", "supported", "decision"),
    [(4, 5, SlotDecision.LAST), (5, 5, SlotDecision.FULL), (6, 5, SlotDecision.FULL), (3, 7, SlotDecision.OK), (3, 5, SlotDecision.OK)],
)
def test_slots(used: int, supported: int, decision: SlotDecision) -> None:
    assert slots(used, supported) is decision


def test_diff() -> None:
    kept = Target("a", Kind.MQTT, ("switch.a",), None)
    new = Target("b", Kind.MATTER, ("switch.b",), None)
    # A record keeps its kind, and what the standby holds is known by it, until the release is done.
    changed = Target("c", Kind.MATTER, ("switch.c",), None)
    begun = Target("f", Kind.MATTER, ("switch.f",), None)
    broken = Target("d", Kind.UNSUPPORTED, ("switch.d",), PROXY)
    unknown = Target("e", Kind.UNSUPPORTED, ("switch.e",), HELPER)
    adopted = {
        "z": Adopted(Kind.WLED, ["z"]),
        "a": Adopted(Kind.MQTT, ["a"]),
        "c": Adopted(Kind.MQTT, ["c"]),
        "d": Adopted(Kind.ESPHOME, ["d"]),
        "f": Adopted(Kind.MATTER, ["6"], releasing=True),
    }

    assert diff([kept, new, changed, broken, unknown, begun], adopted) == Changes(adopt=[new, begun], release=["d", "f", "z"])


def test_a_label_counts_wherever_it_is_and_even_if_disabled(home: Home) -> None:
    lock = home.device("matter", "lock", identifier=f"{NODE}-MatterNodeDevice")
    part = home.device("matter", "part", identifier=f"{NODE}-2")
    child = home.child("matter", lock, "child")
    other = home.device("matter", "other", identifier="deviceid_00000000000000AA-0000000000000010-MatterNodeDevice", labeled=True)
    home.entity("lock.part", "matter", part)
    label = {home.label}
    assert not is_labeled(home.hass, home.label, lock)
    assert is_labeled(home.hass, home.label, other)
    for update, target in ((home.devices.async_update_device, part), (home.devices.async_update_child_device, child), (home.entities.async_update_entity, "lock.part")):
        update(target, labels=label)
        assert is_labeled(home.hass, home.label, lock)
        update(target, labels=set())
        assert not is_labeled(home.hass, home.label, lock)
    home.entities.async_update_entity("lock.part", labels=label, disabled_by=er.RegistryEntryDisabler.USER)
    assert is_labeled(home.hass, home.label, lock)
    assert not is_labeled(home.hass, home.label, "gone")


def test_an_entity_without_a_device_can_be_labeled(home: Home) -> None:
    home.entity("switch.plug", "mqtt", labeled=True)
    home.entities.async_update_entity("switch.plug", disabled_by=er.RegistryEntryDisabler.USER)
    assert is_labeled(home.hass, home.label, "switch.plug")
    home.entities.async_update_entity("switch.plug", labels=set())
    assert not is_labeled(home.hass, home.label, "switch.plug")


def test_a_missing_label_means_something_only_while_the_device_can_be_seen(home: Home) -> None:
    plug = home.device("mqtt", "plug")
    home.entity("switch.plug", "mqtt")
    entry = home.entry("mqtt")
    assert why_kept(home.hass, Kind.MQTT, plug)
    assert why_kept(home.hass, Kind.MQTT, "gone")
    entry.mock_state(home.hass, ConfigEntryState.LOADED)
    assert why_kept(home.hass, Kind.MQTT, plug) is None
    assert why_kept(home.hass, Kind.MQTT, "switch.plug") is None
    assert why_kept(home.hass, Kind.MQTT, "gone") is None
    assert why_kept(home.hass, Kind.MATTER, plug)
    home.devices.async_update_device(plug, disabled_by=dr.DeviceEntryDisabler.USER)
    home.entities.async_update_entity("switch.plug", disabled_by=er.RegistryEntryDisabler.USER)
    assert why_kept(home.hass, Kind.MQTT, plug)
    assert why_kept(home.hass, Kind.MQTT, "switch.plug")
    entry.mock_state(home.hass, ConfigEntryState.NOT_LOADED)


def test_a_known_label_stays_the_one(home: Home) -> None:
    labels = lr.async_get(home.hass)
    known = choose_label(home.hass, "Critical", None)
    assert (known.configured, known.label_id) == ("Critical", home.label)
    # Neither a new name nor another label with the old one changes that.
    labels.async_update(home.label, name="Vital")
    other = labels.async_create("critical").label_id
    assert choose_label(home.hass, "Critical", known) == known
    # Another choice does.
    chosen = choose_label(home.hass, "critical", known)
    assert (chosen.label_id, chosen.is_same(known)) == (other, False)
    assert choose_label(home.hass, "vital", known).is_same(known)

    labels.async_delete(home.label)
    labels.async_delete(other)
    assert choose_label(home.hass, "Critical", known) is None
    labels.async_create("critical")
    recreated = choose_label(home.hass, "Critical", known)
    assert recreated.label_id == known.label_id
    assert not recreated.is_same(known)
    assert not recreated.is_same(None)


@pytest.mark.parametrize("domain", ["esphome", "wled", "homekit_controller"])
def test_one_config_entry_is_one_target(home: Home, domain: str) -> None:
    main = home.device(domain, "node")
    sub = home.device(domain, "sub", labeled=True, via_device_id=main)
    home.entity("switch.main", domain, main, labeled=True)
    home.entity("switch.sub", domain, sub)
    home.entity("switch.unlabeled", domain, home.device(domain, "other sub", via_device_id=main))

    assert home.targets() == [Target(main, Kind(domain), ("switch.main", "switch.sub"), None)]


def test_bluetooth_proxy_refusal_covers_the_whole_node(home: Home) -> None:
    main = home.device("esphome", "proxy")
    sub = home.device("esphome", "sub", labeled=True, via_device_id=main)
    home.entity("switch.sub", "esphome", sub)
    bluetooth_proxy(home, "esphome")

    assert home.targets() == [Target(main, Kind.UNSUPPORTED, ("switch.sub",), PROXY)]


# HomeKit accessories.


def test_a_homekit_accessory_is_a_target(home: Home) -> None:
    home.entry("homekit_controller", data={"Connection": "IP"})
    device = home.device("homekit_controller", "thermostat", labeled=True)
    home.entity("climate.thermostat", "homekit_controller", device)
    home.entity("sensor.temperature", "homekit_controller", device)

    assert home.targets() == [Target(device, Kind.HOMEKIT, ("climate.thermostat",), None)]


def test_a_label_on_a_bridged_accessory_stands_for_the_bridge(home: Home) -> None:
    home.entry("homekit_controller", data={"Connection": "IP"})
    bridge = home.device("homekit_controller", "bridge")
    lock = home.device("homekit_controller", "lock", labeled=True, via_device_id=bridge)
    home.entity("lock.door", "homekit_controller", lock)
    home.entity("switch.plug", "homekit_controller", home.device("homekit_controller", "plug", via_device_id=bridge))

    assert home.targets() == [Target(bridge, Kind.HOMEKIT, ("lock.door",), None)]


@pytest.mark.parametrize("connection", ["BLE", "CoAP"])
def test_other_transports_are_refused(home: Home, connection: str) -> None:
    home.entry("homekit_controller", data={"Connection": connection})
    device = home.device("homekit_controller", "thermostat", labeled=True)
    home.entity("climate.thermostat", "homekit_controller", device)

    assert home.targets() == [Target(device, Kind.UNSUPPORTED, ("climate.thermostat",), REASON_TRANSPORT)]


def test_an_entry_without_a_transport_is_on_the_network(home: Home) -> None:
    """Home Assistant did not store it at first, when there was no other."""
    home.entry("homekit_controller", data={"AccessoryPairingID": "11:22:33:44:55:66"})
    device = home.device("homekit_controller", "thermostat", labeled=True)
    home.entity("climate.thermostat", "homekit_controller", device)

    assert home.targets() == [Target(device, Kind.HOMEKIT, ("climate.thermostat",), None)]


def test_the_transport_only_matters_to_what_is_shared_through_homekit(home: Home) -> None:
    home.entry("homekit_controller", data={"Connection": "BLE"})
    device = home.device("homekit_controller", "thermostat")
    home.entity("climate.homekit", "homekit_controller", device)
    home.entity("climate.mqtt", "mqtt", device, labeled=True)

    assert home.targets() == [Target(device, Kind.MQTT, ("climate.mqtt",), None)]


def test_deleting_the_last_accessory_releases_it(hass: HomeAssistant) -> None:
    assert why_kept(hass, Kind.HOMEKIT, "gone") is None
    # The entry of any other integration covers many devices, so its absence says nothing about this one.
    assert why_kept(hass, Kind.MATTER, "gone") == KEPT_NOT_RUNNING


def test_an_ignored_discovery_does_not_count_as_an_entry(home: Home) -> None:
    home.entry("homekit_controller", source=SOURCE_IGNORE)
    assert why_kept(home.hass, Kind.HOMEKIT, "gone") is None


@pytest.mark.parametrize("disabled_by", [ConfigEntryDisabler.USER, None], ids=["disabled", "not loaded"])
def test_only_the_entry_of_an_accessory_says_anything_about_it(home: Home, disabled_by: ConfigEntryDisabler | None) -> None:
    """One whose entry was deleted is gone, whatever the others do. One whose entry only does not run is still there."""
    home.entry("homekit_controller", disabled_by=disabled_by)
    device = home.device("homekit_controller", "thermostat")
    assert why_kept(home.hass, Kind.HOMEKIT, "gone") is None
    assert why_kept(home.hass, Kind.HOMEKIT, device) == KEPT_NOT_RUNNING
    another = MockConfigEntry(domain="homekit_controller")
    another.add_to_hass(home.hass)
    another.mock_state(home.hass, ConfigEntryState.LOADED)
    home.devices.async_update_device(device, disabled_by=dr.DeviceEntryDisabler.USER)
    assert why_kept(home.hass, Kind.HOMEKIT, device) == KEPT_DISABLED
    another.mock_state(home.hass, ConfigEntryState.NOT_LOADED)


@pytest.mark.parametrize("kind", [Kind.MATTER, Kind.MQTT, Kind.WLED, Kind.ESPHOME, Kind.ZHA])
def test_a_device_of_any_other_kind_is_kept_while_nothing_runs(home: Home, kind: Kind) -> None:
    """Even if it is gone: removing an integration removes its devices, and that is no wish to unpair them."""
    assert why_kept(home.hass, kind, "gone") == KEPT_NOT_RUNNING
    home.entry(kind)
    assert why_kept(home.hass, kind, "gone") == KEPT_NOT_RUNNING


def test_mqtt_entity_without_a_device(home: Home) -> None:
    home.entity("switch.yaml", "mqtt", labeled=True)

    assert home.targets() == [Target("switch.yaml", Kind.MQTT, ("switch.yaml",), None)]


def test_substitution_is_per_labeled_entity(home: Home) -> None:
    device = home.device("matter", "plug", identifier=f"{NODE}-MatterNodeDevice")
    home.entity("switch.matter", "matter", device)
    home.entity("sensor.matter", "matter", device, labeled=True)
    home.entity("switch.tplink", "tplink", device, labeled=True)

    assert home.targets() == [Target(device, Kind.MATTER, ("sensor.matter", "switch.matter"), None)]


def test_substitution_on_another_device_of_a_bridge(home: Home) -> None:
    bridge = home.device("matter", "bridge", identifier=f"{NODE}-MatterNodeDevice")
    first = home.device("matter", "first", identifier=f"{NODE}-2", via_device_id=bridge)
    second = home.device("matter", "second", identifier=f"{NODE}-3", via_device_id=bridge)
    home.entity("light.first", "matter", first, labeled=True)
    home.entity("switch.second", "matter", second)
    home.entity("switch.tplink", "tplink", second, labeled=True)

    assert home.targets() == [Target(bridge, Kind.MATTER, ("light.first", "switch.second"), None)]


def test_a_counterpart_already_labeled_is_listed_once(home: Home) -> None:
    device = home.device("mqtt", "plug")
    home.entity("switch.mqtt", "mqtt", device, labeled=True)
    home.entity("switch.tplink", "tplink", device, labeled=True)

    assert home.targets() == [Target(device, Kind.MQTT, ("switch.mqtt",), None)]


def test_labeled_entity_without_a_counterpart_beside_a_covered_one(home: Home) -> None:
    device = home.device("matter", "plug", identifier=f"{NODE}-MatterNodeDevice")
    home.entity("switch.matter", "matter", device, labeled=True)
    home.entity("light.tplink", "tplink", device, labeled=True)

    assert sorted(home.targets(), key=lambda target: target.kind) == [
        Target(device, Kind.MATTER, ("switch.matter",), None),
        Target("light.tplink", Kind.UNSUPPORTED, ("light.tplink",), "No counterpart on the standby: it gets this device through Matter, which has no such entity"),
    ]


def test_labeled_device_with_mixed_platforms_is_one_target(home: Home) -> None:
    device = home.device("matter", "plug", labeled=True, identifier=f"{NODE}-MatterNodeDevice")
    home.entity("switch.matter", "matter", device)
    home.entity("light.tplink", "tplink", device)
    home.entity("fan.mqtt", "mqtt", device)

    assert home.targets() == [Target(device, Kind.MATTER, ("switch.matter",), None)]


@pytest.mark.parametrize("platform", ["matter", "tplink"])
async def test_labeled_helper_is_never_substituted(hass: HomeAssistant, home: Home, platform: str) -> None:
    await async_get_integration(hass, "template")
    device = home.device(platform, "plug")
    home.entity("switch.plug", platform, device)
    home.entity("switch.helper", "template", device, labeled=True)

    assert home.targets() == [Target("switch.helper", Kind.UNSUPPORTED, ("switch.helper",), HELPER)]


def test_the_label_is_found_by_name_or_id(hass: HomeAssistant) -> None:
    labels = lr.async_get(hass)
    label_id = labels.async_create("Top priority").label_id
    assert find_label(hass, "top PRIORITY") == label_id
    assert find_label(hass, label_id) == label_id
    assert find_label(hass, "critical") is None

    # Renamed, so only its ID still matches what was configured, until another label takes the name.
    labels.async_update(label_id, name="Vital")
    assert find_label(hass, label_id) == label_id
    other = labels.async_create(label_id).label_id
    assert other != label_id
    assert find_label(hass, label_id) == other


@pytest.mark.parametrize(
    ("labels", "index"),
    [
        ({1: "Google", 2: "noir", 4: "Lifeboat"}, 4),
        ({1: "Google", 2: "noir"}, None),
        ({1: "Lifeboat", 2: "noir", 4: "Lifeboat"}, None),
        ({1: "Google", 2: "Lifeboat"}, None),
        ({2: "Lifeboat", 4: "Lifeboat"}, None),
    ],
    ids=["one", "none", "two", "only our own", "our own too"],
)
def test_find_pairing(labels: dict[int, str | None], index: int | None) -> None:
    assert find_pairing(Pairings(labels, own=2), "Lifeboat") == index


@pytest.mark.parametrize(
    ("labels", "index", "label", "allowed"),
    [
        ({2: "noir", 3: "Lifeboat"}, 3, "Lifeboat", True),
        ({2: "noir", 3: "Lifeboat", 4: "Lifeboat"}, 3, "Lifeboat", True),
        ({2: "noir"}, 3, "Lifeboat", False),
        ({2: "noir", 4: "Lifeboat"}, 3, "Lifeboat", False),
        ({2: "noir", 3: "Google"}, 3, "Lifeboat", False),
        ({2: "noir", 3: "lifeboat"}, 3, "Lifeboat", False),
        ({2: "noir", 3: None}, 3, None, False),
        ({2: "noir", 3: ""}, 3, "", False),
        ({2: "noir", 3: "Lifeboat"}, 3, None, False),
        ({2: "noir", 3: "Lifeboat"}, None, None, False),
        ({2: "Lifeboat"}, 2, "Lifeboat", False),
    ],
    ids=["same", "another has the label too", "gone", "moved", "reused", "other case", "no label", "empty label", "label not recorded", "index not recorded", "our own"],
)
def test_may_remove(labels: dict[int, str | None], index: int | None, label: str | None, allowed: bool) -> None:
    assert may_remove(Pairings(labels, own=2), Adopted(Kind.MATTER, ["7"], index, label)) is allowed
