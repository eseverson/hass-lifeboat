"""The commands the primary sends to the standby for the outage alert. Those about devices are in device_api, which the alert has to work without."""

import logging
from dataclasses import dataclass
from itertools import count
from typing import Any, Final

import probatio as vol
from homeassistant.components import websocket_api
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.importlib import async_import_module
from homeassistant.loader import async_get_integration
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, ERROR_NOT_STARTED, ERROR_OTHER_PRIMARY, PROTOCOL, REASON_NOT_STARTED, REASON_STARTING
from .watch import AlertNotAccepted, Primary, Watcher, async_get_watcher

_LOGGER = logging.getLogger(__name__)

DEVICE_API: Final = f"{__package__}.device_api"
# What it answers.
DEVICE_COMMANDS: Final = (
    "lifeboat/adopt_matter",
    "lifeboat/release_matter",
    "lifeboat/find_matter",
    "lifeboat/adopt_entry",
    "lifeboat/adopt_homekit",
    "lifeboat/release_entry",
    "lifeboat/prepare_zigbee",
    "lifeboat/release_zigbee",
    "lifeboat/free_radio",
    "lifeboat/test_zigbee_takeover",
    "lifeboat/describe",
    "lifeboat/test",
)

# The connection that has said hello last. The primary does not say it again if only Lifeboat is reloaded here.
CONNECTION: HassKey[websocket_api.ActiveConnection] = HassKey("lifeboat_connection")


@dataclass(frozen=True)
class Caller:
    """Who said hello over a connection."""

    # Counts the connections in the order of their first hello.
    number: int
    instance_id: str | None


# By connection, for as long as it is open.
_CALLERS: HassKey[dict[websocket_api.ActiveConnection, Caller]] = HassKey("lifeboat_callers")
_NUMBERS = count(1)


def schema(fields: dict[Any, Any]) -> vol.All:
    """Accept fields we do not know: the primary may be months newer than the standby."""
    return vol.All(vol.Schema(fields, extra=vol.ALLOW_EXTRA))


async def async_register_commands(hass: HomeAssistant) -> None:
    """Register all commands. If those about devices cannot be loaded, they say so to the primary."""
    for command in (ws_hello, ws_heartbeat, ws_goodbye, ws_test_alert):
        websocket_api.async_register_command(hass, command)
    try:
        device_api = await async_import_module(hass, DEVICE_API)
        device_api.async_register_commands(hass)
    except Exception:
        _LOGGER.exception("The standby cannot take or test any devices. Outages are announced all the same")
        for name in DEVICE_COMMANDS:
            websocket_api.async_register_command(hass, name, _ws_not_started, vol.Schema({vol.Required("type"): name, vol.Required("id"): cv.positive_int}, extra=vol.ALLOW_EXTRA))


@websocket_api.require_admin
@callback
def _ws_not_started(_hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_error(msg["id"], ERROR_NOT_STARTED, REASON_NOT_STARTED)


@callback
def running_watcher(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any], *, replacing: bool = False) -> Watcher | None:
    """The running standby, or an error reply if there is none, or if it watches another server than the one that asks. With replacing, that one is to be watched from now on."""
    if (watcher := async_get_watcher(hass)) is None:
        connection.send_error(msg["id"], "not_standby", "This instance is not set up as a Lifeboat standby")
        return None
    caller = hass.data.get(_CALLERS, {}).get(connection)
    if caller is not None and not replacing and watcher.is_other(caller.instance_id):
        connection.send_error(msg["id"], ERROR_OTHER_PRIMARY, f"The standby already watches another main server, {watcher.primary.name}")
        return None
    return watcher


@callback
def _note_caller(hass: HomeAssistant, connection: websocket_api.ActiveConnection, instance_id: str | None) -> None:
    """Remember who is at the other end until the connection is closed."""
    callers = hass.data.setdefault(_CALLERS, {})
    known = callers.get(connection)
    callers[connection] = Caller(known.number if known else next(_NUMBERS), instance_id)
    # Home Assistant calls these when the connection is closed.
    connection.subscriptions[_CALLERS] = lambda: callers.pop(connection, None)


