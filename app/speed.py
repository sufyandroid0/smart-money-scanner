"""Shared speed control for requests that run in parallel (25 Dec 2026).

All threads take turns, at least `gap` seconds apart. When the service answers
"too many requests", every thread pauses and the gap grows by a quarter, so the bot
settles just under whatever limit the service really has that day."""
from __future__ import annotations

import threading
import time


class SpeedGate:
    def __init__(self, gap: float, max_gap: float = 0.6):
        self.gap, self.max_gap = gap, max_gap
        self.refused = 0
        self._lock = threading.Lock()
        self._next = 0.0
        self._slowed_at = 0.0

    def wait(self) -> None:
        """Sleep until it is this thread's turn (also honours a pause set meanwhile)."""
        while True:
            with self._lock:
                now = time.monotonic()
                if now >= self._next:
                    self._next = now + self.gap
                    return
                delay = self._next - now
            time.sleep(delay)

    def too_fast(self, pause: float) -> None:
        with self._lock:
            now = time.monotonic()
            self.refused += 1
            if now - self._slowed_at > 1:        # one burst of refusals counts once
                self.gap = min(self.gap * 1.25, self.max_gap)
                self._slowed_at = now
            self._next = max(self._next, now + pause)
