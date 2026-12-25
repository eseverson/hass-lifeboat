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
        # What the standby's page shows, with the device each entity belongs to there, and which entities the standby does not have. By the primary's IDs.
        self.page: dict[str, tuple[str, list[str]]] = {}
        self.absent: set[str] = set()
        # Whether the standby has a copy of the Zigbee network, and with it the entry that its devices are registered for.
        self.has_zigbee = False
        # Whether a takeover of the Zigbee radio has worked there.
        self.is_proven = False
        # How much time has passed with later(), in seconds, for a test that gives the code a clock.
        self.passed = 0.0
        commands = {"adopt_matter": self._adopt, "release_matter": self._release, "find_matter": self._find, "prepare_zigbee": self._prepare_zigbee, "release_zigbee": self._release_zigbee, "test_zigbee_takeover": self._test_takeover, "describe": self._describe, "test": self._test}
        server.replies.update({f"lifeboat/{command}": reply for command, reply in commands.items()})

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

    def add_old_pairings(self, device_id: str, part: str = "MatterNodeDevice") -> None:
        """What Home Assistant remembers of a device that was paired before, with other Matter servers and with this one. Several, because it keeps them in no order."""
        old = {("matter", f"deviceid_{fabric:016X}-{node:016X}-{part}") for fabric in (0x11, 0xAA, 0xFF) for node in (1, 2, 3)}
        self.home.devices.async_update_device(device_id, new_identifiers=self.home.devices.async_get(device_id).identifiers | old)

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

    def share_identity(self, *device_ids: str) -> None:
        """Not every maker gives its devices IDs of their own."""
        for device_id in device_ids:
            self.node(device_id).device.info = self.node(device_ids[0]).device.info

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

    async def later(self, seconds: float, *, settle: bool = True) -> None:
        """Let time pass, and give what was due then a moment to finish. While an action runs, nothing settles until it ends."""
        self.passed += seconds
        async_fire_time_changed(self.hass, dt_util.utcnow() + timedelta(seconds=seconds))
        if settle:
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
        found = [node_id for node_id, (device, _) in self.nodes.items() if device.info.uniqueID == message["unique_id"]]
        return self._answer(found[0] if len(found) == 1 else None)

    def _prepare_zigbee(self, _message: dict[str, Any]) -> dict[str, Any]:
        self.has_zigbee = True
        return {}

    def _release_zigbee(self, _message: dict[str, Any]) -> dict[str, Any]:
        self.has_zigbee = False
        return {}

    def _test_takeover(self, message: dict[str, Any]) -> dict[str, Any]:
        self.is_proven = True
        return {"results": {entity["entity_id"]: None for entity in message["entities"]}}

    @property
    def _matter_runs(self) -> bool:
        return self.server.replies["lifeboat/hello"]["matter_fabric"] is not None

    def _describe(self, message: dict[str, Any]) -> dict[str, Any]:
        held = [(item["kind"], item["standby_ref"]) for item in message["held"]]
        page = {entity_id: device for entity_id, device in self.page.items() if device in held}
        missing, unchecked = [], []
        for item in message["devices"]:
            device = (item["kind"], item["standby_ref"])
            for entity in item["entities"]:
                entity_id = entity["entity_id"]
                if item["kind"] == Kind.MATTER and not self._matter_runs and entity_id in self.page:
                    unchecked.append(entity_id)
                elif entity_id in self.absent or (item["kind"] == Kind.MATTER and not self._matter_runs) or (item["kind"] == Kind.ZHA and not self.has_zigbee):
                    missing.append(entity_id)
                    continue
                if entity["show"]:
                    page[entity_id] = device
        self.page = page
        return {"missing": missing, "unchecked": unchecked}

    def _test(self, message: dict[str, Any]) -> dict[str, Any]:
        result = {"evidence": {Kind.MATTER: "live", Kind.ZHA: "prepared"}.get(message["kind"], "mirrored")}
        reason = self._why_not(message)
        return {"ok": False, **result, "reason": reason} if reason else {"ok": True, **result, "confirmed": [entity["entity_id"] for entity in message.get("entities", ())]}

    def _why_not(self, message: dict[str, Any]) -> str | None:
        if message["kind"] == Kind.MATTER:
            if not self._matter_runs:
                return "Matter is not running on the standby"
            if int(message["standby_ref"][0]) not in self.nodes:
                return "The standby got no answer from the device"
        for entity in message.get("entities", ()):
            if entity["entity_id"] in self.absent:
                return f"The standby does not have {entity['entity_id']}"
            if entity["entity_id"] not in self.page:
                return f"Not on the standby's page: {entity['entity_id']}"
        if message["kind"] == Kind.ZHA and not self.is_proven:
            return "Run the Zigbee takeover test"
        return None
