"""Pine-exact indicators (7.7, D25). Pine semantics, not pandas defaults:

- ta.ema: alpha=2/(n+1), seeded with SMA of first n values (NaN before that).
- ta.rma (used by rsi/atr/dmi): alpha=1/n, seeded with SMA.
- ta.stdev: population (biased) std dev.
- ta.vwap: resets each session; hlc3 source.
- NaN propagates until a series is warm.
All functions are causal and operate on numpy float arrays.
"""
from __future__ import annotations

import numpy as np

nan = np.nan


def _a(x) -> np.ndarray:
    return np.asarray(x, dtype=float)


def sma(x, n: int) -> np.ndarray:
    x = _a(x); out = np.full_like(x, nan)
    if len(x) < n:
        return out
    c = np.cumsum(np.insert(x, 0, 0.0))
    out[n - 1:] = (c[n:] - c[:-n]) / n
    # NaN in window -> NaN (Pine)
    bad = np.isnan(x).astype(float)
    cb = np.cumsum(np.insert(bad, 0, 0.0))
    out[n - 1:][(cb[n:] - cb[:-n]) > 0] = nan
    return out


def ema(x, n: int) -> np.ndarray:
    x = _a(x); out = np.full_like(x, nan)
    a = 2.0 / (n + 1)
    first = next((i for i in range(len(x) - n + 1) if not np.isnan(x[i:i + n]).any()), None)
    if first is None:
        return out
    i0 = first + n - 1
    out[i0] = x[first:first + n].mean()
    for i in range(i0 + 1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1] if not np.isnan(x[i]) else out[i - 1]
    return out


def rma(x, n: int) -> np.ndarray:
    x = _a(x); out = np.full_like(x, nan)
    first = next((i for i in range(len(x) - n + 1) if not np.isnan(x[i:i + n]).any()), None)
    if first is None:
        return out
    i0 = first + n - 1
    out[i0] = x[first:first + n].mean()
    for i in range(i0 + 1, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def tr(h, l, c) -> np.ndarray:
    h, l, c = _a(h), _a(l), _a(c)
    prev = np.concatenate(([nan], c[:-1]))
    out = np.maximum.reduce([h - l, np.abs(h - prev), np.abs(l - prev)])
    out[0] = h[0] - l[0]  # Pine: first bar tr = high-low
    return out


def atr(h, l, c, n: int = 14) -> np.ndarray:
    return rma(tr(h, l, c), n)


def rsi(x, n: int = 14) -> np.ndarray:
    x = _a(x)
    d = np.diff(x, prepend=nan)
    up, dn = np.where(d > 0, d, 0.0), np.where(d < 0, -d, 0.0)
    up[0] = dn[0] = nan
    ru, rd = rma(up[1:], n), rma(dn[1:], n)
    ru, rd = np.concatenate(([nan], ru)), np.concatenate(([nan], rd))
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(rd == 0, 100.0, np.where(ru == 0, 0.0, 100 - 100 / (1 + ru / rd)))
    out[np.isnan(ru) | np.isnan(rd)] = nan
    return out


def stdev(x, n: int) -> np.ndarray:
    x = _a(x); out = np.full_like(x, nan)
    for i in range(n - 1, len(x)):
        w = x[i - n + 1:i + 1]
        if not np.isnan(w).any():
            out[i] = w.std()  # ddof=0
    return out


def highest(x, n: int) -> np.ndarray:
    x = _a(x); out = np.full_like(x, nan)
    for i in range(n - 1, len(x)):
        out[i] = np.nanmax(x[i - n + 1:i + 1])
    return out


def lowest(x, n: int) -> np.ndarray:
    x = _a(x); out = np.full_like(x, nan)
    for i in range(n - 1, len(x)):
        out[i] = np.nanmin(x[i - n + 1:i + 1])
    return out


def crossover(a, b) -> np.ndarray:
    a, b = _a(a), _a(b)
    pa, pb = np.concatenate(([nan], a[:-1])), np.concatenate(([nan], b[:-1]))
    return (a > b) & (pa <= pb)


def crossunder(a, b) -> np.ndarray:
    return crossover(b, a)


def vwap(h, l, c, v, session_ids) -> np.ndarray:
    """hlc3-weighted VWAP resetting whenever session id changes."""
    src = (_a(h) + _a(l) + _a(c)) / 3.0
    v = _a(v); out = np.full_like(src, nan)
    pv = vol = 0.0
    prev = None
    for i, s in enumerate(session_ids):
        if s != prev:
            pv = vol = 0.0
            prev = s
        pv += src[i] * v[i]; vol += v[i]
        out[i] = pv / vol if vol > 0 else nan
    return out


def macd(x, fast=12, slow=26, sig=9):
    m = ema(x, fast) - ema(x, slow)
    s = ema(np.where(np.isnan(m), nan, m), sig)
    return m, s, m - s


def dmi(h, l, c, n: int = 14, smooth: int = 14):
    """Pine ta.dmi: RMA-smoothed DM / TR; returns (+DI, -DI, ADX)."""
    h, l = _a(h), _a(l)
    up = np.diff(h, prepend=nan); dn = -np.diff(l, prepend=nan)
    plus = np.where((up > dn) & (up > 0), up, 0.0); minus = np.where((dn > up) & (dn > 0), dn, 0.0)
    plus[0] = minus[0] = nan
    t = rma(tr(h, l, c), n)
    p = 100 * np.concatenate(([nan], rma(plus[1:], n))) / t
    m = 100 * np.concatenate(([nan], rma(minus[1:], n))) / t
    with np.errstate(divide="ignore", invalid="ignore"):
        dx = 100 * np.abs(p - m) / (p + m)
    adx = np.concatenate(([nan], rma(dx[1:], smooth)))
    return p, m, adx
