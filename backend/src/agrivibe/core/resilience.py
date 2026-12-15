"""Slow and Broken Tools (extension case 2): time limits, a cache for read-only tool results, and one retry.

Three pieces, each in the place it acts:

| Piece               | Where                                  | What it does                                               |
|---------------------|----------------------------------------|------------------------------------------------------------|
| `run_with_timeout`  | around each specialist (tools.py)      | stops a specialist after SPECIALIST_TIMEOUT_S; the turn    |
|                     |                                        | carries on and /chat names it in `missing`                 |
| `ToolResultCache`   | around each FieldSat call, inside the  | serves a repeated read-only call from memory for           |
|                     | field pin (so the key has the real ID) | TOOL_CACHE_TTL_S; failed calls are never stored            |
| `ToolRetry`         | inside the cache, next to the tool     | retries once when an error looks temporary                 |
| `ToolFailureReply`  | around the orchestrator's list_fields  | turns a FieldSat call that raised into an error reply, so  |
|                     |                                        | a stopped FieldSat never crashes the chat turn (HTTP 500)  |

The cache is shared by every specialist and every farmer: FieldSat's readings depend on the field and the
arguments, not on who asks. It lives in process memory, like the baseline's checkpointer, so it is empty
after a restart and is not shared between workers (the backend runs one worker).
"""

import asyncio
import copy
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from agrivibe.core.guardrails import record

logger = logging.getLogger(__name__)

# FieldSat's tools that only read. A server can also mark a tool read-only itself (MCP's readOnlyHint).
READ_ONLY_TOOLS = frozenset({"list_fields", "get_weather_context", "get_satellite_analysis"})
# Errors worth one more try: the provider or the connection hiccuped. "Field not registered" is not.
TEMPORARY = re.compile(
    r"time(?:d)?[ _-]?out|temporar|unavailable|try again|connection|reset by peer|\b50[234]\b|overloaded",
    re.IGNORECASE,
)
TEMPORARY_EXCEPTIONS: tuple[type[BaseException], ...] = (TimeoutError, OSError, httpx.TransportError)


class SpecialistTimeout(Exception):
    """A specialist did not finish within SPECIALIST_TIMEOUT_S."""

    def __init__(self, name: str, seconds: float):
        super().__init__(f"{name} did not answer within {seconds:g} s")
        self.name = name
        self.seconds = seconds


async def run_with_timeout[T](name: str, seconds: float | None, run: Awaitable[T]) -> T:
    """Awaits `run`, but gives up after `seconds`. The specialist's task is cancelled, not left running.

    Args:
        name: The specialist, for the error.
        seconds: The limit, or None for no limit.
        run: The specialist's `ainvoke(...)`.

    Raises:
        SpecialistTimeout: When the limit is reached.
    """
    if seconds is None:
        return await run
    try:
        return await asyncio.wait_for(run, timeout=seconds)
    except TimeoutError as error:
        raise SpecialistTimeout(name, seconds) from error


def is_temporary(error: BaseException) -> bool:
    """True for errors worth one more try. The MCP client wraps a refused or unresolvable connection in a plain
    RuntimeError ("Client failed to connect: ..."), so the message is checked as well as the type."""
    return isinstance(error, TEMPORARY_EXCEPTIONS) or bool(TEMPORARY.search(str(error)))


def is_read_only(tool: Any, name: str) -> bool:
    """True for the tools whose results may be cached: the known FieldSat readers, or a readOnlyHint."""
    if name in READ_ONLY_TOOLS:
        return True
    meta = getattr(tool, "metadata", None) or {}
    annotations = ((meta.get("mcp") or {}).get("tool") or {}).get("annotations") or {}
    return bool(annotations.get("readOnlyHint") or annotations.get("read_only_hint"))


def cache_key(name: str, args: dict[str, Any]) -> str:
    """The tool's name plus its inputs, in a stable order. The same question for another field is another key."""
    return f"{name}:{json.dumps(args, sort_keys=True, default=str)}"


def succeeded(result: Any) -> bool:
    """Only a successful reply with data may be cached: never an error, never an empty reply."""
    if not isinstance(result, ToolMessage) or result.status == "error":
        return False
    artifact = result.artifact if isinstance(result.artifact, dict) else {}
    return bool(artifact.get("structured_content"))


