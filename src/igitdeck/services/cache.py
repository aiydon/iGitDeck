"""Small thread-safe LRU cache for git-derived read models.

Keys must include the mirrored commit so a sync naturally invalidates entries:
objects at one commit never change.
"""

from __future__ import annotations

from collections import OrderedDict
from threading import Lock


class BoundedCache[K, V]:
    def __init__(self, maxsize: int) -> None:
        self.maxsize = max(1, maxsize)
        self._values: OrderedDict[K, V] = OrderedDict()
        self._lock = Lock()

    def get(self, key: K) -> V | None:
        with self._lock:
            value = self._values.get(key)
            if value is not None:
                self._values.move_to_end(key)
            return value

    def set(self, key: K, value: V) -> None:
        with self._lock:
            self._values[key] = value
            self._values.move_to_end(key)
            while len(self._values) > self.maxsize:
                self._values.popitem(last=False)
