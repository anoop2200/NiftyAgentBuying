"""Strategy = Signal + Filters + Contract rule + Exit plan (7.1, D20). Versioned by content hash (P7)."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import time
from typing import Callable, Protocol

import numpy as np


@dataclass(frozen=True)
class ContractRule:
    strike_grid: int = 100
    itm_depths: tuple[int, ...] = (1, 2)      # 0 = ATM allowed


@dataclass(frozen=True)
class ExitPlan:
    """Levels are premium distances from entry (stops are defined on the premium, 7.3)."""
    stop_distance: float | None = None        # fixed premium stop distance
    stop_atr_mult: float | None = None        # alternative: ATR-based stop (software)
    target_distance: float | None = None
    trail_jump: float | None = None           # fixed-step trailing (broker-managed trailingJump)
    trail_atr_mult: float | None = None       # software trailing
    trail_min_step: float = 1.0               # min improvement before touching the broker-side stop
    bar_close_exit: bool = False              # strategy emits exits (trend flip, opposite signal)
    time_stop: time | None = None             # may only be stricter than platform window


@dataclass(frozen=True)
class Filters:
    start: time | None = None
    end: time | None = None
    min_regime_confidence: float = 0.0
    allowed_regimes: tuple[str, ...] = ()     # empty = any
    cost_gate_min_ratio: float = 0.0          # expected move / round-trip cost


@dataclass(frozen=True)
class StrategySpec:
    name: str
    signal_id: str                            # registered signal block
    params: dict = field(default_factory=dict)
    kind: str = "premium"                     # premium | underlying
    timeframe: int = 3
    series: str = "trade"                     # trade | mid
    filters: Filters = Filters()
    contract: ContractRule = ContractRule()
    exit: ExitPlan = ExitPlan()
    hypothesis: str = ""

    def version(self) -> str:
        body = json.dumps(asdict(self), sort_keys=True, default=str)
        return hashlib.sha256(body.encode()).hexdigest()[:12]


@dataclass
class Signal:
    side: str                                 # CE | PE
    bar_index: int
    signal_id: str                            # unique per strategy/bar
    sub_type: str = ""
    confidence: float = 1.0
    rationale: str = ""
    stop: float | None = None                 # premium LEVEL from the chart (e.g. Pine SL); overrides exit.stop_distance
    target: float | None = None               # premium LEVEL; overrides exit.target_distance when stop is set


def spec_to_dict(s: StrategySpec) -> dict:
    """JSON-safe form; `spec_from_dict(spec_to_dict(s)).version() == s.version()` (candidates survive restarts)."""
    return json.loads(json.dumps(asdict(s), default=str))


def spec_from_dict(d: dict) -> StrategySpec:
    def t(x):
        return time.fromisoformat(x) if x else None
    f, e, c = d.get("filters", {}), d.get("exit", {}), d.get("contract", {})
    return StrategySpec(
        name=d["name"], signal_id=d["signal_id"], params=dict(d.get("params", {})), kind=d.get("kind", "premium"),
        timeframe=d.get("timeframe", 3), series=d.get("series", "trade"),
        filters=Filters(start=t(f.get("start")), end=t(f.get("end")), min_regime_confidence=f.get("min_regime_confidence", 0.0),
                        allowed_regimes=tuple(f.get("allowed_regimes", ())), cost_gate_min_ratio=f.get("cost_gate_min_ratio", 0.0)),
        contract=ContractRule(c.get("strike_grid", 100), tuple(c.get("itm_depths", (1, 2)))),
        exit=ExitPlan(stop_distance=e.get("stop_distance"), stop_atr_mult=e.get("stop_atr_mult"),
                      target_distance=e.get("target_distance"), trail_jump=e.get("trail_jump"),
                      trail_atr_mult=e.get("trail_atr_mult"), trail_min_step=e.get("trail_min_step", 1.0),
                      bar_close_exit=bool(e.get("bar_close_exit", False)), time_stop=t(e.get("time_stop"))),
        hypothesis=d.get("hypothesis", ""))


class SignalBlock(Protocol):
    """Evaluated at bar close only (no repaint). One instance per candidate contract."""
    min_bars: int
    def on_bar(self, o: float, h: float, l: float, c: float, v: float, session: str, ts) -> Signal | None: ...
    def exit_signal(self) -> bool: ...


SIGNAL_REGISTRY: dict[str, Callable[..., SignalBlock]] = {}


def register(name: str):
    def deco(cls):
        SIGNAL_REGISTRY[name] = cls
        return cls
    return deco
