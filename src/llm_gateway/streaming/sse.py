"""Server-sent events: parse upstream frames, and tell visible events from the rest.

Lines are split from the raw (never decompressed) byte stream by :func:`iter_lines_capped`,
not ``httpx.Response.aiter_lines``, so neither a decompression bomb nor one endless line
can grow memory without bound. UTF-8 is decoded incrementally, so frames and multi-byte
characters split across network writes come out whole.
"""

from __future__ import annotations

import codecs
from collections.abc import AsyncIterator
from typing import Any


class SSEProtocolError(Exception):
    """The upstream stream broke the protocol: a line or event over the cap, or bad UTF-8."""


async def iter_lines_capped(chunks: AsyncIterator[bytes], max_line_bytes: int) -> AsyncIterator[str]:
    """Split raw bytes into lines (``\n``, ``\r\n`` or ``\r``), each at most ``max_line_bytes``."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    buffer = ""
    async for chunk in chunks:
        try:
            buffer += decoder.decode(chunk)
        except UnicodeDecodeError as exc:
            raise SSEProtocolError("stream is not valid UTF-8") from exc
        lines = buffer.splitlines(keepends=True)
        buffer = ""
        if lines and not lines[-1].endswith(("\n", "\r")):
            buffer = lines.pop()
        for line in lines:
            yield line.rstrip("\r\n")
        # A character is at most 4 bytes, so this bounds the held line in bytes too.
        if len(buffer) * 4 > max_line_bytes and len(buffer.encode()) > max_line_bytes:
            raise SSEProtocolError("line exceeds max_event_bytes")
    try:
        buffer += decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise SSEProtocolError("stream is not valid UTF-8") from exc
    if buffer:
        yield buffer


async def iter_sse_data(lines: AsyncIterator[str], max_event_bytes: int | None = None) -> AsyncIterator[str]:
    """Yield the ``data`` field of each SSE event. Comments and other fields are skipped."""
    data: list[str] = []
    size = 0
    async for line in lines:
        if line == "":
            if data:
                yield "\n".join(data)
                data = []
                size = 0
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            data.append(value)
            size += len(value) + 1
            if max_event_bytes is not None and size > max_event_bytes:
                raise SSEProtocolError("event exceeds max_event_bytes")
    if data:
        # A stream that closes without the final blank line still delivered this event.
        yield "\n".join(data)


def is_visible(chunk: dict[str, Any]) -> bool:
    """True for the first event worth committing to (research/02 §2 "Streaming contract").

    Text, tool-call or refusal deltas, or a finish reason, are visible. Role-only
    deltas, empty content, usage-only chunks and pings are not.
    """
    for choice in chunk.get("choices") or []:
        if choice.get("finish_reason"):
            return True
        delta = choice.get("delta") or {}
        if delta.get("content") or delta.get("tool_calls") or delta.get("refusal"):
            return True
    return False


def has_finish(chunk: dict[str, Any]) -> bool:
    return any(c.get("finish_reason") for c in chunk.get("choices") or [])


def is_usage_only(chunk: dict[str, Any]) -> bool:
    return chunk.get("choices") == [] and chunk.get("usage") is not None
