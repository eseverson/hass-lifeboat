"""The commands the primary sends to the standby."""

import asyncio
import re
from typing import Any

import probatio as vol
from homeassistant.components import websocket_api
from homeassistant.components.lock import CONF_DEFAULT_CODE
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CoreState, HomeAssistant, State, callback, split_entity_id
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .const import DASHBOARD_PATH, PROTOCOL, RADIO_FREE_LIMIT, REASON_NO_MATTER, REASON_STARTING, REASON_UPDATE
from .entries import REASON_OWN_KEY, EntryFailed, SharedEntry, async_has_set_key, async_release, async_release_others, async_set_up
from .matter import MatterFailed, MatterNotReady, OtherDevice, async_check_node, async_commission, async_fabric, async_find_node, async_own_index, async_remove_node
from .naming import async_apply, async_entities_of, async_still_shown, entity_key
from .plan import ENTRY_KINDS, Kind
from .watch import AlertNotAccepted, Primary, Watcher, async_get_watcher
from .zigbee import NetworkInUse, SharedNetwork, ZigbeeFailed, async_prepare, async_prepared_entry, async_release_network, async_zha_entries

# Why a device would not work here in an outage, for the user of the primary.
REASON_GONE = "The standby no longer has this device: take the label off, wait until it is released, and label it again"
REASON_NO_ANSWER = "The standby got no answer from the device"
REASON_NO_ENTITY = "The standby has no entity of this device"
REASON_NO_PAGE = f"The standby could not add its page: {DASHBOARD_PATH} is already in use there, or its log says what went wrong"
REASON_NOT_SHOWN = "The standby's page does not show this device"
REASON_NOT_LOADED = "The device is set up on the standby but not running there: see Settings > Devices & services there"

# Why the standby may still be using the Zigbee radio, for the user of the primary.
REASON_ZHA_RUNS = "ZHA, Home Assistant's Zigbee integration, could not be stopped on the standby: see the log there, or restart Home Assistant there"
REASON_ZHA_SLOW = f"ZHA, Home Assistant's Zigbee integration, has not stopped on the standby within {RADIO_FREE_LIMIT} seconds"

# A text would otherwise pass for the list of its letters.
_IDS = vol.Schema([str])


def _schema(fields: dict[Any, Any]) -> vol.All:
    """Accept fields we do not know: the primary may be months newer than the standby."""
    return vol.All(vol.Schema(fields, extra=vol.ALLOW_EXTRA))


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    for command in (ws_hello, ws_heartbeat, ws_goodbye, ws_adopt_matter, ws_release_matter, ws_find_matter, ws_adopt_entry, ws_release_entry, ws_prepare_zigbee, ws_release_zigbee, ws_free_radio, ws_describe, ws_test, ws_test_alert):
        websocket_api.async_register_command(hass, command)


