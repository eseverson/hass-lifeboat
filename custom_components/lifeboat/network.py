"""See from here whether something on the network answers."""

import asyncio
from contextlib import suppress


async def tcp_open(host: str, port: int, timeout: float = 5) -> bool:
    """Whether something accepts connections there."""
    try:
        async with asyncio.timeout(timeout):
            _, writer = await asyncio.open_connection(host, port)
    # OSError includes TimeoutError; UnicodeError is a hostname that cannot be encoded.
    except (OSError, UnicodeError):
        return False
    writer.close()
    with suppress(OSError):
        await writer.wait_closed()
    return True


async def tcp_closed_after(host: str, port: int, limit: float, timeout: float = 5) -> float | None:
    """Connect, send nothing, and return after how many seconds the other side has closed the connection, or None if it has not within the limit. Raises OSError or UnicodeError if there was no connection."""
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.open_connection(host, port)
    clock = asyncio.get_running_loop().time
    opened = clock()
    try:
        async with asyncio.timeout(limit):
            # Whatever comes is meant for somebody else.
            while await reader.read(1024):
                pass
    except TimeoutError:
        return None
    except OSError:
        # Closed too, only less politely.
        pass
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()
    return clock() - opened
