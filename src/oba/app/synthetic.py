"""Synthetic session generator for self-test/demo only. NOT market data and not used for any evaluation."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np

from ..data.schema import Tick


def synthetic_day(day: date, expiry: date, seed: int = 5, trend: float = 0.9, minutes: int = 330,
                  strikes=(24400, 24500, 24600, 24700)) -> list[Tick]:
    """Nifty spot random walk with drift + CE/PE option premiums via a crude delta model. 1 tick / 10 s per instrument."""
    rng = np.random.default_rng(seed)
    t0 = datetime(day.year, day.month, day.day, 9, 15)
    spot = 24_540.0
    out: list[Tick] = []
    vols = {}
    for i in range(minutes * 6):
        ts = t0 + timedelta(seconds=10 * i)
        spot += trend * 0.17 + rng.normal(0, 1.2) + 3.0 * np.cos(i / 25.0)   # oscillation so EMAs actually cross
        out.append(Tick("NIFTY", ts, ts, spot, spot - 0.05, spot + 0.05))
        for k in strikes:
            for side in ("CE", "PE"):
                intrinsic = max(spot - k, 0) if side == "CE" else max(k - spot, 0)
                delta = 0.5 + np.clip((spot - k) / 400, -0.45, 0.45) * (1 if side == "CE" else -1)
                prem = max(intrinsic + 55 * np.exp(-abs(spot - k) / 250) + rng.normal(0, 0.15), 1.0)
                inst = f"NIFTY-{expiry:%Y%m%d}-{k}-{side}"
                vols[inst] = vols.get(inst, 0) + int(rng.integers(5, 60))
                out.append(Tick(inst, ts, ts, round(prem, 2), round(prem - 0.4, 2), round(prem + 0.4, 2), 500, 500,
                                vols[inst], 100_000))
    return out


def synthetic_context(ts: datetime) -> dict:
    """Supplies VIX / chain / breadth so the regime has enough data quality in the demo."""
    return {"vix_hist": np.linspace(12.0, 13.0, 60), "chain": {"pcr_oi": 1.05, "pcr_vol": 1.0, "atm_iv": 0.14,
                                                               "straddle": 220.0},
            "breadth": {"adv": 30, "dec": 20}, "spread_hist": np.full(40, 0.5)}
