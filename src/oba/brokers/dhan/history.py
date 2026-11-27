"""Dhan history -> canonical 1-minute Candles; implements `fetch_history` of the MarketDataProvider port for backfill.

Verified against the live API on 2026-11-24 (smoke test):
- date-only from/to returns the whole session (an explicit '09:15:00' start drops the 09:15 bar);
- bar timestamps are UTC epoch of the bar START (09:15 IST = first bar); index bars carry non-zero volume;
- option history exists for LISTED contracts, with open_interest when oi=True;
- option series run to 15:39 (post-close bars): they are dropped here, session ends 15:30;
- TODAY's session was empty after hours (re-test in market hours): callers must treat a missing today as a gap.
"""
from __future__ import annotations

import time as _time

import asyncio
from datetime import datetime, time, timedelta, timezone

from ...data.schema import Candle
from .client import DhanClient, DhanError

IST = timezone(timedelta(hours=5, minutes=30))
SESSION_START, SESSION_END = time(9, 15), time(15, 30)
INDEX_SEC = {"NIFTY": ("13", "IDX_I", "INDEX")}


def _ist(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, IST).replace(tzinfo=None)


def candles_from_intraday(inst: str, r: dict) -> list[Candle]:
    """Parallel arrays -> Candles. Skips bars outside 09:15-15:30 and tolerates a missing open_interest array."""
    ts = r.get("timestamp") or []
    oi = r.get("open_interest") or []
    out: list[Candle] = []
    for i, e in enumerate(ts):
        t = _ist(e)
        if not (SESSION_START <= t.time() < SESSION_END):
            continue
        out.append(Candle(inst, 1, t, float(r["open"][i]), float(r["high"][i]), float(r["low"][i]), float(r["close"][i]),
                          int(r["volume"][i]), int(oi[i]) if i < len(oi) else 0, "trade", False, True))
    return sorted(out, key=lambda c: c.start)


class DhanHistory:
    """Backfill source. `contract_to_sid` maps our contract keys (NIFTY-YYYYMMDD-STRIKE-CE) to Dhan security ids."""

    def __init__(self, client: DhanClient, contract_to_sid: dict[str, str]):
        self.c, self.map = client, contract_to_sid
        self.last_error = ""

    def _resolve(self, inst: str) -> tuple[str, str, str] | None:
        if inst in INDEX_SEC:
            return INDEX_SEC[inst]
        sid = self.map.get(inst)
        return (sid, "NSE_FNO", "OPTIDX") if sid else None

    def fetch_sync(self, inst: str, tf: int, start: datetime, end: datetime) -> list[Candle]:
        if tf != 1:
            raise ValueError("backfill uses 1-minute bars; other timeframes are derived (V3)")
        spec = self._resolve(inst)
        if spec is None:
            return []                                   # unknown contract: stays NOT WARM, reported by backfill
        sec, seg, instr = spec
        out: list[Candle] = []
        d = start.date()
        while d <= end.date():                          # one session per call, date-only range (keeps the 09:15 bar)
            if d.weekday() < 5:
                for attempt in range(3):               # transient 429/5xx/timeouts are retried; a persistent failure is a gap
                    try:
                        r = self.c.intraday(sec, seg, instr, 1, d.isoformat(), (d + timedelta(days=1)).isoformat(),
                                            oi=instr == "OPTIDX")
                        out += candles_from_intraday(inst, r)
                        break
                    except DhanError as e:
                        self.last_error = f"{inst} {d}: HTTP {e.status}"
                    except Exception as e:             # network timeout etc.
                        self.last_error = f"{inst} {d}: {type(e).__name__}"
                    _time.sleep(1.5 * (attempt + 1))
            d += timedelta(days=1)
        return [c for c in out if start <= c.start < end]

    async def fetch_history(self, inst, tf, start, end) -> list[Candle]:
        return await asyncio.to_thread(self.fetch_sync, inst, tf, start, end)

    # remaining MarketDataProvider members are served by the live feed/collector, not history
    async def connect(self) -> None: ...
    async def subscribe(self, insts) -> None: ...
    async def unsubscribe(self, insts) -> None: ...
    async def fetch_instrument_master(self) -> list[dict]: return []
    def health(self) -> dict: return {"source": "dhan-history"}
