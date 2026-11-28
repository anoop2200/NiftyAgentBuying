"""Indicator library of the NIFTY Options Strategy Book spec (section 3), ported from its pandas reference code to numpy.

Every function reproduces the pandas semantics of the reference, including warm-up behaviour:
  * rolling(n) windows are NaN until n values exist (min_periods = n), a NaN inside a window makes the result NaN;
  * Wilder smoothing = ewm(alpha=1/n, adjust=False), seeded with the first value;
  * comparisons with NaN are False; the documented fill values are kept (W%R -50, RSI 50, StochRSI 50, CCI/CMO 0).
Inputs are float arrays of one chart (1, 3 or 5 minute candles), oldest first.
"""
from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

NAN = np.nan


def ewm(x, alpha: float) -> np.ndarray:
    x = np.asarray(x, float)
    out = np.empty_like(x)
    if not len(x):
        return out
    a, b = alpha, 1.0 - alpha
    xs = x.tolist()                                  # plain recursion (inputs never contain NaN); lists are ~5x faster
    acc = xs[0]
    res = [acc]
    for v in xs[1:]:
        acc = b * acc + a * v
        res.append(acc)
    return np.array(res)


def wilder(x, n: int) -> np.ndarray:
    return ewm(x, 1.0 / n)


def ema(x, span: int) -> np.ndarray:
    return ewm(x, 2.0 / (span + 1))


def _roll(x, n: int, fn, min_periods: int | None = None) -> np.ndarray:
    """pandas rolling(n, min_periods).fn(); NaN anywhere in a full window -> NaN (fn is nan-propagating)."""
    x = np.asarray(x, float)
    out = np.full(len(x), NAN)
    if len(x) >= n:
        out[n - 1:] = fn(sliding_window_view(x, n), axis=1)
    if min_periods is not None and min_periods < n:
        for i in range(min(n - 1, len(x))):
            if i + 1 >= min_periods:
                out[i] = fn(x[:i + 1])
    return out


def rmean(x, n, min_periods=None):
    return _roll(x, n, np.mean, min_periods)


def rstd0(x, n):
    return _roll(x, n, np.std)                     # population SD (ddof 0)


def rmax(x, n, min_periods=None):
    return _roll(x, n, np.max, min_periods)


def rmin(x, n, min_periods=None):
    return _roll(x, n, np.min, min_periods)


def rsum(x, n):
    return _roll(x, n, np.sum)


def shift(x, k: int = 1) -> np.ndarray:
    x = np.asarray(x, float)
    out = np.full(len(x), NAN)
    if k < len(x):
        out[k:] = x[:len(x) - k]
    return out


def diff(x) -> np.ndarray:
    x = np.asarray(x, float)
    return x - shift(x, 1)


def _div(a, b):
    with np.errstate(all="ignore"):
        b = np.where(b == 0, NAN, b)
        return a / b


# ------------------------------------------------------------------------------------------------ section 3.2
def true_range(h, l, c) -> np.ndarray:
    pc = np.r_[c[:1], c[:-1]]
    return np.maximum.reduce([h - l, np.abs(h - pc), np.abs(l - pc)])


def supertrend(h, l, c, p: int = 10, m: float = 3.0) -> np.ndarray:
    """+1 up (green), -1 down (red)."""
    atr = wilder(true_range(h, l, c), p)
    hl2 = (h + l) / 2
    up, dn = (hl2 - m * atr).tolist(), (hl2 + m * atr).tolist()
    c = np.asarray(c, float).tolist()
    n = len(c)
    d = [1] * n
    if not n:
        return np.array(d, int)
    pfu, pfd = up[0], dn[0]
    for i in range(1, n):
        fu = max(up[i], pfu) if c[i - 1] > pfu else up[i]
        fd = min(dn[i], pfd) if c[i - 1] < pfd else dn[i]
        if d[i - 1] == -1 and c[i] > pfd:
            d[i] = 1
        elif d[i - 1] == 1 and c[i] < pfu:
            d[i] = -1
        else:
            d[i] = d[i - 1]
        pfu, pfd = fu, fd
    return np.array(d, int)


def halftrend(h, l, c, amp: int = 2) -> np.ndarray:
    """TradingView HalfTrend (everget) direction: +1 up, -1 down."""
    n = len(c)
    out = np.ones(n, int)
    if not n:
        return out
    hp, lp = rmax(h, amp, 1), rmin(l, amp, 1)
    hma, lma = rmean(h, amp, 1), rmean(l, amp, 1)
    trend, nxt, maxlow, minhigh = 0, 0, l[0], h[0]
    for i in range(1, n):
        if nxt == 1:
            maxlow = max(lp[i], maxlow)
            if hma[i] < maxlow and c[i] < l[i - 1]:
                trend, nxt, minhigh = 1, 0, hp[i]
        else:
            minhigh = min(hp[i], minhigh)
            if lma[i] > minhigh and c[i] > h[i - 1]:
                trend, nxt, maxlow = 0, 1, lp[i]
        out[i] = 1 if trend == 0 else -1
    return out


def volstop(h, l, c, n: int = 20, mult: float = 2.0) -> np.ndarray:
    """TradingView Volatility Stop, source close: +1 uptrend, -1 downtrend."""
    out = np.ones(len(c), int)
    if not len(c):
        return out
    atr = wilder(true_range(h, l, c), n) * mult
    up, mx, mn, stop = True, c[0], c[0], c[0] - atr[0]
    for i in range(len(c)):
        mx, mn = max(mx, c[i]), min(mn, c[i])
        stop = max(stop, mx - atr[i]) if up else min(stop, mn + atr[i])
        new_up = c[i] - stop >= 0
        if new_up != up:
            up, mx, mn = new_up, c[i], c[i]
            stop = mx - atr[i] if up else mn + atr[i]
        out[i] = 1 if up else -1
    return out


