"""In-memory per-key login slow-down. Never locks out: a throttled key may retry once per `interval`."""

import math
import threading
import time
from collections import deque
from collections.abc import Callable


class LoginLimiter:
    def __init__(
        self, free: int = 5, window: float = 900, interval: float = 30, clock: Callable[[], float] = time.monotonic
    ):
        self._free = free
        self._window = window
        self._interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._maxlen = free + math.ceil(window / interval) + 1
        self._failures: dict[str, deque[float]] = {}
        self._allowed: dict[str, float] = {}  # last attempt let through while throttled

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        for key in list(self._failures):
            times = self._failures[key]
            while times and times[0] <= cutoff:
                times.popleft()
            if not times:
                del self._failures[key]
                self._allowed.pop(key, None)

    def retry_after(self, key: str) -> float:
        """0 when an attempt may go ahead, else seconds to wait."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            times = self._failures.get(key)
            if not times or len(times) < self._free:
                return 0.0
            # Throttled: one attempt per interval, counted from the later of the last failure and the last
            # attempt let through (stamped here so concurrent requests cannot all pass).
            wait = max(times[-1], self._allowed.get(key, 0.0)) + self._interval - now
            if wait > 0:
                return wait
            self._allowed[key] = now
            return 0.0

    def failed(self, key: str) -> None:
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._failures.setdefault(key, deque(maxlen=self._maxlen)).append(now)

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._prune(self._clock())
            self._failures.pop(key, None)
            self._allowed.pop(key, None)