class ToolResultCache(AgentMiddleware):
    """Serves repeated read-only tool calls from memory for `ttl_s` seconds.

    Concurrent calls with the same key wait for the first one instead of all calling the tool
    (single flight), so ten farmers asking about the same field at once cost one FieldSat call.

    Args:
        ttl_s: How long a result is served. 0 turns the cache off.
        max_entries: The oldest entries are dropped beyond this, so memory stays bounded.
        clock: Returns seconds; tests pass a fake one.
    """

    def __init__(self, ttl_s: float, max_entries: int = 512, clock: Callable[[], float] = time.monotonic):
        super().__init__()
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self.clock = clock
        self._entries: OrderedDict[str, tuple[float, ToolMessage]] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self.hits = 0
        self.misses = 0

    def clear(self) -> None:
        self._entries.clear()

    def _get(self, key: str) -> ToolMessage | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        stored_at, message = entry
        if self.clock() - stored_at >= self.ttl_s:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return message

    def _put(self, key: str, message: ToolMessage) -> None:
        self._entries[key] = (self.clock(), copy.deepcopy(message))
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    @staticmethod
    def _copy_for(message: ToolMessage, tool_call_id: str) -> ToolMessage:
        # A fresh copy each time: later middleware (the fence) edits the reply's data in place.
        fresh = copy.deepcopy(message)
        fresh.tool_call_id = tool_call_id
        return fresh

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        name = call["name"]
        if self.ttl_s <= 0 or not is_read_only(request.tool, name):
            return await handler(request)
        key = cache_key(name, call.get("args") or {})
        cached = self._get(key)
        if cached is not None:
            self.hits += 1
            record("tool_cache_hit", key)
            return self._copy_for(cached, call["id"])
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._get(key)  # filled by a concurrent call while this one waited
            if cached is not None:
                self.hits += 1
                record("tool_cache_hit", key)
                return self._copy_for(cached, call["id"])
            self.misses += 1
            result = await handler(request)
            if succeeded(result):
                self._put(key, result)
        if not lock.locked():
            self._locks.pop(key, None)
        return result


class ToolRetry(AgentMiddleware):
    """Retries a tool call once when its error looks temporary (a timeout, 503, a dropped connection).

    Args:
        retries: Extra attempts after the first. 0 turns retrying off.
        delay_s: Wait before each retry.
        tool_names: Only these tools are retried. None: every tool.
    """

    def __init__(self, retries: int = 1, delay_s: float = 0.5, tool_names: set[str] | None = None):
        super().__init__()
        self.retries = retries
        self.delay_s = delay_s
        self.tool_names = frozenset(tool_names) if tool_names is not None else None  # None: every tool

    async def awrap_tool_call(self, request, handler):
        name = request.tool_call["name"]
        if self.tool_names is not None and name not in self.tool_names:
            return await handler(request)
        for attempt in range(self.retries + 1):
            last_try = attempt == self.retries
            try:
                result = await handler(request)
            except Exception as error:
                if not is_temporary(error) or last_try:
                    raise
                record("tool_retry", f"{name}: {type(error).__name__}: {error}"[:200])
            else:
                temporary = isinstance(result, ToolMessage) and result.status == "error" and TEMPORARY.search(result.text)
                if not temporary or last_try:
                    return result
                record("tool_retry", f"{name}: {result.text[:200]}")
            if self.delay_s > 0:
                await asyncio.sleep(self.delay_s)
        raise AssertionError("unreachable")  # pragma: no cover


class ToolFailureReply(AgentMiddleware):
    """Turns an exception from one of these tools into an error reply the model can read.

    The specialists already survive a failed FieldSat call: their tool in tools.py catches it. The orchestrator
    calls one FieldSat tool itself (list_fields), and LangGraph's tool node re-raises such errors, so without
    this a stopped FieldSat failed the whole turn with HTTP 500 (found in a live demo run).

    Args:
        tool_names: The tools to protect. Others are left alone.
    """

    def __init__(self, tool_names: frozenset[str] | set[str]):
        super().__init__()
        self.tool_names = frozenset(tool_names)

    async def awrap_tool_call(self, request, handler):
        name = request.tool_call["name"]
        if name not in self.tool_names:
            return await handler(request)
        try:
            return await handler(request)
        except Exception as error:  # noqa: BLE001 - reported to the model and the trace, not raised
            detail = f"{type(error).__name__}: {error}"[:200]
            record("tool_error", f"{name}: {detail}")
            logger.warning("%s failed: %s", name, detail)
            return ToolMessage(
                content=f"Error: the FieldSat server could not be reached ({detail}). Its data is unavailable.",
                tool_call_id=request.tool_call["id"],
                name=name,
                status="error",
            )


def tool_resilience(cache: ToolResultCache | None, retries: int, delay_s: float = 0.5) -> list[AgentMiddleware]:
    """The middleware next to each FieldSat call, outermost first: the cache, then the retry."""
    middleware: list[AgentMiddleware] = []
    if cache is not None and cache.ttl_s > 0:
        middleware.append(cache)
    if retries > 0:
        middleware.append(ToolRetry(retries, delay_s))
    return middleware


def orchestrator_tool_resilience(retries: int, delay_s: float = 0.5) -> list[AgentMiddleware]:
    """The middleware around the orchestrator's own FieldSat call (list_fields): an error reply instead of a
    crash, outermost, then one retry. The specialists' tools are not touched: they handle their own failures."""
    middleware: list[AgentMiddleware] = [ToolFailureReply({"list_fields"})]
    if retries > 0:
        middleware.append(ToolRetry(retries, delay_s, tool_names={"list_fields"}))
    return middleware
