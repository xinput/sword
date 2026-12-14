"""In-memory per-key login slow-down. Never locks out: a throttled key may retry once per `interval`.

Routes call `attempt()` before checking credentials. It counts the attempt as a failure up front, so a burst of
concurrent requests cannot all get through while the slow password checks run; `succeeded()` clears the count.

Keys are client addresses. An IPv6 client usually holds a whole /64, so IPv6 addresses count per /64; otherwise
an attacker would get a fresh budget for every address it rotates through. On top of the per-key budget there is
a global one: once `global_free` attempts are counted across all keys within the window, only one attempt per
`global_interval` goes ahead, whatever the key. The number of keys is capped; new keys beyond the cap share one
overflow bucket, so memory stays bounded and the overflow bucket is throttled like any other key.
"""

import ipaddress
import math
import threading
import time
from collections import deque
from collections.abc import Callable

OVERFLOW = "*overflow*"  # the shared bucket of keys beyond `max_keys`


def client_key(ip: str) -> str:
    """The limiter key of a client address: an IPv6 address counts as its /64, anything else as itself."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Network((addr, 64), strict=False))
    return str(addr)


class LoginLimiter:
    def __init__(
        self,
        free: int = 5,
        window: float = 900,
        interval: float = 30,
        clock: Callable[[], float] = time.monotonic,
        global_free: int = 100,
        global_interval: float = 2,
        max_keys: int = 10_000,
    ):
        self._free = free
        self._window = window
        self._interval = interval
        self._clock = clock
        self._global_free = global_free
        self._global_interval = global_interval
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._maxlen = free + math.ceil(window / interval) + 1
        self._attempts: dict[str, deque[float]] = {}
        self._last = -math.inf  # time of the latest counted attempt, any key

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        for key in list(self._attempts):
            times = self._attempts[key]
            while times and times[0] <= cutoff:
                times.popleft()
            if not times:
                del self._attempts[key]

    def _key(self, ip: str) -> str:
        key = client_key(ip)
        if key not in self._attempts and len(self._attempts) >= self._max_keys:
            return OVERFLOW
        return key

    def attempt(self, key: str) -> float:
        """0 when the attempt may go ahead (it is then counted until `succeeded()`), else seconds to wait."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            key = self._key(key)
            times = self._attempts.get(key) or deque(maxlen=self._maxlen)
            if len(times) >= self._free:
                # throttled: one attempt per interval after the last counted one
                wait = times[-1] + self._interval - now
                if wait > 0:
                    return wait
            if sum(len(t) for t in self._attempts.values()) >= self._global_free:
                # many keys failing at once: one attempt per global interval, whatever the key
                wait = self._last + self._global_interval - now
                if wait > 0:
                    return wait
            times.append(now)
            self._attempts[key] = times
            self._last = now
            return 0.0

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._prune(self._clock())
            key = client_key(key)
            if key != OVERFLOW:
                self._attempts.pop(key, None)
