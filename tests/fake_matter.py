"""Matter devices, and the client of a Matter server that controls them."""

import itertools
from types import SimpleNamespace
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from matter_server.client.models.node import MatterFabricData
from matter_server.common.errors import NodeNotExists
from matter_server.common.models import CommissioningParameters

CODE = "34970112332"
QR_CODE = "MT:Y.K9042C00KA0648G00"


class FakeDevice:
    """A device and the controllers it is paired with."""

    _serials = itertools.count(1)

    def __init__(self, labels: dict[int, str], supported: int = 5) -> None:
        # By fabric index.
        self.labels = dict(labels)
        self.supported = supported
        number = next(self._serials)
        self.info = SimpleNamespace(vendorID=0x1234, productID=1, serialNumber=f"SN{number}", uniqueID=f"unique{number}")

    def join(self, label: str) -> int:
        """Pair with one more controller, at the lowest free index as real devices may do."""
        index = next(index for index in itertools.count(1) if index not in self.labels)
        self.labels[index] = label
        return index


class FakeNode:
    """A device as one controller knows it."""

    def __init__(self, node_id: int, device: FakeDevice, own: int) -> None:
        self.node_id = node_id
        self.device = device
        self.own = own
        self.available = True

    @property
    def device_info(self) -> SimpleNamespace:
        return self.device.info


class FakeMatterClient:
    """The calls Lifeboat makes, answered by the fake devices."""

    def __init__(self) -> None:
        self.server_info = SimpleNamespace(compressed_fabric_id=0xAA)
        self.nodes: dict[int, FakeNode] = {}
        self.calls: list[tuple[Any, ...]] = []
        # Raised by the method of that name.
        self.errors: dict[str, BaseException] = {}
        # Whether RemoveFabric does what it says.
        self.removes = True
        self.fabric_label = "Lifeboat"

    def made(self, name: str) -> list[tuple[Any, ...]]:
        """The arguments of every call of that method."""
        return [call[1:] for call in self.calls if call[0] == name]

    def _call(self, name: str, *args: Any) -> None:
        self.calls.append((name, *args))
        if error := self.errors.get(name):
            raise error

    def _reach(self, node_id: int) -> FakeNode:
        if (node := self.nodes.get(node_id)) is None:
            raise NodeNotExists(f"Node {node_id} does not exist")
        return node

    def get_nodes(self) -> list[FakeNode]:
        return list(self.nodes.values())

    async def get_fabric_label(self) -> str | None:
        self._call("get_fabric_label")
        return self.fabric_label

    async def read_attribute(self, node_id: int, attribute_path: str | list[str]) -> dict[str, Any]:
        self._call("read_attribute", node_id, attribute_path)
        node = self._reach(node_id)
        values = {"0/62/2": node.device.supported, "0/62/3": len(node.device.labels), "0/62/5": node.own}
        return {path: values[path] for path in ([attribute_path] if isinstance(attribute_path, str) else attribute_path)}

    async def get_matter_fabrics(self, node_id: int) -> list[MatterFabricData]:
        self._call("get_matter_fabrics", node_id)
        node = self._reach(node_id)
        assert node.available, "the real client answers from its cache"
        return [MatterFabricData(fabric_id=1, vendor_id=0x134B, fabric_index=index, fabric_label=label or None) for index, label in node.device.labels.items()]

    async def open_commissioning_window(self, node_id: int, timeout: int = 300) -> CommissioningParameters:
        self._call("open_commissioning_window", node_id, timeout)
        self._reach(node_id)
        return CommissioningParameters(setup_pin_code=20202021, setup_manual_code=CODE, setup_qr_code=QR_CODE)

    async def commission_with_code(self, code: str, network_only: bool = False) -> SimpleNamespace:
        self._call("commission_with_code", code, network_only)
        return SimpleNamespace(node_id=7)

    async def remove_node(self, node_id: int) -> None:
        self._call("remove_node", node_id)
        self._reach(node_id)
        del self.nodes[node_id]

    async def remove_matter_fabric(self, node_id: int, fabric_index: int) -> None:
        self._call("remove_matter_fabric", node_id, fabric_index)
        if self.removes:
            self._reach(node_id).device.labels.pop(fabric_index, None)


class FakeMatterHelpers:
    """Stands in for homeassistant.components.matter.helpers, whose import needs the whole camera and stream stack."""

    def __init__(self, client: FakeMatterClient) -> None:
        self.client = client
        self.node_ids: dict[str, int] = {}

    def get_matter(self, hass: HomeAssistant) -> SimpleNamespace:
        # As in the real one, which does not check that there is an entry.
        assert hass.config_entries.async_loaded_entries("matter")[0]
        return SimpleNamespace(matter_client=self.client)

    def node_from_ha_device_id(self, hass: HomeAssistant, ha_device_id: str) -> FakeNode | None:
        if dr.async_get(hass).async_get(ha_device_id) is None:
            raise HomeAssistantError(f"Invalid device ID: {ha_device_id}")
        return self.client.nodes.get(self.node_ids.get(ha_device_id))
