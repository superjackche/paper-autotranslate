"""Shared FIFO admission for all documents; failures are returned, never replayed."""
from collections import Counter, deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import threading
import time


class AdmissionGate:
    def __init__(self, maximum, minimum, qps, backoff, recovery):
        if not 1 <= minimum <= maximum or qps <= 0 or backoff < 0 or recovery < 1:
            raise ValueError("Invalid API admission budget")
        self.maximum, self.minimum, self.limit = maximum, minimum, maximum
        self.interval, self.backoff, self.recovery = 1 / qps, backoff, recovery
        self.condition = threading.Condition()
        self.waiters = deque()
        self.active = self.peak = self.successes = self.failures = 0
        self.next_start = self.blocked_until = 0
        self.admitted = self.completed = 0
        self.wait_seconds = self.upstream_seconds = 0
        self.statuses = Counter()

    def enter(self):
        started = time.monotonic()
        ticket = object()
        with self.condition:
            self.waiters.append(ticket)
            while True:
                now = time.monotonic()
                delay = max(self.next_start, self.blocked_until) - now
                if self.waiters[0] is ticket and self.active < self.limit and delay <= 0:
                    self.waiters.popleft()
                    self.active += 1
                    self.peak = max(self.peak, self.active)
                    self.admitted += 1
                    self.next_start = now + self.interval
                    elapsed = now - started
                    self.wait_seconds += elapsed
                    self.condition.notify_all()
                    return elapsed
                self.condition.wait(timeout=delay if delay > 0 else None)

    def leave(self, status, retry_after, elapsed):
        with self.condition:
            self.active -= 1
            self.completed += 1
            self.upstream_seconds += elapsed
            if status is None:
                self.condition.notify_all()
                return
            self.statuses[str(status)] += 1
            now = time.monotonic()
            if status in (429, 500, 502, 503, 504):
                self.successes = 0
                self.failures += 1
                delay = self.backoff
                if retry_after:
                    try:
                        delay = max(delay, float(retry_after))
                    except ValueError:
                        try:
                            delay = max(delay, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
                        except (ValueError, TypeError):
                            pass  # An invalid upstream header cannot override our configured delay.
                self.blocked_until = max(self.blocked_until, now + delay)
                if status == 429 or self.failures >= 2:
                    self.limit = max(self.minimum, self.limit // 2)
                    self.failures = 0
            elif status == 200:
                self.failures = 0
                self.successes += 1
                if self.successes >= self.recovery and now >= self.blocked_until:
                    self.limit = min(self.maximum, self.limit + 1)
                    self.successes = 0
            self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return {"active": self.active, "waiting": len(self.waiters), "limit": self.limit,
                    "maximum": self.maximum, "qps": 1 / self.interval, "peak": self.peak,
                    "cooldown_seconds": max(0, self.blocked_until - time.monotonic()),
                    "admitted": self.admitted, "completed": self.completed,
                    "statuses": dict(self.statuses), "wait_seconds": self.wait_seconds,
                    "upstream_seconds": self.upstream_seconds}
