"""Ask before doing what cannot be undone from here."""

from typing import Any

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow, RepairsFlowResult
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant

from .keeper import LABEL_CHANGED_ISSUE, async_get_keeper
from .matter_sharing import MAY_REMAIN_ISSUE


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None) -> RepairsFlow:
    # There the user does the work, and only says that it is done.
    return ConfirmRepairFlow() if issue_id.startswith(MAY_REMAIN_ISSUE) else KeeperRepairFlow()


class KeeperRepairFlow(ConfirmRepairFlow):
    """Tell the keeper what the user confirmed."""

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        if user_input is not None:
            # Unloading the entry clears the issue, but not a form that is already open.
            if (keeper := async_get_keeper(self.hass)) is None:
                return self.async_abort(reason="not_loaded")
            if device_id := self.data[ATTR_DEVICE_ID]:
                await keeper.async_confirm_last_slot(device_id)
            elif self.issue_id == LABEL_CHANGED_ISSUE:
                # The form's own data, from when it was opened: the issue may ask about something else by now.
                if not await keeper.async_confirm_label(self.data["label_id"], self.data["created_at"], self.data["devices"]):
                    return self.async_abort(reason="nothing_to_confirm")
            # These too are from when it was opened. What it did not name is not confirmed.
            elif not await keeper.async_confirm_replaced(self.data.get("fabric"), self.data.get("controller")):
                return self.async_abort(reason="not_replaced")
        return await super().async_step_confirm(user_input)
