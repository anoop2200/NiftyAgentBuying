"""Learned market regime (ML step 2a): a 3-state Gaussian HMM on 15-minute NIFTY spot bars.

Rule-based regimes (regime/engine.py) say what the market looks like by fixed thresholds. This model LEARNS the states
from the data and re-learns them every day, so "what is normal" moves with the market.

Point in time, no look-ahead:
  * walk-forward: the model used for day D is fitted only on sessions BEFORE D (expanding window, capped);
  * inside the day the state comes from FORWARD filtering (bars up to now), never from smoothing over the whole day.
States are named after every fit from their own means (fits can permute them):
  FAST-MOVE = highest realised vol; of the other two, QUIET-TREND = higher efficiency (|net move| / path), CHOP = the rest.
  (On NIFTY 2026 data the fast state is also the most directional: high vol here means impulse, not whipsaw.)
Pure numpy (no new dependency); a fit on ~2,000 bars takes milliseconds.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np

BAR_MIN = 15
NAMES = ("CHOP", "QUIET-TREND", "FAST-MOVE")
FEATURES = ("ret", "log_vol", "efficiency")


# ------------------------------------------------------------------------------------------- features
def bar_features(spot1: list) -> list[tuple[datetime, np.ndarray]]:
    """15-minute bars from one session's 1-minute spot candles -> [(bar_end, [ret, log_vol, efficiency])].
    Only complete bars (all their minutes present up to the bar end)."""
    if not spot1:
        return []
    d = spot1[0].start.date()
    t0 = datetime(d.year, d.month, d.day, 9, 15)
    groups: dict[int, list] = {}
    for b in spot1:
        k = int((b.start - t0).total_seconds() // 60) // BAR_MIN
        if k >= 0:
            groups.setdefault(k, []).append(b)
    out = []
    prev_c = None
    for k in sorted(groups):
        g = sorted(groups[k], key=lambda b: b.start)
        if len(g) < BAR_MIN * 0.8:
            prev_c = g[-1].c
            continue
        o = prev_c if prev_c else g[0].o
        closes = [o] + [b.c for b in g]
        r = np.diff(np.log(closes))
        path = float(np.abs(r).sum())
        rv = math.sqrt(float((r ** 2).sum())) or 1e-6
        out.append((t0 + timedelta(minutes=BAR_MIN * (k + 1)),
                    np.array([math.log(g[-1].c / o), math.log(rv), abs(float(r.sum())) / path if path else 0.0])))
        prev_c = g[-1].c
    return out


# ------------------------------------------------------------------------------------------- HMM
@dataclass
class GaussianHMM:
    k: int = 3
    pi: np.ndarray = field(default=None)
    A: np.ndarray = field(default=None)
    mu: np.ndarray = field(default=None)
    var: np.ndarray = field(default=None)
    scale_mu: np.ndarray = field(default=None)
    scale_sd: np.ndarray = field(default=None)
    names: list[str] = field(default_factory=list)
    loglik: float = float("nan")

    def _logb(self, X: np.ndarray) -> np.ndarray:            # (T, k) log emission densities (diagonal Gaussians)
        d = X[:, None, :] - self.mu[None, :, :]
        return -0.5 * (np.log(2 * np.pi * self.var)[None] + d ** 2 / self.var[None]).sum(-1)

    def _z(self, X):
        return (np.asarray(X, float) - self.scale_mu) / self.scale_sd

    def fit(self, seqs: list[np.ndarray], iters: int = 60, seed: int = 0, tol: float = 1e-4) -> "GaussianHMM":
        """seqs: one (T, 3) array per session (the HMM restarts each day: overnight is not a 15-minute step)."""
        allx = np.vstack(seqs)
        self.scale_mu, self.scale_sd = allx.mean(0), allx.std(0) + 1e-9
        Z = [self._z(s) for s in seqs]
        allz = np.vstack(Z)
        # deterministic init: split by volatility quantiles, then by efficiency
        q = np.argsort(allz[:, 1])
        parts = np.array_split(q, self.k)
        self.mu = np.array([allz[p].mean(0) for p in parts])
        self.var = np.array([allz[p].var(0) + 0.1 for p in parts])
        self.pi = np.full(self.k, 1 / self.k)
        self.A = np.full((self.k, self.k), 0.1 / (self.k - 1)) + np.eye(self.k) * (0.9 - 0.1 / (self.k - 1))
        prev = -np.inf
        for _ in range(iters):
            g_sum, xi_sum, pi_acc = np.zeros(self.k), np.zeros((self.k, self.k)), np.zeros(self.k)
            m_acc, v_acc, ll = np.zeros_like(self.mu), np.zeros_like(self.var), 0.0
            stats = []
            for z in Z:
                gamma, xi, l = self._e_step(z)
                ll += l
                stats.append((z, gamma))
                pi_acc += gamma[0]; g_sum += gamma.sum(0); xi_sum += xi
                m_acc += gamma.T @ z
            self.pi = pi_acc / pi_acc.sum()
            self.A = xi_sum / np.maximum(xi_sum.sum(1, keepdims=True), 1e-12)
            self.mu = m_acc / np.maximum(g_sum[:, None], 1e-12)
            for z, gamma in stats:
                v_acc += (gamma[:, :, None] * (z[:, None, :] - self.mu[None]) ** 2).sum(0)
            self.var = v_acc / np.maximum(g_sum[:, None], 1e-12) + 1e-3
            if ll - prev < tol * abs(ll):
                break
            prev = ll
        self.loglik = float(ll)
        self._name()
        return self

    def _e_step(self, z):
        T = len(z)
        lb = self._logb(z)
        cmax = lb.max(1)
        B = np.exp(lb - cmax[:, None])
        a = np.zeros((T, self.k)); c = np.zeros(T)
        a[0] = self.pi * B[0]; c[0] = a[0].sum(); a[0] /= c[0]
        for t in range(1, T):
            a[t] = (a[t - 1] @ self.A) * B[t]; c[t] = a[t].sum(); a[t] /= c[t]
        b = np.ones((T, self.k))
        for t in range(T - 2, -1, -1):
            b[t] = (self.A @ (B[t + 1] * b[t + 1])) / c[t + 1]
        gamma = a * b
        gamma /= gamma.sum(1, keepdims=True)
        xi = np.zeros((self.k, self.k))
        for t in range(T - 1):
            m = a[t][:, None] * self.A * (B[t + 1] * b[t + 1])[None] / c[t + 1]
            xi += m
        return gamma, xi, float(np.log(c).sum() + cmax.sum())

    def _name(self):
        raw = self.mu * self.scale_sd + self.scale_mu                 # back to feature units
        vol, eff = raw[:, 1], raw[:, 2]
        hv = int(np.argmax(vol))
        rest = [i for i in range(self.k) if i != hv]
        tr = max(rest, key=lambda i: eff[i])
        self.names = ["" for _ in range(self.k)]
        self.names[hv], self.names[tr] = "FAST-MOVE", "QUIET-TREND"
        for i in rest:
            if i != tr:
                self.names[i] = "CHOP"

    def filter(self, X: np.ndarray) -> np.ndarray:
        """Forward (causal) state probabilities for one session: row t uses bars 0..t only."""
        z = self._z(X)
        lb = self._logb(z)
        out = np.zeros((len(z), self.k))
        a = self.pi.copy()
        for t in range(len(z)):
            p = (a if t == 0 else a @ self.A) * np.exp(lb[t] - lb[t].max())
            a = p / p.sum()
            out[t] = a
        return out

    def to_dict(self) -> dict:
        return {"k": self.k, "pi": self.pi.tolist(), "A": self.A.tolist(), "mu": self.mu.tolist(), "var": self.var.tolist(),
                "scale_mu": self.scale_mu.tolist(), "scale_sd": self.scale_sd.tolist(), "names": self.names,
                "loglik": self.loglik, "features": list(FEATURES), "bar_min": BAR_MIN,
                "means_raw": {n: (np.array(m) * self.scale_sd + self.scale_mu).round(5).tolist() for n, m in zip(self.names, self.mu)}}

    @classmethod
    def from_dict(cls, d: dict) -> "GaussianHMM":
        m = cls(d["k"])
        for f in ("pi", "A", "mu", "var", "scale_mu", "scale_sd"):
            setattr(m, f, np.array(d[f]))
        m.names, m.loglik = list(d["names"]), d.get("loglik", float("nan"))
        return m


# ------------------------------------------------------------------------------------------- walk-forward
def walk_forward(source, min_train: int = 15, max_train: int = 60, days: list[date] | None = None) -> tuple[list[dict], GaussianHMM | None]:
    """Per 15-minute bar of every session with >= min_train earlier sessions: the causal regime from a model fitted on
    earlier sessions only. Returns (rows, model fitted on ALL sessions for tomorrow / live use)."""
    sess: list[tuple[date, list]] = []
    gaps: dict[date, float | None] = {}
    prev_close = None
    for d in source.days():
        sb = source.spot_bars(d)
        f = bar_features(sb)
        if sb:
            gaps[d] = round(sb[0].o / prev_close - 1, 5) if prev_close else None      # known at the open
            prev_close = sb[-1].c
        if len(f) >= 4:
            sess.append((d, f))
    rows, model = [], None
    for i, (d, f) in enumerate(sess):
        if i < min_train or (days and d not in days):
            continue
        train = [np.array([x for _, x in s]) for _, s in sess[max(0, i - max_train):i]]
        m = GaussianHMM().fit(train)
        P = m.filter(np.array([x for _, x in f]))
        for (ts, x), p in zip(f, P):
            j = int(np.argmax(p))
            rows.append({"date": d.isoformat(), "bar_end": ts, "state": m.names[j], "conf": round(float(p[j]), 3), "gap": gaps.get(d),
                         **{f"p_{n}": round(float(p[m.names.index(n)]), 3) for n in NAMES},
                         "ret": round(float(x[0]), 5), "log_vol": round(float(x[1]), 3), "efficiency": round(float(x[2]), 3)})
    if len(sess) >= min_train:
        model = GaussianHMM().fit([np.array([x for _, x in s]) for _, s in sess[-max_train:]])
    return rows, model


def state_at(regime_rows: list[dict], ts: datetime) -> dict | None:
    """Latest regime row of the same session whose bar ended at or before ts (point in time)."""
    best = None
    for r in regime_rows:
        if r["bar_end"].date() == ts.date() and r["bar_end"] <= ts and (best is None or r["bar_end"] > best["bar_end"]):
            best = r
    return best
