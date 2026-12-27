"""What runs on the primary: the link, which the outage alert depends on, and the sharing of devices, which it does not."""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import probatio as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN, TEST_ALERT_TIMEOUT
from .link import StandbyError, StandbyLink, StandbyUnavailable, describe_error

if TYPE_CHECKING:
    from .coverage import Coverage
    from .keeper import Keeper

_LOGGER = logging.getLogger(__name__)

SEND_TEST_ALERT: Final = "send_test_alert"


@dataclass
class PrimaryData:
    """What runs on the primary."""

    link: StandbyLink
    # Both None if they could not be started.
    keeper: Keeper | None = None
    coverage: Coverage | None = None

    @callback
    def give_up_sharing(self) -> None:
        """Go on with the link alone. Nothing is saved: what could not be loaded must not be overwritten."""
        keeper, coverage, self.keeper, self.coverage = self.keeper, self.coverage, None, None
        for part in (coverage, keeper):
            if part is not None:
                try:
                    part.halt()
                except Exception:
                    _LOGGER.exception("Could not stop the sharing of devices")

    async def stop(self) -> None:
        """Say goodbye and end everything. The goodbye waits for nothing: without it, a restart is soon taken for an outage."""
        parts = [part for part in (self.coverage, self.keeper) if part is not None]
        try:
            for part in parts:
                part.halt()
        finally:
            try:
                await self.link.stop()
            finally:
                try:
                    if self.coverage is not None:
                        await self.coverage.stop()
                finally:
                    if self.keeper is not None:
                        await self.keeper.stop()


type PrimaryConfigEntry = ConfigEntry[PrimaryData]


@callback
def async_get_primary(hass: HomeAssistant) -> PrimaryData | None:
    """The running primary role, if this instance has it."""
    data = next((entry.runtime_data for entry in hass.config_entries.async_loaded_entries(DOMAIN)), None)
    return data if isinstance(data, PrimaryData) else None


@callback
def async_register_test_alert(hass: HomeAssistant) -> None:
    async def send_test_alert(_call: ServiceCall) -> None:
        if (primary := async_get_primary(hass)) is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_primary")
        try:
            await primary.link.call("lifeboat/test_alert", timeout=TEST_ALERT_TIMEOUT)
        except (StandbyUnavailable, StandbyError) as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="test_alert_failed", translation_placeholders={"reason": describe_error(err)}) from err

    async_register_admin_service(hass, DOMAIN, SEND_TEST_ALERT, send_test_alert, vol.Schema({}))