@callback
def _watcher(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> Watcher | None:
    """The running standby, or an error reply if there is none."""
    if (watcher := async_get_watcher(hass)) is None:
        connection.send_error(msg["id"], "not_standby", "This instance is not set up as a Lifeboat standby")
    return watcher


@websocket_api.websocket_command(
    _schema(
        {
            vol.Required("type"): "lifeboat/hello",
            vol.Required("protocol"): int,
            vol.Required("primary_name"): str,
            vol.Required("primary_host"): str,
            vol.Required("primary_port"): cv.port,
            vol.Optional("router_host", default=None): vol.Any(str, None),
        }
    )
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_hello(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Remember the primary and describe this standby."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    await watcher.async_hello(Primary(msg["primary_name"], msg["primary_host"], msg["primary_port"], msg["router_host"]))
    fabric, label = await async_fabric(hass)
    connection.send_result(msg["id"], {"protocol": PROTOCOL, "matter_fabric": fabric, "matter_label": label})


@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/heartbeat"}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_heartbeat(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Note that the primary is up, and say what is wrong with the alerts: it is the primary that the user looks at."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    # Accepting it would arm a detector that has nothing to probe and no name to report.
    if watcher.primary is None:
        connection.send_error(msg["id"], "not_paired", "Send lifeboat/hello first")
        return
    await watcher.async_heartbeat()
    problems = watcher.alert_problems
    connection.send_result(msg["id"], {} if problems is None else {"alert_problems": problems})


@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/goodbye"}))
@websocket_api.require_admin
@callback
def ws_goodbye(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    watcher.async_goodbye()
    connection.send_result(msg["id"], {})


# The field is named token because Home Assistant logs messages at debug level, and leaves out what has that name.
@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/adopt_matter", vol.Required("token"): str}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_adopt_matter(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Pair with a device the primary has opened to pairing."""
    if _watcher(hass, connection, msg) is None:
        return
    try:
        node_id = await async_commission(hass, msg["token"])
    except MatterFailed as err:
        connection.send_error(msg["id"], "matter_failed", str(err))
        return
    connection.send_result(msg["id"], {"node_id": node_id, "fabric_index": await async_own_index(hass, node_id)})


@websocket_api.websocket_command(
    _schema(
        {
            vol.Required("type"): "lifeboat/release_matter",
            vol.Required("node_id"): int,
            vol.Optional("vendor_id", default=None): vol.Any(int, None),
            vol.Optional("product_id", default=None): vol.Any(int, None),
            vol.Optional("serial_number", default=None): vol.Any(str, None),
            vol.Optional("unique_id", default=None): vol.Any(str, None),
        }
    )
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_release_matter(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Unpair from a device."""
    if _watcher(hass, connection, msg) is None:
        return
    try:
        await async_remove_node(hass, msg["node_id"], msg["vendor_id"], msg["product_id"], msg["serial_number"], msg["unique_id"])
    except OtherDevice as err:
        connection.send_error(msg["id"], "other_device", str(err))
        return
    except MatterFailed as err:
        connection.send_error(msg["id"], "matter_failed", str(err))
        return
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(
    _schema(
        {
            vol.Required("type"): "lifeboat/find_matter",
            vol.Required("vendor_id"): int,
            vol.Required("product_id"): int,
            vol.Optional("serial_number", default=None): vol.Any(str, None),
            vol.Optional("unique_id", default=None): vol.Any(str, None),
        }
    )
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_find_matter(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Say which node a device is here, for a primary that has lost its record."""
    if _watcher(hass, connection, msg) is None:
        return
    try:
        node_id = async_find_node(hass, msg["vendor_id"], msg["product_id"], msg["serial_number"], msg["unique_id"])
    except MatterFailed as err:
        connection.send_error(msg["id"], "matter_failed", str(err))
        return
    connection.send_result(msg["id"], {"node_id": node_id, "fabric_index": None if node_id is None else await async_own_index(hass, node_id)})


@websocket_api.websocket_command(
    _schema(
        {
            vol.Required("type"): "lifeboat/adopt_entry",
            vol.Required("kind"): str,
            vol.Required("host"): str,
            vol.Required("unique_id"): str,
            vol.Optional("port", default=None): vol.Any(cv.port, None),
            # Named like that in lifeboat/adopt_matter, for the same reason.
            vol.Optional("token", default=None): vol.Any(str, None),
            vol.Optional("options", default=dict): dict,
            # What the primary has on record for the device.
            vol.Optional("entry_id", default=None): vol.Any(str, None),
        }
    )
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_adopt_entry(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Connect to a WLED or ESPHome device of the primary, in addition to it."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    if msg["kind"] not in ENTRY_KINDS:
        connection.send_error(msg["id"], "entry_failed", REASON_UPDATE)
        return
    try:
        entry = await async_set_up(hass, watcher, SharedEntry(**{name: msg[name] for name in ("kind", "host", "unique_id", "port", "token", "options")}), msg["entry_id"])
    except EntryFailed as err:
        connection.send_error(msg["id"], "entry_failed", str(err))
        return
    connection.send_result(msg["id"], {"entry_id": entry.entry_id, "unique_id": entry.unique_id})


@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/release_entry", vol.Required("entry_id"): str}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_release_entry(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Disconnect from a device, unless it was the user who set it up here."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    try:
        await async_release(hass, watcher, msg["entry_id"])
    except EntryFailed as err:
        connection.send_error(msg["id"], "entry_failed", str(err))
        return
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(
    _schema(
        {
            vol.Required("type"): "lifeboat/prepare_zigbee",
            vol.Required("entry_id"): str,
            vol.Required("title"): str,
            vol.Optional("unique_id", default=None): vol.Any(str, None),
            vol.Required("version"): int,
            vol.Required("minor_version"): int,
            vol.Required("data"): dict,
            vol.Required("made"): vol.Coerce(float),
            vol.Optional("alarms", default=list): [str],
            # Named like that in lifeboat/adopt_matter, for the same reason: the database contains the key of the network, and the options can hold the code of the alarm panel.
            vol.Required("token"): {vol.Required("database"): str, vol.Required("options"): dict},
        }
    )
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_prepare_zigbee(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Keep a copy of the primary's Zigbee network for an outage. Nothing contacts the radio."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    fields = {name: msg[name] for name in ("entry_id", "title", "unique_id", "version", "minor_version", "data", "made", "alarms")}
    try:
        await async_prepare(hass, watcher, SharedNetwork(**fields, options=msg["token"]["options"], token=msg["token"]["database"]))
    except NetworkInUse as err:
        connection.send_error(msg["id"], "busy", str(err))
        return
    except ZigbeeFailed as err:
        connection.send_error(msg["id"], "zigbee_failed", str(err))
        return
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/release_zigbee"}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_release_zigbee(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Delete the copy of the primary's Zigbee network, which contains its key."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    try:
        await async_release_network(hass, watcher)
    except ZigbeeFailed as err:
        connection.send_error(msg["id"], "zigbee_failed", str(err))
        return
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/free_radio"}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_free_radio(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Let go of the Zigbee radio, because the primary is about to start its ZHA. A result means that ZHA has stopped here and stays off; whether the radio was in use until now is only for the log there."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    if (radio := watcher.radio) is None:
        # Lifeboat could not start what takes the radio, but Home Assistant starts ZHA by itself if the standby crashed with it enabled.
        entry, _ = async_zha_entries(hass)
        was_busy, reason = False, REASON_ZHA_RUNS if entry is not None and entry.disabled_by is None else None
    else:
        was_busy = radio.is_busy
        try:
            async with asyncio.timeout(RADIO_FREE_LIMIT):
                reason = None if await radio.async_let_go() else REASON_ZHA_RUNS
        except TimeoutError:
            # Letting go goes on without this.
            reason = REASON_ZHA_SLOW
    if reason is not None:
        connection.send_error(msg["id"], "radio_in_use", reason)
        return
    connection.send_result(msg["id"], {"held": was_busy})


@websocket_api.websocket_command(
    _schema(
        {
            vol.Required("type"): "lifeboat/describe",
            vol.Required("devices"): list,
            # What the primary holds on to without having anything to say about it.
            vol.Optional("held", default=list): list,
            # The unique IDs of WLED and ESPHome devices that it could not share yet.
            vol.Optional("wanted", default=list): list,
        }
    )
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_describe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Take over the names and areas of the primary, and show what it shares. What it only holds on to stays shown if it was. This is all the primary holds, so what else Lifeboat has set up here is let go of."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    shown, missing, unchecked = async_apply(hass, msg["devices"], watcher.shown, async_prepared_entry(hass, watcher))
    shown += async_still_shown(hass, msg["held"], [entity_id for entity_id in watcher.shown if entity_id not in shown])
    await watcher.async_set_shown(shown)
    connection.send_result(msg["id"], {"missing": missing, "unchecked": unchecked})
    try:
        held = {ref for item in (*msg["devices"], *msg["held"]) for ref in _IDS(item["standby_ref"])}
        wanted = _IDS(msg["wanted"])
    except (KeyError, TypeError, vol.Invalid):
        # It could be about any of them.
        return
    await async_release_others(hass, watcher, held, wanted)


@websocket_api.websocket_command(
    _schema(
        {
            vol.Required("type"): "lifeboat/test",
            vol.Required("kind"): str,
            vol.Required("standby_ref"): [str],
            # Those the page is to show, as in lifeboat/describe.
            vol.Optional("entities", default=list): [vol.Schema({vol.Required("key"): str, vol.Required("entity_id"): str}, extra=vol.ALLOW_EXTRA)],
            vol.Optional("vendor_id", default=None): vol.Any(int, None),
            vol.Optional("product_id", default=None): vol.Any(int, None),
            vol.Optional("serial_number", default=None): vol.Any(str, None),
            vol.Optional("unique_id", default=None): vol.Any(str, None),
        }
    )
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_test(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Say whether a device would work from here in an outage. Only reads: testing must not move or switch anything, nor change what is here."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    if hass.state is not CoreState.running:
        # Much is still unavailable, which says nothing about an outage later on.
        connection.send_error(msg["id"], "not_ready", REASON_STARTING)
        return
    entries = async_entities_of(hass, msg["kind"], msg["standby_ref"])
    match msg["kind"]:
        case Kind.MATTER:
            result = {"evidence": "live"}
            reason = await _test_matter(hass, msg)
        case Kind.MQTT:
            # The broker repeats what the device last said. That it still answers is not known.
            result = {"evidence": "mirrored"}
            reason = _test_entities(hass, entries)
        case Kind.WLED | Kind.ESPHOME:
            result = {"evidence": "live"}
            reason = await _test_entry(hass, msg, entries)
        case _:
            result = {}
            reason = REASON_UPDATE
    if reason is None:
        reason = _test_page(hass, msg["entities"], entries, watcher)
    # The entities are named because a version that does not know the field would leave them out, and the primary must not take that for a yes.
    connection.send_result(msg["id"], {"ok": True, **result, "confirmed": [entity["entity_id"] for entity in msg["entities"]]} if reason is None else {"ok": False, **result, "reason": reason})


@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/test_alert"}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_test_alert(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Let the user see whether an alert would reach them."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    if hass.state is not CoreState.running:
        # The action of a phone may still be missing.
        connection.send_error(msg["id"], "not_ready", REASON_STARTING)
        return
    try:
        await watcher.async_test_alert()
    except AlertNotAccepted as err:
        connection.send_error(msg["id"], "test_alert_failed", str(err))
        return
    connection.send_result(msg["id"], {})


async def _test_matter(hass: HomeAssistant, msg: dict[str, Any]) -> str | None:
    """Why a Matter device cannot be used from here, or None if it answered."""
    if not msg["standby_ref"] or not msg["standby_ref"][0].isdecimal():
        return REASON_GONE
    try:
        await async_check_node(hass, int(msg["standby_ref"][0]), msg["vendor_id"], msg["product_id"], msg["serial_number"], msg["unique_id"])
    except OtherDevice:
        return REASON_GONE
    except MatterNotReady:
        return REASON_NO_MATTER
    except MatterFailed:
        return REASON_NO_ANSWER
    return None


async def _test_entry(hass: HomeAssistant, msg: dict[str, Any], entries: list[er.RegistryEntry]) -> str | None:
    """Why a device with a config entry of its own cannot be used from here, as far as the entry tells. Whether the device answers is up to its entities: the integration is connected to it, or polls it."""
    entry = hass.config_entries.async_get_entry(msg["standby_ref"][0]) if msg["standby_ref"] else None
    if entry is None or entry.domain != msg["kind"]:
        return REASON_GONE
    if entry.state is not ConfigEntryState.LOADED:
        return REASON_NOT_LOADED
    if await async_has_set_key(hass, entry):
        # It would work, but at the expense of the primary.
        return REASON_OWN_KEY
    if not any(hass.states.get(entity.entity_id) for entity in entries):
        return REASON_NO_ENTITY
    return None


@callback
def _test_entities(hass: HomeAssistant, entries: list[er.RegistryEntry]) -> str | None:
    """Why a device cannot be used from here, judged by its entities, or None if it can."""
    states = [state for entry in entries if (state := hass.states.get(entry.entity_id))]
    if not states:
        return REASON_NO_ENTITY
    if unavailable := [state.entity_id for state in states if state.state == STATE_UNAVAILABLE]:
        return f"Unavailable on the standby: {', '.join(unavailable)}"
    return None


@callback
def _test_page(hass: HomeAssistant, wanted: list[dict[str, Any]], entries: list[er.RegistryEntry], watcher: Watcher) -> str | None:
    """Why the user cannot operate these entities of a device from the page, or None if that is possible. A device can answer for a part that does not."""
    if not watcher.has_page():
        return REASON_NO_PAGE
    shown = watcher.shown
    if wanted:
        here = {(entry.domain, entity_key(entry.platform, entry.unique_id)): entry for entry in entries}
        found = {entity["entity_id"]: here.get((split_entity_id(entity["entity_id"])[0], entity["key"])) for entity in wanted}
    else:
        found = {entry.entity_id: entry for entry in entries if entry.entity_id in shown}
    if not found:
        return REASON_NOT_SHOWN
    if missing := [entity_id for entity_id, entry in found.items() if entry is None]:
        return f"The standby does not have {', '.join(missing)}"

    offered = list(found.values())
    states = {entry.entity_id: hass.states.get(entry.entity_id) for entry in offered}
    for trouble, affected in (
        ("Not on the standby's page:", [entry.entity_id for entry in offered if entry.entity_id not in shown]),
        ("Disabled on the standby:", [entry.entity_id for entry in offered if entry.disabled]),
        # Without a state, it is only registered.
        ("Unavailable on the standby:", [entity_id for entity_id, state in states.items() if state is None or state.state == STATE_UNAVAILABLE]),
        ("Needs a code, which the page cannot ask for: set a default code on the standby for", [entry.entity_id for entry in offered if _lacks_code(entry, states[entry.entity_id])]),
    ):
        if affected:
            return f"{trouble} {', '.join(affected)}"
    return None


def _lacks_code(entry: er.RegistryEntry, state: State | None) -> bool:
    """Whether Home Assistant would refuse to operate a lock without a code, going by the same rule."""
    if state is None or entry.domain != LOCK_DOMAIN or not (code_format := state.attributes.get("code_format")):
        return False
    return re.match(code_format, entry.options.get(LOCK_DOMAIN, {}).get(CONF_DEFAULT_CODE, "")) is None
