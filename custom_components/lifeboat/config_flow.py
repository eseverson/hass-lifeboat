"""Set up Lifeboat: pick a role, then configure it."""

import re
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

import probatio as vol
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE, ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, TextSelector, TextSelectorConfig, TextSelectorType

from .const import CONF_ADDRESS, CONF_AWAY_HINT, CONF_LABEL, CONF_NOTIFY_ACTIONS, CONF_ROLE, CONF_ROUTER_HOST, DEFAULT_LABEL, DOMAIN, ERROR_OTHER_PRIMARY, PROTOCOL, ROLE_PRIMARY, ROLE_STANDBY
from .label import find_label
from .link import Connection, InvalidAuth, StandbyError, StandbyUnavailable, async_hello
from .watch import async_router_answers

_TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_ERROR_CODES = {"unauthorized": "not_admin", "unknown_command": "lifeboat_missing", "not_standby": "lifeboat_missing"}


def _standby_schema(hass: HomeAssistant) -> vol.Schema:
    actions = sorted(f"notify.{name}" for name in hass.services.async_services_for_domain("notify") if name != "send_message")
    return vol.Schema(
        {
            vol.Optional(CONF_NOTIFY_ACTIONS, default=[]): SelectSelector(SelectSelectorConfig(options=actions, multiple=True, custom_value=True)),
            vol.Optional(CONF_AWAY_HINT, default=""): TextSelector(),
        }
    )


def _standby_errors(user_input: dict[str, Any]) -> dict[str, str]:
    # The selector takes typed values, and anything else would fail only when an alert is due.
    # notify.send_message needs a target entity, so it cannot deliver an alert.
    if all(re.fullmatch(r"notify\.(?!send_message$)[a-z0-9_]+", action) for action in user_input[CONF_NOTIFY_ACTIONS]):
        return {}
    return {CONF_NOTIFY_ACTIONS: "invalid_notify_action"}


def _primary_schema(hass: HomeAssistant, with_token: bool) -> vol.Schema:
    address = vol.UNDEFINED
    with suppress(NoURLAvailableError):
        address = get_url(hass, allow_external=False, allow_cloud=False, allow_ip=True)
    token: dict[Any, Any] = {vol.Required(CONF_TOKEN): _TOKEN_SELECTOR} if with_token else {}
    return vol.Schema(
        {
            vol.Required(CONF_URL): TextSelector(),
            **token,
            vol.Required(CONF_LABEL, default=DEFAULT_LABEL): TextSelector(),
            vol.Required(CONF_ADDRESS, default=address): TextSelector(),
            vol.Optional(CONF_ROUTER_HOST, default=""): TextSelector(),
        }
    )


