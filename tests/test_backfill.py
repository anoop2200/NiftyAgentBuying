import asyncio
from datetime import date, datetime, timedelta

from oba.__main__ import build
from oba.app.backfill import completed_only, derive_completed, expected_minutes, find_gaps
from oba.app.synthetic import synthetic_day
from oba.data.replay import ReplayProvider
from oba.data.schema import Candle
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec

D1, D2, EXP = date(2026, 11, 23), date(2026, 11, 24), date(2026, 12, 1)
SPEC = StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                    exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True))


def _c(start, n):
    return [Candle("X", 1, start + timedelta(minutes=i), 1, 2, 0.5, 1.5, 1, closed=True) for i in range(n)]


def test_completed_only_drops_forming_minute_and_derives_causally():
    t0 = datetime(2026, 11, 24, 9, 15)
    c = _c(t0, 20)
    now = t0 + timedelta(minutes=10, seconds=30)            # 09:25:30 -> 09:25 minute still forming
    done = completed_only(c, now)
    assert done[-1].start == t0 + timedelta(minutes=9)
    b3 = derive_completed(done, 3, now)
    assert b3[-1].start == t0 + timedelta(minutes=6)        # 09:21-09:24 bar closed; 09:24-09:27 not yet


def test_gap_detection():
    t0 = datetime(2026, 11, 24, 9, 15)
    c = _c(t0, 30)
    del c[5:8]
    assert expected_minutes(D2, t0 + timedelta(minutes=30)) == 30
    assert find_gaps(c, D2, t0 + timedelta(minutes=30)) == 3


def test_late_start_backfill_makes_regime_and_instances_ready(tmp_path):
    wide = tuple(range(24300, 25100, 100))
    full1 = synthetic_day(D1, EXP, seed=1, minutes=375, strikes=wide)
    full2 = synthetic_day(D2, EXP, seed=2, minutes=375, strikes=wide)
    now = datetime(2026, 11, 24, 12, 0)                      # late start at noon
    prov = ReplayProvider(full1 + [t for t in full2 if t.ts_exch < now])
    p = build(tmp_path, D2, EXP, clock=lambda: now)
    p.add_strategy(SPEC)
    p.startup()
    assert p.snapshot is None
    rep = asyncio.run(p.backfill(prov, [D1], now))
    assert rep.spot_bars_3m > 100 and p.snapshot is not None          # ~2 days of 3m bars
    assert p.snapshot.data_quality > 0.55 and not p.snapshot.unknown
    pl = next(iter(p.planes.values()))
    assert rep.warm and all(rep.warm.values()) and not rep.not_warm      # instances warmed by replay
    assert rep.tick_archive_gap is not None and any("late start" in n for n in rep.notes)
    assert not rep.gaps                                                  # synthetic data is gapless
    assert p.audit.rows("backfill.done")


def test_without_history_instances_stay_not_warm_and_cannot_enter(tmp_path):
    now = datetime(2026, 11, 24, 10, 0)
    p = build(tmp_path, D2, EXP, clock=lambda: now)
    p.add_strategy(SPEC)
    p.startup()
    rep = asyncio.run(p.backfill(ReplayProvider([]), [D1], now))
    assert rep.spot_bars_3m == 0 and p.snapshot is None and any("regime stays UNKNOWN" in n for n in rep.notes)
    pl = next(iter(p.planes.values()))
    assert not any(pl.runtime.is_warm(k) for k in pl.runtime.inst)


def test_no_lookahead_backfill_excludes_future_bars(tmp_path):
    now = datetime(2026, 11, 24, 11, 0)
    prov = ReplayProvider(synthetic_day(D2, EXP, seed=2))            # contains the WHOLE day, including the future
    p = build(tmp_path, D2, EXP, clock=lambda: now)
    p.add_strategy(SPEC)
    asyncio.run(p.backfill(prov, [], now))
    assert max(b.start for b in p.spot_bars) + timedelta(minutes=3) <= now
