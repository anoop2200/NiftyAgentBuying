"""Position manager (7.3, 9.3, D58): enforces levels on ticks, trailing, bar-close and time exits.

Backed conceptually by a broker-side stop leg; here we compute the exit decision and the broker-side stop
modifications, honoring the 25-modification cap (with a reserve held back for the exit) and a minimum step.
Platform window always wins over strategy time rules.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time

from ..core.session import Window
from ..strategy.model import ExitPlan


@dataclass
class Managed:
    entry: float
    stop: float
    target: float | None
    plan: ExitPlan
    high_water: float
    mods_used: int = 0
    broker_stop: float = 0.0


MOD_CAP = 25
MOD_RESERVE = 5


def open_managed(entry: float, plan: ExitPlan, atr: float | None = None) -> Managed:
    if plan.stop_distance is not None:
        stop = entry - plan.stop_distance
    elif plan.stop_atr_mult is not None and atr:
        stop = entry - plan.stop_atr_mult * atr
    else:
        raise ValueError("exit plan must declare a premium stop (risk engine needs it)")
    tgt = entry + plan.target_distance if plan.target_distance else None
    return Managed(entry, stop, tgt, plan, entry, 0, stop)


def on_tick(m: Managed, px: float, now: time, window: Window, atr: float | None = None,
            bar_exit_flag: bool = False) -> tuple[str | None, float | None]:
    """Returns (exit_reason | None, new_broker_stop | None)."""
    # platform window wins
    if now >= window.flat_by:
        return "FORCED_EXIT", None
    if now >= window.forced_exit_start:
        return "FORCED_EXIT", None
    if m.plan.time_stop and now >= min(m.plan.time_stop, window.forced_exit_start):
        return "TIME_STOP", None
    if px <= m.stop:
        return "STOP", None
    if m.target is not None and px >= m.target:
        return "TARGET", None
    if bar_exit_flag:
        return "SIGNAL_FLIP", None
    new_broker = None
    if px > m.high_water:
        m.high_water = px
        cand = None
        if m.plan.trail_jump:
            cand = m.high_water - m.plan.trail_jump
        elif m.plan.trail_atr_mult and atr:
            cand = m.high_water - m.plan.trail_atr_mult * atr
        if cand is not None and cand > m.stop:
            m.stop = cand  # internal stop ratchets on every tick (enforced locally)
            if cand - m.broker_stop >= m.plan.trail_min_step and m.mods_used < MOD_CAP - MOD_RESERVE:
                m.broker_stop, m.mods_used, new_broker = cand, m.mods_used + 1, cand
    return None, new_broker
