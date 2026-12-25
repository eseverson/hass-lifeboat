"""Every call into Home Assistant's Matter integration and its Matter client, for both roles."""

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.util.hass_dict import HassKey

from .const import COMMISSION_TIMEOUT, INDEX_TIMEOUT, MATTER_TIMEOUT, PAIRING_TIMEOUT, TEST_TIMEOUT

# The Matter client library is only installed where Matter is used, so everything from it and from the integration is imported where it is needed.
if TYPE_CHECKING:
    from matter_server.client import MatterClient
    from chip.clusters.Objects import BasicInformation
    from matter_server.client.models.node import MatterNode

_LOGGER = logging.getLogger(__name__)

# OperationalCredentials, on the node itself.
_SUPPORTED_FABRICS = "0/62/2"
_COMMISSIONED_FABRICS = "0/62/3"
_CURRENT_FABRIC_INDEX = "0/62/5"

# Whether this standby is pairing a device.
_PAIRING: HassKey[bool] = HassKey("lifeboat_pairing")


# The Matter integration identifies a device as deviceid_<fabric>-<node>-<part>.
_DEVICE_ID = "deviceid_"


@dataclass(frozen=True)
class Pairings:
    """The controllers a Matter device is paired with."""

    # By fabric index.
    labels: Mapping[int, str | None]
    # The index of this server's own pairing.
    own: int


class MatterFailed(Exception):
    """A Matter call did not succeed. The text never quotes what was sent, which can be a pairing code."""


class MatterNotReady(MatterFailed):
    """Matter or the device cannot be reached right now, so nothing was tried."""


class OtherDevice(MatterFailed):
    """The node ID belongs to another device here than the one it was sent for, or to none."""


@asynccontextmanager
async def _calls(limit: float, level: int = logging.DEBUG) -> AsyncIterator[None]:
    """Turn every way in which a Matter call can fail into MatterFailed. The level is for logging what the text leaves out."""
    try:
        async with asyncio.timeout(limit):
            yield
    except asyncio.CancelledError:
        # The client cancels its calls when it loses the server. That is a failure like any other, unless this task is being cancelled too.
        if asyncio.current_task().cancelling():
            raise
        raise MatterFailed("The connection to the Matter server was lost") from None
    except MatterFailed:
        raise
    except TimeoutError:
        raise MatterFailed("The Matter server or the device did not answer in time") from None
    except Exception as err:
        # Any type, because the client also lets through what its parser and its connection raise. Only its name is logged: the rest can quote a pairing code.
        _LOGGER.log(level, "The Matter server or the device answered with %s", type(err).__name__)
        raise MatterFailed("The Matter server or the device answered with an error") from None


@callback
def _client(hass: HomeAssistant) -> MatterClient:
    if not hass.config_entries.async_loaded_entries("matter"):
        raise MatterNotReady("Matter is not running")
    from homeassistant.components.matter.helpers import get_matter  # noqa: PLC0415

    return get_matter(hass).matter_client


async def async_fabric(hass: HomeAssistant) -> tuple[str | None, str | None]:
    """The identity and label of this instance's Matter controller, as far as they can be read. An empty label means that it has none."""
    try:
        client = _client(hass)
    except MatterNotReady:
        return None, None
    if (info := client.server_info) is None:
        return None, None
    fabric = f"{info.compressed_fabric_id:016X}"
    try:
        async with _calls(10):
            return fabric, await client.get_fabric_label() or ""
    except MatterFailed:
        # An old or busy Matter server; the primary does not pair while the label is unknown.
        return fabric, None


@callback
def async_fabric_id(hass: HomeAssistant) -> str | None:
    """The identity of this instance's Matter controller as its unique IDs start with it, if it can be told."""
    try:
        info = _client(hass).server_info
    except MatterNotReady:
        return None
    return f"{info.compressed_fabric_id:016X}" if info else None


