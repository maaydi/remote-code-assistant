"""A small in-process sliding-window rate limiter."""

import threading
import time
from collections import deque
from collections.abc import Callable

_MAX_KEYS = 10_000


class RateLimiter:
    """Allow ``limit`` events per ``window`` seconds for each key."""

    def __init__(self, limit: int, window: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = {}

    def check(self, key: str, *, consume: bool = True) -> float | None:
        """``None`` when the event is allowed (and counted, if ``consume``), else seconds until it would be."""
        if self.limit <= 0:
            return None
        with self._lock:
            now = self._clock()
            events = self._events.setdefault(key, deque())
            while events and now - events[0] >= self.window:
                events.popleft()
            if len(events) >= self.limit:
                return events[0] + self.window - now
            if consume:
                events.append(now)
            if len(self._events) > _MAX_KEYS:
                self._prune(now)
            return None

    def _prune(self, now: float) -> None:
        for key in [k for k, events in self._events.items() if not events or now - events[-1] >= self.window]:
            del self._events[key]
