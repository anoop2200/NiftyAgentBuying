"""Promotion gate, probation and demotion (10.2, 10.4, D40-D41, P5).

Promotion ALWAYS needs the owner (approve() requires actor == 'owner'). Demotion/pausing are automatic.
Fast elimination of clear losers, slow promotion of winners.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from ..core.audit import AuditLog
from ..risk.sizing import capital_adequacy
from .evaluation import TradeRec, evaluate
from .trials import TrialLedger

MIN_TRADES, MIN_DAYS = 100, 28
PROBATION_TRADES = 30
PROBATION_BUDGET_MULT = 1.5


@dataclass
class Gate:
    checks: dict[str, tuple[bool, str]] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(ok for ok, _ in self.checks.values())

    def failures(self) -> list[str]:
        return [f"{k}: {m}" for k, (ok, m) in self.checks.items() if not ok]


def promotion_gate(trades: list[TradeRec], days: int, trials: TrialLedger, adequacy: dict | None = None,
                   min_pf: float = 1.2, max_dd_r: float = 8.0) -> tuple[Gate, dict]:
    rep = evaluate(trades, trials.adjusted_pct_lo())
    o, g = rep["overall"], Gate()
    g.checks["duration"] = (days >= MIN_DAYS, f"{days}d (need {MIN_DAYS})")
    g.checks["trades"] = (o["n"] >= MIN_TRADES, f"{o['n']} (need {MIN_TRADES})")
    g.checks["expectancy_ci"] = (o["ci_lo"] > 0, f"E={o['expectancy_r']:.3f}R, adj CI lo={o['ci_lo']:.3f}")
    g.checks["profit_factor"] = (o["profit_factor"] >= min_pf, f"PF={o['profit_factor']:.2f}")
    avg_risk = np.mean([t.planned_risk for t in trades]) if trades else 0
    dd_r = o["max_dd"] / avg_risk if avg_risk else float("inf")
    g.checks["drawdown"] = (dd_r <= max_dd_r, f"maxDD={dd_r:.1f}R")
    g.checks["outliers"] = ("ex_top2" in rep and rep["ex_top2"]["net"] > 0, "positive without top-2 trades")
    regimes_ok = [k for k, s in rep.get("by_regime", {}).items() if s["n"] >= 15 and s["expectancy_r"] > 0]
    g.checks["multi_regime"] = (len(regimes_ok) >= 2, f"positive in {len(regimes_ok)} regimes")
    g.checks["cost_stress"] = (rep.get("stress", {}).get("expectancy_r", -1) > 0, "positive at +50% costs")
    if adequacy is not None:
        g.checks["capital_adequacy"] = (adequacy["adequate"], adequacy["message"])
    return g, rep


def is_clear_loser(trades: list[TradeRec], trials: TrialLedger, min_n: int = 30) -> bool:
    """Fast elimination: enough trades and the CI's upper bound is already below zero."""
    if len(trades) < min_n:
        return False
    return evaluate(trades, trials.adjusted_pct_lo())["overall"]["ci_hi"] < 0


class _Persist(dict):
    """dict that persists the whole registry whenever it is mutated."""

    def __init__(self, owner):
        super().__init__()
        self._owner = owner

    def __setitem__(self, k, v):
        super().__setitem__(k, v)
        self._owner._persist()

    def pop(self, *a):
        r = super().pop(*a)
        self._owner._persist()
        return r

    def __delitem__(self, k):
        super().__delitem__(k)
        self._owner._persist()


