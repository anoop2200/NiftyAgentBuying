"""Strategy Book execution (spec 2.4, 2.5, 4): option choice, the exit state machine and the cost model.

The same ExitState drives the backtest and paper trading, bar by bar, so both close a trade on the same bar, at the same
price, for the same reason.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .rules import BOOK, EXITS, SQUARE_OFF

QTY = 65
TICK = 0.05


@dataclass
class OptBar:
    t: int            # start, epoch minutes
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0


def option_key(expiry, strike: int, side: str, underlying: str = "NIFTY") -> str:
    return f"{underlying}-{expiry:%Y%m%d}-{int(strike)}-{side}"


def pick_option(bars_by_key: dict, expiry, side: str, index_close: float, tc: int, target: float, m_range, lo: float, hi: float):
    """Strike whose entry-bar open is closest to the premium target (spec 2.4). bars_by_key: key -> sorted [OptBar] of
    the trade day. Returns (key, strike, entry bar index, entry price) or None."""
    atm = int(round(index_close / 50) * 50)
    day = tc // 1440
    best = None
    for m in m_range:
        k = atm + 50 * m if side == "CE" else atm - 50 * m
        bars = bars_by_key.get(option_key(expiry, k, side))
        if not bars:
            continue
        f = next((i for i, b in enumerate(bars) if b.t >= tc), None)
        if f is None or bars[f].t // 1440 != day or bars[f].t - tc > 3:
            continue
        px = bars[f].o
        if best is None or abs(px - target) < abs(best[3] - target):
            best = (option_key(expiry, k, side), k, f, px)
    if best is None or not lo <= best[3] <= hi:
        return None
    return best


@dataclass
class ExitState:
    """One open trade. Feed the option's 1-minute bars in order (the entry bar first) to on_bar()."""
    entry: float
    profile: str
    stop: float = 0.0
    peak: float = 0.0
    armed: bool = False
    flip_min: int | None = None          # close time of the index candle where the Supertrend turned against the trade
    bars_seen: int = 0

    def __post_init__(self):
        p = EXITS[self.profile]
        if not self.stop:
            self.stop, self.peak = self.entry * (1 - p["sl"]), self.entry

    def on_bar(self, b: OptBar, *, kill: bool = False) -> tuple[float, str] | None:
        """Spec 4.4 order of checks. Returns (exit price, reason) or None."""
        first = self.bars_seen == 0
        self.bars_seen += 1
        p = EXITS[self.profile]
        if b.t % 1440 >= SQUARE_OFF:
            return b.o, "SQUARE_OFF"
        if kill and not first:
            return b.o, "KILL"
        if self.flip_min is not None and not first and b.t >= self.flip_min:
            return b.o, "ST_FLIP"
        if not first and b.o <= self.stop:
            return b.o, "TRAIL_SL" if self.armed else "SL"
        if b.l <= self.stop:
            return self.stop, "TRAIL_SL" if self.armed else "SL"
        self.peak = max(self.peak, b.h)
        if p["be"] is not None and self.peak >= self.entry * (1 + p["be"]):
            self.stop = max(self.stop, self.entry)
        if p["trig"] is not None and self.peak >= self.entry * (1 + p["trig"]):
            self.armed = True
            self.stop = max(self.stop, self.peak * (1 - p["step"]))
        return None

    def to_dict(self) -> dict:
        return {"entry": self.entry, "profile": self.profile, "stop": self.stop, "peak": self.peak, "armed": self.armed,
                "flip_min": self.flip_min, "bars_seen": self.bars_seen}


def manage_exit(bars: list[OptBar], f: int, entry: float, profile: str, flip_min: int | None):
    """Batch form (backtest): (exit bar index, exit price, reason)."""
    st = ExitState(entry, profile, flip_min=flip_min)
    for j in range(f, len(bars)):
        r = st.on_bar(bars[j])
        if r is not None:
            return j, r[0], r[1]
    return len(bars) - 1, bars[-1].o, "END"


