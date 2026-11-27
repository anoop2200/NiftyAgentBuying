"""Klinger (owner's Pine script) port: the streaming block must match a straight array transcription of the script."""
import numpy as np

from oba.indicators import pine
from oba.strategy.signals import Klinger


def series(n=600, seed=3):
    r = np.random.default_rng(seed)
    c = 150 + np.cumsum(r.normal(0, 2.0, n))
    c = np.maximum(c, 5)
    o = c + r.normal(0, 1.0, n)
    h = np.maximum(o, c) + r.uniform(0, 3, n)
    l = np.minimum(o, c) - r.uniform(0, 3, n)
    v = r.integers(1000, 50000, n).astype(float)
    return o, h, l, c, v


def reference(o, h, l, c, v, L=28):
    """Line-by-line array transcription of the Pine script (Condition 1 and 2 signal bars)."""
    n = len(c)
    hlc3 = (h + l + c) / 3
    ch = np.concatenate(([np.nan], np.diff(hlc3)))
    sv = np.where(ch >= 0, v, -v)
    kvo = pine.ema(sv, 55) - pine.ema(sv, 75)
    sig, sigl = pine.ema(kvo, 9), pine.ema(kvo, 33)
    mfm = np.where(h != l, ((c - l) - (h - c)) / np.where(h != l, h - l, 1), 0.0)
    ad = np.cumsum(mfm * v)
    osc = pine.ema(ad, 9) - pine.ema(ad, 33)
    pc, ph, pl = np.concatenate(([0], c[:-1])), np.concatenate(([0], h[:-1])), np.concatenate(([0], l[:-1]))
    tr = np.maximum(np.maximum(h - l, abs(h - pc)), abs(l - pc))
    up, dn = h - ph, pl - l
    dmp = np.where(up > dn, np.maximum(up, 0), 0.0)
    dmm = np.where(dn > up, np.maximum(dn, 0), 0.0)
    sTR = np.zeros(n); sP = np.zeros(n); sM = np.zeros(n)
    a = b = d = 0.0
    for i in range(n):
        a = a - a / L + tr[i]; b = b - b / L + dmp[i]; d = d - d / L + dmm[i]
        sTR[i], sP[i], sM[i] = a, b, d
    dip, dim = sP / sTR * 100, sM / sTR * 100
    didiff = dip - dim
    dx = abs(dip - dim) / (dip + dim) * 100
    adx = pine.sma(dx, L)
    sm = pine.ema(didiff * adx, L)
    psm = np.concatenate(([np.nan], sm[:-1]))
    with np.errstate(invalid="ignore"):
        strong = ((didiff < 0) & (sm <= psm)) | ((didiff > 0) & (sm >= psm))
        up_ok = strong & (didiff > 0)
        psigl = np.concatenate(([np.nan], sigl[:-1]))
        c1 = pine.crossover(sig, sigl) & (osc > 0) & (sigl > psigl) & up_ok
        c2 = pine.crossover(osc, np.zeros(n)) & (sig > sigl) & up_ok
    return set(np.flatnonzero(c1)), set(np.flatnonzero(c2))


def run(mode, o, h, l, c, v):
    k = Klinger("CE", mode=mode)
    out = {}
    for i in range(len(c)):
        s = k.on_bar(o[i], h[i], l[i], c[i], v[i], "d", None)
        if s:
            out[i] = s
    return out


def test_klinger_matches_script_transcription():
    o, h, l, c, v = series()
    r1, r2 = reference(o, h, l, c, v)
    s1, s2 = run(1, o, h, l, c, v), run(2, o, h, l, c, v)
    assert set(s2) == r2 and r2                                  # condition 2: every bar identical
    assert set(s1) == r1 and r1                                  # condition 1 (default: wide candle -> SL = low - buffer)
    for i, s in {**s1, **s2}.items():
        assert s.stop < c[i] and abs(s.target - c[i] - (2.0 if i in s1 else 4.0) * (c[i] - s.stop)) < 0.05


def test_klinger_c2_stop_rule_and_warmup():
    o, h, l, c, v = series(seed=11)
    k = Klinger("PE", mode=2)
    assert not k.warm
    for i in range(len(c)):
        s = k.on_bar(o[i], h[i], l[i], c[i], v[i], "d", None)
        if s:
            red_tight = c[i] < o[i] and c[i] - l[i] < 10
            assert abs(s.stop - round(l[i] - (10 if red_tight else 4), 2)) < 1e-9
    assert k.warm
