"""Strategy Book rules (spec sections 2, 5 and 6): candles, conditions and the signal of every strategy.

Signals come from the NIFTY INDEX chart; only the option is traded. All functions are pure and causal: the value on a
candle depends only on that candle and earlier ones, so evaluating the history up to "now" in live trading gives the same
answer as the backtest did for that candle.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from . import indicators as I

SESSION_START, LAST_SIGNAL, SQUARE_OFF = 555, 900, 915          # minutes of day: 09:15, 15:00, 15:15


@dataclass(frozen=True)
class Strategy:
    sid: str                 # the spec's id (kept so every trade can be checked against the document)
    name: str                # plain-English name shown in the UI
    tf: int                  # chart minutes
    side: str                # CE | PE
    target: float            # premium target (Rs)
    exit: str                # X1 | E5 | X2
    kind: str                # "fresh" (U1/PB: first rising-edge signal, retried) | "first" (Q: first qualifying candle only)
    summary: str = ""
    trigger: str = ""
    conds: tuple = ()

    @property
    def label(self) -> str:
        return f"{self.name} · {self.sid}"

    @property
    def m_range(self) -> range:
        return range(-9, 5) if self.kind == "fresh" else range(-10, 7)

    @property
    def band(self) -> tuple[float, float]:
        return (150.0, 350.0) if self.kind == "fresh" else (0.6 * self.target, 1.4 * self.target)


BOOK: dict[str, Strategy] = {s.sid: s for s in [
    Strategy("U1", "Pivot Breakout Call", 3, "CE", 250, "X1", "fresh",
             "3-min: Bollinger(20,3.5) breakout, Supertrend up, RSI>70, W%R>-20, above yesterday's R1; skip if NIFTY rose >0.91% in 30 min"),
    Strategy("PB", "Opening-Range Breakdown Put", 3, "PE", 250, "E5", "fresh",
             "3-min: Bollinger(20,2.5) breakdown, Supertrend(14,3) down, RSI<25, W%R<-90, below the opening-range low and EMA200; gap up at most 0.14%"),
    Strategy("Q1", "Momentum Burst Call", 3, "CE", 200, "X1", "first",
             "3-min: Bollinger(20,3) breakout, ADX trend, 5-min HalfTrend up, CCI>200, CMO>50, close near EMA20",
             "bb30", ("adx", "ht5m", "cci200", "cmo", "ema20near")),
    Strategy("Q2", "Afternoon Trend Call", 3, "CE", 250, "E5", "first",
             "3-min, from 12:00: Bollinger(20,3) breakout, ADX trend, 5-min HalfTrend up, Awesome Osc rising, 10-candle momentum",
             "bb30", ("adx", "ht5m", "ao", "mom10", "pm")),
    Strategy("Q3", "Afternoon VWAP Call", 5, "CE", 150, "X2", "first",
             "5-min, from 12:00: Bollinger(20,3) breakout above VWAP, ADX trend, W%R(50)>-20, CCI>200",
             "bb30", ("vwap", "adx", "wr50", "cci200", "pm")),
    Strategy("Q4", "VWAP Breakout Call", 3, "CE", 250, "X1", "first",
             "3-min: Bollinger(20,3.5) breakout above VWAP, ADX trend, RSI>60, close near EMA20",
             "bb35", ("vwap", "adx", "rsi60", "ema20near")),
    Strategy("Q5", "Morning Breakdown Put", 1, "PE", 250, "X1", "first",
             "1-min, before 12:00: Bollinger(20,3.5) breakdown below VWAP, 5-min Volatility Stop down, StochRSI<20, 5-min %B<0.2",
             "bb35", ("vwap", "vst5m", "srsi", "pctb5", "am")),
    Strategy("Q6", "Afternoon Breakdown Put", 1, "PE", 250, "E5", "first",
             "1-min, from 12:00: Bollinger(20,3.5) breakdown, 3-min Supertrend down, 5-min HalfTrend down, StochRSI<20, momentum",
             "bb35", ("st3m", "ht5m", "srsi", "mom10", "pm")),
    Strategy("Q7", "Trend Breakdown Put", 5, "PE", 250, "X1", "first",
             "5-min: Bollinger(20,3) breakdown, ADX trend down, 3-min Supertrend down, W%R(50)<-80, CMO<-50, close near EMA20",
             "bb30", ("adx", "st3m", "wr50", "cmo", "ema20near")),
    Strategy("Q8", "Afternoon Scalp Call", 1, "CE", 150, "X1", "first",
             "1-min, from 12:00: Bollinger(20,3.5) breakout, HalfTrend up, 5-min Supertrend up, Awesome Osc rising, 5-min %B>0.8",
             "bb35", ("ht", "st5m", "ao", "pctb5", "pm")),
    # Parallel set N1-N8 (separate spec). Paper forward-test only: the spec itself does not recommend them for money.
    Strategy("N1", "SAR Volatility Call", 3, "CE", 150, "X2", "first",
             "3-min: Parabolic SAR turns up, above the Ichimoku cloud, 5-min Hull MA rising, KST and RVI positive, ATR expanding",
             "psarf", ("ichi", "hma5m", "kst", "rvi", "atrx")),
    Strategy("N2", "SAR Volatility Put", 5, "PE", 250, "X1", "first",
             "5-min: Parabolic SAR turns down, below the Ichimoku cloud, 3-min Heikin-Ashi red, Ultimate Osc < 40, RVI negative, ATR expanding",
             "psarf", ("ichi", "ha3m", "uo", "rvi", "atrx")),
    Strategy("N3", "Camarilla Breakout Call", 5, "CE", 150, "E5", "first",
             "5-min: close breaks above yesterday's Camarilla H4, EMA 8>21>55, Heikin-Ashi green, Ultimate Osc > 60, RVI positive, ATR expanding",
             "cam4", ("emastack", "ha", "uo", "rvi", "atrx")),
    Strategy("N4", "SAR Trend Put", 3, "PE", 150, "X1", "first",
             "3-min: Parabolic SAR turns down, below the Ichimoku cloud, 5-min Hull MA falling, Ultimate Osc < 40, squeeze momentum falling, trending market (CHOP < 38.2)",
             "psarf", ("ichi", "hma5m", "uo", "sqzmom", "chop38")),
    Strategy("N5", "Smooth Trend Put", 5, "PE", 200, "E5", "first",
             "5-min: Parabolic SAR turns down, KAMA falling, 3-min Heikin-Ashi red, Fisher falling below 0, RVI negative, trending market (CHOP < 38.2)",
             "psarf", ("kama", "ha3m", "fisher", "rvi", "chop38")),
    Strategy("N6", "Late Opening-Range Call", 5, "CE", 200, "X1", "first",
             "5-min, from 13:30: close breaks above the 09:15-09:30 high, above the Ichimoku cloud, EMA 8>21>55, TRIX rising, Ultimate Osc > 60",
             "orb15", ("ichi", "emastack", "trix", "uo", "late")),
    Strategy("N7", "Late SAR Call", 5, "CE", 250, "E5", "first",
             "5-min, from 13:30: Parabolic SAR turns up, Hull MA rising, EMA 8>21>55, Fisher rising above 0, Ultimate Osc > 60",
             "psarf", ("hma", "emastack", "fisher", "uo", "late")),
    Strategy("N8", "Early SAR Call", 3, "CE", 150, "E5", "first",
             "3-min, before 10:15: Parabolic SAR turns up, regression slope up, Heikin-Ashi green, RVI positive, squeeze momentum rising",
             "psarf", ("lrs", "ha", "rvi", "sqzmom", "h1")),
]}
BASE = [s for s in BOOK if not s.startswith("N")]
PARALLEL = [s for s in BOOK if s.startswith("N")]


def flip_from(sid: str, signal_close: int, entry_min: int) -> int:
    """The N spec counts a Supertrend flip from the signal candle's close; the base book from the entry bar."""
    return signal_close if sid.startswith("N") else entry_min