@callback
def _nodes(hass: HomeAssistant) -> dict[str, MatterNode]:
    """The nodes of this instance's Matter controller, by what the identifiers of all their devices begin with."""
    fabric = async_fabric_id(hass)
    return {f"{_DEVICE_ID}{fabric}-{node.node_id:016X}-": node for node in _client(hass).get_nodes()} if fabric else {}


@callback
def async_node_of(hass: HomeAssistant, device: dr.AnyDeviceEntry) -> str | None:
    """What the identifiers of every device of the Matter node this device is part of begin with.

    A device that was paired again keeps the identifiers of its old pairings, in no order. The integration's own helpers take any of them, so they miss the node.
    """
    found = {f"{fabric}-{node}-" for domain, value in device.identifiers if domain == "matter" and value.startswith(_DEVICE_ID) for fabric, node, *_ in [value.split("-")]}
    if len(found) > 1:
        found = (found & _nodes(hass).keys()) or found
    # Node IDs count up, so this is the newest pairing.
    return max(found, default=None)


# On the primary.


@callback
def _node(hass: HomeAssistant, device_id: str) -> tuple[MatterClient, MatterNode]:
    client = _client(hass)
    device = dr.async_get(hass).async_get(device_id)
    node = _nodes(hass).get(async_node_of(hass, device)) if device else None
    # The client answers for an unavailable node from its cache, which is no basis for changing pairings.
    if node is None or not node.available:
        raise MatterNotReady("The device cannot be reached")
    return client, node


async def async_pairings(hass: HomeAssistant, device_id: str) -> Pairings:
    """Read from the device which controllers it is paired with."""
    client, node = _node(hass, device_id)
    async with _calls(MATTER_TIMEOUT):
        labels = {fabric.fabric_index: fabric.fabric_label for fabric in await client.get_matter_fabrics(node.node_id)}
        own = (await client.read_attribute(node.node_id, _CURRENT_FABRIC_INDEX))[_CURRENT_FABRIC_INDEX]
    if own not in labels:
        raise MatterFailed("The device did not say which pairing belongs to this server")
    return Pairings(labels, own)


async def async_slots(hass: HomeAssistant, device_id: str) -> tuple[int, int]:
    """How many controllers the device is paired with, and how many it supports."""
    client, node = _node(hass, device_id)
    async with _calls(MATTER_TIMEOUT):
        values = await client.read_attribute(node.node_id, [_SUPPORTED_FABRICS, _COMMISSIONED_FABRICS])
        return values[_COMMISSIONED_FABRICS], values[_SUPPORTED_FABRICS]


async def async_open_window(hass: HomeAssistant, device_id: str) -> str:
    """Let one more controller pair with the device, and return the code it needs."""
    client, node = _node(hass, device_id)
    async with _calls(MATTER_TIMEOUT, logging.WARNING):
        return (await client.open_commissioning_window(node.node_id, timeout=PAIRING_TIMEOUT)).setup_manual_code


async def async_remove_pairing(hass: HomeAssistant, device_id: str, fabric_index: int) -> None:
    """Remove a pairing from the device. Only for one that plan.may_remove allows."""
    client, node = _node(hass, device_id)
    async with _calls(MATTER_TIMEOUT):
        await client.remove_matter_fabric(node.node_id, fabric_index)


@callback
def async_identity(hass: HomeAssistant, device_id: str) -> dict[str, Any] | None:
    """What tells this device from others for every controller, as the standby's commands take it. None if it did not say."""
    _, node = _node(hass, device_id)
    if (info := node.device_info) is None:
        return None
    return {"vendor_id": info.vendorID, "product_id": info.productID, "serial_number": info.serialNumber, "unique_id": info.uniqueID}


# On the standby.


@callback
def _check_not_pairing(hass: HomeAssistant) -> None:
    if hass.data.get(_PAIRING):
        raise MatterFailed("The standby is already pairing a device")


