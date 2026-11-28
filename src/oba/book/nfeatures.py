"""Indicators and conditions of the parallel strategies N1-N8 (spec "NIFTY Parallel Strategies", section 3), ported
from the pandas reference to numpy with the same warm-up and NaN semantics (rolling windows NaN until full, NaN
comparisons False, EMAs adjust=False, Wilder = alpha 1/n, everything on continuous history)."""
from __future__ import annotations

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from . import indicators as I

NAN = np.nan


def _gt(a, b):
    with np.errstate(invalid="ignore"):
        return np.nan_to_num(np.asarray(a, float) > np.asarray(b, float)).astype(bool)


def _lt(a, b):
    with np.errstate(invalid="ignore"):
        return np.nan_to_num(np.asarray(a, float) < np.asarray(b, float)).astype(bool)


def linreg_end(y, n: int):
    """TradingView linreg(y, n, 0) and slope (spec reference, including its NaN handling)."""
    y = np.asarray(y, float)
    x = np.arange(n, dtype=float)
    xm, sxx = x.mean(), ((x - x.mean()) ** 2).sum()
    ym = I.rmean(y, n)
    sxy = np.full(len(y), NAN)
    if len(y) >= n:
        sxy[n - 1:] = np.convolve(np.nan_to_num(y), x[::-1], mode="valid")
    with np.errstate(invalid="ignore"):
        slope = (sxy - n * xm * ym) / sxx
        return ym + slope * (n - 1 - xm), slope


def wma(x, n: int) -> np.ndarray:
    x = np.asarray(x, float)
    out = np.full(len(x), NAN)
    if len(x) >= n:
        w = np.arange(1, n + 1, dtype=float)
        out[n - 1:] = sliding_window_view(x, n) @ w / w.sum()        # NaN in a window -> NaN, as rolling().apply
    return out


