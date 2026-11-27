"""Causal normalization (6.8, P8). Every continuous feature keeps raw + normalized + rolling percentile + z-score
+ rate of change + acceleration + direction. Only past-and-present values are ever used."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class FeatureValue:
    id: str
    version: str
    tf: int
    raw: float
    pct: float          # rolling percentile 0..100 (nan if history short)
    z: float
    roc: float
    accel: float
    direction: int      # -1,0,+1
    quality: float      # 1 good .. 0 missing/low-quality (e.g. VIX proxy for IV)


def norm(history: np.ndarray, min_hist: int = 20, quality: float = 1.0, fid: str = "", ver: str = "1",
         tf: int = 3, window: int = 250) -> FeatureValue:
    """`history` is the causal series ending at the current value (current included)."""
    h = np.asarray(history, dtype=float)
    h = h[~np.isnan(h)][-window:]
    if len(h) == 0:
        return FeatureValue(fid, ver, tf, np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0.0)
    cur = h[-1]
    pct = z = np.nan
    if len(h) >= min_hist:
        pct = float((h <= cur).mean() * 100)
        sd = h.std()
        z = float((cur - h.mean()) / sd) if sd > 0 else 0.0
    roc = float(cur - h[-2]) if len(h) > 1 else np.nan
    accel = float(roc - (h[-2] - h[-3])) if len(h) > 2 else np.nan
    d = 0 if np.isnan(roc) or roc == 0 else (1 if roc > 0 else -1)
    q = quality if len(h) >= min_hist else min(quality, 0.3)
    return FeatureValue(fid, ver, tf, float(cur), pct, z, roc, accel, d, q)
