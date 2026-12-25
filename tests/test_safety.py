"""Tests for the alerts about leaks, smoke, gas, carbon monoxide and heat during an outage."""

import asyncio
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from custom_components.lifeboat.const import SAFETY_CLASSES
from custom_components.lifeboat.safety import SafetyWatch

from .conftest import HELLO, World
from .fake_matter import FakeMatterHelpers
from .fake_standby import until
from .home import Home
from .test_outbox import Slow
from .test_watch import Push, go_down, titles

SINK = "binary_sensor.kitchen_sink_water"
DATA = {"url": "/lifeboat", "clickAction": "/lifeboat", "priority": "high", "channel": "Lifeboat safety", "importance": "high", "push": {"interruption-level": "time-sensitive"}}
DETECTED = "Water detected: Kitchen Sink Water"
NO_MORE = "No more water: Kitchen Sink Water"


@pytest.fixture
def phone(hass: HomeAssistant) -> list[ServiceCall]:
    return async_mock_service(hass, "notify", "phone")


class Sensors:
    """The primary's sensors, as the standby has them."""

    def __init__(self, hass: HomeAssistant, home: Home, primary: Any) -> None:
        self.hass = hass
        self.home = home
        self.primary = primary
        self.items: dict[str, dict[str, Any]] = {}
        self.attributes: dict[str, dict[str, Any]] = {}

    async def share(self, entity_id: str = SINK, name: str = "Kitchen Sink Water", device_class: str | None = "moisture", platform: str = "mqtt", area: str | None = "Kitchen") -> None:
        """Have the primary share one more, which has no state yet."""
        domain, key = entity_id.split(".")
        # The fabric of the fake Matter server, and a node on it.
        unique_id = f"00000000000000AA-0000000000000007-{key}" if platform == "matter" else key
        self.home.entities.async_get_or_create(domain, platform, unique_id, suggested_object_id=key, original_device_class=device_class, config_entry=self.home.entry(platform))
        ref = {"matter": "7", "mqtt": key}.get(platform, self.home.entry(platform).entry_id)
        self.items[entity_id] = {"kind": platform, "standby_ref": [ref], "entities": [{"key": key, "entity_id": entity_id, "name": name, "area": area, "show": True}]}
        self.attributes[entity_id] = {"friendly_name": name, "device_class": device_class}
        await self.describe()

    async def describe(self, *without: str) -> None:
        reply = await self.primary("lifeboat/describe", devices=[item for entity_id, item in self.items.items() if entity_id not in without])
        assert reply["result"] == {"missing": [], "unchecked": []}

    async def turn(self, state: str | None, entity_id: str = SINK) -> None:
        if state is None:
            self.hass.states.async_remove(entity_id)
        else:
            self.hass.states.async_set(entity_id, state, self.attributes[entity_id])
        await self.hass.async_block_till_done()


@pytest.fixture
async def sensors(hass: HomeAssistant, home: Home, matter: FakeMatterHelpers, primary) -> Sensors:
    """The sensors of a primary that has said hello and sent one heartbeat."""
    await primary(HELLO)
    await primary("lifeboat/heartbeat")
    return Sensors(hass, home, primary)


@pytest.fixture
async def sink(sensors: Sensors) -> Sensors:
    """With a dry leak sensor among them."""
    await sensors.share()
    await sensors.turn("off")
    return sensors


