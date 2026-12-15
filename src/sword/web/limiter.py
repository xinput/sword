"""In-memory per-key login slow-down. Never locks out: a throttled key may retry once per `interval`.

Routes call `attempt()` before checking credentials. It counts the attempt as a failure up front, so a burst of
concurrent requests cannot all get through while the slow password checks run; `succeeded()` clears the count.

Keys are client addresses. An IPv6 client usually holds a whole /64, so IPv6 addresses count per /64; otherwise
an attacker would get a fresh budget for every address it rotates through.

On top of the per-key budget there is a global one, against guessing spread over many keys: once `global_free`
attempts were counted across all keys within the window, keys that already failed share the global rate fairly.
Each of them may go ahead once per `global_interval` times the number of failing keys, so together they get about
one attempt per `global_interval`, and a key polling fast cannot take another key's turn. Keys with no counted
attempt in the window ("clean": nothing failed recently) and keys that logged in successfully recently ("trusted")
skip the global gate, so an attack from other addresses never starves the admin; they still get the per-key
budget.

The number of tracked keys is capped at `max_keys`; a new key beyond the cap evicts the key with the fewest
counted attempts (the oldest of those), so memory stays bounded and every client keeps a budget of its own. The
global count is kept apart from the keys, so evicting keys does not lift the global gate.
"""

import ipaddress
import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable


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
        trust_ttl: float = 30 * 24 * 3600,
        max_trusted: int = 1000,
    ):
        self._free = free
        self._window = window
        self._interval = interval
        self._clock = clock
        self._global_free = global_free
        self._global_interval = global_interval
        self._max_keys = max_keys
        self._trust_ttl = trust_ttl
        self._max_trusted = max_trusted
        self._lock = threading.Lock()
        self._maxlen = free + math.ceil(window / interval) + 1
        self._attempts: dict[str, deque[float]] = {}
        # times of the latest `global_free` counted attempts, any key; full and all in the window = global pressure
        self._recent: deque[float] = deque(maxlen=max(1, global_free))
        self._trusted: OrderedDict[str, float] = OrderedDict()  # key -> time of its latest successful login

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        for key in list(self._attempts):
            times = self._attempts[key]
            while times and times[0] <= cutoff:
                times.popleft()
            if not times:
                del self._attempts[key]
        trust_cutoff = now - self._trust_ttl
        while self._trusted and next(iter(self._trusted.values())) <= trust_cutoff:
            self._trusted.popitem(last=False)

    def _under_pressure(self, now: float) -> bool:
        return len(self._recent) >= self._global_free and self._recent[0] > now - self._window

    def _make_room(self) -> None:
        """Evict the key with the fewest counted attempts (the one idle longest among those) to stay at `max_keys`."""
        while len(self._attempts) >= self._max_keys:
            victim = min(self._attempts, key=lambda k: (len(self._attempts[k]), self._attempts[k][-1]))
            del self._attempts[victim]

    def attempt(self, key: str) -> float:
        """0 when the attempt may go ahead (it is then counted until `succeeded()`), else seconds to wait."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            key = client_key(key)
            times = self._attempts.get(key)
            if times:
                if len(times) >= self._free:
                    # throttled: one attempt per interval after the last counted one
                    wait = times[-1] + self._interval - now
                    if wait > 0:
                        return wait
                if key not in self._trusted and self._under_pressure(now):
                    # many keys failing at once: each failing key gets its fair share of the global rate
                    wait = times[-1] + self._global_interval * len(self._attempts) - now
                    if wait > 0:
                        return wait
            else:
                self._make_room()
                times = deque(maxlen=self._maxlen)
                self._attempts[key] = times
            times.append(now)
            self._recent.append(now)
            return 0.0

    def succeeded(self, key: str) -> None:
        with self._lock:
            now = self._clock()
            self._prune(now)
            key = client_key(key)
            self._attempts.pop(key, None)
            self._trusted.pop(key, None)
            self._trusted[key] = now
            while len(self._trusted) > self._max_trusted:
                self._trusted.popitem(last=False)
