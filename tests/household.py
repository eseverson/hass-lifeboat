"""A primary with its devices, and a standby that shares them."""

import asyncio
from datetime import timedelta
from typing import Any

from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.lifeboat.const import DOMAIN
from custom_components.lifeboat.keeper import Keeper
from custom_components.lifeboat.plan import Adopted, Kind

from .fake_matter import CODE, FakeDevice, FakeMatterHelpers, FakeNode
from .fake_standby import FakeStandby, Pauses, until
from .home import Home


class Household:
    """A primary with labeled Matter devices, and what its standby controls."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry, server: FakeStandby, home: Home, matter: FakeMatterHelpers, pauses: Pauses) -> None:
        self.hass = hass
        self.entry = entry
        self.server = server
        self.home = home
        self.matter = matter
        self.client = matter.client
        self.pauses = pauses
        # The standby's nodes: the device and the index of its pairing.
        self.nodes: dict[int, tuple[FakeDevice, int | None]] = {}
        # The labels of the pairings a device gains when the standby joins it.
        self.joins = ["Lifeboat"]
        # Whether the standby says which pairing is its own, as every version but the first does.
        self.tells_index = True
        server.replies.update({"lifeboat/adopt_matter": self._adopt, "lifeboat/release_matter": self._release, "lifeboat/find_matter": self._find, "lifeboat/test": self._test})

    @property
    def keeper(self) -> Keeper:
        return self.entry.runtime_data.keeper

    def add(self, name: str = "lock", labels: dict[int, str] | None = None, *, own: int = 3, supported: int = 5, labeled: bool = True) -> str:
        """Add a Matter device and return its device ID."""
        node_id = len(self.client.nodes) + 15
        device_id = self.home.device("matter", name, labeled=labeled, identifier=f"deviceid_{0xAA:016X}-{node_id:016X}-MatterNodeDevice", name_by_user=f"The {name}")
        self.home.entity(f"lock.{name}", "matter", device_id)
        self.client.nodes[node_id] = FakeNode(node_id, FakeDevice(labels or {1: "Google", own: "noir"}, supported), own)
        self.matter.node_ids[device_id] = node_id
        return device_id

    def node(self, device_id: str) -> FakeNode:
        return self.client.nodes[self.matter.node_ids[device_id]]

    def labels(self, device_id: str) -> dict[int, str]:
        return self.node(device_id).device.labels

    def record(self, device_id: str, node_id: str, index: int | None = None, label: str = "Lifeboat", *, releasing: bool = False) -> Adopted:
        """What the primary should have on record for a device."""
        return Adopted(Kind.MATTER, [node_id], index, None if index is None else label, self.identity(device_id), releasing)

    def identity(self, device_id: str) -> dict[str, Any]:
        info = self.node(device_id).device.info
        return {"vendor_id": info.vendorID, "product_id": info.productID, "serial_number": info.serialNumber, "unique_id": info.uniqueID}

    def label(self, device_id: str, labeled: bool) -> None:
        self.home.devices.async_update_device(device_id, labels={self.home.label} if labeled else set())

    def hello(self, **changes: Any) -> None:
        """Change what the standby says about itself."""
        self.server.replies["lifeboat/hello"] = {**self.server.replies["lifeboat/hello"], **changes}

    async def start(self) -> None:
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()
        await until(lambda: self.entry.runtime_data.link.connected)
        await self.keeper.reconcile()

    async def reconnect(self) -> None:
        await self.server.drop()
        await until(lambda: not self.entry.runtime_data.link.connected)
        await until(lambda: self.pauses.lengths[-1:] == [5])
        await self.pauses.end()
        await until(lambda: self.entry.runtime_data.link.connected)

    async def later(self, seconds: float) -> None:
        """Let time pass, and give what was due then a moment to finish."""
        async_fire_time_changed(self.hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await self.hass.async_block_till_done()
        await asyncio.sleep(0.05)

    def sent(self, command: str) -> list[dict[str, Any]]:
        return [{key: value for key, value in message.items() if key not in ("id", "type")} for message in self.server.received if message["type"] == f"lifeboat/{command}"]

    def issue(self, issue_id: str) -> ir.IssueEntry | None:
        return ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)

    async def confirm(self, issue_id: str) -> dict[str, Any]:
        flows = repairs_flow_manager(self.hass)
        form = await flows.async_init(DOMAIN, context={"issue_id": issue_id})
        assert (form["type"], form["step_id"]) == (FlowResultType.FORM, "confirm")
        result = await flows.async_configure(form["flow_id"], {})
        await self.hass.async_block_till_done()
        await self.keeper.reconcile()
        return result

    async def remove_orphaned(self, device_id: str, context: Context | None = None) -> None:
        await self.hass.services.async_call(DOMAIN, "remove_orphaned_pairing", {"device_id": device_id}, blocking=True, context=context)

    def _adopt(self, message: dict[str, Any]) -> dict[str, Any]:
        assert message["token"] == CODE
        opened = self.client.made("open_commissioning_window")[-1][0]
        device = self.client.nodes[opened].device
        index = None
        for label in self.joins:
            index = device.join(label)
        node_id = max(self.nodes, default=6) + 1
        self.nodes[node_id] = (device, index)
        return self._answer(node_id)

    def _answer(self, node_id: int | None) -> dict[str, Any]:
        reply: dict[str, Any] = {"node_id": node_id}
        if self.tells_index:
            reply["fabric_index"] = self.nodes[node_id][1] if node_id in self.nodes else None
        return reply

    def _release(self, message: dict[str, Any]) -> dict[str, Any] | str:
        device, index = self.nodes.get(message["node_id"], (None, None))
        if device is not None:
            if message.get("unique_id") not in (None, device.info.uniqueID):
                return "other_device"
            del self.nodes[message["node_id"]]
            device.labels.pop(index, None)
        return {}

    def _find(self, message: dict[str, Any]) -> dict[str, Any]:
        return self._answer(next((node_id for node_id, (device, _) in self.nodes.items() if device.info.uniqueID == message["unique_id"]), None))

    def _test(self, message: dict[str, Any]) -> dict[str, Any]:
        if message["kind"] != Kind.MATTER:
            return {"ok": True, "evidence": "mirrored"}
        ok = int(message["standby_ref"][0]) in self.nodes
        return {"ok": ok, "evidence": "live", **({} if ok else {"reason": "The standby got no answer from the device"})}
