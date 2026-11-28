"""Strategy Book paper trading inside the live platform.

Fed with the platform's closed 1-minute candles (NIFTY index + options). It applies EXACTLY the backtest rules, so a paper
day can be compared trade for trade with a backtest of the same day:
  * signals on closed index candles (U1/PB: first fresh signal, retried; Q: first qualifying candle only);
  * the option is chosen by the open of the first 1-minute option bar at/after the signal candle's close (up to 3 min
    later), so the choice waits until those bars are complete (about 5 minutes) and then fills at that historical open;
    exits are then replayed from that bar onward. Paper P&L therefore equals the backtest; a real order would be a
    market buy at the start of the entry minute instead;
  * exits on 1-minute option bars in the spec's order (square-off, flip, gap through stop, stop, then trail update).
Paper only: nothing here can place an order. 1 lot (65), each strategy independent, one trade per strategy per day.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

from .execution import ExitState, OptBar, close_trade, option_key, pick_option
from .rules import BOOK, EXIT_TEXT, SESSION_START, Frame, complete, flip_close, flip_from, minute, signals, to_dt

log = logging.getLogger("oba.book")
SETTLE = 5          # minutes after the signal candle's close before the option is chosen (all bars it may use are closed)


class BookPlane:
    def __init__(self, *, spot_inst: str, expiry: date, out_dir, kv_get, kv_set, audit=None, sids=None,
                 history_bars=None, today: date | None = None, warm_days: int = 35):
        self.spot_inst, self.expiry, self.audit = spot_inst, expiry, audit
        self.kv_get, self.kv_set = kv_get, kv_set
        self.dir = Path(out_dir)
        self.sids = list(sids or BOOK)
        self.today = today or date.today()
        self.warm_days = warm_days
        self._m1: dict[int, tuple] = {}                       # epoch minute -> (o,h,l,c), index, warm history + today
        for b in history_bars or []:
            self._add_index(minute(b.start), b.o, b.h, b.l, b.c)
        self.opt: dict[str, dict[int, OptBar]] = {}          # contract -> start minute -> bar (today)
        self.last_index_min: int | None = None
        self._frames_at: int | None = None
        self._frames: dict = {}
        self.errors = 0
        st = self.kv_get(self._kv()) or {}
        self.state: dict[str, dict] = {s: st.get(s) or {"done": False, "pending": None, "pos": None, "signals": []} for s in self.sids}
        self.trades: list[dict] = st.get("_trades", [])

    # ------------------------------------------------------------------ state
    def _kv(self) -> str:
        return f"book:{self.today.isoformat()}"

    def _save(self) -> None:
        self.kv_set(self._kv(), {**self.state, "_trades": self.trades})

    def _add_index(self, m: int, o, h, l, c) -> None:
        if SESSION_START <= m % 1440 < 930:
            self._m1[m] = (o, h, l, c)

    def _m1_frame(self) -> Frame:
        ks = sorted(self._m1)
        lo = ks[-1] - 1440 * (self.warm_days * 7 // 5 + 2) if ks else 0     # ~warm_days trading days of history
        ks = [k for k in ks if k >= lo]
        a = np.array([self._m1[k] for k in ks], float).reshape(-1, 4)
        return Frame(1, np.array(ks, np.int64), a[:, 0], a[:, 1], a[:, 2], a[:, 3])

    # ------------------------------------------------------------------ input
    def on_candles(self, candles, *, kill_soft: bool = False, kill_hard: bool = False) -> None:
        """Closed candles from the platform, in any order. Index first, then options (within one call)."""
        try:
            idx = sorted((c for c in candles if c.inst == self.spot_inst and c.tf == 1 and c.series == "trade" and c.closed),
                         key=lambda c: c.start)
            opts = sorted((c for c in candles if c.inst != self.spot_inst and c.tf == 1 and c.series == "trade" and c.closed),
                          key=lambda c: c.start)
            for c in opts:
                self.opt.setdefault(c.inst, {})[minute(c.start)] = OptBar(minute(c.start), c.o, c.h, c.l, c.c, float(c.v or 0))
            for c in idx:
                m = minute(c.start)
                if c.start.date() != self.today:
                    continue
                self._add_index(m, c.o, c.h, c.l, c.c)
                self.last_index_min = max(self.last_index_min or m, m)
                self._on_index_close(m + 1, kill_soft)
            self._manage(kill_hard)
            self._save()
        except Exception as e:                                   # paper research must never break the trading loop
            self.errors += 1
            log.exception("book error: %s", e)

    # ------------------------------------------------------------------ signals
    def _on_index_close(self, now_min: int, kill_soft: bool) -> None:
        if self._frames_at != now_min:
            self._frames, self._frames_at = {}, now_min
        m1 = None
        for sid in self.sids:
            s, st = BOOK[sid], self.state[sid]
            if (now_min % 1440 - SESSION_START) % s.tf:
                continue                                         # no candle of this chart closed now
            m1 = m1 if m1 is not None else self._m1_frame()
            df, sig, stdir = signals(m1, sid, self._frames)
            if not len(df) or int(df.t[-1] + df.tf) != now_min:
                continue
            pos = st["pos"]
            if pos and pos["exit"]["flip_min"] is None:
                f = flip_close(df, stdir, s.side, flip_from(sid, pos.get("tc", pos["entry_min"]), pos["entry_min"]))
                if f is not None:
                    pos["exit"]["flip_min"] = f
            if st["done"] or st["pending"] or pos:
                continue
            today = df.day == now_min // 1440
            hits = np.flatnonzero(sig & today)
            if s.kind == "first":
                if not len(hits):
                    continue
                if hits[0] != len(df) - 1:                     # an earlier candle qualified (we were not running then)
                    st["done"] = True
                    st["signals"].append({"time": to_dt(int(df.t[hits[0]])).strftime("%H:%M"), "result": "missed (platform not running)"})
                    continue
            elif not len(hits) or hits[-1] != len(df) - 1:
                continue
            t0 = int(df.t[-1])
            if kill_soft:
                st["signals"].append({"time": to_dt(t0).strftime("%H:%M"), "result": "kill switch on: not taken"})
                if s.kind == "first":
                    st["done"] = True
                continue
            st["pending"] = {"signal_min": t0, "tc": now_min, "index_close": float(df.c[-1])}
            st["signals"].append({"time": to_dt(t0).strftime("%H:%M"), "result": "choosing option"})
            self._audit("book.signal", {"sid": sid, "time": to_dt(t0).strftime("%H:%M"), "index": float(df.c[-1])})

    # ------------------------------------------------------------------ entries and exits
    def _bars(self, key: str) -> list[OptBar]:
        return [b for _, b in sorted(self.opt.get(key, {}).items())]

    def _manage(self, kill_hard: bool) -> None:
        now = self.last_index_min + 1 if self.last_index_min is not None else None
        for sid in self.sids:
            s, st = BOOK[sid], self.state[sid]
            p = st["pending"]
            if p and now is not None and now >= p["tc"] + SETTLE:
                st["pending"] = None
                keys = {k for k in self.opt if k.startswith(f"NIFTY-{self.expiry:%Y%m%d}-")}
                lo, hi = s.band
                pick = pick_option({k: self._bars(k) for k in keys}, self.expiry, s.side, p["index_close"], p["tc"], s.target,
                                   s.m_range, lo, hi)
                sg = st["signals"][-1] if st["signals"] else {}
                if pick is None:
                    sg["result"] = "no option in the premium band" + ("" if s.kind == "first" else ": waits for the next fresh signal")
                    if s.kind == "first":
                        st["done"] = True
                    continue
                key, strike, f, px = pick
                bar = self._bars(key)[f]
                st["done"] = True
                sg["result"] = f"bought {strike} {s.side} at {px:.2f}"
                st["pos"] = {"key": key, "strike": strike, "entry": px, "entry_min": bar.t, "v_in": bar.v,
                             "signal_min": p["signal_min"], "tc": p["tc"], "next_min": bar.t, "exit": ExitState(px, s.exit).to_dict()}
                self._audit("book.entry", {"sid": sid, "contract": key, "price": px, "time": to_dt(bar.t).strftime("%H:%M")})
                self._flip_since_entry(sid, st["pos"], now)
            pos = st["pos"]
            if pos:
                ex = ExitState(**pos["exit"])
                for b in self._bars(pos["key"]):
                    if b.t < pos["next_min"]:
                        continue
                    r = ex.on_bar(b, kill=kill_hard)
                    pos["next_min"] = b.t + 1
                    pos["last_bar"] = {"t": b.t, "o": b.o, "c": b.c, "v": b.v}
                    if r is not None:
                        self._close(sid, pos, b, *r)
                        break
                else:
                    pos["exit"] = ex.to_dict()

    def _flip_since_entry(self, sid: str, pos: dict, now: int) -> None:
        """The entry is filled a few minutes after its bar (SETTLE): a Supertrend flip on a candle that closed in between
        must still count, as it does in the backtest."""
        s = BOOK[sid]
        df, _, stdir = signals(self._m1_frame(), sid, {})
        k = len(complete(df, now))
        f = flip_close(complete(df, now), stdir[:k], s.side, flip_from(sid, pos.get("tc", pos["entry_min"]), pos["entry_min"]))
        if f is not None:
            pos["exit"]["flip_min"] = f

    def flatten(self, reason: str = "KILL") -> None:
        """Hard kill: close every paper position at its option's last price."""
        for sid in self.sids:
            pos = self.state[sid]["pos"]
            bars = self._bars(pos["key"]) if pos else []
            if bars:
                b = bars[-1]
                self._close(sid, pos, OptBar(b.t, b.c, b.c, b.c, b.c, b.v), b.c, reason)
        self._save()

    def warm_from_store(self, store) -> None:
        """After a restart: today's index and option bars already recorded by the platform."""
        for c in store.candle_objs(self.spot_inst, 1, self.today):
            self._add_index(minute(c.start), c.o, c.h, c.l, c.c)
        for inst in store.instruments_on(self.today):
            if inst != self.spot_inst:
                for c in store.candle_objs(inst, 1, self.today):
                    self.opt.setdefault(inst, {})[minute(c.start)] = OptBar(minute(c.start), c.o, c.h, c.l, c.c, float(c.v or 0))
        today = [m for m in self._m1 if m // 1440 == (minute(datetime(self.today.year, self.today.month, self.today.day)) // 1440)]
        if today:
            self.last_index_min = max(today)

    def _close(self, sid: str, pos: dict, bar: OptBar, px: float, reason: str) -> None:
        s = BOOK[sid]
        t = close_trade(sid, self.today.isoformat(), s.side, pos["strike"], pos["key"], pos["signal_min"], pos["entry_min"],
                        pos["entry"], pos["v_in"], bar, px, reason, {"plane": "BOOK-PAPER"})
        d = t.to_dict()
        self.trades.append(d)
        self.state[sid]["pos"] = None
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / "paper_trades.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(d) + "\n")
        self._audit("book.exit", {"sid": sid, "contract": pos["key"], "price": px, "reason": reason, "pnl": d["pnl"]})

    def close_day(self) -> None:
        """End of session: a position whose option never printed a 15:15 bar exits at its last bar's open ("END", as the
        backtest does)."""
        for sid in self.sids:
            pos = self.state[sid]["pos"]
            if pos:
                bars = self._bars(pos["key"])
                if bars:
                    self._close(sid, pos, bars[-1], bars[-1].o, "END")
        self._save()

    def _audit(self, kind: str, payload: dict) -> None:
        if self.audit is not None:
            self.audit.append(kind, "book", payload)

    # ------------------------------------------------------------------ read model
    def view(self) -> dict:
        rows = []
        for sid in self.sids:
            s, st = BOOK[sid], self.state[sid]
            pos = st["pos"]
            done = next((t for t in reversed(self.trades) if t["sid"] == sid), None)
            status = ("in position" if pos else "choosing option" if st["pending"] else
                      "traded today" if done else "done for today" if st["done"] else "watching")
            mark = (pos.get("last_bar") or {}).get("c") if pos else None
            rows.append({"sid": sid, "name": s.name, "label": s.label, "set": "Parallel" if sid.startswith("N") else "Book", "chart": f"{s.tf}m", "side": s.side, "target": s.target,
                         "exit_profile": s.exit, "exit_text": EXIT_TEXT[s.exit], "summary": s.summary, "status": status,
                         "signals": st["signals"][-5:],
                         "position": None if not pos else {"contract": pos["key"], "strike": pos["strike"], "entry": pos["entry"],
                                                           "entry_time": to_dt(pos["entry_min"]).strftime("%H:%M"),
                                                           "stop": round(pos["exit"]["stop"], 2), "peak": pos["exit"]["peak"],
                                                           "trailing": pos["exit"]["armed"], "mark": mark,
                                                           "upnl": round((mark - pos["entry"]) * 65, 0) if mark else None},
                         "trade": done})
        pn = [t["pnl"] for t in self.trades]
        return {"day": self.today.isoformat(), "strategies": rows, "trades": self.trades, "errors": self.errors,
                "totals": {"pnl": round(sum(pn), 2), "trades": len(pn), "wins": sum(1 for x in pn if x > 0),
                           "open": sum(1 for r in rows if r["position"])}}


def history_for(hist_dir, today: date, days: int = 35, spot: str = "NIFTY") -> list:
    """Index 1-minute bars of the last `days` cached sessions before today (warm-up)."""
    from ..backtest.sources import ParquetSource
    try:
        src = ParquetSource(hist_dir)
        ds = [d for d in src.days() if d < today][-days:]
        out = []
        for d in ds:
            out += src.spot_bars(d)
        return out
    except Exception as e:
        log.warning("book warm-up history unavailable: %s", e)
        return []
