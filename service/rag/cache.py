# Thread-safe in-process TTL/LRU cache for explanations.

from collections import OrderedDict
from copy import deepcopy
from threading import RLock
from time import monotonic

CACHE_MAX_SIZE = 512
CACHE_TTL_SECONDS = 24 * 60 * 60

class ExplanationCache:

    def __init__(
        self,
        max_size=CACHE_MAX_SIZE,
        ttl_seconds=CACHE_TTL_SECONDS,
        clock=monotonic,
    ):

        if max_size <= 0 or ttl_seconds <= 0:
            raise ValueError(
                "Invalid cache configuration"
            )

        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self.clock = clock

        self._items = OrderedDict()
        self._lock = RLock()

    def get(self, key):

        with self._lock:

            item = self._items.get(key)

            if item is None:
                return None

            expires_at, value = item

            if self.clock() >= expires_at:

                del self._items[key]

                return None

            self._items.move_to_end(key)

            return deepcopy(value)

    def put(self, key, value):

        with self._lock:

            self._items[key] = (
                self.clock() + self.ttl_seconds,
                deepcopy(value),
            )

            self._items.move_to_end(key)

            while len(self._items) > self.max_size:

                self._items.popitem(
                    last=False
                )

    def clear(self):

        with self._lock:
            self._items.clear()

    def __len__(self):

        with self._lock:

            now = self.clock()

            expired = [
                key
                for key, (expires_at, _)
                in self._items.items()
                if expires_at <= now
            ]

            for key in expired:
                del self._items[key]

            return len(self._items)
