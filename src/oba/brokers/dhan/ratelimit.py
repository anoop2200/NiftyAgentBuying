"""Central rate limiter (5.10, V1). Limits are per user, shared with the owner's other systems, so stay well inside."""
from __future__ import annotations

import time
from collections import deque


class Window:
    def __init__(self, n: int, per_s: float):
        self.n, self.per, self.q = n, per_s, deque()

    def wait_time(self, now: float) -> float:
        while self.q and now - self.q[0] >= self.per:
            self.q.popleft()
        return 0.0 if len(self.q) < self.n else self.per - (now - self.q[0])

    def hit(self, now: float) -> None:
        self.q.append(now)


# Verified limits (V1). Option chain: 1 request / 3 s.
LIMITS = {
    "data": [(5, 1.0), (100_000, 86_400.0)],
    "quote": [(1, 1.0)],
    "order": [(10, 1.0), (250, 60.0), (1000, 3600.0), (7000, 86_400.0)],
    "nontrading": [(20, 1.0)],
    "optionchain": [(1, 3.0)],
}


class RateLimiter:
    def __init__(self, clock=time.monotonic, sleep=time.sleep, safety: float = 0.8):
        self.clock, self.sleep = clock, sleep
        self.w = {k: [Window(max(1, int(n * safety)), p) for n, p in v] for k, v in LIMITS.items()}

    def acquire(self, category: str) -> float:
        """Blocks (via injected sleep) until allowed; returns total wait."""
        waited = 0.0
        while True:
            now = self.clock()
            need = max(w.wait_time(now) for w in self.w[category])
            if need <= 0:
                for w in self.w[category]:
                    w.hit(now)
                return waited
            self.sleep(need)
            waited += need
