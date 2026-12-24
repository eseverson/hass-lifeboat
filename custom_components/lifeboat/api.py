"""The commands the primary sends to the standby."""

from typing import Any

import probatio as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN, PROTOCOL
from .matter import MatterFailed, OtherDevice, async_commission, async_fabric, async_find_node, async_own_index, async_remove_node
from .naming import async_apply, async_still_shown
from .watch import Primary, Watcher


def _schema(fields: dict[Any, Any]) -> vol.All:
    """Accept fields we do not know: the primary may be months newer than the standby."""
    return vol.All(vol.Schema(fields, extra=vol.ALLOW_EXTRA))


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    for command in (ws_hello, ws_heartbeat, ws_goodbye, ws_adopt_matter, ws_release_matter, ws_find_matter, ws_describe):
        websocket_api.async_register_command(hass, command)


@callback
def _watcher(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> Watcher | None:
    """The running standby, or an error reply if there is none."""
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        if isinstance(entry.runtime_data, Watcher):
            return entry.runtime_data
    connection.send_error(msg["id"], "not_standby", "This instance is not set up as a Lifeboat standby")
    return None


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
    connection.send_result(
        msg["id"],
        {
            "protocol": PROTOCOL,
            "ha_version": __version__,
            "integrations": sorted({entry.domain for entry in hass.config_entries.async_entries() if entry.state is ConfigEntryState.LOADED}),
            "matter_fabric": fabric,
            "matter_label": label,
        },
    )


@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/heartbeat"}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_heartbeat(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    # Accepting it would arm a detector that has nothing to probe and no name to report.
    if watcher.primary is None:
        connection.send_error(msg["id"], "not_paired", "Send lifeboat/hello first")
        return
    await watcher.async_heartbeat()
    connection.send_result(msg["id"], {})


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


@websocket_api.websocket_command(_schema({vol.Required("type"): "lifeboat/describe", vol.Required("devices"): list, vol.Optional("held", default=list): list}))
@websocket_api.require_admin
@websocket_api.async_response
async def ws_describe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Take over the names and areas of the primary, and show what it shares. What it only holds on to stays shown if it was."""
    if (watcher := _watcher(hass, connection, msg)) is None:
        return
    shown, missing = async_apply(hass, msg["devices"])
    shown += async_still_shown(hass, msg["held"], [entity_id for entity_id in watcher.shown if entity_id not in shown])
    await watcher.async_set_shown(shown)
    connection.send_result(msg["id"], {"missing": missing})
