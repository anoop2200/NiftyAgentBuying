"""Historical data for the backtester: a Parquet cache (one file per day) read WITHOUT the platform's DuckDB file
(the Lab worker is another process and cannot open the platform's database).

File `<dir>/<YYYY-MM-DD>.parquet`: columns inst, start, o, h, l, c, v, oi  (1-minute bars, session 09:15-15:29).
inst = "NIFTY" for the index, or a contract key "NIFTY-YYYYMMDD-STRIKE-CE|PE". Writers: our own close-out (recorded data),
Dhan history for listed contracts (verified), Dhan rolling expired options (shape UNVERIFIED, see rolling.py).
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from pathlib import Path

import duckdb

from ..data.schema import Candle

KEY = re.compile(r"^NIFTY-(\d{8})-(\d+)-(CE|PE)$")
SPOT = "NIFTY"
# DATA PROVENANCE (owner rule: backtests use Dhan data ONLY): every cache file is tagged with where its bars came from and
# the reader refuses anything else. "test-fixture" exists solely so unit tests can run offline; production never allows it.
DHAN_SOURCES = {"dhan-intraday", "dhan-rolling"}
TAG = b"oba_source"


class ForeignDataError(Exception):
    pass


def write_day(cache_dir: str | Path, day: date, bars: list[Candle], source: str) -> int:
    """Persist one day of 1-minute bars (index + options) to the cache. Returns rows written."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    if not set(source.split("+")) <= DHAN_SOURCES | {"test-fixture"}:      # "a+b" = merged contributions, each must be allowed
        raise ForeignDataError(f"refusing to cache data from unknown source {source!r}")
    rows = [b for b in bars if b.tf == 1 and b.start.date() == day]
    if not rows:
        return 0
    t = pa.table({"inst": [b.inst for b in rows], "start": [b.start for b in rows], "o": [b.o for b in rows],
                  "h": [b.h for b in rows], "l": [b.l for b in rows], "c": [b.c for b in rows],
                  "v": [int(b.v) for b in rows], "oi": [int(b.oi) for b in rows]})
    t = t.replace_schema_metadata({TAG: source.encode()})
    d = Path(cache_dir)
    d.mkdir(parents=True, exist_ok=True)
    pq.write_table(t, d / f"{day.isoformat()}.parquet")
    return len(rows)


def merge_day(cache_dir: str | Path, day: date, bars: list[Candle], source: str) -> int:
    """Add bars from one Dhan source to a day's file (index from intraday + options from rolling). The file's tag lists
    every source that contributed, so provenance stays auditable."""
    import pyarrow.parquet as pq
    p = Path(cache_dir) / f"{day.isoformat()}.parquet"
    have: dict[tuple, Candle] = {}
    tags = {source}
    if p.exists():
        meta = pq.read_schema(p).metadata or {}
        tags |= set(meta.get(TAG, b"").decode().split("+"))
        for inst, bs in ParquetSource(cache_dir, allow_fixture="test-fixture" in tags)._load(day).items():
            for b in bs:
                have[(b.inst, b.start)] = b
    for b in bars:
        have[(b.inst, b.start)] = b
    return write_day(cache_dir, day, sorted(have.values(), key=lambda c: (c.inst, c.start)), "+".join(sorted(tags)))


