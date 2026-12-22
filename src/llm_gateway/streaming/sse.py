"""Server-sent events: parse upstream frames, and tell visible events from the rest.

``httpx.Response.aiter_lines`` decodes UTF-8 incrementally and joins lines split across
network reads, so frames and multi-byte characters split across writes come out whole.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any


async def iter_sse_data(lines: AsyncIterator[str]) -> AsyncIterator[str]:
    """Yield the ``data`` field of each SSE event. Comments and other fields are skipped."""
    data: list[str] = []
    async for line in lines:
        if line == "":
            if data:
                yield "\n".join(data)
                data = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            data.append(value)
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
