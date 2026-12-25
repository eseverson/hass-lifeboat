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
