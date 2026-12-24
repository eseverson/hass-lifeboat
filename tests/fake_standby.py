"""A standby's WebSocket API and a pause the tests control."""

import asyncio
from collections.abc import Callable
from typing import Any

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

TOKEN = "s3cret-long-lived-token"


class FakeStandby:
    """Speak just enough of Home Assistant's WebSocket API, and record what arrives."""

    def __init__(self) -> None:
        self.token = TOKEN
        # Every command received, over all connections.
        self.received: list[dict[str, Any]] = []
        self.connections = 0
        # Replies by command type: a result dict, an error code, None for no reply at all, or a function that takes the message and returns one of these.
        self.replies: dict[str, dict[str, Any] | str | Callable[[dict[str, Any]], dict[str, Any] | str | None] | None] = {"lifeboat/hello": {"protocol": 1, "ha_version": "2026.12.3", "integrations": ["matter"], "matter_fabric": "0000000000000ABC", "matter_label": "Lifeboat", "added_later": 1}}
        self.silent_auth = False
        self._sockets: list[web.WebSocketResponse] = []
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
        await self.drop()
        await self._server.close()

    async def drop(self) -> None:
        for socket in self._sockets:
            await socket.close()
        self._sockets.clear()

    async def _serve(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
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
            if reply is None:
                continue
            if isinstance(reply, str):
                await socket.send_json({"id": message["id"], "type": "result", "success": False, "error": {"code": reply, "message": f"refused: {reply}"}})
            else:
                await socket.send_json({"id": message["id"], "type": "result", "success": True, "result": reply})
        return socket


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

    async def end(self) -> None:
        """End the current pause once there is one."""
        await until(lambda: any(not future.done() for future in self._waiting))
        for future in self._waiting:
            if not future.done():
                future.set_result(None)
        self._waiting.clear()


async def until(condition: Callable[[], Any]) -> None:
    """Wait for something that needs real socket traffic."""
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.001)