async def async_commission(hass: HomeAssistant, code: str) -> int:
    """Pair with a device on the network and return its node ID."""
    client = _client(hass)
    # The primary may have lost the connection or restarted, and be asking again.
    _check_not_pairing(hass)
    hass.data[_PAIRING] = True
    try:
        async with _calls(COMMISSION_TIMEOUT, logging.WARNING):
            return (await client.commission_with_code(code, network_only=True)).node_id
    finally:
        hass.data[_PAIRING] = False


async def async_own_index(hass: HomeAssistant, node_id: int) -> int | None:
    """The index of this instance's pairing on a device, or None if the device does not say."""
    try:
        client = _client(hass)
        async with _calls(INDEX_TIMEOUT):
            return (await client.read_attribute(node_id, _CURRENT_FABRIC_INDEX))[_CURRENT_FABRIC_INDEX]
    except MatterFailed:
        return None


async def async_remove_node(hass: HomeAssistant, node_id: int, vendor_id: int | None, product_id: int | None, serial_number: str | None, unique_id: str | None) -> None:
    """Unpair from a device, unless the node is known to be another one. One that is not known counts as unpaired."""
    client = _client(hass)
    from matter_server.common.errors import NodeNotExists  # noqa: PLC0415

    if async_is_other_device(hass, node_id, vendor_id, product_id, serial_number, unique_id):
        raise OtherDevice(f"Node {node_id} is another device on the standby")
    async with _calls(MATTER_TIMEOUT):
        with suppress(NodeNotExists):
            await client.remove_node(node_id)


async def async_check_node(hass: HomeAssistant, node_id: int, vendor_id: int | None, product_id: int | None, serial_number: str | None, unique_id: str | None) -> None:
    """Return if a device answers over its pairing with this instance. Raises OtherDevice if the node is not that device or gone."""
    client = _client(hass)
    from matter_server.common.errors import NodeNotExists  # noqa: PLC0415

    if all(node.node_id != node_id for node in client.get_nodes()) or async_is_other_device(hass, node_id, vendor_id, product_id, serial_number, unique_id):
        raise OtherDevice(f"Node {node_id} is not that device on the standby")
    async with _calls(TEST_TIMEOUT):
        try:
            # Neither the client nor the server answers this from what it remembers, unlike get_matter_fabrics or node.available.
            values = await client.read_attribute(node_id, _COMMISSIONED_FABRICS)
        except NodeNotExists:
            raise OtherDevice(f"Node {node_id} does not exist on the standby") from None
        if values.get(_COMMISSIONED_FABRICS) is None:
            raise MatterFailed("The device did not send the value")


@callback
def async_is_other_device(hass: HomeAssistant, node_id: int, vendor_id: int | None, product_id: int | None, serial_number: str | None, unique_id: str | None) -> bool:
    """Whether the node is known to be another device than the one described. A node ID can be given out again, for one after a restored backup."""
    info = next((node.device_info for node in _client(hass).get_nodes() if node.node_id == node_id), None)
    return info is not None and _is_device(info, vendor_id, product_id, serial_number, unique_id) is False


def _is_device(info: BasicInformation, vendor_id: int | None, product_id: int | None, serial_number: str | None, unique_id: str | None) -> bool | None:
    """Whether this describes the same device. None if nothing speaks against it, but it could be another one of the same model."""
    if vendor_id not in (None, info.vendorID) or product_id not in (None, info.productID):
        return False
    if info.uniqueID and unique_id:
        return info.uniqueID == unique_id
    if info.serialNumber and serial_number:
        return info.serialNumber == serial_number
    return None


@callback
def async_find_node(hass: HomeAssistant, vendor_id: int, product_id: int, serial_number: str | None, unique_id: str | None) -> int | None:
    """The node ID of a device the primary describes, unless it is unknown or not the only match."""
    client = _client(hass)
    # A device being paired is not known yet, and "not found" would be wrong a moment later.
    _check_not_pairing(hass)
    found = [node.node_id for node in client.get_nodes() if (info := node.device_info) is not None and _is_device(info, vendor_id, product_id, serial_number, unique_id)]
    return found[0] if len(found) == 1 else None
