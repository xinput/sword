"""In-memory per-key login slow-down. Never locks out: a throttled key may retry once per `interval`."""

import threading
import time
from collections import deque


class LoginLimiter:
    def __init__(self, free: int = 5, window: float = 900, interval: float = 30, clock=time.monotonic):
        self._free = free
        self._window = window
        self._interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        for key in list(self._failures):
            times = self._failures[key]
            while times and times[0] <= cutoff:
                times.popleft()
            if not times:
                del self._failures[key]

    def retry_after(self, key: str) -> float:
        """0 when an attempt may go ahead, else seconds to wait."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            times = self._failures.get(key)
            if not times or len(times) < self._free:
                return 0
            # Throttled: one attempt per interval, counted from the last failure (each allowed attempt
            # that fails is recorded as a failure, which restarts the wait).
            return max(0.0, times[-1] + self._interval - now)

    def failed(self, key: str) -> None:
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._failures.setdefault(key, deque()).append(now)

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._prune(self._clock())
            self._failures.pop(key, None)
