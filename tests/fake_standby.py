"""A standby's WebSocket API and a pause the tests control."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer
from homeassistant.const import __version__ as HA_VERSION

TOKEN = "s3cret-long-lived-token"
LIFEBOAT_VERSION = json.loads((Path(__file__).parent.parent / "custom_components/lifeboat/manifest.json").read_text())["version"]


class FakeStandby:
    """Speak just enough of Home Assistant's WebSocket API, and record what arrives."""

    def __init__(self) -> None:
        self.token = TOKEN
        # Every command received, over all connections.
        self.received: list[dict[str, Any]] = []
        self.connections = 0
        # Replies by command type: a result dict, an error code, None for no reply at all, a future with one of these for later, or a function that takes the message and returns one of all these.
        self.replies: dict[str, dict[str, Any] | str | Awaitable[Any] | Callable[[dict[str, Any]], Any] | None] = {
            "lifeboat/hello": {"protocol": 1, "matter_fabric": "0000000000000ABC", "matter_label": "Lifeboat", "ha_version": HA_VERSION, "lifeboat_version": LIFEBOAT_VERSION, "added_later": 1}
        }
        self.silent_auth = False
        self._sockets: list[web.WebSocketResponse] = []
        self._late: set[asyncio.Task[None]] = set()
        self._closing = False
        app = web.Application()
        app.router.add_get("/api/websocket", self._serve)
        self._server = TestServer(app, host="127.0.0.1")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.port}"

    def types(self) -> list[str]:
        return [message["type"].removeprefix("lifeboat/") for message in self.received]

    async def start(self) -> None:
        await self._server.start_server()

    async def close(self) -> None:
        self._closing = True
        await self.drop()
        await self._server.close()

    async def drop(self) -> None:
        for socket in self._sockets:
            await socket.close()
        self._sockets.clear()

    async def _serve(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        if self._closing:
            # The test ended while the link was connecting. The server would wait for as long as this socket is open.
            await socket.close()
            return socket
        self._sockets.append(socket)
        self.connections += 1
        if not self.silent_auth:
            await socket.send_json({"type": "auth_required"})
        async for frame in socket:
            if frame.type is not WSMsgType.TEXT:
                continue
            message = frame.json()
            if message["type"] == "auth":
                if message["access_token"] == self.token:
                    await socket.send_json({"type": "auth_ok"})
                else:
                    await socket.send_json({"type": "auth_invalid", "message": "Invalid access token or password"})
                    await socket.close()
                continue
            self.received.append(message)
            reply = self.replies.get(message["type"], {})
            if callable(reply):
                reply = reply(message)
            if isinstance(reply, Awaitable):
                # Later commands are answered meanwhile, as Home Assistant does.
                task = asyncio.create_task(self._answer_late(socket, message, reply))
                self._late.add(task)
                task.add_done_callback(self._late.discard)
            else:
                await self._answer(socket, message, reply)
        return socket

    async def _answer_late(self, socket: web.WebSocketResponse, message: dict[str, Any], reply: Awaitable[Any]) -> None:
        await self._answer(socket, message, await reply)

    async def _answer(self, socket: web.WebSocketResponse, message: dict[str, Any], reply: dict[str, Any] | str | None) -> None:
        if isinstance(reply, str):
            await socket.send_json({"id": message["id"], "type": "result", "success": False, "error": {"code": reply, "message": f"refused: {reply}"}})
        elif reply is not None:
            await socket.send_json({"id": message["id"], "type": "result", "success": True, "result": reply})


class Pauses:
    """Stands in for the link's sleep: each pause lasts until the test ends it."""

    def __init__(self) -> None:
        self.lengths: list[float] = []
        self._waiting: list[asyncio.Future[None]] = []

    async def __call__(self, seconds: float) -> None:
        future = asyncio.get_running_loop().create_future()
        self.lengths.append(seconds)
        self._waiting.append(future)
        await future

    @property
    def waiting(self) -> bool:
        return any(not future.done() for future in self._waiting)

    async def end(self) -> None:
        """End the current pause once there is one."""
        await until(lambda: self.waiting)
        for future in self._waiting:
            if not future.done():
                future.set_result(None)
        self._waiting.clear()


async def until(condition: Callable[[], Any]) -> None:
    """Wait for something that needs real socket traffic."""
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.001)
