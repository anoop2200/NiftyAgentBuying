"""Strategy Book backtest on the Dhan history cache, and the spec's validation trades (section 7.3)."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime

import numpy as np

from .execution import OptBar, close_trade, manage_exit, pick_option
from .rules import BOOK, Frame, flip_close, frame_1m, minute, signals, to_dt

# Spec 7.3: strike, entry minute and exit reason must match; prices within Rs 0.05; P&L within Rs 1.
VALIDATION = [
    ("Q4", "2026-10-12", "CE", 22450, "09:18", "09:22", 233.40, 198.39, "SL", -2361),
    ("U1", "2026-10-12", "CE", 22450, "09:18", "09:22", 233.40, 198.39, "SL", -2361),
    ("PB", "2026-10-14", "PE", None, "13:06", "13:48", None, None, "ST_FLIP", -2571),
    ("Q1", "2026-09-29", "CE", 22500, "11:15", "12:22", 210.95, 228.22, "TRAIL_SL", 1038),
    ("Q2", "2026-09-25", "CE", 22950, "14:03", "15:15", 240.25, 266.55, "SQUARE_OFF", 1625),
    ("Q3", "2026-09-25", "CE", 23150, "14:05", "14:09", 148.60, 126.31, "SL", -1534),
    ("Q5", "2026-09-09", "PE", 23750, "09:16", "10:17", 252.25, 249.40, "ST_FLIP", -270),
    ("Q6", "2026-09-24", "PE", 23350, "13:27", "14:36", 240.40, 290.05, "ST_FLIP", 3142),
    ("Q7", "2026-08-19", "PE", 24300, "09:20", "11:53", 214.75, 221.34, "TRAIL_SL", 343),
    ("Q8", "2026-08-12", "CE", 24400, "14:55", "15:15", 152.85, 145.10, "SQUARE_OFF", -589),
]


def opt_bars(candles) -> list[OptBar]:
    return [OptBar(minute(b.start), b.o, b.h, b.l, b.c, float(b.v or 0)) for b in sorted(candles, key=lambda x: x.start)]


def trade_day(m1: Frame, frames: dict, sid: str, day: date, bars_by_key: dict, expiry) -> tuple[object, list[dict]]:
    """The strategy's trade on `day` (or None) plus every signal seen that day with what happened to it."""
    s = BOOK[sid]
    df, sig, st = signals(m1, sid, frames)
    d = (datetime(day.year, day.month, day.day) - datetime(1970, 1, 1)).days
    idx = np.flatnonzero(sig & (df.day == d))
    if s.kind == "first":
        idx = idx[:1]
    seen = []
    lo, hi = s.band
    for i in idx:
        tc = int(df.t[i] + df.tf)
        pick = pick_option(bars_by_key, expiry, s.side, float(df.c[i]), tc, s.target, s.m_range, lo, hi)
        if pick is None:
            seen.append({"signal": to_dt(int(df.t[i])).strftime("%H:%M"), "result": "no option in the premium band"})
            continue
        key, strike, f, px = pick
        bars = bars_by_key[key]
        flip = flip_close(df, st, s.side, bars[f].t)
        j, xp, why = manage_exit(bars, f, px, s.exit, flip)
        t = close_trade(sid, day.isoformat(), s.side, strike, key, int(df.t[i]), bars[f].t, px, bars[f].v, bars[j], xp, why)
        seen.append({"signal": to_dt(int(df.t[i])).strftime("%H:%M"), "result": "traded"})
        return t, seen
    return None, seen


def run(source, days: list[date] | None = None, sids: list[str] | None = None, warm_days: int = 35, log=None) -> dict:
    """Backtest the book over `days` (default: every cached day after the warm-up). Indicators run continuously over the
    whole loaded history, as the spec requires."""
    all_days = source.days()
    if not all_days:
        return {"ok": False, "note": "no history cached"}
    days = days or all_days[min(warm_days, max(len(all_days) - 1, 0)):]
    first = days[0]
    load = [d for d in all_days if d <= days[-1]]
    load = [d for d in load if d >= first] if not load else load[max(0, [i for i, d in enumerate(load) if d >= first][0] - warm_days):]
    spot = []
    for d in load:
        spot += source.spot_bars(d)
    m1 = frame_1m(spot)
    frames: dict = {}
    sids = sids or list(BOOK)
    trades, signals_seen = [], defaultdict(list)
    for d in days:
        ob = source.option_bars(d)
        if not ob:
            continue
        bars = {k: opt_bars(v) for k, v in ob.items()}
        exp = source.expiry_for(d)
        for sid in sids:
            t, seen = trade_day(m1, frames, sid, d, bars, exp)
            if seen:
                signals_seen[sid].append({"day": d.isoformat(), "signals": seen})
            if t is not None:
                trades.append(t.to_dict())
        if log:
            log(d)
    return {"ok": True, "from": days[0].isoformat(), "to": days[-1].isoformat(), "sessions": len(days),
            "warm_from": load[0].isoformat(), "trades": trades, "stats": stats(trades), "signals": dict(signals_seen),
            "validation": validate(trades, {d.isoformat() for d in days}), "built_at": datetime.now().isoformat(timespec="seconds")}


def stats(trades: list[dict]) -> dict:
    out = {}
    for sid in list(BOOK) + ["ALL"]:
        ts = [t for t in trades if sid == "ALL" or t["sid"] == sid]
        pn = [t["pnl"] for t in ts]
        win, loss = [x for x in pn if x > 0], [x for x in pn if x <= 0]
        eq = np.cumsum(pn) if pn else np.zeros(1)
        dd = float(np.max(np.maximum.accumulate(np.r_[0, eq]) - np.r_[0, eq]))
        out[sid] = {"name": BOOK[sid].name if sid in BOOK else "Whole book", "trades": len(ts),
                    "win_rate": round(len(win) / len(ts), 3) if ts else None,
                    "pf": round(sum(win) / -sum(loss), 2) if loss and sum(loss) else None, "net": round(sum(pn), 0),
                    "max_dd": round(-dd, 0), "avg_win": round(float(np.mean(win)), 0) if win else None,
                    "avg_loss": round(float(np.mean(loss)), 0) if loss else None}
    return out


def validate(trades: list[dict], covered: set[str]) -> list[dict]:
    """Compare with the spec's reference trades on the days the cache covers."""
    out = []
    for sid, day, side, strike, t_in, t_out, p_in, p_out, why, pnl in VALIDATION:
        row = {"sid": sid, "name": BOOK[sid].name, "day": day, "expected": {"strike": strike, "entry_time": t_in, "exit_time": t_out,
               "entry": p_in, "exit": p_out, "reason": why, "pnl": pnl}}
        if day not in covered:
            out.append({**row, "status": "NOT COVERED", "note": "day not in the Dhan history cache (or inside the warm-up)"})
            continue
        got = next((t for t in trades if t["sid"] == sid and t["day"] == day), None)
        if got is None:
            out.append({**row, "status": "MISSING", "got": None})
            continue
        checks = {"strike": strike is None or got["strike"] == strike, "entry_time": got["entry_time"] == t_in,
                  "exit_time": got["exit_time"] == t_out, "reason": got["reason"] == why,
                  "prices": p_in is None or (abs(got["entry"] - p_in) <= 0.051 and abs(got["exit"] - p_out) <= 0.051),
                  "pnl": abs(got["pnl"] - pnl) <= 1.0}
        out.append({**row, "got": {k: got[k] for k in ("strike", "entry_time", "exit_time", "entry", "exit", "reason", "pnl")},
                    "checks": checks, "status": "MATCH" if all(checks.values()) else "DIFFERS"})
    return out
