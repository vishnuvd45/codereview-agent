"""A small in-process cache with a lifetime and a maximum number of entries."""
import time
from collections import OrderedDict
from typing import Any


class TTLCache:
    """Least recently used entries are dropped first. For use in one event loop."""

    def __init__(self, max_entries: int, ttl: float):
        self._max_entries = max_entries
        self._ttl = ttl
        self._entries: OrderedDict[Any, tuple[float, Any]] = OrderedDict()

    def get(self, key: Any) -> Any | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return entry[1]

    def put(self, key: Any, value: Any) -> None:
        self._entries[key] = (time.monotonic() + self._ttl, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def drop(self, key: Any) -> None:
        self._entries.pop(key, None)
