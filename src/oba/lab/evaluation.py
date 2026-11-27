"""Evaluation report (10.3). Every number is a deterministic computation (P13); no LLM produces figures."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass
class TradeRec:
    net: float
    gross: float
    costs: float
    r: float                     # net / planned risk
    regime: str = "UNKNOWN"
    hour: int = 10
    expiry_day: bool = False
    mae: float = 0.0
    mfe: float = 0.0
    hold_min: float = 0.0
    entry_slip: float = 0.0
    exit_slip: float = 0.0
    planned_risk: float = 0.0
    day: str = ""


def bootstrap_ci(x: np.ndarray, pct_lo: float = 2.5, n: int = 4000, seed: int = 11) -> tuple[float, float, float]:
    """Mean with bootstrap CI. Returns (mean, lo, hi); `pct_lo` is the lower percentile (trial-adjusted: smaller = stricter)."""
    x = np.asarray(x, float)
    if len(x) == 0:
        return 0.0, 0.0, 0.0
    rng = np.random.default_rng(seed)
    means = x[rng.integers(0, len(x), (n, len(x)))].mean(1)
    return float(x.mean()), float(np.percentile(means, pct_lo)), float(np.percentile(means, 100 - pct_lo))


def profit_factor(net: np.ndarray) -> float:
    w, l = net[net > 0].sum(), -net[net < 0].sum()
    return float("inf") if l == 0 and w > 0 else (0.0 if l == 0 else float(w / l))


def max_drawdown(net: np.ndarray) -> float:
    eq = np.cumsum(net)
    return float((np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:] - eq).max()) if len(net) else 0.0


def _stats(ts: list[TradeRec], pct_lo: float = 2.5) -> dict:
    net = np.array([t.net for t in ts]); r = np.array([t.r for t in ts])
    m, lo, hi = bootstrap_ci(r, pct_lo)
    wins, losses = net[net > 0], net[net < 0]
    return {"n": len(ts), "net": float(net.sum()), "win_rate": float((net > 0).mean()) if len(net) else 0.0,
            "expectancy_r": m, "ci_lo": lo, "ci_hi": hi, "profit_factor": profit_factor(net),
            "max_dd": max_drawdown(net), "avg_win": float(wins.mean()) if len(wins) else 0.0,
            "avg_loss": float(losses.mean()) if len(losses) else 0.0,
            "payoff": float(wins.mean() / -losses.mean()) if len(wins) and len(losses) else 0.0,
            "avg_hold_min": float(np.mean([t.hold_min for t in ts])) if ts else 0.0,
            "costs": float(sum(t.costs for t in ts))}


def evaluate(trades: list[TradeRec], pct_lo: float = 2.5, cost_stress: float = 1.5) -> dict:
    rep = {"overall": _stats(trades, pct_lo)}
    if not trades:
        return rep
    # slippage/cost stress: costs 50% worse than assumed (10.2)
    stressed = [TradeRec(t.net - (cost_stress - 1) * t.costs, t.gross, t.costs * cost_stress,
                         (t.net - (cost_stress - 1) * t.costs) / t.planned_risk if t.planned_risk else t.r)
                for t in trades]
    rep["stress"] = _stats(stressed, pct_lo)
    # dependence on outliers: drop the 2 best trades
    order = sorted(trades, key=lambda t: -t.net)
    rep["ex_top2"] = _stats(order[2:], pct_lo) if len(order) > 4 else rep["overall"]
    by = lambda key: {k: _stats([t for t in trades if key(t) == k], pct_lo) for k in sorted({key(t) for t in trades}, key=str)}
    rep["by_regime"], rep["by_hour"] = by(lambda t: t.regime), by(lambda t: t.hour)
    rep["by_expiry_day"] = by(lambda t: t.expiry_day)
    mae, mfe = np.array([t.mae for t in trades]), np.array([t.mfe for t in trades])
    rep["mae_mfe"] = {"mae_mean": float(mae.mean()), "mfe_mean": float(mfe.mean()),
                      "mfe_capture": float(np.mean([t.net / (t.mfe * 1.0) if t.mfe > 0 else 0 for t in trades]))}
    rep["execution"] = {"entry_slip": float(np.mean([t.entry_slip for t in trades])),
                        "exit_slip": float(np.mean([t.exit_slip for t in trades]))}
    return rep


def from_roundtrips(rts, regime_of=lambda rt: "UNKNOWN") -> list[TradeRec]:
    return [TradeRec(rt.net, rt.gross, rt.costs, rt.r, regime_of(rt), 10, False, rt.mae, rt.mfe,
                     planned_risk=rt.planned_risk) for rt in rts]
