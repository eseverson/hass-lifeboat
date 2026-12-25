"""Send messages through the user's notify actions, and try again until they are accepted."""

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Final
from urllib.parse import urlsplit

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import slugify

from .const import CONF_NOTIFY_ACTIONS, DASHBOARD_PATH, DOMAIN, NOTIFY_RETRY, NOTIFY_TIMEOUT
from .network import tcp_open

_LOGGER = logging.getLogger(__name__)

# The slot of the messages about the primary, each of which replaces the last.
OUTAGE: Final = "outage"

# With the first three nothing has been sent yet, and a timeout says nothing about what was sent. Others can be about that: a server can hang up on it, and what requests raises for an answer like "bad request" is an OSError too.
_NO_REJECTION: Final = (aiohttp.ClientConnectorError, ConnectionRefusedError, socket.gaierror, TimeoutError)


# Told apart by identity: two messages can say the same.
@dataclass(eq=False)
class _Message:
    """A message still being sent."""

    payload: dict[str, Any]
    # Those that have not accepted it.
    actions: list[str]
    # What to add to its data, for the actions that can make something of it.
    urgent: dict[str, Any] = field(default_factory=dict)


def compose(title: str, text: str) -> dict[str, Any]:
    """A message that opens the page when tapped."""
    return {"title": title, "message": text, "data": {"url": DASHBOARD_PATH, "clickAction": DASHBOARD_PATH}}


async def _async_check_push_service(hass: HomeAssistant, action: str) -> None:
    """Raise if a phone's push service cannot be reached: mobile_app only logs that, so the alert would be lost without a retry."""
    domain, _, service = action.partition(".")
    if domain != "notify":
        return
    for entry in hass.config_entries.async_entries("mobile_app"):
        if slugify(f"mobile_app_{entry.data.get('device_name')}") != service:
            continue
        # A phone connected by local push gets the alert over the LAN, with or without the internet.
        if entry.data.get("webhook_id") in hass.data.get("mobile_app", {}).get("push_channel", {}):
            return
        if (parts := urlsplit(entry.data.get("app_data", {}).get("push_url") or "")).hostname:
            # The URL can carry a secret, so it stays out of the message.
            if not await tcp_open(parts.hostname, parts.port or 443):
                raise HomeAssistantError("The push service cannot be reached")
        return


def _is_no_rejection(error: BaseException) -> bool:
    """Whether an action has failed for another reason than what it was given. Integrations raise errors of their own, but mostly say what caused them."""
    seen: set[int] = set()
    cause: BaseException | None = error
    # An error can be its own cause, also by way of others.
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, _NO_REJECTION):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


async def _async_notify(hass: HomeAssistant, action: str, payload: dict[str, Any], urgent: dict[str, Any] | None = None) -> None:
    """Hand a message to a notify action, with the urgent data unless the action rejects that: some know other priorities. It can fail in any way its integration likes."""
    domain, _, service = action.partition(".")
    async with asyncio.timeout(NOTIFY_TIMEOUT):
        await _async_check_push_service(hass, action)
        if urgent:
            try:
                await hass.services.async_call(domain, service, {**payload, "data": {**payload.get("data", {}), **urgent}}, blocking=True)
                return
            except Exception as err:
                # None of these is about the data, and after a timeout the message may even have arrived. The first is the limit above or the end of the delivery, which an action can turn into an error of its own.
                if asyncio.current_task().cancelling() or _is_no_rejection(err):
                    raise
                _LOGGER.debug("Could not notify through %s with urgent data, trying without: %s", action, str(err) or type(err).__name__)
        await hass.services.async_call(domain, service, payload, blocking=True)


