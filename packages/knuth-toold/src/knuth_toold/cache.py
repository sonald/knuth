from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import anyio

from knuth.core.tools import ToolResult


@dataclass(frozen=True, slots=True)
class ToolCacheDescriptor:
    """Trusted provider facts the broker cannot derive from canonical args."""

    scope: str
    dependency_fingerprint: str

    def __post_init__(self) -> None:
        if not self.scope or not self.dependency_fingerprint:
            raise ValueError("tool cache scope and dependency fingerprint are required")


@runtime_checkable
class ToolResultCache(Protocol):
    async def get(self, cache_key: str) -> ToolResult | None:
        ...

    async def put(self, cache_key: str, result: ToolResult) -> None:
        ...


class MemoryToolResultCache:
    """Bounded process-local LRU cache used by memory runtimes and tests."""

    def __init__(self, *, max_entries: int = 256) -> None:
        if max_entries < 1:
            raise ValueError("tool result cache max_entries must be positive")
        self._max_entries = max_entries
        self._entries: OrderedDict[str, ToolResult] = OrderedDict()
        self._lock = anyio.Lock()

    async def get(self, cache_key: str) -> ToolResult | None:
        async with self._lock:
            result = self._entries.get(cache_key)
            if result is None:
                return None
            self._entries.move_to_end(cache_key)
            return result.model_copy(deep=True)

    async def put(self, cache_key: str, result: ToolResult) -> None:
        async with self._lock:
            self._entries[cache_key] = result.model_copy(deep=True)
            self._entries.move_to_end(cache_key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)


__all__ = [
    "MemoryToolResultCache",
    "ToolCacheDescriptor",
    "ToolResultCache",
]
