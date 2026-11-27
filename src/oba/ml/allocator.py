"""Strategy allocator by regime (ML step 4): how much of its normal risk each strategy deserves in the current regime.

Why not a bandit: a bandit explores because it only sees outcomes of the arms it pulls. Here every signal, taken or
not, gets a labelled outcome (step 1), so we have full information and nothing to explore. The allocator is the
Bayesian estimate a Thompson sampler would draw from, used directly (deterministic, reproducible).

Model, per (strategy version, learned regime):
  * mean R per signal with a normal posterior, shrunk toward the strategy's own all-regime mean, which is itself
    shrunk toward 0 (pseudo-counts K_STRAT and K_REGIME): small cells say little until they have data;
  * P(edge > 0) = Phi(posterior mean / posterior sd);
  * weight = min(1, 2 * P): a coin-flip edge keeps full size, a likely-negative edge is cut, and weights below
    W_SKIP become 0 (skip). Bounded influence: never above 1, so it can only down-size or skip (guardrail).
Updates are cheap: the nightly job refits on every labelled signal so far (it learns after every closed session).
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np

K_STRAT, K_REGIME, W_SKIP = 30.0, 20.0, 0.25


def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


@dataclass
class RegimeAllocator:
    sigma: float = 1.5                                   # pooled sd of R per signal
    strat: dict = field(default_factory=dict)            # version -> {"mean", "n"}
    cells: dict = field(default_factory=dict)            # "version|state" -> {"mean","sd","p_pos","weight","n","raw"}
    names: dict = field(default_factory=dict)

    @classmethod
    def fit(cls, rows: list[dict]) -> "RegimeAllocator":
        rs = [r for r in rows if r.get("r_net") is not None]
        a = cls()
        if not rs:
            return a
        a.sigma = float(np.std([r["r_net"] for r in rs])) or 1.0
        byv, byc = defaultdict(list), defaultdict(list)
        for r in rs:
            byv[r["version"]].append(r["r_net"])
            byc[(r["version"], r.get("hmm_state"))].append(r["r_net"])
            a.names[r["version"]] = r.get("strategy", r["version"])
        for v, x in byv.items():                         # strategy level: shrink toward 0
            a.strat[v] = {"mean": float(np.sum(x)) / (K_STRAT + len(x)), "n": len(x), "raw": float(np.mean(x))}
        for (v, s), x in byc.items():
            if s is None:
                continue
            a.cells[f"{v}|{s}"] = a._cell(v, x)
        return a

    def _cell(self, v: str, x: list[float]) -> dict:
        m0 = self.strat.get(v, {}).get("mean", 0.0)
        n = len(x)
        mean = (K_REGIME * m0 + float(np.sum(x))) / (K_REGIME + n)
        sd = self.sigma / math.sqrt(K_REGIME + n)
        p = _phi(mean / sd)
        return {"mean": round(mean, 4), "sd": round(sd, 4), "p_pos": round(p, 3), "weight": self._w(p), "n": n,
                "raw": round(float(np.mean(x)), 3) if n else None}

    @staticmethod
    def _w(p: float) -> float:
        w = min(1.0, 2.0 * p)
        return 0.0 if w < W_SKIP else round(w, 3)

    def weight(self, version: str, state: str | None) -> tuple[float, float, str]:
        """(weight 0..1, P(edge > 0), basis). Unknown regime or a new strategy fall back to the strategy level / full."""
        c = self.cells.get(f"{version}|{state}") if state else None
        if c is not None:
            return c["weight"], c["p_pos"], "regime"
        s = self.strat.get(version)
        if s is None:
            return 1.0, 0.5, "no history"
        sd = self.sigma / math.sqrt(K_STRAT + s["n"])
        p = _phi(s["mean"] / sd)
        return self._w(p), round(p, 3), "strategy"

    def table(self) -> list[dict]:
        out = []
        for key, c in sorted(self.cells.items()):
            v, s = key.split("|", 1)
            out.append({"version": v, "strategy": self.names.get(v, v), "regime": s, **c})
        return out

    def to_dict(self) -> dict:
        return {"sigma": self.sigma, "strat": self.strat, "cells": self.cells, "names": self.names,
                "k_strat": K_STRAT, "k_regime": K_REGIME, "w_skip": W_SKIP}

    @classmethod
    def from_dict(cls, d: dict) -> "RegimeAllocator":
        return cls(d["sigma"], d["strat"], d["cells"], d.get("names", {}))


# ------------------------------------------------------------------------------------------- walk-forward
def walk_forward(rows: list[dict], min_train: int = 20, block: int = 5, embargo: int = 1) -> list[dict]:
    rows = [r for r in rows if r.get("r_net") is not None]
    days = sorted({r["date"] for r in rows})
    out = []
    for s in range(min_train + embargo, len(days), block):
        test, train = set(days[s:s + block]), set(days[:s - embargo])
        a = RegimeAllocator.fit([r for r in rows if r["date"] in train and r.get("eligible")])
        for r in rows:
            if r["date"] in test:
                w, p, basis = a.weight(r["version"], r.get("hmm_state"))
                out.append({**r, "w": w, "p_pos": p, "basis": basis, "block": days[s]})
    return out


def _max_dd(xs: list[float]) -> float:
    eq = np.cumsum(xs) if xs else np.zeros(1)
    return round(float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq])) - np.concatenate([[0.0], eq]))), 2)


def evaluate(oos: list[dict], n_boot: int = 2000, seed: int = 0) -> dict:
    el = sorted([r for r in oos if r.get("eligible")], key=lambda r: r["signal_ts"])
    if len(el) < 50:
        return {"ok": False, "note": f"only {len(el)} out-of-sample eligible signals"}
    base = [r["r_net"] for r in el]
    alloc = [r["w"] * r["r_net"] for r in el]
    risk = sum(r["w"] for r in el)
    res = {"ok": True, "signals": len(el), "sessions": len({r["date"] for r in el}),
           "from": el[0]["date"], "to": el[-1]["date"],
           "base_total_r": round(sum(base), 1), "base_avg_r": round(float(np.mean(base)), 3), "base_max_dd_r": _max_dd(base),
           "alloc_total_r": round(sum(alloc), 1), "alloc_r_per_risk": round(sum(alloc) / risk, 3) if risk else None,
           "alloc_max_dd_r": _max_dd(alloc), "risk_used": round(risk / len(el), 3),
           "skipped": sum(1 for r in el if r["w"] == 0)}
    by_day = defaultdict(list)                       # resample whole TEST BLOCKS: every day in a block was scored by the
    for r in el:                                     # same fitted model, so days inside a block are not independent
        by_day[r.get("block", r["date"])].append(r)
    ds = list(by_day)
    rng = np.random.default_rng(seed)
    g = []
    for _ in range(n_boot):
        pick = [x for i in rng.choice(len(ds), len(ds)) for x in by_day[ds[i]]]
        rk = sum(x["w"] for x in pick)
        if rk:
            g.append(sum(x["w"] * x["r_net"] for x in pick) / rk - float(np.mean([x["r_net"] for x in pick])))
    lo, hi = np.quantile(g, [0.05, 0.95]) if g else (np.nan, np.nan)
    res["gain_per_risk_r"] = round(res["alloc_r_per_risk"] - res["base_avg_r"], 3) if risk else None
    res["gain_ci90"] = [round(float(lo), 3), round(float(hi), 3)]
    from .meta import P_USEFUL, placebo_p
    res["placebo_p"] = placebo_p(el, lambda x: x["w"])
    res["verdict"] = ("USEFUL" if res["placebo_p"] < P_USEFUL and res["alloc_max_dd_r"] <= res["base_max_dd_r"] else
                      "PROMISING" if (res["gain_per_risk_r"] or 0) > 0 and res["placebo_p"] < 0.2 else "NO EDGE")
    res["verdict_rule"] = ("USEFUL = the same sizes handed out at random within each test block do as well under 2.5% of the time"
                           " (placebo p < 0.025) and drawdown is not higher; PROMISING = positive gain, placebo p < 0.2")
    return res
