"""TEST FIXTURES ONLY. Synthetic 1-minute bars so the backtester can be unit-tested offline. These are not market data and the
product code deliberately has no generator like this (backtests use Dhan data only); caches written here are tagged
'test-fixture' and rejected by the production reader."""
from datetime import date, datetime, timedelta

import numpy as np

from oba.backtest.sources import ParquetSource, write_day
from oba.data.schema import Candle

SPOT = "NIFTY"


def fixture_bars(day: date, expiry: date, seed: int = 1, drift: float = 0.0, strikes=range(24800, 25300, 100),
                 minutes: int = 375, amp: float = 0.6) -> list[Candle]:
    rng = np.random.default_rng(seed)
    t0 = datetime(day.year, day.month, day.day, 9, 15)
    spot, bars = 25_000.0 + float(rng.normal(0, 30)), []
    for m in range(minutes):
        ts = t0 + timedelta(minutes=m)
        path = [spot + float(rng.normal(0, 1.5)) + amp * float(np.sin((m + k) / 14.0)) * 6 + drift * 0.02 for k in range(4)]
        bars.append(Candle(SPOT, 1, ts, path[0], max(path), min(path), path[-1], int(rng.integers(900_000, 1_500_000)), 0, "trade", False, True))
        spot = path[-1]
        for k in strikes:
            for r in ("CE", "PE"):
                sign = 1 if r == "CE" else -1
                prem = lambda px: max(sign * (px - k), 0.0) + 60.0 * float(np.exp(-abs(px - k) / 260.0)) + 1.0
                ps = [prem(p) + float(rng.normal(0, 0.12)) for p in path]
                bars.append(Candle(f"NIFTY-{expiry:%Y%m%d}-{k}-{r}", 1, ts, ps[0], max(ps), min(ps), ps[-1],
                                   int(rng.integers(20, 400)), 100_000 + m, "trade", False, True))
    return bars


def write_fixture_days(cache_dir, days: list[date], expiry: date, **kw) -> ParquetSource:
    for i, d in enumerate(days):
        write_day(cache_dir, d, fixture_bars(d, expiry, seed=i + 1, **kw), "test-fixture")
    return ParquetSource(cache_dir, allow_fixture=True)
