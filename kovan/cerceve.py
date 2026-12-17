"""Ortak IPC aktarımı. Bekleme sürelerini bağlantının evresi belirler."""

from asyncio import IncompleteReadError

from .protokol import canonical, decode
from .sozlesme import CLOSED, SCHEMA, TOO_LARGE, Fault, Obj

MAX_FRAME = 2 * 1024 * 1024


async def read_frame(reader) -> Obj:
    try:
        size = int.from_bytes(await reader.readexactly(4), "big")
        if size > MAX_FRAME:
            raise Fault(TOO_LARGE)
        return decode(await reader.readexactly(size), MAX_FRAME)
    except (IncompleteReadError, OSError):
        raise Fault(CLOSED, retryable=True) from None


async def write_frame(writer, value: Obj) -> None:
    if not isinstance(value, dict):
        raise Fault(SCHEMA)
    raw = canonical(value)
    if len(raw) > MAX_FRAME:
        raise Fault(TOO_LARGE)
    try:
        writer.write(len(raw).to_bytes(4, "big") + raw)
        await writer.drain()
    except OSError:
        raise Fault(CLOSED, retryable=True) from None
