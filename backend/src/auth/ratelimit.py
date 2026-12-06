"""In-memory sliding-window rate limiter for login attempts.

NOTE: this is per-process state for the POC. With several API workers/replicas each process
counts separately; move it to Postgres or Redis before running more than one process.
"""

import threading
import time
from collections import deque
from collections.abc import Callable, Iterable


class SlidingWindowLimiter:
    def __init__(
        self, window_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.window = window_seconds
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, keys: Iterable[str], limit: int) -> bool:
        """Record one attempt for every key. Returns False (and records nothing) if any key
        already has `limit` attempts inside the window."""
        keys = list(keys)
        with self._lock:
            now = self._clock()
            cutoff = now - self.window
            for key in keys:
                q = self._hits.get(key)
                if q is None:
                    continue
                while q and q[0] <= cutoff:
                    q.popleft()
                if not q:
                    del self._hits[key]
                elif len(q) >= limit:
                    return False
            for key in keys:
                self._hits.setdefault(key, deque()).append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


login_limiter = SlidingWindowLimiter()