def costs(entry: float, exit_: float, v_in: float, v_out: float, qty: int = QTY) -> dict:
    """Spec 2.5: slippage + statutory charges on 65 units, floored at Rs 85 per round trip."""
    t_in, t_out = (3 if v_in < 500 else 1), (3 if v_out < 500 else 1)
    buy, sell = (entry + t_in * TICK) * qty, max(exit_ - t_out * TICK, 0) * qty
    slip = (t_in + t_out) * TICK * qty
    brok = min(20.0, 0.0003 * buy) + min(20.0, 0.0003 * sell)
    stt, exch, sebi, stamp = 0.001 * sell, 0.00035 * (buy + sell), 0.000001 * (buy + sell), 0.00003 * buy
    gst = 0.18 * (brok + exch + sebi)
    modelled = slip + brok + stt + exch + sebi + stamp + gst
    return {"modelled": round(modelled, 2), "cost": round(max(modelled, 85.0), 2)}


def lot_size_for_day(day) -> int:
    from datetime import date as _d
    d = _d.fromisoformat(day) if isinstance(day, str) else day
    return 65 if d >= _d(2026, 1, 1) else 75 if d >= _d(2024, 11, 20) else 25 if d >= _d(2024, 4, 26) else 50


def costs_n(entry: float, exit_: float, v_in: float, v_out: float, day) -> dict:
    """N spec trade_cost: per-unit charges at the contract lot size, x65, floor Rs 85 (dated STT/exchange rates)."""
    from datetime import date as _d
    d = _d.fromisoformat(day) if isinstance(day, str) else day
    lot = lot_size_for_day(d)
    stt = 0.0005 if d < _d(2023, 4, 1) else 0.000625 if d < _d(2024, 10, 1) else 0.001 if d < _d(2026, 4, 1) else 0.0015
    exch = 0.00053 if d < _d(2023, 4, 1) else 0.0005 if d < _d(2024, 1, 1) else 0.000495 if d < _d(2024, 10, 1) else 0.00035
    sebi, stamp, gst = 0.000001, 0.00003, 0.18

    def leg(px, buy, illiquid):
        slip = (3 if illiquid else 1) * TICK
        fill = max(px + slip if buy else px - slip, TICK)
        fill = round(round(fill / TICK) * TICK, 2)
        turn = fill * lot
        brok = min(20.0, 0.0003 * turn)
        ex, se = turn * exch, turn * sebi
        tax = (turn * stamp) if buy else (turn * stt)
        return fill, brok + ex + se + tax + gst * (brok + ex + se)

    fb, cb = leg(entry, True, (v_in or 0) < 500)
    fs, cs = leg(exit_, False, (v_out or 0) < 500)
    per_unit = (fb - entry) + (exit_ - fs) + (cb + cs) / lot
    return {"modelled": round(per_unit * QTY, 2), "cost": max(per_unit * QTY, 85.0)}


@dataclass
class Trade:
    sid: str
    day: str
    side: str
    strike: int
    contract: str
    signal_min: int
    entry_min: int
    exit_min: int
    entry: float
    exit: float
    reason: str
    cost: float
    pnl: float
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        from .rules import to_dt
        s = BOOK[self.sid]
        return {"sid": self.sid, "name": s.name, "label": s.label, "day": self.day, "side": self.side, "strike": self.strike,
                "contract": self.contract, "signal": to_dt(self.signal_min).strftime("%H:%M"),
                "entry_time": to_dt(self.entry_min).strftime("%H:%M"), "exit_time": to_dt(self.exit_min).strftime("%H:%M"),
                "entry": round(self.entry, 2), "exit": round(self.exit, 2), "reason": self.reason, "cost": self.cost,
                "pnl": round(self.pnl, 2), **self.extra}


def close_trade(sid, day, side, strike, key, signal_min, entry_min, entry, v_in, exit_bar: OptBar, exit_px, reason, extra=None) -> Trade:
    c = costs_n(entry, exit_px, v_in, exit_bar.v, day) if sid.startswith("N") else costs(entry, exit_px, v_in, exit_bar.v)
    pnl = (exit_px - entry) * QTY - c["cost"]
    return Trade(sid, day, side, strike, key, signal_min, entry_min, exit_bar.t, entry, exit_px, reason, c["cost"], pnl, extra or {})
