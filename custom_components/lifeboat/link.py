"""The primary's WebSocket connection to the standby."""

import asyncio
import logging
from asyncio import sleep
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, fields
from datetime import datetime
from itertools import count
from math import inf
from time import monotonic
from typing import Any, Self

import aiohttp
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import instance_id
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from yarl import URL

from .const import (
    ALERT_REPORTED_AFTER,
    AUTH_RETRY,
    CALL_TIMEOUT,
    CLOSE_TIMEOUT,
    CONF_ADDRESS,
    CONF_ROUTER_HOST,
    DOMAIN,
    ERROR_OTHER_PRIMARY,
    GOODBYE_TIMEOUT,
    HEARTBEAT_INTERVAL,
    PROTOCOL,
    RECONNECT_FIRST,
    RECONNECT_MAX,
    REASON_UPDATE,
    UNREACHABLE_AFTER,
)

_LOGGER = logging.getLogger(__name__)

UNREACHABLE_ISSUE = "standby_unreachable"
PROTOCOL_ISSUE = "protocol_mismatch"
ALERT_ISSUE = "alert_not_ready"
OTHER_PRIMARY_ISSUE = "other_primary"
# What is still sent to a standby that speaks another protocol: outage alerts matter most.
_ANY_PROTOCOL = ("lifeboat/heartbeat", "lifeboat/goodbye")


class StandbyUnavailable(Exception):
    """The standby cannot be reached, or the connection was lost. The user gets to read the text."""


class InvalidAuth(StandbyUnavailable):
    """The standby rejected the token."""


class StandbyError(Exception):
    """The standby answered with an error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def describe_error(err: Exception) -> str:
    """What went wrong, for the user. The code of an error from the standby is for the log."""
    if isinstance(err, StandbyError) and err.code == "unknown_command":
        return REASON_UPDATE
    return (isinstance(err, StandbyError) and err.message) or str(err)


@dataclass(frozen=True)
class HelloInfo:
    """What the standby said about itself."""

    protocol: int = 0
    matter_fabric: str | None = None
    matter_label: str | None = None
    # What HomeKit accessories know the standby by: its controller ID and its public key.
    homekit_controller: str | None = None
    homekit_key: str | None = None
    # Why it has neither, for the user. An older version does not say it.
    homekit_error: str | None = None
    # An older version says neither.
    ha_version: str | None = None
    lifeboat_version: str | None = None

    @classmethod
    def from_reply(cls, reply: Mapping[str, Any]) -> Self:
        known = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in reply.items() if key in known})


class Connection:
    """One authenticated WebSocket connection."""

    def __init__(self, hass: HomeAssistant, socket: aiohttp.ClientWebSocketResponse) -> None:
        self._socket = socket
        self._ids = count(1)
        # A result of None means the connection was lost before the reply came.
        self._replies: dict[int, asyncio.Future[dict[str, Any] | None]] = {}
        # Ends when the connection does.
        self.reader = hass.async_create_background_task(self._read(), f"{DOMAIN} reader")

    @classmethod
    async def open(cls, hass: HomeAssistant, url: str, token: str) -> Self:
        """Connect and authenticate."""
        socket = None
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                socket = await async_get_clientsession(hass).ws_connect(f"{url}/api/websocket", timeout=aiohttp.ClientWSTimeout(ws_close=CLOSE_TIMEOUT))
                await socket.receive_json()
                await socket.send_json({"type": "auth", "access_token": token})
                answer = (await socket.receive_json())["type"]
            if answer == "auth_invalid":
                raise InvalidAuth("The standby rejected the token")
            if answer != "auth_ok":
                raise StandbyUnavailable("Not a Home Assistant WebSocket API")
        # TypeError, KeyError and ValueError are what a server that is not Home Assistant produces.
        except (aiohttp.ClientError, OSError, TypeError, KeyError, ValueError) as err:
            await _close(socket)
            raise StandbyUnavailable(f"Could not connect: {type(err).__name__}") from None
        except BaseException:
            await _close(socket)
            raise
        return cls(hass, socket)

    @property
    def lost(self) -> bool:
        return self.reader.done()

    async def call(self, command: str, timeout: float, data: Mapping[str, Any]) -> dict[str, Any]:
        """Send one command and wait for its reply."""
        if self.lost:
            raise StandbyUnavailable("Not connected to the standby")
        number = next(self._ids)
        reply = self._replies[number] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout):
                await self._socket.send_json({**data, "id": number, "type": command})
                message = await reply
        except TimeoutError:
            raise StandbyUnavailable("The standby did not answer in time") from None
        except (aiohttp.ClientError, OSError) as err:
            _LOGGER.debug("%s failed: %s", command, type(err).__name__)
            raise StandbyUnavailable("The connection to the standby was lost") from None
        finally:
            del self._replies[number]
        if message is None:
            raise StandbyUnavailable("The connection to the standby was lost")
        if not message.get("success"):
            error = message.get("error") or {}
            raise StandbyError(error.get("code", "unknown"), error.get("message", ""))
        return message.get("result") or {}

    async def close(self) -> None:
        self.fail_calls()
        try:
            await _close(self._socket)
        finally:
            self.reader.cancel()
        await asyncio.wait([self.reader])

    @callback
    def fail_calls(self) -> None:
        """Fail every call in flight."""
        for reply in self._replies.values():
            if not reply.done():
                reply.set_result(None)

    async def _read(self) -> None:
        try:
            async for frame in self._socket:
                if frame.type is not aiohttp.WSMsgType.TEXT:
                    continue
                message = frame.json()
                if (reply := self._replies.get(message.get("id"))) and not reply.done():
                    reply.set_result(message)
        except (aiohttp.ClientError, OSError, TypeError, ValueError, AttributeError) as err:
            _LOGGER.debug("Reading from the standby failed: %s", type(err).__name__)
        finally:
            self.fail_calls()


async def _close(socket: aiohttp.ClientWebSocketResponse | None) -> None:
    if socket is not None:
        with suppress(aiohttp.ClientError, OSError):
            await socket.close()


async def _hello_fields(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, Any]:
    address = URL(data[CONF_ADDRESS])
    message: dict[str, Any] = {"protocol": PROTOCOL, "primary_name": hass.config.location_name, "primary_host": address.host, "primary_port": address.port}
    if router_host := data.get(CONF_ROUTER_HOST):
        message["router_host"] = router_host
    try:
        message["primary_id"] = await instance_id.async_get(hass)
    except Exception:
        # Of any type, as when a new ID cannot be stored. The standby must hear from us all the same.
        _LOGGER.exception("Could not get the ID of this Home Assistant")
    return message


async def async_hello(hass: HomeAssistant, connection: Connection, data: Mapping[str, Any], *, replace: bool = False) -> HelloInfo:
    """Tell the standby who we are and learn who it is. With replace, it watches this server from now on even if it has watched another one."""
    fields = await _hello_fields(hass, data)
    return HelloInfo.from_reply(await connection.call("lifeboat/hello", CALL_TIMEOUT, {**fields, "replace": True} if replace else fields))


class AlertCheck:
    """What the standby finds wrong with its outage alerts. The user is told here, on the server they look at, once it has lasted."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        # Since when each problem has been in every report, and when the last report came. On the monotonic clock.
        self._since: dict[str, float] = {}
        self._reported = -inf

    @callback
    def async_note(self, reply: Mapping[str, Any]) -> None:
        """Take in the reply to a heartbeat."""
        now = monotonic()
        problems = reply.get("alert_problems")
        if now - self._reported >= ALERT_REPORTED_AFTER:
            self._since = {}
        elif not isinstance(problems, list):
            # As while it is starting. An older version never says anything.
            return
        if isinstance(problems, list):
            self._reported = now
            self._since = {problem: self._since.get(problem, now) for problem in problems if isinstance(problem, str)}
        if lasting := [problem for problem, since in self._since.items() if now - since >= ALERT_REPORTED_AFTER]:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                ALERT_ISSUE,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ALERT_ISSUE,
                translation_placeholders={"problems": "\n".join(f"- {problem}" for problem in lasting)},
            )
        else:
            ir.async_delete_issue(self._hass, DOMAIN, ALERT_ISSUE)


