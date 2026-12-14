import threading
import time
from collections import deque
from typing import Callable, Dict, Tuple

_CLOSED = "closed"
_OPEN = "open"
_HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int,
        window_s: float,
        open_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._failure_threshold = failure_threshold
        self._window_s = window_s
        self._open_s = open_s
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: deque = deque()
        self._state = _CLOSED
        self._open_until = 0.0
        self._probe_in_flight = False
        self._opens = 0

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def opens(self) -> int:
        with self._lock:
            return self._opens

    def allow(self) -> bool:
        with self._lock:
            if self._state == _CLOSED:
                return True
            if self._state == _OPEN and self._clock() < self._open_until:
                return False
            if self._probe_in_flight:
                return False
            self._state = _HALF_OPEN
            self._probe_in_flight = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._failures.clear()
            self._state = _CLOSED
            self._probe_in_flight = False

    def record_failure(self) -> None:
        with self._lock:
            now = self._clock()
            if self._state == _HALF_OPEN:
                self._open(now)
                return
            self._failures.append(now)
            while self._failures and now - self._failures[0] > self._window_s:
                self._failures.popleft()
            if len(self._failures) >= self._failure_threshold:
                self._open(now)

    def _open(self, now: float) -> None:
        self._state = _OPEN
        self._open_until = now + self._open_s
        self._probe_in_flight = False
        self._failures.clear()
        self._opens += 1


_BREAKERS: Dict[Tuple[str, int, float, float], CircuitBreaker] = {}
_BREAKERS_LOCK = threading.Lock()


def breaker_for(endpoint_url: str, failure_threshold: int, window_s: float, open_s: float) -> CircuitBreaker:
    key = (endpoint_url, failure_threshold, window_s, open_s)
    with _BREAKERS_LOCK:
        breaker = _BREAKERS.get(key)
        if breaker is None:
            breaker = CircuitBreaker(failure_threshold, window_s, open_s)
            _BREAKERS[key] = breaker
        return breaker