class ParquetSource:
    """Read-only view over the cache. Everything is loaded per day on demand. Refuses non-Dhan data."""

    def __init__(self, cache_dir: str | Path, allow_fixture: bool = False):
        self.dir = Path(cache_dir)
        self.allow_fixture = allow_fixture
        self._con = duckdb.connect(":memory:")
        self._cache: dict[date, dict[str, list[Candle]]] = {}

    def days(self) -> list[date]:
        return sorted(date.fromisoformat(p.stem) for p in self.dir.glob("*.parquet")) if self.dir.exists() else []

    def sources(self, day: date) -> set[str]:
        import pyarrow.parquet as pq
        meta = pq.read_schema(self.dir / f"{day.isoformat()}.parquet").metadata or {}
        return set(meta.get(TAG, b"").decode().split("+")) - {""}

    def _check(self, day: date) -> None:
        ok = DHAN_SOURCES | ({"test-fixture"} if self.allow_fixture else set())
        src = self.sources(day)
        if not src or not src <= ok:
            raise ForeignDataError(f"{day}: cache file source {sorted(src) or 'untagged'} is not Dhan data; backtests use Dhan only")

    def _load(self, day: date) -> dict[str, list[Candle]]:
        if day in self._cache:
            return self._cache[day]
        p = self.dir / f"{day.isoformat()}.parquet"
        out: dict[str, list[Candle]] = {}
        if p.exists():
            self._check(day)
            for inst, start, o, h, l, c, v, oi in self._con.execute(
                    f"SELECT inst,start,o,h,l,c,v,oi FROM read_parquet('{p.as_posix()}') ORDER BY inst,start").fetchall():
                out.setdefault(inst, []).append(Candle(inst, 1, start, o, h, l, c, v, oi, "trade", False, True))
        self._cache = {day: out}                       # keep one day in memory
        return out

    def spot_bars(self, day: date) -> list[Candle]:
        return self._load(day).get(SPOT, [])

    def option_bars(self, day: date) -> dict[str, list[Candle]]:
        return {k: v for k, v in self._load(day).items() if KEY.match(k)}

    def expiries(self) -> list[date]:
        seen: set[date] = set()
        for d in self.days():
            for k in self.option_bars(d):
                seen.add(datetime.strptime(KEY.match(k).group(1), "%Y%m%d").date())
        return sorted(seen)

    def expiry_for(self, day: date) -> date | None:
        ex = {datetime.strptime(KEY.match(k).group(1), "%Y%m%d").date() for k in self.option_bars(day)}
        ex = {e for e in ex if e >= day}
        return min(ex) if ex else None

    def coverage(self) -> dict:
        ds = self.days()
        srcs: set[str] = set()
        for d in ds:
            srcs |= self.sources(d)
        return {"days": len(ds), "first": ds[0].isoformat() if ds else None, "last": ds[-1].isoformat() if ds else None,
                "days_with_options": sum(1 for d in ds if self.option_bars(d)), "sources": sorted(srcs)}


def rebuild_fixed_strikes(series: list[dict], expiry) -> dict[str, list[Candle]]:
    """O11: rolling data gives bars for RELATIVE strikes (ATM, ATM+1 ...); the strike that is "ATM" changes as spot moves.
    A fixed-strike series is rebuilt by re-indexing every bar on the strike value it reports. Gaps appear when spot has
    moved out of the requested window: they are left as gaps, never interpolated.

    series items: {"right": "CE"|"PE", "timestamp": [epoch...], "open"/"high"/"low"/"close"/"volume"/"oi": [...], "strike": [...]}
    """
    from ..brokers.dhan.history import _ist
    out: dict[str, dict[datetime, Candle]] = {}
    for s in series:
        n = len(s["timestamp"])
        for i in range(n):
            k = int(round(float(s["strike"][i])))
            t = _ist(s["timestamp"][i])
            if not (time(9, 15) <= t.time() < time(15, 30)):               # Dhan option series run to 15:39: drop post-close bars
                continue
            exp = expiry(t.date()) if callable(expiry) else expiry          # per-day expiry for multi-day rolling data
            inst = f"NIFTY-{exp:%Y%m%d}-{k}-{s['right']}"
            oi = s.get("oi") or []
            out.setdefault(inst, {})[t] = Candle(inst, 1, t, float(s["open"][i]), float(s["high"][i]), float(s["low"][i]),
                                                 float(s["close"][i]), int(s["volume"][i]), int(oi[i]) if i < len(oi) else 0,
                                                 "trade", False, True)
    return {k: sorted(v.values(), key=lambda c: c.start) for k, v in out.items()}
