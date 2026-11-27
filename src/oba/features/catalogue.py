"""Feature catalogue (Appendix B) with versioned registry (6.12, P7). Subset implemented now; items marked
'formula to be fixed' (ST05, LI01, TM08, LI08, IV08, OP03/OP04 basket) are intentionally absent until O2 lands.
Missing inputs yield NaN with quality 0 (P12) and never invalidate other features.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import numpy as np

from ..indicators import pine
from .normalize import FeatureValue, norm

FEATURE_VERSION = "1"
nan = np.nan


@dataclass
class Bars:
    o: np.ndarray; h: np.ndarray; l: np.ndarray; c: np.ndarray; v: np.ndarray
    session: list
    ts: list


@dataclass
class FeatureInput:
    ts: datetime
    bars: dict[int, Bars]                       # completed bars only, by timeframe (3 primary; 1/5/15/30/60 optional)
    fut_bars: Bars | None = None                # futures volume is the real volume signal (D11)
    vix_hist: np.ndarray | None = None          # daily or intraday India VIX history ending now
    chain: dict | None = None                   # pcr_oi, pcr_vol, atm_iv, straddle, ce_oi_chg, pe_oi_chg, atm_iv_hist
    breadth: dict | None = None                 # adv, dec
    spread_hist: np.ndarray | None = None       # option spread history (LI06)
    fut_basis_hist: np.ndarray | None = None
    prev_close: float | None = None
    dte: int | None = None
    premium: float | None = None                # ATM premium for buyer-cost features
    theta_per_3m: float | None = None


REGISTRY: dict[str, str] = {}   # id -> description (versioned as a whole by FEATURE_VERSION)


def _reg(fid: str, desc: str):
    REGISTRY[fid] = desc


for _i, _d in {
    "TR01": "direction", "TR02": "EMA 9/20/50 alignment", "TR03": "EMA slope/ATR", "TR04": "fast-slow separation/ATR",
    "TR05": "ADX", "VO01": "ATR", "VO02": "ATR %", "VO03": "ATR percentile", "VO04": "ATR change",
    "VO06": "realized vol", "VO07": "BB bandwidth", "VO08": "range expansion", "MO01": "RSI", "MO02": "RSI slope",
    "MO03": "ROC", "MO04": "MACD hist", "MO05": "3m return", "MO06": "5m return", "MO07": "15m return",
    "ST01": "day-range position", "ST02": "opening-range state", "ST10": "VWAP deviation (ATR)",
    "OP01": "PCR OI", "OP02": "PCR volume", "IV01": "ATM IV", "IV02": "IV percentile (VIX proxy until 30d)",
    "IV06": "ATM straddle", "LI04": "futures volume confirmation", "LI06": "spread", "BR01": "adv/dec ratio",
    "BR05": "India VIX", "BR06": "India VIX change", "TM01": "minutes since open", "TM02": "minutes to close",
    "TM09": "days to expiry", "FU01": "futures basis", "BC01": "break-even move %", "BC02": "theta burn share",
}.items():
    _reg(_i, _d)


def _ema_slope(c, n, atr):
    e = pine.ema(c, n)
    return (e[-1] - e[-2]) / atr if len(e) > 1 and not np.isnan(e[-1]) and atr else nan


def compute(inp: FeatureInput, primary_tf: int = 3) -> dict[str, FeatureValue]:
    out: dict[str, FeatureValue] = {}
    b = inp.bars.get(primary_tf)
    tf = primary_tf

    def put(fid, hist, q=1.0, t=tf, min_hist=20):
        out[fid] = norm(hist, min_hist, q, fid, FEATURE_VERSION, t)

    def missing(fid, t=tf):
        out[fid] = FeatureValue(fid, FEATURE_VERSION, t, nan, nan, nan, nan, nan, 0, 0.0)

    if b is not None and len(b.c) >= 30:
        c, h, l, v = b.c, b.h, b.l, b.v
        a = pine.atr(h, l, c, 14)
        e9, e20, e50 = pine.ema(c, 9), pine.ema(c, 20), pine.ema(c, 50)
        at = a[-1]
        put("VO01", a)
        put("VO02", a / c * 100)
        put("VO03", pd_rank(a))
        put("VO04", pd_roc(a))
        # alignment series
        align = np.where((e9 > e20) & (e20 > e50), 1.0, np.where((e9 < e20) & (e20 < e50), -1.0, 0.0))
        align[np.isnan(e50)] = nan
        put("TR02", align, min_hist=5)
        sl = np.array([(e20[i] - e20[i - 1]) / a[i] if a[i] else nan for i in range(1, len(c))])
        put("TR03", sl)
        put("TR04", (e9 - e20) / a)
        _, _, adx = pine.dmi(h, l, c, 14, 14)
        put("TR05", adx)
        put("TR01", np.sign(sl) if len(sl) else np.array([nan]), min_hist=5)
        put("MO01", pine.rsi(c, 14))
        put("MO02", np.diff(pine.rsi(c, 14), prepend=nan))
        put("MO03", c / np.concatenate((np.full(10, nan), c[:-10])) - 1)
        m, s, hist = pine.macd(c)
        put("MO04", hist)
        put("MO05", c / np.concatenate(([nan], c[:-1])) - 1)
        bw_sd = pine.stdev(c, 20)
        put("VO07", 4 * bw_sd / pine.sma(c, 20))
        rng = h - l
        put("VO08", rng / pine.sma(rng, 14))
        lr = np.diff(np.log(c), prepend=nan)
        put("VO06", pine.stdev(lr[1:], 20) * np.sqrt(125 * 252) if len(lr) > 21 else np.array([nan]))
        # session-aware
        sess = b.session
        today = np.array([s_ == sess[-1] for s_ in sess])
        hd, ld, cd = h[today], l[today], c[today]
        if len(cd):
            lo, hi = ld.min(), hd.max()
            put("ST01", np.array([(cd[-1] - lo) / (hi - lo) if hi > lo else 0.5]), min_hist=1)
            vw = pine.vwap(h, l, c, v, sess)
            put("ST10", (c - vw) / a)
            orb = min(len(cd), 5)  # first 15 min on 3m bars
            orh, orl = hd[:orb].max(), ld[:orb].min()
            st = 1.0 if cd[-1] > orh else (-1.0 if cd[-1] < orl else 0.0)
            put("ST02", np.array([st]), min_hist=1)
        for k, name in ((5, "MO06"), (15, "MO07")):
            hb = inp.bars.get(k)
            if hb is not None and len(hb.c) > 1:
                put(name, hb.c / np.concatenate(([nan], hb.c[:-1])) - 1, t=k)
            else:
                missing(name, k)
    else:
        for fid in ("VO01", "VO02", "VO03", "VO04", "TR01", "TR02", "TR03", "TR04", "TR05", "MO01", "MO02", "MO03",
                    "MO04", "MO05", "VO06", "VO07", "VO08", "ST01", "ST02", "ST10"):
            missing(fid)

    # futures volume is the real volume signal
    fb = inp.fut_bars
    if fb is not None and len(fb.v) >= 20:
        put("LI04", fb.v / pine.sma(fb.v, 20), min_hist=5)
    else:
        missing("LI04")
    if inp.vix_hist is not None and len(inp.vix_hist):
        put("BR05", inp.vix_hist, min_hist=10, t=1)
        put("BR06", pd_roc(inp.vix_hist), min_hist=10, t=1)
        # IV percentile: VIX percentile proxy while own IV history < 30 days, flagged low quality (6.11)
        ivh = inp.chain.get("atm_iv_hist") if inp.chain else None
        if ivh is not None and len(ivh) >= 30:
            put("IV02", ivh)
        else:
            f = norm(inp.vix_hist, 10, 0.4, "IV02", FEATURE_VERSION, 1)
            out["IV02"] = f
    else:
        for f_ in ("BR05", "BR06", "IV02"):
            missing(f_, 1)
    ch = inp.chain
    if ch:
        for fid, key in (("OP01", "pcr_oi"), ("OP02", "pcr_vol"), ("IV01", "atm_iv"), ("IV06", "straddle")):
            if ch.get(key) is not None:
                put(fid, np.array([ch[key]]), min_hist=1, t=1)
            else:
                missing(fid, 1)
    else:
        for fid in ("OP01", "OP02", "IV01", "IV06"):
            missing(fid, 1)
    if inp.breadth and inp.breadth.get("adv") is not None:
        a_, d_ = inp.breadth["adv"], inp.breadth["dec"]
        put("BR01", np.array([a_ / max(d_, 1)]), min_hist=1, t=1)
    else:
        missing("BR01", 1)
    if inp.spread_hist is not None and len(inp.spread_hist):
        put("LI06", inp.spread_hist, min_hist=10, t=1)
    else:
        missing("LI06", 1)
    if inp.fut_basis_hist is not None and len(inp.fut_basis_hist):
        put("FU01", inp.fut_basis_hist, min_hist=10, t=1)
    else:
        missing("FU01", 1)
    # session / expiry
    t = inp.ts
    mins = (t.hour * 60 + t.minute) - (9 * 60 + 15)
    out["TM01"] = norm(np.array([mins]), 1, 1.0, "TM01", FEATURE_VERSION, 1)
    out["TM02"] = norm(np.array([375 - mins]), 1, 1.0, "TM02", FEATURE_VERSION, 1)
    out["TM09"] = norm(np.array([inp.dte if inp.dte is not None else nan]), 1, 1.0 if inp.dte is not None else 0.0,
                       "TM09", FEATURE_VERSION, 1)
    # buyer-cost
    if inp.premium and ch and ch.get("atm_iv") is not None and inp.theta_per_3m is not None:
        out["BC02"] = norm(np.array([abs(inp.theta_per_3m) / inp.premium]), 1, 1.0, "BC02", FEATURE_VERSION, 1)
    else:
        missing("BC02", 1)
    return out


def pd_rank(a: np.ndarray) -> np.ndarray:
    """Causal rolling percentile series (expanding window up to 250)."""
    out = np.full(len(a), nan)
    for i in range(len(a)):
        w = a[max(0, i - 249):i + 1]
        w = w[~np.isnan(w)]
        if len(w) >= 20 and not np.isnan(a[i]):
            out[i] = (w <= a[i]).mean() * 100
    return out


def pd_roc(a: np.ndarray) -> np.ndarray:
    a = np.asarray(a, dtype=float)
    return np.concatenate(([nan], np.diff(a)))
