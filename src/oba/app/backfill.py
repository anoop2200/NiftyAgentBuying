"""Startup backfill and late-start recovery (5.9, 6.11, P12).

History comes from the broker (1-minute candles only; 3/30-minute are DERIVED, V3). Completed bars only (causal).
Anything that cannot be rebuilt stays NOT WARM and may not enter. Gaps are reported, never hidden.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from ..data.candles import aggregate
from ..data.schema import Candle

SESSION_MINUTES = 375           # 09:15-15:30


@dataclass
class BackfillReport:
    spot_bars_3m: int = 0
    days_loaded: list[str] = field(default_factory=list)
    gaps: dict[str, int] = field(default_factory=dict)         # day -> missing 1-minute bars
    warm: dict[str, bool] = field(default_factory=dict)         # contract -> warm
    not_warm: list[str] = field(default_factory=list)
    tick_archive_gap: tuple[str, str] | None = None             # window with no recorded raw ticks (late start)
    notes: list[str] = field(default_factory=list)


def expected_minutes(day: date, now: datetime) -> int:
    start = datetime(day.year, day.month, day.day, 9, 15)
    end = datetime(day.year, day.month, day.day, 15, 30)
    stop = min(end, now.replace(second=0, microsecond=0)) if now.date() == day else end
    return max(int((stop - start).total_seconds() // 60), 0)


def find_gaps(c1: list[Candle], day: date, now: datetime) -> int:
    got = {c.start for c in c1 if c.start.date() == day}
    return max(expected_minutes(day, now) - len(got), 0)


def completed_only(c1: list[Candle], now: datetime) -> list[Candle]:
    """Drop the still-forming minute: only bars that closed before `now` (no look-ahead, P8)."""
    cutoff = now.replace(second=0, microsecond=0)
    return [c for c in c1 if c.start + timedelta(minutes=1) <= cutoff]


def derive_completed(c1: list[Candle], tf: int, now: datetime) -> list[Candle]:
    """tf-minute bars whose whole window has closed (or the final partial bar of a finished session)."""
    out = []
    for b in aggregate(c1, tf):
        end = b.start + timedelta(minutes=tf)
        close = b.start.replace(hour=15, minute=30, second=0, microsecond=0)
        if end <= now.replace(second=0, microsecond=0) or (b.partial and now >= close):
            out.append(b)
    return out


def bars_as_tuples(bars: list[Candle], tf: int) -> list[tuple]:
    return [(b.o, b.h, b.l, b.c, b.v, b.start.date().isoformat(), b.start + timedelta(minutes=tf)) for b in bars]


async def backfill(platform, provider, prior_days: list[date], now: datetime, spot_inst: str | None = None) -> BackfillReport:
    """1) index history -> 3m spot bars -> regime ready at the open. 2) per-instance option history -> warm-up replay."""
    rep = BackfillReport()
    spot_inst = spot_inst or platform.spot_inst
    all1: list[Candle] = []
    for d in sorted(prior_days) + [now.date()]:
        s, e = datetime(d.year, d.month, d.day, 9, 15), datetime(d.year, d.month, d.day, 15, 30)
        c1 = completed_only(await provider.fetch_history(spot_inst, 1, s, min(e, now)), now)
        if c1:
            rep.days_loaded.append(d.isoformat())
        g = find_gaps(c1, d, now)
        if g:
            rep.gaps[d.isoformat()] = g
        all1 += c1
    if not all1:
        rep.notes.append("no index history: regime stays UNKNOWN until enough live bars exist")
        return rep
    bars3 = []
    for d in sorted({c.start.date() for c in all1}):
        bars3 += derive_completed([c for c in all1 if c.start.date() == d], 3, now)
    platform.spot_bars = bars3
    platform.spot = all1[-1].c
    rep.spot_bars_3m = len(bars3)
    platform._update_regime(now)
    # option instances: today's history replayed into each instance (no signals are acted on during replay)
    for p in platform.planes.values():
        for key in p.runtime.ensure_instances(platform.spot):
            cname = p.runtime.contract_key(key)
            tf = p.spec.timeframe
            ob: list[Candle] = []
            # prior sessions too: slow indicators (e.g. Klinger, ~110 bars) must be warm at the open, like on the chart
            for d in sorted(prior_days) + [now.date()]:
                s = datetime(d.year, d.month, d.day, 9, 15)
                e = min(datetime(d.year, d.month, d.day, 15, 30), now)
                o1 = completed_only(await provider.fetch_history(cname, 1, s, e), now)
                ob += derive_completed(o1, tf, now) if tf != 1 else o1
            p.runtime.warm_up(key, bars_as_tuples(ob, tf))
            ok = p.runtime.is_warm(key)
            rep.warm[cname] = ok
            if not ok:
                rep.not_warm.append(cname)
    if now.time() > time(9, 20):
        rep.tick_archive_gap = (datetime(now.year, now.month, now.day, 9, 15).isoformat(), now.isoformat())
        rep.notes.append("late start: raw ticks before start are not in the archive (flagged)")
    platform.audit.append("backfill.done", "system", {"days": rep.days_loaded, "gaps": rep.gaps,
                                                      "not_warm": rep.not_warm, "spot_bars_3m": rep.spot_bars_3m})
    return rep
