"""In-memory per-key login slow-down. Never locks out: a throttled key may retry once per `interval`.

Routes call `attempt()` before checking credentials. It counts the attempt as a failure up front, so a burst of
concurrent requests cannot all get through while the slow password checks run; `succeeded()` clears the count.
"""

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
        self._attempts: dict[str, deque[float]] = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        for key in list(self._attempts):
            times = self._attempts[key]
            while times and times[0] <= cutoff:
                times.popleft()
            if not times:
                del self._attempts[key]

    def attempt(self, key: str) -> float:
        """0 when the attempt may go ahead (it is then counted until `succeeded()`), else seconds to wait."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            times = self._attempts.setdefault(key, deque(maxlen=self._maxlen))
            if len(times) >= self._free:
                # throttled: one attempt per interval after the last counted one
                wait = times[-1] + self._interval - now
                if wait > 0:
                    return wait
            times.append(now)
            return 0.0

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._prune(self._clock())
            self._attempts.pop(key, None)