class Outbox:
    """Send each message to every notify action until it accepts it. Messages in one slot arrive in the order they were sent; those in different slots do not wait for each other."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, save: Callable[[], Awaitable[None]]) -> None:
        """Save is called when a message has got through, to store what is still pending."""
        self.hass = hass
        self.entry = entry
        self._save = save
        # By slot.
        self._pending: dict[str, list[_Message]] = {}
        # By slot and action.
        self._deliveries: dict[str, dict[str, asyncio.Task[None]]] = {}

    @callback
    def send(self, slot: str, payload: dict[str, Any], *, urgent: dict[str, Any] | None = None, replace: bool = False, unless_pending: bool = False) -> None:
        """Send a message after those of its slot that are still being sent, or in their place. It is up to the caller to have it saved.

        With unless_pending, an action that has not accepted the same message yet does not get it twice: that one stands, and what was to follow it is dropped.
        """
        if replace:
            self._cancel(slot)
        actions = list(self.entry.options.get(CONF_NOTIFY_ACTIONS, []))
        if unless_pending:
            actions = [action for action in actions if not self._still_to_come(slot, payload, action)]
        if actions:
            self._pending.setdefault(slot, []).append(_Message(payload, actions, urgent or {}))
        # Also if nothing was added: whatever has ended a delivery, what it was to send is still there.
        if slot in self._pending:
            self._deliver(slot)

    @callback
    def stored(self) -> dict[str, Any]:
        """What is still being sent, for the store. The message about the primary is where versions without slots have it."""
        # Copied, so that a later change still differs from what was saved.
        pending = {slot: [asdict(message) for message in messages] for slot, messages in self._pending.items()}
        return {"pending": pending.pop(OUTAGE, [None])[-1], "pending_by_slot": pending}

    @callback
    def resume(self, stored: dict[str, Any]) -> None:
        """Go on with what was still being sent when that was stored."""
        pending = dict(stored.get("pending_by_slot", {}))
        if outage := stored.get("pending"):
            pending[OUTAGE] = [outage]
        self._pending = {slot: [_Message(message["payload"], list(message["actions"]), message.get("urgent", {})) for message in messages] for slot, messages in pending.items()}
        # Only then, because a delivery can end at once, and what is saved after it has to be complete.
        for slot in pending:
            self._deliver(slot)

    @callback
    def stop(self) -> None:
        """Stop sending. What is pending stays so."""
        for deliveries in self._deliveries.values():
            for task in deliveries.values():
                task.cancel()

    @callback
    def _cancel(self, slot: str) -> None:
        for task in self._deliveries.pop(slot, {}).values():
            task.cancel()
        self._pending.pop(slot, None)

    @callback
    def _still_to_come(self, slot: str, payload: dict[str, Any], action: str) -> bool:
        """Whether an action has yet to accept this very message. If so, what was to follow it is dropped for this action."""
        waiting = [message for message in self._pending.get(slot, []) if action in message.actions]
        for position, message in enumerate(waiting):
            if message.payload == payload:
                for later in waiting[position + 1 :]:
                    self._settle(slot, later, action)
                return True
        return False

    @callback
    def _settle(self, slot: str, message: _Message, action: str) -> None:
        """Take a message off the list of an action."""
        message.actions.remove(action)
        if not message.actions:
            self._pending[slot].remove(message)
        if not self._pending[slot]:
            del self._pending[slot]

    @callback
    def _deliver(self, slot: str) -> None:
        """Have a task send what is pending in a slot to each of the actions concerned, unless one is still at it."""
        deliveries = self._deliveries.setdefault(slot, {})
        for action in dict.fromkeys(action for message in self._pending[slot] for action in message.actions):
            if (task := deliveries.get(action)) is None or task.done():
                deliveries[action] = self.entry.async_create_background_task(self.hass, self._async_deliver(slot, action), f"{DOMAIN} {action}")

    async def _async_deliver(self, slot: str, action: str) -> None:
        """Send one notify action what is pending for it in a slot."""
        while message := next((message for message in self._pending.get(slot, []) if action in message.actions), None):
            await self._async_insist(action, message)
            # A newer message may have replaced this one while the call was finishing. That one has a task of its own.
            if message not in self._pending.get(slot, []):
                return
            self._settle(slot, message, action)
            await self._save()

    async def _async_insist(self, action: str, message: _Message) -> None:
        """Call one notify action until it succeeds or is no longer wanted."""
        level = logging.WARNING
        # An action removed from the options while its alert was still pending is given up on.
        while action in self.entry.options.get(CONF_NOTIFY_ACTIONS, []):
            try:
                await _async_notify(self.hass, action, message.payload, message.urgent)
                break
            # Whatever went wrong, the alert must still get out. An action can also cancel its own call.
            except (Exception, asyncio.CancelledError) as err:  # noqa: BLE001
                # But if it was canceled from here, it ends, whatever the action has made of that.
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError from err
                _LOGGER.log(level, "Could not notify through %s, retrying every %s seconds: %s", action, NOTIFY_RETRY, str(err) or type(err).__name__)
                level = logging.DEBUG
            await asyncio.sleep(NOTIFY_RETRY)

    async def async_try(self, payload: dict[str, Any]) -> list[str]:
        """Call every notify action once, beside the messages that are still being sent: those are neither replaced nor held up. Returns what went wrong, for the user to read."""
        actions = self.entry.options.get(CONF_NOTIFY_ACTIONS, [])
        failures = await asyncio.gather(*(self._async_try(action, payload) for action in actions))
        return [f"{action}: {failure}" for action, failure in zip(actions, failures, strict=True) if failure]

    async def _async_try(self, action: str, payload: dict[str, Any]) -> str | None:
        """Call one notify action once, and return what went wrong."""
        try:
            await _async_notify(self.hass, action, payload)
        except TimeoutError:
            return "no answer in time"
        except HomeAssistantError as err:
            return str(err) or type(err).__name__
        except Exception as err:
            # The text of any other error is not meant for the user, and can carry an address with a secret in it.
            _LOGGER.exception("Could not send a test alert through %s", action)
            return f"{type(err).__name__}, see the log of the standby"
        return None
