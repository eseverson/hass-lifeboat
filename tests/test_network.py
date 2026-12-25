"""Tests for the silent connection to the Zigbee radio, against real sockets on this computer."""

import asyncio
import socket
import struct
from collections.abc import Awaitable, Callable

import pytest

from custom_components.lifeboat.network import tcp_closed_after

HOST = "127.0.0.1"

type Client = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@pytest.fixture
async def serve(socket_enabled: None):
    """Start something that listens, and return its port. What has to happen with a connection is up to the test."""
    servers = []

    async def start(client: Client) -> int:
        server = await asyncio.start_server(client, HOST, 0)
        servers.append(server)
        return server.sockets[0].getsockname()[1]

    yield start
    for server in servers:
        server.close()


async def test_a_connection_that_stays_open(serve) -> None:
    received = asyncio.get_running_loop().create_future()

    async def client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # The radio may be talking to somebody else.
        writer.write(b"\x1a\xc0\x38\xbc\x7e")
        received.set_result(await reader.read())
        writer.close()

    assert await tcp_closed_after(HOST, await serve(client), 0.2) is None
    # Nothing was sent, and the connection does not stay behind: the radio would serve nobody else.
    async with asyncio.timeout(1):
        assert await received == b""


@pytest.mark.parametrize("reset", [False, True])
async def test_a_connection_that_is_closed_at_once(serve, reset: bool) -> None:
    async def client(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if reset:
            # Without waiting for anything, which the other side sees as an error.
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        writer.close()

    closed_after = await tcp_closed_after(HOST, await serve(client), 5)
    assert closed_after is not None and closed_after < 0.4


async def test_a_connection_that_is_closed_later(serve) -> None:
    async def client(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(0.6)
        writer.close()

    closed_after = await tcp_closed_after(HOST, await serve(client), 5)
    assert closed_after is not None and 0.55 < closed_after < 2


async def test_no_connection(socket_enabled: None, unused_tcp_port: int) -> None:
    with pytest.raises(ConnectionRefusedError):
        await tcp_closed_after(HOST, unused_tcp_port, 5)
