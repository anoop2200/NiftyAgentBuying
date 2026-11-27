"""Shadow methods B and C (6.5, D15): clustering and transition detection. NEVER feed live decisions until proven stable.
Pure numpy (no sklearn dependency yet)."""
from __future__ import annotations

import numpy as np


def cusum_change_score(x: np.ndarray, k: float = 0.5, window: int = 60) -> float:
    """Two-sided standardized CUSUM on the trailing window; large value = likely change point (TRN09)."""
    x = np.asarray(x, dtype=float)
    x = x[~np.isnan(x)][-window:]
    if len(x) < 15:
        return 0.0
    base, sd = x[: len(x) // 2], x.std() or 1.0
    mu = base.mean()
    z = (x[len(x) // 2:] - mu) / sd
    pos = neg = hi = 0.0
    for v in z:
        pos = max(0.0, pos + v - k)
        neg = max(0.0, neg - v - k)
        hi = max(hi, pos, neg)
    return float(hi)


def transition_label(trend_hist: list[float], vol_hist: list[float]) -> str | None:
    """Coarse transition states from recent dimension strengths (strengthening/weakening/expansion)."""
    if len(trend_hist) < 5 or len(vol_hist) < 5:
        return None
    dt, dv = trend_hist[-1] - trend_hist[-5], vol_hist[-1] - vol_hist[-5]
    if dv > 15:
        return "VOL_EXPANSION"
    if dv < -15:
        return "VOL_CONTRACTION"
    if dt > 12:
        return "TREND_STRENGTHENING"
    if dt < -12:
        return "TREND_WEAKENING"
    return None


class ShadowKMeans:
    """Tiny k-means with fixed seed. Cluster IDs carry no meaning until profiled (6.5); `distance()` feeds the
    unknown-regime check (far from any cluster)."""

    def __init__(self, k: int = 5, seed: int = 7, iters: int = 50):
        self.k, self.seed, self.iters, self.c = k, seed, iters, None

    def fit(self, X: np.ndarray) -> "ShadowKMeans":
        X = np.asarray(X, float)
        rng = np.random.default_rng(self.seed)
        c = [X[rng.integers(len(X))]]          # farthest-point init: deterministic, avoids merged clusters
        while len(c) < self.k:
            d = np.min([((X - p) ** 2).sum(1) for p in c], axis=0)
            c.append(X[int(np.argmax(d))])
        c = np.array(c)
        for _ in range(self.iters):
            lab = np.argmin(((X[:, None] - c[None]) ** 2).sum(-1), axis=1)
            nc = np.array([X[lab == j].mean(0) if (lab == j).any() else c[j] for j in range(self.k)])
            if np.allclose(nc, c):
                break
            c = nc
        self.c = c
        return self

    def predict(self, x: np.ndarray) -> tuple[int, float]:
        d = np.sqrt(((self.c - np.asarray(x, float)) ** 2).sum(-1))
        j = int(np.argmin(d))
        return j, float(d[j])