class Registry:
    """Strategy modes: PAPER (always on) with LIVE layered on top: PROBATION then FULL (3.3)."""

    def __init__(self, audit: AuditLog, trials: TrialLedger, store=None):
        self.audit, self.trials, self.store = audit, trials, store
        # version -> PAPER | PROPOSED | PROBATION | FULL | PAUSED | ELIMINATED. Persisted on EVERY change when a store is
        # given: a promotion or demotion must survive a restart, and the Lab worker (another process) reads it.
        self.mode: dict[str, str] = _Persist(self)
        self.forced_paper: set[str] = set()
        self.probation: dict[str, dict] = _Persist(self)
        if store is not None:
            m, p, f = store.load_registry()
            dict.update(self.mode, m); dict.update(self.probation, p); self.forced_paper |= f

    def _persist(self) -> None:
        if self.store is not None:
            self.store.save_registry(dict(self.mode), dict(self.probation), self.forced_paper)

    def reload(self) -> None:
        """Pick up changes made by another process (e.g. the Lab worker proposed or eliminated a candidate)."""
        if self.store is not None:
            m, p, f = self.store.load_registry()
            dict.clear(self.mode); dict.update(self.mode, m)
            dict.clear(self.probation); dict.update(self.probation, p)
            self.forced_paper = set(f)

    def eliminate(self, version: str, why: str) -> bool:
        """Automatic fast elimination of a clear loser (safety direction: needs no owner). Owner may revive manually."""
        if self.mode.get(version) != "PAPER":        # live strategies are demoted by their own path, never eliminated here
            return False
        self.mode[version] = "ELIMINATED"
        self.trials.set_status(version, "ELIMINATED")
        self.audit.append("lab.eliminated", "lab", {"v": version, "why": why})
        return True

    def add(self, version: str) -> None:
        if version not in self.mode:
            self.mode[version] = "PAPER"

    def propose(self, version: str, gate: Gate) -> bool:
        if version in self.forced_paper or not gate.passed or self.mode.get(version) != "PAPER":
            return False
        self.mode[version] = "PROPOSED"
        self.audit.append("lab.promotion_proposed", "lab", {"v": version, "checks": {k: v[1] for k, v in gate.checks.items()}})
        return True

    def approve(self, version: str, actor: str) -> bool:
        if actor != "owner" or self.mode.get(version) != "PROPOSED":
            self.audit.append("lab.approve_denied", actor, {"v": version})
            return False
        self.mode[version] = "PROBATION"
        self.probation[version] = {"trades": 0, "pnl": 0.0}
        self.audit.append("lab.promoted_probation", actor, {"v": version})
        return True

    def reject(self, version: str, actor: str) -> None:
        if self.mode.get(version) == "PROPOSED":
            self.mode[version] = "PAPER"
            self.audit.append("lab.promotion_rejected", actor, {"v": version})

    def on_live_trade(self, version: str, net: float, per_trade_ceiling: float, rolling: list[float]) -> str | None:
        """Automatic demotion on loss-budget breach or negative rolling expectancy; graduate after 30 clean trades."""
        p = self.probation.setdefault(version, {"trades": 0, "pnl": 0.0})
        p["trades"] += 1; p["pnl"] += net
        self._persist()                      # in-place edits of the inner dict are not caught by _Persist
        mode = self.mode.get(version)
        if mode == "PROBATION" and p["pnl"] <= -PROBATION_BUDGET_MULT * per_trade_ceiling:
            return self._demote(version, "PROBATION_LOSS_BUDGET")
        if len(rolling) >= 20 and np.mean(rolling[-20:]) < 0 and mode in ("PROBATION", "FULL"):
            return self._demote(version, "NEGATIVE_ROLLING_EXPECTANCY")
        if mode == "PROBATION" and p["trades"] >= PROBATION_TRADES:
            self.mode[version] = "FULL"
            self.audit.append("lab.full_status", "lab", {"v": version, "pnl": p["pnl"]})
            return "FULL"
        return None

    def _demote(self, version: str, why: str) -> str:
        self.mode[version] = "PAPER"
        self.probation.pop(version, None)
        self.audit.append("lab.demoted", "lab", {"v": version, "why": why})
        return "DEMOTED:" + why

    def owner_override(self, version: str, action: str) -> None:
        """Owner can force paper, pause, demote or promote; every override is logged."""
        if action == "force_paper":
            self.forced_paper.add(version); self.mode[version] = "PAPER"
        elif action == "pause":
            self.mode[version] = "PAUSED"
        elif action == "demote":
            self._demote(version, "OWNER")
        self.audit.append("lab.owner_override", "owner", {"v": version, "action": action})

    def live_versions(self) -> list[str]:
        return [v for v, m in self.mode.items() if m in ("PROBATION", "FULL")]
