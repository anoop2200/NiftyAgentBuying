"""Independent watchdog (8.7, D31): separate process, own broker connection, thin copy of the HARD limits.

It does not import the strategy/risk stack. It sees: heartbeat from the main app, broker positions for OUR tagged
contracts, and equity. It can only move toward safety (flatten / stop entries).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


@dataclass
class ThinLimits:
    equity_start_of_day: float
    daily_loss_pct: float = 6.4
    heartbeat_timeout_s: float = 20.0
    max_position_loss_pct_of_equity: float = 4.8     # 1.5x per-trade ceiling: a stop that gapped far through


@dataclass
class Watchdog:
    limits: ThinLimits
    flatten: Callable[[str], None]                   # (reason) -> cancel + exit via its OWN broker connection
    stop_entries: Callable[[str], None]
    last_beat: float | None = None
    fired: list[str] = field(default_factory=list)

    def heartbeat(self, now: float) -> None:
        self.last_beat = now

    def check(self, now: float, open_positions: int, day_pnl: float, worst_position_loss: float = 0.0) -> list[str]:
        acts = []
        L = self.limits
        if open_positions > 0 and (self.last_beat is None or now - self.last_beat > L.heartbeat_timeout_s):
            acts.append("HEARTBEAT_LOST_FLATTEN")                     # missing heartbeat with a position open -> flatten
        if -day_pnl >= L.equity_start_of_day * L.daily_loss_pct / 100:
            acts.append("DAILY_LOSS_BACKSTOP_FLATTEN")
        if worst_position_loss >= L.equity_start_of_day * L.max_position_loss_pct_of_equity / 100:
            acts.append("POSITION_LOSS_BACKSTOP_FLATTEN")
        for a in acts:
            if a not in self.fired:
                self.fired.append(a)
                self.stop_entries(a)
                self.flatten(a)
        return acts