def hma(c, n: int = 21) -> np.ndarray:
    return wma(2 * wma(c, n // 2) - wma(c, n), int(np.sqrt(n)))


def psar(h, l, step: float = 0.02, mx: float = 0.2) -> np.ndarray:
    h, l = np.asarray(h, float).tolist(), np.asarray(l, float).tolist()
    n = len(h)
    out = [1] * n
    if not n:
        return np.array(out, int)
    bull, af, ep, sar = True, step, h[0], l[0]
    for i in range(1, n):
        sar = sar + af * (ep - sar)
        if bull:
            sar = min(sar, l[i - 1], l[i - 2] if i > 1 else l[i - 1])
            if l[i] < sar:
                bull, sar, ep, af = False, ep, l[i], step
            elif h[i] > ep:
                ep, af = h[i], min(af + step, mx)
        else:
            sar = max(sar, h[i - 1], h[i - 2] if i > 1 else h[i - 1])
            if h[i] > sar:
                bull, sar, ep, af = True, ep, h[i], step
            elif l[i] < ep:
                ep, af = l[i], min(af + step, mx)
        out[i] = 1 if bull else -1
    return np.array(out, int)


def heikin(o, h, l, c, need: int = 2) -> np.ndarray:
    """+1 = last `need` Heikin-Ashi candles green, -1 red, 0 mixed."""
    o, h, l, c = (np.asarray(v, float) for v in (o, h, l, c))
    n = len(c)
    if not n:
        return np.zeros(0, int)
    hc = (o + h + l + c) / 4
    hcl = hc.tolist()
    ho = [(o[0] + c[0]) / 2]
    for i in range(1, n):
        ho.append((ho[-1] + hcl[i - 1]) / 2)
    ho = np.array(ho)
    up = I.rsum((hc > ho).astype(float), need) == need
    dn = I.rsum((hc < ho).astype(float), need) == need
    return np.where(up, 1, np.where(dn, -1, 0))


def kama(c, n: int = 10, fast: int = 2, slow: int = 30) -> np.ndarray:
    v = np.asarray(c, float)
    ch = np.abs(v - np.r_[np.full(n, NAN), v[:-n]])[:len(v)]
    vol = I.rsum(np.abs(np.diff(v, prepend=v[0])), n)
    with np.errstate(all="ignore"):
        er = np.nan_to_num(ch / vol)
    sc = ((er * (2 / (fast + 1) - 2 / (slow + 1)) + 2 / (slow + 1)) ** 2).tolist()
    vl = v.tolist()
    k = [vl[0]] if vl else []
    for i in range(1, len(vl)):
        k.append(k[-1] + sc[i] * (vl[i] - k[-1]))
    return np.array(k)


def fisher(h, l, n: int = 9) -> np.ndarray:
    hl2 = ((np.asarray(h, float) + np.asarray(l, float)) / 2)
    hh, ll = I.rmax(hl2, n).tolist(), I.rmin(hl2, n).tolist()
    x = hl2.tolist()
    fv, prev, out = 0.0, 0.0, []
    for i in range(len(x)):
        den = hh[i] - ll[i]
        raw = 0.0 if not den > 0 else 0.66 * ((x[i] - ll[i]) / den - 0.5) + 0.67 * fv     # NaN den -> 0
        fv = min(max(raw, -0.999), 0.999)
        prev = 0.5 * np.log((1 + fv) / (1 - fv)) + 0.5 * prev
        out.append(prev)
    return np.array(out)


def ichimoku(h, l):
    ten = (I.rmax(h, 9) + I.rmin(l, 9)) / 2
    kij = (I.rmax(h, 26) + I.rmin(l, 26)) / 2
    sa = I.shift((ten + kij) / 2, 26)
    sb = I.shift((I.rmax(h, 52) + I.rmin(l, 52)) / 2, 26)
    return ten, kij, np.maximum(sa, sb), np.minimum(sa, sb)                # NaN propagates, as np.maximum on Series


def _div0(a, b):
    with np.errstate(all="ignore"):
        return np.asarray(a, float) / np.where(np.asarray(b, float) == 0, NAN, b)


def n_conditions(m1, tf: int, df) -> dict:
    """{name: (call_bool, put_bool)} on the tf chart (spec section 3 `features`)."""
    from .rules import resample, to_base
    if "FN" in df.cache:
        return df.cache["FN"]
    o, h, l, c = df.o, df.h, df.l, df.c
    mins, day = df.mins, df.day
    pc = I.shift(c, 1)
    F = {}
    # --- triggers
    ps = psar(h, l)
    psp = np.r_[ps[:1], ps[:-1]]
    F["psarf"] = ((ps == 1) & (psp == -1), (ps == -1) & (psp == 1))
    h4, l4 = np.full(len(c), NAN), np.full(len(c), NAN)
    starts, ends = I.day_groups(day)
    prev = None
    for s, e in zip(starts, ends):
        if prev is not None:
            ph, pl, pcl = prev
            h4[s:e], l4[s:e] = pcl + 1.1 * (ph - pl) / 2, pcl - 1.1 * (ph - pl) / 2
        prev = (h[s:e].max(), l[s:e].min(), c[e - 1])
    F["cam4"] = (_gt(c, h4) & ~_gt(pc, h4), _lt(c, l4) & ~_lt(pc, l4))
    w = (mins >= 555) & (mins < 570)
    orh, orl = np.full(len(c), NAN), np.full(len(c), NAN)
    for s, e in zip(starts, ends):
        m = w[s:e]
        if m.any():
            orh[s:e], orl[s:e] = h[s:e][m].max(), l[s:e][m].min()
    aft = mins >= 570
    F["orb15"] = (aft & _gt(c, orh) & ~_gt(pc, orh), aft & _lt(c, orl) & ~_lt(pc, orl))
    # --- trend
    ten, kij, ctop, cbot = ichimoku(h, l)
    F["ichi"] = (_gt(c, ctop) & _gt(ten, kij), _lt(c, cbot) & _lt(ten, kij))
    hm = hma(c, 21)
    F["hma"] = (_gt(hm, I.shift(hm, 1)), _lt(hm, I.shift(hm, 1)))
    km = kama(c)
    F["kama"] = (_gt(km, I.shift(km, 1)), _lt(km, I.shift(km, 1)))
    _, sl50 = linreg_end(c, 50)
    F["lrs"] = (_gt(sl50, 0), _lt(sl50, 0))
    e8, e21, e55 = I.ema(c, 8), I.ema(c, 21), I.ema(c, 55)
    F["emastack"] = (_gt(e8, e21) & _gt(e21, e55), _lt(e8, e21) & _lt(e21, e55))
    ha = heikin(o, h, l, c)
    F["ha"] = (ha == 1, ha == -1)
    for nm, htf, fn in [("ha3m", 3, lambda d: heikin(d.o, d.h, d.l, d.c)),
                        ("hma5m", 5, lambda d: np.sign(np.nan_to_num(I.diff(hma(d.c, 21)), nan=0.0)).astype(int))]:
        hd = resample(m1, htf)
        v = to_base(fn(hd), hd, df)
        F[nm] = (v == 1, v == -1)
    # --- momentum
    e3 = I.ema(I.ema(I.ema(c, 15), 15), 15)
    with np.errstate(all="ignore"):
        trix = (e3 / I.shift(e3, 1) - 1) * 10000
    F["trix"] = (_gt(trix, 0) & _gt(trix, I.shift(trix, 1)), _lt(trix, 0) & _lt(trix, I.shift(trix, 1)))
    fi = fisher(h, l, 9)
    fp = np.r_[0.0, fi[:-1]]
    F["fisher"] = ((fi > 0) & (fi > fp), (fi < 0) & (fi < fp))
    pcl = np.where(np.isnan(pc), l, pc)
    pch = np.where(np.isnan(pc), h, pc)
    mn = np.minimum(l, pcl)
    bp, trr = c - mn, np.maximum(h, pch) - mn
    av = lambda n: _div0(I.rsum(bp, n), I.rsum(trr, n))                  # noqa: E731
    uo = 100 * (4 * av(7) + 2 * av(14) + av(28)) / 7
    F["uo"] = (_gt(uo, 60), _lt(uo, 40))
    with np.errstate(all="ignore"):
        roc = lambda n: (c / I.shift(c, n) - 1) * 100                     # noqa: E731
        kst = I.rmean(roc(10), 10) + 2 * I.rmean(roc(15), 10) + 3 * I.rmean(roc(20), 10) + 4 * I.rmean(roc(30), 15)
    ksig = I.rmean(kst, 9)
    F["kst"] = (_gt(kst, 0) & _gt(kst, ksig), _lt(kst, 0) & _lt(kst, ksig))
    sw = lambda x: (x + 2 * I.shift(x, 1) + 2 * I.shift(x, 2) + I.shift(x, 3)) / 6   # noqa: E731
    rvi = _div0(I.rsum(sw(c - o), 10), I.rsum(sw(h - l), 10))
    rsg = sw(rvi)
    F["rvi"] = (_gt(rvi, 0) & _gt(rvi, rsg), _lt(rvi, 0) & _lt(rvi, rsg))
    mid = I.rmean(c, 20)
    dmid = ((I.rmax(h, 20) + I.rmin(l, 20)) / 2 + mid) / 2
    sm = linreg_end(c - dmid, 20)[0]
    smp = I.shift(sm, 1)
    F["sqzmom"] = (_gt(sm, 0) & _gt(sm, smp), _lt(sm, 0) & _lt(sm, smp))
    # --- context
    tr = I.true_range(h, l, c)
    with np.errstate(all="ignore"):
        chop = 100 * np.log10(_div0(I.rsum(tr, 14), I.rmax(h, 14) - I.rmin(l, 14))) / np.log10(14)
        ax = I.wilder(tr, 5) / I.wilder(tr, 20)
    F["chop38"] = (_lt(chop, 38.2),) * 2
    F["atrx"] = (_gt(ax, 1.2),) * 2
    F["h1"] = (mins < 615,) * 2
    F["late"] = (mins >= 810,) * 2
    df.cache["FN"] = F
    return F
