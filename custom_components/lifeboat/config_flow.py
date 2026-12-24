"""Set up Lifeboat: pick a role, then configure it."""

import re
from typing import Any

import probatio as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, TextSelector

from .const import CONF_AWAY_HINT, CONF_NOTIFY_ACTIONS, CONF_ROLE, DOMAIN, ROLE_STANDBY


def _standby_schema(hass: HomeAssistant) -> vol.Schema:
    # notify.send_message needs a target entity, so it cannot be called the way alerts are sent.
    actions = sorted(f"notify.{name}" for name in hass.services.async_services_for_domain("notify") if name != "send_message")
    return vol.Schema(
        {
            vol.Optional(CONF_NOTIFY_ACTIONS, default=[]): SelectSelector(SelectSelectorConfig(options=actions, multiple=True, custom_value=True)),
            vol.Optional(CONF_AWAY_HINT, default=""): TextSelector(),
        }
    )


def _standby_errors(user_input: dict[str, Any]) -> dict[str, str]:
    # The selector takes typed values, and anything else would fail only when an alert is due.
    if all(re.fullmatch(r"notify\.[a-z0-9_]+", action) for action in user_input[CONF_NOTIFY_ACTIONS]):
        return {}
    return {CONF_NOTIFY_ACTIONS: "invalid_notify_action"}


class LifeboatConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add Lifeboat to this instance."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=[ROLE_STANDBY])

    async def async_step_standby(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and not (errors := _standby_errors(user_input)):
            return self.async_create_entry(title="Lifeboat standby", data={CONF_ROLE: ROLE_STANDBY}, options=user_input)
        schema = self.add_suggested_values_to_schema(_standby_schema(self.hass), user_input or {})
        return self.async_show_form(step_id="standby", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> StandbyOptionsFlow:
        return StandbyOptionsFlow()


class StandbyOptionsFlow(OptionsFlow):
    """Change who is told, and how to reach the standby from away."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # No reload afterwards: the options are read when an alert is sent, and a reload would restart the startup grace.
        errors: dict[str, str] = {}
        if user_input is not None and not (errors := _standby_errors(user_input)):
            return self.async_create_entry(data=user_input)
        schema = self.add_suggested_values_to_schema(_standby_schema(self.hass), user_input or self.config_entry.options)
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
