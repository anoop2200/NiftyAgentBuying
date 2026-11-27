"""Reference signal blocks. Real Pine ports are added as scripts arrive (7.7). These exercise the framework."""
from __future__ import annotations

import numpy as np

from ..indicators import pine
from .model import Signal, register


@register("ema_vwap_cross")
class EmaVwapCross:
    """Premium-signal: fast EMA crosses above slow EMA while close > VWAP. Buys the leg whose premium chart it reads
    (the same logic runs on the CE and PE instances, D22)."""

    def __init__(self, side: str, fast: int = 9, slow: int = 21, **_):
        self.side, self.fast, self.slow = side, fast, slow
        self.min_bars = slow + 2
        self.h, self.l, self.c, self.v, self.sess = [], [], [], [], []
        self._i = -1
        self._flip = False

    def on_bar(self, o, h, l, c, v, session, ts):
        self._i += 1
        self.h.append(h); self.l.append(l); self.c.append(c); self.v.append(v); self.sess.append(session)
        if len(self.c) < self.min_bars:
            return None
        f, s = pine.ema(self.c, self.fast), pine.ema(self.c, self.slow)
        vw = pine.vwap(self.h, self.l, self.c, self.v, self.sess)
        up = pine.crossover(f, s)[-1]
        self._flip = bool(pine.crossunder(f, s)[-1])
        if up and c > vw[-1]:
            return Signal(self.side, self._i, f"{self.side}-{self._i}", "ema_cross", rationale="EMA cross above VWAP")
        return None

    def exit_signal(self) -> bool:
        return self._flip

    @property
    def warm(self) -> bool:
        return len(self.c) >= self.min_bars


class _Ema:
    """Streaming Pine ta.ema: seeded with the SMA of the first n valid values, then alpha-smoothed."""
    def __init__(self, n: int):
        self.n, self.a, self.buf, self.v = n, 2.0 / (n + 1), [], float("nan")

    def __call__(self, x: float) -> float:
        if x != x:                                  # NaN input
            if self.v == self.v:
                return self.v
            self.buf = []
            return self.v
        if self.v != self.v:
            self.buf.append(x)
            if len(self.buf) == self.n:
                self.v = sum(self.buf) / self.n
            return self.v
        self.v = self.a * x + (1 - self.a) * self.v
        return self.v