def _clean(user_input: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """The input as it is stored, and the fields that are wrong."""
    data = {key: value.strip() for key, value in user_input.items()}
    data.setdefault(CONF_ROUTER_HOST, "")
    data[CONF_LABEL] = data.get(CONF_LABEL) or DEFAULT_LABEL
    errors: dict[str, str] = {}
    for key in (CONF_URL, CONF_ADDRESS):
        try:
            data[key] = cv.url(data[key]).rstrip("/")
        except vol.Invalid:
            errors[key] = "invalid_url"
    return data, errors


async def _async_validate(user_input: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """The same after a look at the network. Before the standby is asked anything: it takes over what the hello says."""
    data, errors = _clean(user_input)
    # With a wrong one, the standby would never report an outage. That this server reaches it does not mean that the standby does, which says so itself later on.
    if data[CONF_ROUTER_HOST] and not errors and not await async_router_answers(data[CONF_ROUTER_HOST]):
        errors[CONF_ROUTER_HOST] = "router_unreachable"
    return data, errors


class OtherPrimary(Exception):
    """The standby watches another server. The text says which."""


async def _async_check_standby(hass: HomeAssistant, data: Mapping[str, Any], *, replace: bool = False) -> str | None:
    """Say hello once, and name what is wrong if it does not work. Raises OtherPrimary, except with replace."""
    try:
        connection = await Connection.open(hass, data[CONF_URL], data[CONF_TOKEN])
        try:
            info = await async_hello(hass, connection, data, replace=replace)
        finally:
            await connection.close()
    except InvalidAuth:
        return "invalid_auth"
    except StandbyUnavailable:
        return "cannot_connect"
    except StandbyError as err:
        if err.code == ERROR_OTHER_PRIMARY:
            raise OtherPrimary(err.message) from None
        return _ERROR_CODES.get(err.code, "cannot_connect")
    return None if info.protocol == PROTOCOL else "protocol"


class LifeboatConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add Lifeboat to this instance."""

    VERSION = 1

    def __init__(self) -> None:
        # What the user has entered, and which server the standby watches, while they are asked whether to replace that one.
        self._entered: dict[str, Any] = {}
        self._other = ""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=[ROLE_PRIMARY, ROLE_STANDBY])

    async def async_step_primary(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = await _async_validate(user_input)
            if not errors:
                return await self._async_connect(data)
        return self._show_primary_form("primary", user_input or {}, errors)

    async def _async_connect(self, data: dict[str, Any], *, replace: bool = False) -> ConfigFlowResult:
        """Finish if the standby accepts this server, and otherwise ask again."""
        entry = self._get_reconfigure_entry() if self.source == SOURCE_RECONFIGURE else None
        try:
            error = await _async_check_standby(self.hass, {**entry.data, **data} if entry else data, replace=replace)
        except OtherPrimary as err:
            self._entered, self._other = data, str(err)
            return await self.async_step_replace_primary()
        if error:
            errors = {"base": error}
            return self._show_primary_form("reconfigure", data, errors) if entry else self._show_primary_form("primary", data, errors)
        if entry:
            return self.async_update_reload_and_abort(entry, data_updates=data)
        # So that devices can be given it right away.
        if find_label(self.hass, data[CONF_LABEL]) is None:
            lr.async_get(self.hass).async_create(data[CONF_LABEL])
        return self.async_create_entry(title="Lifeboat primary", data={CONF_ROLE: ROLE_PRIMARY, **data})

    async def async_step_replace_primary(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask before the standby stops watching another server."""
        if user_input is not None:
            return await self._async_connect(self._entered, replace=True)
        return self.async_show_form(step_id="replace_primary", description_placeholders={"reason": self._other})

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        # Home Assistant offers this for every entry of an integration that has the step.
        if entry.data[CONF_ROLE] != ROLE_PRIMARY:
            return self.async_abort(reason="standby_reconfigure")
        errors: dict[str, str] = {}
        if user_input is not None:
            data, errors = await _async_validate(user_input)
            # Not created here: a mistyped name would become a label that no device has.
            if find_label(self.hass, data[CONF_LABEL]) is None:
                errors[CONF_LABEL] = "label_not_found"
            if not errors:
                return await self._async_connect(data)
        return self._show_primary_form("reconfigure", user_input or entry.data, errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {CONF_TOKEN: user_input[CONF_TOKEN].strip()}
            # A token that works is enough here: heartbeats go on even to an incompatible standby, and Repairs says it if the standby watches another server.
            try:
                error = await _async_check_standby(self.hass, {**entry.data, **data})
            except OtherPrimary:
                error = None
            if error in (None, "protocol"):
                return self.async_update_reload_and_abort(entry, data_updates=data)
            errors = {"base": error}
        return self.async_show_form(step_id="reauth_confirm", data_schema=vol.Schema({vol.Required(CONF_TOKEN): _TOKEN_SELECTOR}), errors=errors)

    def _show_primary_form(self, step_id: str, values: Mapping[str, Any], errors: dict[str, str]) -> ConfigFlowResult:
        schema = _primary_schema(self.hass, with_token=self.source not in (SOURCE_REAUTH, SOURCE_RECONFIGURE))
        # The token is never sent back to the browser.
        suggested = {key: value for key, value in values.items() if key != CONF_TOKEN}
        return self.async_show_form(step_id=step_id, data_schema=self.add_suggested_values_to_schema(schema, suggested), errors=errors, description_placeholders={"example_url": "http://standby.local:8123"})

    async def async_step_standby(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and not (errors := _standby_errors(user_input)):
            return self.async_create_entry(title="Lifeboat standby", data={CONF_ROLE: ROLE_STANDBY}, options=user_input)
        schema = self.add_suggested_values_to_schema(_standby_schema(self.hass), user_input or {})
        return self.async_show_form(step_id="standby", data_schema=schema, errors=errors)

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        return config_entry.data[CONF_ROLE] == ROLE_STANDBY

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