def rsi(c, n: int = 14) -> np.ndarray:
    d = np.nan_to_num(diff(c), nan=0.0)
    g, l_ = wilder(np.clip(d, 0, None), n), wilder(np.clip(-d, 0, None), n)
    with np.errstate(all="ignore"):
        return np.nan_to_num(100 - 100 / (1 + g / l_), nan=50.0)


def bollinger(c, n: int = 20, k: float = 2.0):
    mid, sd = rmean(c, n), rstd0(c, n)
    return mid + k * sd, mid, mid - k * sd


def williams_r(h, l, c, n: int = 14) -> np.ndarray:
    hh, ll = rmax(h, n), rmin(l, n)
    return np.nan_to_num(-100 * _div(hh - c, hh - ll), nan=-50.0)


def stoch_rsi_k(c, n: int = 14, smooth: int = 3) -> np.ndarray:
    r = rsi(c, n)
    lo, hi = rmin(r, n), rmax(r, n)
    return np.nan_to_num(rmean(100 * _div(r - lo, hi - lo), smooth), nan=50.0)


def cci(h, l, c, n: int = 20) -> np.ndarray:
    tp = (h + l + c) / 3
    sma = rmean(tp, n)
    md = np.full(len(tp), NAN)
    if len(tp) >= n:
        w = sliding_window_view(tp, n)
        md[n - 1:] = np.abs(w - w.mean(axis=1, keepdims=True)).mean(axis=1)
    return np.nan_to_num(_div(tp - sma, 0.015 * md), nan=0.0)


def cmo(c, n: int = 14) -> np.ndarray:
    d = diff(c)                                       # first value NaN, as pandas diff()
    with np.errstate(all="ignore"):
        su, sd = rsum(np.where(np.isnan(d), NAN, np.clip(d, 0, None)), n), rsum(np.where(np.isnan(d), NAN, np.clip(-d, 0, None)), n)
    return np.nan_to_num(100 * _div(su - sd, su + sd), nan=0.0)


def awesome(h, l) -> np.ndarray:
    hl2 = (h + l) / 2
    return rmean(hl2, 5) - rmean(hl2, 34)


def adx_di(h, l, c, n: int = 14):
    tr = true_range(h, l, c)
    up = np.nan_to_num(diff(h), nan=0.0)
    dn = -np.nan_to_num(diff(l), nan=0.0)
    atr = wilder(tr, n)
    with np.errstate(all="ignore"):
        pdi = 100 * wilder(np.where((up > dn) & (up > 0), up, 0.0), n) / atr
        ndi = 100 * wilder(np.where((dn > up) & (dn > 0), dn, 0.0), n) / atr
        adx = np.nan_to_num(wilder(np.nan_to_num(100 * np.abs(pdi - ndi) / (pdi + ndi)), n))
    return adx, pdi, ndi


# ------------------------------------------------------------------------------------------------ day-based
def day_groups(day_id: np.ndarray):
    """Start index of each day's run (rows are sorted by time)."""
    starts = np.flatnonzero(np.r_[True, day_id[1:] != day_id[:-1]])
    return starts, np.r_[starts[1:], len(day_id)]


def session_vwap_index(h, l, c, day_id) -> np.ndarray:
    tp = (h + l + c) / 3
    out = np.empty(len(tp))
    for s, e in zip(*day_groups(day_id)):
        out[s:e] = np.cumsum(tp[s:e]) / np.arange(1, e - s + 1)
    return out


def _per_day(day_id, values_by_day: dict, shift_days: int = 0) -> np.ndarray:
    days = sorted(values_by_day)
    out = np.full(len(day_id), NAN)
    for i, d in enumerate(days):
        src = i - shift_days
        if 0 <= src < len(days):
            out[day_id == d] = values_by_day[days[src]]
    return out


def prev_day_pivots(h, l, c, day_id):
    """Classic pivots of the previous day present in the data: R1 = 2P - L, S1 = 2P - H."""
    r1, s1 = {}, {}
    for s, e in zip(*day_groups(day_id)):
        hh, ll, cc = h[s:e].max(), l[s:e].min(), c[e - 1]
        p = (hh + ll + cc) / 3
        r1[day_id[s]], s1[day_id[s]] = 2 * p - ll, 2 * p - hh
    return _per_day(day_id, r1, 1), _per_day(day_id, s1, 1)


def opening_range(h, l, mins, day_id):
    """High/low of candles starting 09:15-09:44; usable from 09:45."""
    orh, orl = {}, {}
    w = (mins >= 555) & (mins < 585)
    for s, e in zip(*day_groups(day_id)):
        m = w[s:e]
        if m.any():
            orh[day_id[s]], orl[day_id[s]] = h[s:e][m].max(), l[s:e][m].min()
    return _per_day_missing(day_id, orh), _per_day_missing(day_id, orl), mins >= 585


def _per_day_missing(day_id, by_day: dict) -> np.ndarray:
    out = np.full(len(day_id), NAN)
    for d, v in by_day.items():
        out[day_id == d] = v
    return out


def opening_gap(o, c, day_id) -> np.ndarray:
    """(today's first open / previous day's last close - 1) x 100."""
    first_o, last_c = {}, {}
    for s, e in zip(*day_groups(day_id)):
        first_o[day_id[s]], last_c[day_id[s]] = o[s], c[e - 1]
    days = sorted(first_o)
    gap = {d: ((first_o[d] / last_c[days[i - 1]] - 1) * 100 if i else NAN) for i, d in enumerate(days)}
    return _per_day_missing(day_id, gap)
