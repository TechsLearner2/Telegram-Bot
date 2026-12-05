"""Sliding-window per-user rate limiting (in-memory).

Set RATE_LIMIT_MESSAGES=0 in .env to disable limiting entirely (the default).
"""
from __future__ import annotations

import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self, max_events: int, window_seconds: float) -> None:
        self.max_events = max_events
        self.window = window_seconds
        self.enabled = max_events > 0
        self._events: dict[int, deque[float]] = defaultdict(deque)

    def is_allowed(self, user_id: int) -> bool:
        """Record an event and return whether the user is under the limit."""
        if not self.enabled:
            return True
        now = time.monotonic()
        events = self._events.get(user_id)
        if events is not None:
            while events and now - events[0] > self.window:
                events.popleft()
            if not events:
                self._events.pop(user_id, None)
                events = None
        if events is None:
            if len(self._events) >= 10_000:
                stale = [
                    uid for uid, dq in self._events.items() if not dq or now - dq[-1] > self.window
                ]
                for uid in stale:
                    self._events.pop(uid, None)
            events = self._events[user_id]
        if len(events) >= self.max_events:
            return False
        events.append(now)
        return True

    def retry_after(self, user_id: int) -> int:
        if not self.enabled:
            return 0
        events = self._events.get(user_id)
        if not events:
            return 0
        wait = self.window - (time.monotonic() - events[0])
        return max(0, int(wait) + 1)
