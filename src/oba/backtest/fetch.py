"""Fill the backtest cache from DHAN ONLY (owner rule). Read-only data calls; resumable (existing days are skipped);
failures are recorded and left as gaps, never filled with invented data.

  index 1-min bars          : /charts/intraday       (verified)  -> source tag "dhan-intraday"
  expired options (rolling) : /charts/rollingoption  (verified)  -> source tag "dhan-rolling"
Holidays are the weekdays Dhan returns no index bars for; they move the weekly expiry back (Tuesday holiday -> Monday).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

from ..brokers.dhan.client import DhanClient, DhanError
from ..brokers.dhan.history import candles_from_intraday
from ..brokers.dhan.rolling import approx_weekly_expiry, fetch_rolling
from ..data.schema import Candle
from .sources import ParquetSource, merge_day, rebuild_fixed_strikes


def trading_days(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def fetch_index(client: DhanClient, days: list[date], out_dir, log=print) -> tuple[list[date], list[date], list[str]]:
    """Index 1-minute bars per day (date-only range keeps the 09:15 bar). Returns (days_with_bars, holidays, problems)."""
    done, holidays, problems = [], [], []
    for d in days:
        try:
            r = client.intraday("13", "IDX_I", "INDEX", 1, d.isoformat(), (d + timedelta(days=1)).isoformat(), False)
        except DhanError as e:
            problems.append(f"index {d}: HTTP {e.status}")
            continue
        # The range is inclusive at BOTH ends, so a request for a holiday returns the NEXT day's bars: keep only bars of `d`,
        # or the holiday is miscounted as a trading day (it broke expiry labels until a real fetch exposed it).
        bars = [b for b in candles_from_intraday("NIFTY", r) if b.start.date() == d]
        if bars:
            merge_day(out_dir, d, bars, "dhan-intraday")
            done.append(d)
        else:
            holidays.append(d)
            log(f"  {d}: no index bars (holiday, or the API excludes the current day)")
    return done, holidays, problems


def fetch_options_rolling(client: DhanClient, days: list[date], out_dir, holidays=frozenset(), window: int = 5,
                          expiry_code: int = 1, log=print) -> tuple[list[date], list[str]]:
    """Expired weekly options, fixed strikes rebuilt from relative-strike data (O11). window=5 covers ITM2 on the 100 grid."""
    if not days:
        return [], []
    series, problems = fetch_rolling(client, days, range(-window, window + 1), "WEEK", expiry_code)
    if not series:
        return [], problems + ["no option series could be read"]
    contracts = rebuild_fixed_strikes(series, lambda d: approx_weekly_expiry(d, holidays))
    by_day: dict[date, list[Candle]] = defaultdict(list)
    for bars in contracts.values():
        for b in bars:
            by_day[b.start.date()].append(b)
    done = []
    for d in days:
        if by_day.get(d):
            merge_day(out_dir, d, by_day[d], "dhan-rolling")
            done.append(d)
    return done, problems


def fetch_range(client: DhanClient, start: date, end: date, out_dir, *, options: bool = True, window: int = 5,
                refresh: bool = False, log=print) -> dict:
    have = set(ParquetSource(out_dir).days())          # listing only; reading data would enforce the Dhan-only rule
    days = [d for d in trading_days(start, end) if refresh or d not in have]
    if refresh:                                        # replace, never merge into stale files (they may carry wrong labels)
        for d in days:
            (Path(out_dir) / f"{d.isoformat()}.parquet").unlink(missing_ok=True)
    log(f"fetching {len(days)} day(s) from Dhan ({len(trading_days(start, end)) - len(days)} already cached)")
    idx_done, holidays, problems = fetch_index(client, days, out_dir, log)
    opt_done: list[date] = []
    if options and idx_done:
        opt_done, p2 = fetch_options_rolling(client, idx_done, out_dir, frozenset(holidays), window, log=log)
        problems += p2
    return {"requested": len(days), "index_days": [d.isoformat() for d in idx_done],
            "holidays": [d.isoformat() for d in holidays], "option_days": [d.isoformat() for d in opt_done],
            "problems": problems[:30], "n_problems": len(problems)}


def update_cache(client: DhanClient, out_dir, today: date, max_back: int = 10, log=print) -> dict:
    """After the close: fetch every session missing since the last cached one, up to today, so the history (and the ML
    dataset built from it) grows by itself. A day that got index bars but no option bars is removed again so the next
    close-out retries it; the cache never keeps a half day (the dataset would label nothing for it, silently)."""
    have = ParquetSource(out_dir).days()
    start = max((have[-1] + timedelta(days=1)) if have else today, today - timedelta(days=max_back))
    if start > today:
        return {"requested": 0, "index_days": [], "option_days": [], "holidays": [], "retry_later": [], "problems": []}
    res = fetch_range(client, start, today, out_dir, log=log)
    half = sorted(set(res["index_days"]) - set(res["option_days"]))
    for d in half:
        (Path(out_dir) / f"{d}.parquet").unlink(missing_ok=True)
    return {**res, "retry_later": half}