class StandbyLink:
    """Keep a connection to the standby and send it heartbeats."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._ready = False
        # Kept after the connection is lost.
        self.info: HelloInfo | None = None
        self._connection: Connection | None = None
        self._task: asyncio.Task[None] | None = None
        self._listeners: list[Callable[[], None]] = []
        self._cancel_unreachable: CALLBACK_TYPE | None = None
        self._delay = RECONNECT_FIRST
        self._alerts = AlertCheck(hass)
        self._stopped = False

    async def start(self) -> None:
        """Connect in the background: the standby must never hold up the primary."""
        self._expect_connection()
        self._task = self.entry.async_create_background_task(self.hass, self._run(), f"{DOMAIN} link")

    @property
    def connected(self) -> bool:
        """Whether the standby can be called."""
        # The session needs a moment to notice a lost connection. Meanwhile a failed call must not be followed by the next one.
        return self._ready and not self._connection.lost

    async def stop(self) -> None:
        """Say goodbye and end everything, waiting at most 5 s."""
        if self._stopped:
            return
        self._stopped = True
        connection = self._connection
        if connection is not None:
            connection.fail_calls()
        try:
            async with asyncio.timeout(GOODBYE_TIMEOUT):
                if self._task is not None:
                    # Before the goodbye, so that no heartbeat can follow and cancel it.
                    self._task.cancel()
                    await asyncio.wait([self._task])
                if connection is not None:
                    try:
                        if self.connected:
                            # Closing afterwards has to fit in the same limit.
                            await connection.call("lifeboat/goodbye", GOODBYE_TIMEOUT - CLOSE_TIMEOUT, {})
                    finally:
                        await connection.close()
        except (StandbyUnavailable, StandbyError, TimeoutError) as err:
            _LOGGER.debug("Could not say goodbye to the standby: %s", err)
        self._ready = False
        if self._cancel_unreachable is not None:
            self._cancel_unreachable()
            self._cancel_unreachable = None
        for issue_id in (UNREACHABLE_ISSUE, PROTOCOL_ISSUE, ALERT_ISSUE, OTHER_PRIMARY_ISSUE):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def call(self, command: str, *, timeout: float = CALL_TIMEOUT, **fields: Any) -> dict[str, Any]:
        """Run a command on the standby."""
        if self._stopped or not self.connected:
            raise StandbyUnavailable("Not connected to the standby")
        if command not in _ANY_PROTOCOL:
            self.check_protocol()
        return await self._connection.call(command, timeout, fields)

    def check_protocol(self) -> None:
        """Raise StandbyError if the standby would not understand what this server asks of it."""
        if self.info.protocol != PROTOCOL:
            raise StandbyError("protocol", "The standby runs an incompatible version of Lifeboat")

    async def refresh(self) -> HelloInfo:
        """Ask again who the standby is: its Matter server can start, or be replaced, while we stay connected."""
        self.info = HelloInfo.from_reply(await self.call("lifeboat/hello", **await _hello_fields(self.hass, self.entry.data)))
        return self.info

    @callback
    def on_connected(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call the listener after each successful hello."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    async def _run(self) -> None:
        while True:
            try:
                await self._session()
            except InvalidAuth:
                # Every attempt trips the standby's failed-login warning, hence the long wait; a finished reauth reloads the entry and cuts it short. Asking again each time covers a flow that could not start, and does nothing while one is open.
                self.entry.async_start_reauth(self.hass)
                await sleep(AUTH_RETRY)
                continue
            except (StandbyUnavailable, StandbyError) as err:
                _LOGGER.debug("No connection to the standby: %s", err)
                if isinstance(err, StandbyError) and err.code == ERROR_OTHER_PRIMARY:
                    self._refused(err.message)
                else:
                    self._expect_connection()
            # Losing the standby must never end the link.
            except Exception:
                _LOGGER.exception("Unexpected error in the link to the standby")
            await sleep(self._delay)
            self._delay = min(self._delay * 2, RECONNECT_MAX)

    @callback
    def _refused(self, reason: str) -> None:
        """Tell the user that the standby watches another server. It can be reached, so that is not what is wrong."""
        self._forget_unreachable()
        ir.async_create_issue(
            self.hass, DOMAIN, OTHER_PRIMARY_ISSUE, is_fixable=False, severity=ir.IssueSeverity.ERROR, translation_key=OTHER_PRIMARY_ISSUE, translation_placeholders={"reason": reason}
        )

    @callback
    def _forget_unreachable(self) -> None:
        if self._cancel_unreachable is not None:
            self._cancel_unreachable()
            self._cancel_unreachable = None
        ir.async_delete_issue(self.hass, DOMAIN, UNREACHABLE_ISSUE)

    async def _session(self) -> None:
        """Connect once and send heartbeats until the connection is lost."""
        connection = self._connection = await Connection.open(self.hass, self.entry.data[CONF_URL], self.entry.data[CONF_TOKEN])
        try:
            await self._hello(connection)
            while not connection.lost:
                try:
                    self._alerts.async_note(await connection.call("lifeboat/heartbeat", CALL_TIMEOUT, {}))
                except StandbyError as err:
                    if err.code != "not_paired":
                        raise
                    # The standby lost what it knew about us.
                    await self._hello(connection)
                await self._pause(connection)
        finally:
            # When stopping, the connection still has a goodbye to carry.
            if not self._stopped:
                self._ready = False
                self._expect_connection()
                await connection.close()

    async def _pause(self, connection: Connection) -> None:
        """Wait for the next heartbeat, or for the connection to drop."""
        pause = asyncio.ensure_future(sleep(HEARTBEAT_INTERVAL))
        try:
            await asyncio.wait([pause, connection.reader], return_when=asyncio.FIRST_COMPLETED)
        finally:
            pause.cancel()

    async def _hello(self, connection: Connection) -> None:
        self.info = await async_hello(self.hass, connection, self.entry.data)
        self._ready = True
        self._delay = RECONNECT_FIRST
        self._forget_unreachable()
        ir.async_delete_issue(self.hass, DOMAIN, OTHER_PRIMARY_ISSUE)
        # The token works again, so there is nothing left to sign in to.
        for flow in list(self.entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])
        if self.info.protocol == PROTOCOL:
            ir.async_delete_issue(self.hass, DOMAIN, PROTOCOL_ISSUE)
        else:
            ir.async_create_issue(self.hass, DOMAIN, PROTOCOL_ISSUE, is_fixable=False, severity=ir.IssueSeverity.ERROR, translation_key=PROTOCOL_ISSUE)
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("Error in a callback for the connection to the standby")

    @callback
    def _expect_connection(self) -> None:
        """Raise an issue unless a hello succeeds in time. Failed attempts do not restart the count."""
        if self._cancel_unreachable is None:
            self._cancel_unreachable = async_call_later(self.hass, UNREACHABLE_AFTER, self._async_unreachable)

    @callback
    def _async_unreachable(self, _now: datetime) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, OTHER_PRIMARY_ISSUE)
        ir.async_create_issue(self.hass, DOMAIN, UNREACHABLE_ISSUE, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=UNREACHABLE_ISSUE)
