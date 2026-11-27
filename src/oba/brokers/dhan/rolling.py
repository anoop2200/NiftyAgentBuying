"""Dhan rolling EXPIRED-options history (V3, O11). Shape and limits VERIFIED against the live API on 2026-11-24:

- POST /charts/rollingoption, one request returns ONE side: {"data": {"ce": {...}, "pe": null}} (or pe filled, ce null).
  Arrays: timestamp (epoch), open, high, low, close, volume, oi, iv (percent), spot, strike (the ABSOLUTE strike of the
  contract that sat at the requested relative offset at that minute). 385 bars per day (09:15-15:39: post-close bars).
- fromDate AND toDate are INCLUSIVE; a span of more than 2 calendar days fails with DH-905 (the documented 30 days is not
  honoured). So requests are 1-2 day chunks. Weekend/holiday days return no bars (no error).
- Offsets ATM-n .. ATM+10 work; ATM+11 returns empty. expiryFlag WEEK/MONTH and expiryCode 1/2 all work.
- expiryCode 1 on an expiry day is the contract expiring that day (iv 0 at the close); the next day it is the next weekly.
- Weekly Nifty expiry is TUESDAY; when Tuesday is a holiday it moves to the previous trading day (seen: 19 Oct 2026).

Fixed-strike series are rebuilt by re-indexing on the reported strike (`backtest.sources.rebuild_fixed_strikes`); gaps stay gaps.
"""
from __future__ import annotations

from datetime import date, timedelta

from .client import DhanClient, DhanError

MAX_SPAN_DAYS = 2                     # observed limit: from..to inclusive, at most 2 calendar days


def approx_weekly_expiry(day: date, holidays=frozenset()) -> date:
    """Weekly expiry for `day`: the nearest Tuesday on/after it, moved BACK to the previous trading day when that Tuesday
    is a holiday (holidays = weekdays Dhan returned no index bars for). Thursday before the Sep-2025 move (assumed 2025-09-02)."""
    wd = 1 if day >= date(2025, 9, 2) else 3
    e = day + timedelta(days=(wd - day.weekday()) % 7)
    while e in holidays or e.weekday() >= 5:
        e -= timedelta(days=1)
    return e if e >= day else day + timedelta(days=(wd - day.weekday()) % 7 + 7)


def strike_label(offset: int) -> str:
    return "ATM" if offset == 0 else f"ATM{offset:+d}"


def parse_rolling(resp) -> dict[str, dict]:
    """-> {"CE": arrays} and/or {"PE": arrays} for whichever side carries data."""
    d = resp.get("data", resp) if isinstance(resp, dict) else {}
    out: dict[str, dict] = {}
    for key, right in (("ce", "CE"), ("pe", "PE")):
        a = d.get(key) if isinstance(d, dict) else None
        if isinstance(a, dict) and a.get("timestamp") and a.get("strike"):
            out[right] = a
    return out


def chunk_days(days: list[date]) -> list[tuple[date, date]]:
    """Group sorted trading days into requests of at most 2 calendar days (from, to inclusive)."""
    have, out, done = set(days), [], set()
    for d in sorted(days):
        if d in done:
            continue
        nxt = d + timedelta(days=1)
        if nxt in have:
            out.append((d, nxt)); done |= {d, nxt}
        else:
            out.append((d, d)); done.add(d)
    return out


def fetch_rolling(client: DhanClient, days: list[date], offsets: range, expiry_flag: str = "WEEK", expiry_code: int = 1,
                  underlying_id: int = 13) -> tuple[list[dict], list[str]]:
    """Returns (series, problems). One call per (chunk, offset, CALL|PUT). Nothing is invented when a call fails."""
    series: list[dict] = []
    problems: list[str] = []
    for a, b in chunk_days(days):
        for off in offsets:
            for typ in ("CALL", "PUT"):
                try:
                    r = client.rolling_option(underlying_id, strike_label(off), typ, a.isoformat(), b.isoformat(),
                                              expiry_flag=expiry_flag, expiry_code=expiry_code)
                except DhanError as e:
                    problems.append(f"{strike_label(off)} {typ} {a}..{b}: HTTP {e.status} {e.body.get('errorCode') if isinstance(e.body, dict) else ''}")
                    continue
                want = "CE" if typ == "CALL" else "PE"
                got = parse_rolling(r).get(want)
                if got is None:
                    problems.append(f"{strike_label(off)} {typ} {a}..{b}: no bars returned")
                else:
                    series.append({**got, "right": want, "offset": off})
    return series, problems
