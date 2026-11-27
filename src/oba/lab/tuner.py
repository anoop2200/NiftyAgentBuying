"""Tuner (10.6, D43): never edits a live strategy in place; creates a NEW version within pre-declared bounds,
validated walk-forward. The new version re-enters paper and restarts its evidence clock."""
from __future__ import annotations

from dataclasses import replace

import numpy as np

from ..strategy.model import ExitPlan, StrategySpec
from .evaluation import TradeRec, evaluate
from .trials import TrialLedger


def walk_forward_splits(n: int, folds: int = 4, min_train: int = 40) -> list[tuple[range, range]]:
    """Expanding-window splits: train on earlier trades, test on the next block. Causal by construction."""
    if n < min_train + folds:
        return []
    step = (n - min_train) // folds
    return [(range(0, min_train + i * step), range(min_train + i * step, min_train + (i + 1) * step)) for i in range(folds)]


def wf_expectancy(trades: list[TradeRec], folds: int = 4) -> float | None:
    sp = walk_forward_splits(len(trades), folds)
    if not sp:
        return None
    oos = [trades[i] for _, te in sp for i in te]
    return float(np.mean([t.r for t in oos]))


def propose_version(spec: StrategySpec, changes: dict, bounds: dict[str, tuple[float, float]],
                    trials: TrialLedger, live_versions: set[str]) -> tuple[StrategySpec | None, str]:
    """changes: exit-plan fields, e.g. {'stop_distance': 14}. Bounds are pre-declared per field."""
    for k, v in changes.items():
        lo, hi = bounds.get(k, (None, None))
        if lo is None or not (lo <= v <= hi):
            return None, f"{k}={v} outside declared bounds"
    new = replace(spec, exit=replace(spec.exit, **changes), name=spec.name)
    if new.version() == spec.version():
        return None, "no change"
    if new.version() in live_versions:
        return None, "would alias a live version"          # a live version is never edited in place
    if not trials.register(new.version(), spec.name, "tuner", f"tuned from {spec.version()}: {changes}"):
        return None, "already tried"
    return new, ""