EXITS = {"X1": dict(sl=.15, trig=.15, step=.15, be=None),
         "E5": dict(sl=.15, trig=.40, step=.25, be=.20),
         "X2": dict(sl=.15, trig=None, step=None, be=None)}
EXIT_TEXT = {"X1": "stop -15%; from +15% trail 15% under the high",
             "E5": "stop -15%; at +20% stop to entry; from +40% trail 25% under the high",
             "X2": "stop -15%, no trail"}


# ------------------------------------------------------------------------------------------------ candles
@dataclass
class Frame:
    """Candles of one chart. t = candle START in minutes since the epoch (naive IST)."""
    tf: int
    t: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    cache: dict = field(default_factory=dict)

    @property
    def mins(self) -> np.ndarray:
        return self.t % 1440

    @property
    def day(self) -> np.ndarray:
        return self.t // 1440

    def __len__(self):
        return len(self.t)


def minute(dt) -> int:
    """datetime -> minutes since the epoch (naive)."""
    import datetime as _d
    return int((dt - _d.datetime(1970, 1, 1)).total_seconds() // 60)


def to_dt(m: int):
    import datetime as _d
    return _d.datetime(1970, 1, 1) + _d.timedelta(minutes=int(m))


def frame_1m(bars) -> Frame:
    """1-minute index bars (objects with start,o,h,l,c), session minutes only, sorted, duplicates dropped."""
    rows = {}
    for b in bars:
        m = minute(b.start)
        if SESSION_START <= m % 1440 < 930:
            rows[m] = (b.o, b.h, b.l, b.c)
    ks = sorted(rows)
    a = np.array([rows[k] for k in ks], float).reshape(-1, 4)
    return Frame(1, np.array(ks, np.int64), a[:, 0], a[:, 1], a[:, 2], a[:, 3])


def resample(m1: Frame, tf: int) -> Frame:
    """Group 1-minute bars on floor(start, tf): open first, high max, low min, close last (spec 2.1)."""
    if tf == 1:
        return Frame(1, m1.t.copy(), m1.o.copy(), m1.h.copy(), m1.l.copy(), m1.c.copy())
    b = m1.t - (m1.t % tf)
    starts = np.flatnonzero(np.r_[True, b[1:] != b[:-1]])
    ends = np.r_[starts[1:], len(b)]
    return Frame(tf, b[starts], m1.o[starts], np.maximum.reduceat(m1.h, starts), np.minimum.reduceat(m1.l, starts), m1.c[ends - 1])


def complete(f: Frame, now_min: int) -> Frame:
    """Drop a still-forming last candle (its close time is after now)."""
    k = int(np.searchsorted(f.t + f.tf, now_min, side="right"))
    return Frame(f.tf, f.t[:k], f.o[:k], f.h[:k], f.l[:k], f.c[:k])


def to_base(values: np.ndarray, htf: Frame, base: Frame) -> np.ndarray:
    """Higher-timeframe value known at the HTF candle close, read at each base candle close (spec 2.2)."""
    known = htf.t + htf.tf
    idx = np.searchsorted(known, base.t + base.tf, side="right") - 1
    out = np.full(len(base), np.nan)
    ok = idx >= 0
    out[ok] = np.asarray(values, float)[idx[ok]]
    return out


# ------------------------------------------------------------------------------------------------ conditions
def q_conditions(m1: Frame, tf: int, df: Frame | None = None) -> dict:
    """{name: (call_bool, put_bool)} on the tf chart (spec 6.2 q_conditions)."""
    df = df if df is not None else resample(m1, tf)
    if "F" in df.cache:
        return df.cache["F"]
    c, h, l = df.c, df.h, df.l
    mins = df.mins
    F = {}
    mid, sd = I.rmean(c, 20), I.rstd0(c, 20)
    with np.errstate(invalid="ignore"):
        F["bb30"] = (c > mid + 3.0 * sd, c < mid - 3.0 * sd)
        F["bb35"] = (c > mid + 3.5 * sd, c < mid - 3.5 * sd)
        ht = I.halftrend(h, l, c)
        F["ht"] = (ht == 1, ht == -1)
        vw = I.session_vwap_index(h, l, c, df.day)
        F["vwap"] = (c > vw, c < vw)
        adx, pdi, ndi = I.adx_di(h, l, c, 14)
        F["adx"] = ((adx > 25) & (pdi > ndi), (adx > 25) & (ndi > pdi))
        for nm, htf, fn in [("st3m", 3, lambda d: I.supertrend(d.h, d.l, d.c, 10, 3.0)),
                            ("st5m", 5, lambda d: I.supertrend(d.h, d.l, d.c, 10, 3.0)),
                            ("vst5m", 5, lambda d: I.volstop(d.h, d.l, d.c)),
                            ("ht5m", 5, lambda d: I.halftrend(d.h, d.l, d.c))]:
            hd = resample(m1, htf)
            v = to_base(fn(hd), hd, df)
            F[nm] = (v == 1, v == -1)
        r = I.rsi(c)
        F["rsi60"] = (r > 60, r < 40)
        k = I.stoch_rsi_k(c)
        F["srsi"] = (k > 80, k < 20)
        w50 = I.williams_r(h, l, c, 50)
        F["wr50"] = (w50 > -20, w50 < -80)
        cc = I.cci(h, l, c, 20)
        F["cci200"] = (cc > 200, cc < -200)
        cm = I.cmo(c, 14)
        F["cmo"] = (cm > 50, cm < -50)
        ao = I.awesome(h, l)
        aop = I.shift(ao, 1)
        F["ao"] = ((ao > 0) & (ao > aop), (ao < 0) & (ao < aop))
        m10 = (c / I.shift(c, 10) - 1) * 100
        th = 0.1 * np.sqrt(tf)
        F["mom10"] = (m10 > th, m10 < -th)
        d5 = resample(m1, 5)
        m5, s5 = I.rmean(d5.c, 20), I.rstd0(d5.c, 20)
        pb = to_base(I._div(d5.c - (m5 - 2 * s5), 4 * s5), d5, df)
        F["pctb5"] = (pb > 0.8, pb < 0.2)
        de = (c / I.ema(c, 20) - 1) * 100
        F["ema20near"] = (de <= 0.4, de >= -0.4)
        F["am"] = (mins < 720, mins < 720)
        F["pm"] = (mins >= 720, mins >= 720)
    df.cache["F"] = F
    return F


def u1_signals(df3: Frame) -> tuple[np.ndarray, np.ndarray]:
    c = df3.c
    up35, _, _ = I.bollinger(c, 20, 3.5)
    st = I.supertrend(df3.h, df3.l, c, 10, 3.0)
    r = I.rsi(c, 14)
    wr = I.williams_r(df3.h, df3.l, c, 14)
    r1, _ = I.prev_day_pivots(df3.h, df3.l, c, df3.day)
    with np.errstate(invalid="ignore"):
        k = (c > up35) & (st == 1) & (r > 70) & (wr > -20) & (c > r1)
        fresh = k & ~np.r_[False, k[:-1]]
        roc10 = (c / I.shift(c, 10) - 1) * 100
        fresh &= ~(roc10 > 0.91)
    mins = df3.mins
    return fresh & (mins >= SESSION_START) & (mins <= LAST_SIGNAL), st


def pb_signals(df3: Frame) -> tuple[np.ndarray, np.ndarray]:
    c = df3.c
    _, _, lo25 = I.bollinger(c, 20, 2.5)
    st14 = I.supertrend(df3.h, df3.l, c, 14, 3.0)
    r = I.rsi(c, 14)
    wr = I.williams_r(df3.h, df3.l, c, 14)
    _, orl, after = I.opening_range(df3.h, df3.l, df3.mins, df3.day)
    e200 = I.ema(c, 200)
    gap = I.opening_gap(df3.o, c, df3.day)
    with np.errstate(invalid="ignore"):
        k = (c < lo25) & (st14 == -1) & (r < 25) & (wr < -90) & after & (c < orl) & (c < e200) & (gap <= 0.14)
    fresh = k & ~np.r_[False, k[:-1]]
    return fresh & (df3.mins <= LAST_SIGNAL), st14


def signals(m1: Frame, sid: str, frames: dict | None = None) -> tuple[Frame, np.ndarray, np.ndarray]:
    """(chart, signal bool per candle, Supertrend direction used for the flip exit).
    U1/PB: fresh signals (any of them may trade, first that fits the premium band). Q: every qualifying candle (only the
    first one of a day may trade)."""
    s = BOOK[sid]
    frames = frames if frames is not None else {}
    df = frames.get(s.tf)
    if df is None:
        df = frames[s.tf] = resample(m1, s.tf)
    key = ("sig", sid)
    if key in df.cache:
        return df, *df.cache[key]
    if sid == "U1":
        sig, st = u1_signals(df)
    elif sid == "PB":
        sig, st = pb_signals(df)
    else:
        if sid.startswith("N"):
            from .nfeatures import n_conditions
            F = n_conditions(m1, s.tf, df)
        else:
            F = q_conditions(m1, s.tf, df)
        k = 0 if s.side == "CE" else 1
        sig = F[s.trigger][k] & (df.mins >= SESSION_START) & (df.mins <= LAST_SIGNAL)
        for cnd in s.conds:
            sig = sig & F[cnd][k]
        if "st10" not in df.cache:
            df.cache["st10"] = I.supertrend(df.h, df.l, df.c, 10, 3.0)
        st = df.cache["st10"]
    df.cache[key] = (np.asarray(sig, bool), st)
    return df, *df.cache[key]


def flip_close(df: Frame, st: np.ndarray, side: str, entry_min: int) -> int | None:
    """Close time (epoch minutes) of the first candle closing after entry where the Supertrend turns against the trade."""
    against = -1 if side == "CE" else 1
    chg = np.r_[False, (st[1:] != st[:-1]) & (st[1:] == against)]
    closes = df.t[chg] + df.tf
    later = closes[closes > entry_min]          # entry_min: see flip_from
    return int(later[0]) if len(later) else None
