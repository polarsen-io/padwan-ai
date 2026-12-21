import asyncio
import os
import sys
from collections.abc import AsyncIterator

_READ_SIZE = 64 * 1024
_INHERITED_ENV = (
    (
        "APPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "USERNAME",
        "USERPROFILE",
    )
    if sys.platform == "win32"
    else ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")
)


async def read_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
    """Yield lines without delimiters, including an unterminated final line."""
    pending = bytearray()
    while chunk := await stream.read(_READ_SIZE):
        *lines, remainder = chunk.split(b"\n")
        for line in lines:
            if pending:
                pending.extend(line)
                line = bytes(pending)
                pending.clear()
            yield line
        pending.extend(remainder)
    if pending:
        yield bytes(pending)


def server_environment(env: dict[str, str] | None) -> dict[str, str]:
    """Overlay explicit server variables on the SDK's inherited allowlist."""
    inherited = {
        name: value
        for name in _INHERITED_ENV
        if (value := os.environ.get(name)) is not None and not value.startswith("()")
    }
    if env is not None:
        inherited.update(env)
    return inherited