async def restart(hass: HomeAssistant, standby: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(standby.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize("platform", ["matter", "mqtt", "esphome", "wled"])
async def test_a_sensor_that_trips_between_heartbeat_and_declaration(hass: HomeAssistant, sensors: Sensors, world: World, phone, platform: str) -> None:
    await sensors.share(platform=platform)
    await sensors.turn("off")
    await go_down(hass, world, 20)
    await sensors.turn("on")
    await world.advance(hass, 159)
    assert not phone
    await world.advance(hass, 1)
    assert titles(phone) == ["noir is down", DETECTED]
    assert phone[1].data == {"title": DETECTED, "message": "Kitchen. Noticed by the standby while noir is down.", "data": DATA}
    await world.advance(hass, 60)
    assert len(phone) == 2


async def test_one_that_trips_and_clears_before_the_declaration(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await go_down(hass, world, 20)
    # Once each is enough, however often it changes.
    for state in ("on", "off", "on", "off"):
        await sink.turn(state)
    await world.advance(hass, 160)
    assert titles(phone) == ["noir is down", DETECTED, NO_MORE]
    assert phone[2].data == {"title": NO_MORE, "message": "Kitchen. Noticed by the standby while noir is down.", "data": DATA}


async def test_one_that_clears_shortly_before_the_declaration(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await go_down(hass, world, 20)
    await sink.turn("on")
    await world.advance(hass, 130)
    await sink.turn("off")
    await world.advance(hass, 30)
    await world.advance(hass, 29)
    assert titles(phone) == ["noir is down", DETECTED]
    await world.advance(hass, 1)
    assert titles(phone) == ["noir is down", DETECTED, NO_MORE]


async def test_one_that_trips_and_clears_during_the_outage(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await go_down(hass, world)
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]
    await sink.turn("off")
    await world.advance(hass, 59)
    assert titles(phone) == ["noir is down", DETECTED]
    await world.advance(hass, 1)
    assert titles(phone) == ["noir is down", DETECTED, NO_MORE]
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED, NO_MORE, DETECTED]


async def test_off_for_less_than_a_minute_is_still_the_same_alarm(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await go_down(hass, world)
    for _ in range(3):
        await sink.turn("on")
        await world.advance(hass, 30)
        await sink.turn("off")
        await world.advance(hass, 59)
    assert titles(phone) == ["noir is down", DETECTED]
    # Its last word was off.
    await sink.turn("unavailable")
    await world.advance(hass, 1)
    assert titles(phone) == ["noir is down", DETECTED, NO_MORE]


async def test_two_that_clear_one_after_the_other(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await sink.share("binary_sensor.boiler", "Boiler")
    await go_down(hass, world)
    for entity_id in (SINK, "binary_sensor.boiler"):
        await sink.turn("on", entity_id)
    phone.clear()
    await sink.turn("off", "binary_sensor.boiler")
    await world.advance(hass, 40)
    await sink.turn("off")
    await world.advance(hass, 20)
    assert titles(phone) == ["No more water: Boiler"]
    await world.advance(hass, 39)
    assert len(phone) == 1
    await world.advance(hass, 1)
    assert titles(phone) == ["No more water: Boiler", NO_MORE]


@pytest.mark.parametrize("sign", ["lifeboat/heartbeat", "lifeboat/goodbye", HELLO], ids=["heartbeat", "goodbye", "hello"])
async def test_one_that_tripped_before_the_last_heartbeat_or_goodbye(hass: HomeAssistant, sink: Sensors, primary, world: World, phone, sign: Any) -> None:
    await sink.turn("on")
    await primary(sign)
    await go_down(hass, world, 600)
    assert titles(phone) == ["noir is down"]
    # The primary did not see it dry again, but nobody was told here that it was wet.
    await sink.turn("off")
    assert titles(phone) == ["noir is down"]
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]


async def test_nothing_while_the_primary_is_up_or_only_the_link_is_broken(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await sink.turn("on")
    await sink.turn("off")
    await world.advance(hass, 900)
    await sink.turn("on")
    await world.advance(hass, 60)
    assert titles(phone) == ["Lifeboat lost contact with noir"]


async def test_what_happened_since_the_link_broke_is_told_with_the_outage(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await go_down(hass, world)
    await sink.turn("on")
    world.open_hosts.add("primary.test")
    await world.advance(hass, 1)
    await world.advance(hass, 900)
    assert titles(phone) == ["noir is down", DETECTED, "Lifeboat lost contact with noir"]
    phone.clear()
    for state in ("off", "on", "off", "on", "off"):
        await sink.turn(state)
    assert not phone
    await go_down(hass, world, 15)
    # That it was wet is known.
    assert titles(phone) == ["noir is down"]
    await world.advance(hass, 45)
    assert titles(phone) == ["noir is down", NO_MORE]


async def test_a_new_alarm_after_the_link_broke(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await go_down(hass, world)
    await sink.turn("on")
    world.open_hosts.add("primary.test")
    await world.advance(hass, 1)
    await world.advance(hass, 870)
    # It is dry for a while, but by the time that this counts, nothing is announced any more.
    await sink.turn("off")
    await world.advance(hass, 30)
    await world.advance(hass, 60)
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED, "Lifeboat lost contact with noir"]
    phone.clear()
    await go_down(hass, world, 15)
    assert titles(phone) == ["noir is down", DETECTED]


async def test_on_unavailable_on_is_no_new_alarm(hass: HomeAssistant, sink: Sensors, primary, world: World, phone) -> None:
    await sink.turn("on")
    await primary("lifeboat/heartbeat")
    # As with a change of the broker, which takes the sensors along.
    await sink.turn("unavailable")
    await go_down(hass, world)
    for state in ("on", "unavailable", "unknown", "on", None, "on"):
        await sink.turn(state)
    assert titles(phone) == ["noir is down"]


async def test_off_unavailable_on_is_an_alarm(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await sink.turn("unavailable")
    await go_down(hass, world)
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]


async def test_a_first_value_during_the_outage_that_is_on(hass: HomeAssistant, sensors: Sensors, world: World, phone) -> None:
    await sensors.share()
    await sensors.turn("unavailable")
    await go_down(hass, world)
    await sensors.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]


THINGS = {
    "moisture": ("Water detected", "No more water"),
    "smoke": ("Smoke detected", "No more smoke"),
    "gas": ("Gas detected", "No more gas"),
    "carbon_monoxide": ("Carbon monoxide detected", "No more carbon monoxide"),
    "heat": ("Heat detected", "No more heat"),
}


async def test_all_five_classes_and_no_other(hass: HomeAssistant, sensors: Sensors, world: World, phone) -> None:
    assert set(THINGS) == SAFETY_CLASSES
    for device_class in (*THINGS, "door", "cold", "problem", None):
        await sensors.share(f"binary_sensor.{device_class}", f"The {device_class}", device_class)
    # Not everything that is on is a binary sensor, whatever its class.
    await sensors.share("sensor.soil", "Soil", "moisture")
    await sensors.share("light.sink", "Light", None)
    # Not every leak sensor here is one that the primary shares.
    sensors.attributes["binary_sensor.own"] = {"device_class": "moisture"}
    everything = list(sensors.attributes)
    for entity_id in everything:
        await sensors.turn("off", entity_id)
    await go_down(hass, world)
    phone.clear()
    for state, which in (("on", 0), ("off", 1)):
        for entity_id in everything:
            await sensors.turn(state, entity_id)
        await world.advance(hass, 60)
        assert titles(phone) == [f"{texts[which]}: The {device_class}" for device_class, texts in THINGS.items()]
        phone.clear()


async def test_the_class_can_be_in_the_registry_only(hass: HomeAssistant, sink: Sensors, home: Home, world: World, phone) -> None:
    del sink.attributes[SINK]["device_class"]
    await go_down(hass, world)
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]
    # What the user made of it counts.
    home.entities.async_update_entity(SINK, device_class="door")
    await sink.turn("off")
    await world.advance(hass, 60)
    assert len(phone) == 2


async def test_off_is_announced_only_after_on(hass: HomeAssistant, standby: MockConfigEntry, sink: Sensors, world: World, phone) -> None:
    await sink.share("binary_sensor.boiler", "Boiler")
    await sink.turn("on", "binary_sensor.boiler")
    await sink.primary("lifeboat/heartbeat")
    await go_down(hass, world)
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]
    await sink.turn("unavailable")
    await sink.turn("unavailable", "binary_sensor.boiler")

    await restart(hass, standby)
    # It has said so already.
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]
    await sink.turn("off", "binary_sensor.boiler")
    await sink.turn("off")
    await world.advance(hass, 30)
    # From here on it counts again.
    await restart(hass, standby)
    await world.advance(hass, 59)
    assert titles(phone) == ["noir is down", DETECTED]
    await world.advance(hass, 1)
    assert titles(phone) == ["noir is down", DETECTED, NO_MORE]


@pytest.mark.parametrize("state", ["on", "off"])
async def test_what_a_sensor_did_during_a_restart_of_the_standby(hass: HomeAssistant, standby: MockConfigEntry, sink: Sensors, world: World, phone, state: str) -> None:
    await go_down(hass, world)
    if state == "off":
        await sink.turn("on")
    phone.clear()
    assert await hass.config_entries.async_unload(standby.entry_id)
    await sink.turn(state)
    assert await hass.config_entries.async_setup(standby.entry_id)
    await hass.async_block_till_done()
    assert titles(phone) == ([DETECTED] if state == "on" else [])
    await world.advance(hass, 60)
    assert titles(phone) == [DETECTED if state == "on" else NO_MORE]


async def test_what_was_noted_before_a_restart_of_the_standby(hass: HomeAssistant, standby: MockConfigEntry, sink: Sensors, primary, world: World, phone) -> None:
    await go_down(hass, world, 20)
    await sink.turn("on")
    assert await hass.config_entries.async_unload(standby.entry_id)
    # It is asleep, or its integration does not start.
    await sink.turn(None)
    assert await hass.config_entries.async_setup(standby.entry_id)
    await go_down(hass, world, 600)
    assert titles(phone) == ["noir is down", DETECTED]
    await primary("lifeboat/heartbeat")
    phone.clear()

    # Forgotten in the store as well.
    await sink.turn("off")
    await sink.turn("on")
    await primary("lifeboat/heartbeat")
    assert await hass.config_entries.async_unload(standby.entry_id)
    await sink.turn(None)
    assert await hass.config_entries.async_setup(standby.entry_id)
    await go_down(hass, world, 600)
    assert titles(phone) == ["noir is down"]


async def test_a_sensor_that_is_on_when_the_standby_starts_after_a_power_cut(hass: HomeAssistant, standby: MockConfigEntry, sink: Sensors, primary, world: World, phone) -> None:
    await sink.turn("on")
    await restart(hass, standby)
    await go_down(hass, world, 600)
    # Whether the primary was there to report it is not known.
    assert titles(phone) == ["noir is down", DETECTED]
    await primary("lifeboat/heartbeat")
    await go_down(hass, world)
    assert titles(phone) == ["noir is down", DETECTED, "noir is back", "noir is down"]


async def test_an_undelivered_safety_alert_survives_a_restart(hass: HomeAssistant, standby: MockConfigEntry, sink: Sensors, world: World) -> None:
    push = Push(hass, "phone")
    await go_down(hass, world)
    await sink.turn("on")
    await restart(hass, standby)
    push.reachable = True
    await world.advance(hass, 60)
    assert sorted(push.delivered) == [DETECTED, "noir is down"]


async def test_once_the_primary_is_back_only_what_is_pending_is_sent(hass: HomeAssistant, sink: Sensors, primary, world: World) -> None:
    push = Push(hass, "phone")
    await go_down(hass, world)
    await sink.turn("on")
    await primary("lifeboat/heartbeat")
    await sink.turn("off")
    push.reachable = True
    await world.advance(hass, 60)
    assert sorted(push.delivered) == [DETECTED, "noir is back"]


async def test_the_next_outage_starts_afresh(hass: HomeAssistant, sink: Sensors, primary, world: World, phone) -> None:
    await sink.share("binary_sensor.boiler", "Boiler")
    await go_down(hass, world)
    await sink.turn("on")
    await sink.turn("on", "binary_sensor.boiler")
    await primary("lifeboat/heartbeat")
    await sink.turn("off")
    await primary("lifeboat/heartbeat")
    phone.clear()
    await go_down(hass, world)
    await sink.turn("off", "binary_sensor.boiler")
    await world.advance(hass, 60)
    assert titles(phone) == ["noir is down"]
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]


async def test_a_sensor_that_keeps_changing_does_not_pile_up_messages(hass: HomeAssistant, sink: Sensors, world: World) -> None:
    push = Push(hass, "phone")
    await go_down(hass, world)
    for _ in range(3):
        await sink.turn("on")
        await sink.turn("off")
        await world.advance(hass, 60)
    push.reachable = True
    await world.advance(hass, 60)
    # That of the outage has a slot of its own.
    push.delivered.remove("noir is down")
    assert push.delivered == [DETECTED, NO_MORE]


async def test_a_sensor_that_keeps_changing_does_not_keep_a_slow_action_from_getting_the_alarm(hass: HomeAssistant, sink: Sensors, world: World) -> None:
    push = Push(hass, "phone")
    await go_down(hass, world)
    await sink.turn("on")
    await sink.turn("off")
    # The second try is under way when the sensor has been off long enough.
    slow = Slow(hass, "phone")
    await world.advance(hass, 60)
    for state in ("on", "off") * 10:
        await sink.turn(state)
    # One for the outage and one for the alarm.
    assert (slow.calls, slow.canceled) == (2, 0)
    slow.go.set()
    await until(lambda: len(slow.accepted) == 2)
    assert (sorted(slow.accepted), push.delivered) == ([DETECTED, "noir is down"], [])


async def test_a_sensor_that_is_on_when_it_is_labeled(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await sink.describe(SINK)
    await sink.turn("on")
    await sink.describe()
    await sink.turn("unavailable")
    await sink.turn("on")
    await go_down(hass, world)
    assert titles(phone) == ["noir is down"]


async def test_a_sensor_that_turned_off_while_it_was_not_labeled(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await sink.turn("on")
    await sink.describe(SINK)
    await sink.turn("off")
    await sink.describe()
    await go_down(hass, world)
    assert titles(phone) == ["noir is down"]
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]


async def test_an_action_that_cancels_a_call_gets_the_next_alarm(hass: HomeAssistant, sink: Sensors, world: World) -> None:
    received: list[str] = []

    async def canceled_at_first(call: ServiceCall) -> None:
        received.append(call.data["title"])
        if call.data["title"] == DETECTED and received.count(DETECTED) == 1:
            raise asyncio.CancelledError

    await go_down(hass, world)
    hass.services.async_register("notify", "phone", canceled_at_first)
    await sink.turn("on")
    # It dries while nothing is announced, and gets wet again.
    world.open_hosts.add("primary.test")
    await world.advance(hass, 1)
    await world.advance(hass, 900)
    await sink.turn("off")
    await world.advance(hass, 60)
    await sink.turn("on")
    assert received.count(DETECTED) == 1
    await go_down(hass, world, 15)
    assert received.count(DETECTED) == 2


async def test_what_was_known_of_a_sensor_is_forgotten_when_it_is_taken_off_the_page(hass: HomeAssistant, sink: Sensors, primary, world: World, phone) -> None:
    await sink.turn("on")
    await primary("lifeboat/heartbeat")
    await sink.describe(SINK)
    await sink.turn("off")
    await sink.turn("unavailable")
    await sink.describe()
    await go_down(hass, world)
    await sink.turn("on")
    assert titles(phone) == ["noir is down", DETECTED]


async def test_an_alarm_is_not_announced_once_its_sensor_has_been_taken_off_the_page(hass: HomeAssistant, sink: Sensors, world: World, phone) -> None:
    await sink.turn("on")
    await sink.describe(SINK)
    await go_down(hass, world)
    assert titles(phone) == ["noir is down"]


async def test_a_sensor_deleted_before_the_declaration(hass: HomeAssistant, sink: Sensors, home: Home, world: World, phone) -> None:
    await sink.share("binary_sensor.boiler", "Boiler")
    await go_down(hass, world, 20)
    await sink.turn("on")
    await sink.turn("on", "binary_sensor.boiler")
    await sink.turn(None)
    home.entities.async_remove(SINK)
    await world.advance(hass, 160)
    assert titles(phone) == ["noir is down", "Water detected: Boiler"]


async def test_a_sensor_without_an_area_and_a_primary_without_a_name(hass: HomeAssistant, standby: MockConfigEntry, sensors: Sensors, world: World, phone, hass_storage: dict[str, Any]) -> None:
    await sensors.share(area=None)
    await sensors.turn("off")
    await go_down(hass, world)
    await sensors.turn("on")
    assert phone[1].data["message"] == "Noticed by the standby while noir is down."
    assert await hass.config_entries.async_unload(standby.entry_id)
    # What is stored about the primary cannot be read.
    hass_storage["lifeboat.standby"]["data"]["primary"] = None
    assert await hass.config_entries.async_setup(standby.entry_id)
    await sensors.turn("off")
    await world.advance(hass, 60)
    assert phone[2].data["message"] == "Noticed by the standby while the main server is down."


async def test_the_outage_alert_does_not_depend_on_the_safety_alerts(
    hass: HomeAssistant, standby: MockConfigEntry, sink: Sensors, primary, world: World, phone, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(self: SafetyWatch) -> None:
        raise RuntimeError("broken")

    for method in ("start", "heard", "went_down", "shown_changed"):
        monkeypatch.setattr(SafetyWatch, method, broken)
    await restart(hass, standby)
    for command in (HELLO, "lifeboat/heartbeat"):
        assert (await primary(command))["success"]
    await sink.describe()
    assert (await primary("lifeboat/goodbye"))["success"]
    await go_down(hass, world, 600)
    assert titles(phone) == ["noir is down"]
    assert hass_storage["lifeboat.standby"]["data"]["status"] == "down"
    assert hass.states.get("binary_sensor.lifeboat_primary").state == "off"
    await primary("lifeboat/heartbeat")
    assert titles(phone) == ["noir is down", "noir is back"]
    assert "RuntimeError: broken" in caplog.text


async def test_a_sensor_that_cannot_be_announced_does_not_cost_the_others_their_alert(
    hass: HomeAssistant, sink: Sensors, world: World, phone, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await sink.share("binary_sensor.boiler", "Boiler")
    area_of = er.async_get_effective_area_id

    def broken(hass: HomeAssistant, entry: er.RegistryEntry) -> str | None:
        if entry.entity_id == SINK:
            raise RuntimeError("broken")
        return area_of(hass, entry)

    monkeypatch.setattr(er, "async_get_effective_area_id", broken)
    await go_down(hass, world, 20)
    await sink.turn("on")
    await sink.turn("on", "binary_sensor.boiler")
    await world.advance(hass, 160)
    assert titles(phone) == ["noir is down", "Water detected: Boiler"]
    assert f"Could not announce {SINK}" in caplog.text
