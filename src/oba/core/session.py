"""Trading window / forced-exit schedule (9.5, D34). Platform window always wins; strategies may only be stricter."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time


def t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


@dataclass(frozen=True)
class Window:
    entry_start: time = time(9, 30)
    entry_end: time = time(15, 0)
    forced_exit_start: time = time(15, 10)
    escalate_market_by: time = time(15, 13)
    flat_by: time = time(15, 15)

    def entries_allowed(self, now: time) -> bool:
        return self.entry_start <= now < self.entry_end

    def phase(self, now: time) -> str:
        if now < self.entry_start:
            return "PRE_ENTRY"
        if now < self.entry_end:
            return "ENTRY"
        if now < self.forced_exit_start:
            return "MANAGE"
        if now < self.escalate_market_by:
            return "FORCED_EXIT"
        if now < self.flat_by:
            return "ESCALATE"
        return "FLAT_DEADLINE"

    def intersect(self, strat_start: time | None, strat_end: time | None) -> "Window":
        """Strategies may be stricter, never wider."""
        s = max(self.entry_start, strat_start) if strat_start else self.entry_start
        e = min(self.entry_end, strat_end) if strat_end else self.entry_end
        return Window(s, e, self.forced_exit_start, self.escalate_market_by, self.flat_by)

    @classmethod
    def from_settings(cls, svc) -> "Window":
        return cls(t(svc.get("window.entry_start")), t(svc.get("window.entry_end")),
                   t(svc.get("window.forced_exit_start")), t(svc.get("window.escalate_market_by")),
                   t(svc.get("window.flat_by")))