@register("klinger")
class Klinger:
    """Owner's Pine 'Klinger Signal' (2026-11-26) on the option PREMIUM chart; one instance per CE/PE contract.
    mode 1 = Condition 1: KVO signal(9) crosses above KVO signal(33), A/D osc > 0, slow signal rising, strong up-trend.
             SL = EMA7 - buf when (close-low) < rng, else low - buf (or skip); target = close + rr x risk.
    mode 2 = Condition 2: A/D osc crosses above 0, KVO sig > sig slow, strong up-trend.
             SL = low - bufA for a red candle with (close-low) < rng, else low - bufB; target = close + rr x risk.
    Strong up-trend = JD DMI/ADX mid-line green (length 28). Levels are premium rupees, as on the TradingView chart.
    Exits are SL / target / platform square-off only (the script has no signal exit). Streaming, O(1) per bar."""

    def __init__(self, side: str, mode: int = 1, use_trend: bool = True, trend_len: int = 28, fast: int = 9, slow: int = 33,
                 ema_len: int = 7, c1_buf: float = 2.0, c1_rng: float = 10.0, c1_skip_wide: bool = False, c1_rr: float = 2.0,
                 c2_rng: float = 10.0, c2_buf_a: float = 10.0, c2_buf_b: float = 4.0, c2_rr: float = 4.0, **_):
        self.side, self.mode = side, int(mode)
        self.use_trend, self.L = use_trend, int(trend_len)
        self.c1 = (c1_buf, c1_rng, c1_skip_wide, c1_rr)
        self.c2 = (c2_rng, c2_buf_a, c2_buf_b, c2_rr)
        self.e55, self.e75, self.sig_e, self.sigl_e = _Ema(55), _Ema(75), _Ema(9), _Ema(33)
        self.adf, self.ads = _Ema(int(fast)), _Ema(int(slow))
        self.sm, self.e7 = _Ema(self.L), _Ema(int(ema_len))
        self.ad = 0.0
        self.sTR = self.sDMp = self.sDMm = 0.0
        self.dx: list[float] = []
        self.prev = None                            # previous bar (h, l, c, hlc3)
        self.p_sig = self.p_sigl = self.p_osc = self.p_sm = float("nan")
        self.n = 0
        self.min_bars = 110                         # KVO slow signal needs 75 + 33 bars
        self._i = -1

    def on_bar(self, o, h, l, c, v, session, ts):
        self._i += 1
        self.n += 1
        nan = float("nan")
        hlc3 = (h + l + c) / 3.0
        pv = self.prev
        sv = v if (pv is not None and hlc3 - pv[3] >= 0) else -v          # ta.change is na on the first bar -> -volume
        k55, k75 = self.e55(sv), self.e75(sv)
        kvo = k55 - k75 if (k55 == k55 and k75 == k75) else nan
        sig, sigl = self.sig_e(kvo), self.sigl_e(kvo)
        self.ad += ((c - l) - (h - c)) / (h - l) * v if h != l else 0.0
        f, s = self.adf(self.ad), self.ads(self.ad)
        osc = f - s if (f == f and s == s) else nan
        # JD DMI/ADX strong-trend
        pc, ph, pl = (pv[2], pv[0], pv[1]) if pv else (0.0, 0.0, 0.0)          # nz(x[1]) = 0 on the first bar
        tr = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - ph, pl - l
        dmp = max(up, 0) if up > dn else 0.0
        dmm = max(dn, 0) if dn > up else 0.0
        L = self.L
        self.sTR += -self.sTR / L + tr
        self.sDMp += -self.sDMp / L + dmp
        self.sDMm += -self.sDMm / L + dmm
        dip = self.sDMp / self.sTR * 100 if self.sTR else nan
        dim = self.sDMm / self.sTR * 100 if self.sTR else nan
        didiff = dip - dim
        dx = abs(dip - dim) / (dip + dim) * 100 if (dip == dip and dip + dim) else nan
        self.dx.append(dx)
        if len(self.dx) > L:
            self.dx.pop(0)
        adx = sum(self.dx) / L if len(self.dx) == L and all(x == x for x in self.dx) else nan
        sm = self.sm(didiff * adx if adx == adx else nan)
        strong = (didiff < 0 and sm <= self.p_sm) or (didiff > 0 and sm >= self.p_sm)
        trend_ok = (not self.use_trend) or (strong and didiff > 0)
        e7 = self.e7(c)
        out = None
        if self.mode == 1:
            cross = sig > sigl and self.p_sig <= self.p_sigl
            if cross and osc > 0 and sigl > self.p_sigl and trend_ok:
                buf, rng, skip, rr = self.c1
                sl = None
                if c - l < rng:
                    sl = e7 - buf
                    if sl >= c:
                        sl = l - buf
                elif not skip:
                    sl = l - buf
                if sl is not None and sl < c:
                    out = Signal(self.side, self._i, f"{self.side}-{self._i}", "klinger_c1", rationale="Klinger KVO signal cross, strong up-trend",
                                 stop=round(sl, 2), target=round(c + rr * (c - sl), 2))
        else:
            cross = osc > 0 and self.p_osc <= 0
            if cross and sig > sigl and trend_ok:
                rng, ba, bb, rr = self.c2
                sl = l - ba if (c < o and c - l < rng) else l - bb
                out = Signal(self.side, self._i, f"{self.side}-{self._i}", "klinger_c2", rationale="A/D oscillator crosses 0, strong up-trend",
                             stop=round(sl, 2), target=round(c + rr * (c - sl), 2))
        self.prev = (h, l, c, hlc3)
        self.p_sig, self.p_sigl, self.p_osc, self.p_sm = sig, sigl, osc, sm
        return out

    def exit_signal(self) -> bool:
        return False

    @property
    def warm(self) -> bool:
        return self.n >= self.min_bars