@websocket_api.websocket_command(
    schema(
        {
            vol.Required("type"): "lifeboat/hello",
            vol.Required("protocol"): int,
            vol.Required("primary_name"): str,
            vol.Required("primary_host"): str,
            vol.Required("primary_port"): cv.port,
            vol.Optional("router_host", default=None): vol.Any(str, None),
            vol.Optional("primary_id", default=None): vol.Any(str, None),
            # Only once the user has confirmed it.
            vol.Optional("replace", default=False): bool,
        }
    )
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_hello(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Remember the primary and describe this standby. A server other than the primary is refused: its heartbeats would hide an outage of the primary, and its first description would delete the primary's devices here."""
    _note_caller(hass, connection, msg["primary_id"])
    if (watcher := running_watcher(hass, connection, msg, replacing=msg["replace"])) is None:
        return
    hass.data[CONNECTION] = connection
    is_new = watcher.is_other(msg["primary_id"])
    await watcher.async_hello(Primary(msg["primary_name"], msg["primary_host"], msg["primary_port"], msg["router_host"], msg["primary_id"]))
    if is_new:
        watcher.entry.async_create_background_task(hass, _async_forget_network(hass, watcher), f"{DOMAIN} previous Zigbee network")
    versions = {"ha_version": HA_VERSION, "lifeboat_version": str((await async_get_integration(hass, DOMAIN)).version)}
    connection.send_result(msg["id"], {"protocol": PROTOCOL, **await _async_identity(hass), **versions})


async def _async_forget_network(hass: HomeAssistant, watcher: Watcher) -> None:
    """Delete the previous primary's Zigbee network. The new one may have none and would not ask for it, and in an outage, the standby would take the radio of the previous one."""
    try:
        device_api = await async_import_module(hass, DEVICE_API)
        await device_api.async_forget_network(hass, watcher)
    except Exception:
        _LOGGER.exception("The Zigbee network of the previous main server may still be on this standby")


async def _async_identity(hass: HomeAssistant) -> dict[str, str | None]:
    """What devices know this standby by. The primary has to get an answer in any case: without one, it sends no heartbeats."""
    try:
        device_api = await async_import_module(hass, DEVICE_API)
        return await device_api.async_identity(hass)
    except Exception:
        _LOGGER.exception("Could not tell the main server what devices know this standby by, so it shares no Matter and HomeKit devices. Outages are announced all the same")
        return {"matter_fabric": None, "matter_label": None, "homekit_controller": None, "homekit_key": None, "homekit_error": REASON_NOT_STARTED}


@websocket_api.websocket_command(schema({vol.Required("type"): "lifeboat/heartbeat"}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_heartbeat(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Note that the primary is up, and say what is wrong with the alerts: it is the primary that the user looks at."""
    if (watcher := running_watcher(hass, connection, msg)) is None:
        return
    # Accepting it would arm a detector that has nothing to probe and no name to report.
    if watcher.primary is None:
        connection.send_error(msg["id"], "not_paired", "Send lifeboat/hello first")
        return
    caller = hass.data.get(_CALLERS, {}).get(connection)
    await watcher.async_heartbeat(caller.number if caller else 0)
    problems = watcher.alert_problems
    connection.send_result(msg["id"], {} if problems is None else {"alert_problems": problems})


@websocket_api.websocket_command(schema({vol.Required("type"): "lifeboat/goodbye"}))
@websocket_api.require_admin
@callback
def ws_goodbye(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if (watcher := running_watcher(hass, connection, msg)) is None:
        return
    watcher.async_goodbye()
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(schema({vol.Required("type"): "lifeboat/test_alert"}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_test_alert(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Let the user see whether an alert would reach them."""
    if (watcher := running_watcher(hass, connection, msg)) is None:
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
