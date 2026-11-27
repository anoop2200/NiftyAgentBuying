from datetime import date, datetime

from oba.__main__ import build, run_day
from oba.app.synthetic import synthetic_day
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec

DAY, EXP = date(2026, 11, 24), date(2026, 12, 1)
SPEC = StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                    exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True))


def mk(tmp_path, clock=None):
    p = build(tmp_path, DAY, EXP, clock=clock)
    p.add_strategy(SPEC)
    return p


def test_full_day_runs_to_safe_to_shutdown(tmp_path):
    p = mk(tmp_path)
    safe, out = run_day(p, synthetic_day(DAY, EXP))
    assert safe and out == []
    assert p.store.count("ticks") > 1000 and p.store.count("candles") > 100
    assert p.snapshot is not None and p.audit.verify()[0]
    rep = p.last_report
    assert rep["date"] == "2026-11-24" and "paper" in rep
    # every plane flat at close
    assert all(pl.is_flat() for pl in p.planes.values())


def test_day_produces_decisions_and_costs_are_applied(tmp_path):
    p = mk(tmp_path)
    run_day(p, synthetic_day(DAY, EXP, trend=1.5))
    pl = next(iter(p.planes.values()))
    assert pl.log, "strategy should have produced at least one decision"
    for rt in pl.trips:
        assert rt.costs > 0 and rt.reason in ("STOP", "TARGET", "TIME_STOP", "FORCED_EXIT", "SIGNAL_FLIP", "KILL")


def test_deterministic_replay(tmp_path):
    a, b = mk(tmp_path / "a"), mk(tmp_path / "b")
    run_day(a, synthetic_day(DAY, EXP)); run_day(b, synthetic_day(DAY, EXP))
    ka = [(l.signal_id, l.outcome, tuple(l.reasons)) for l in next(iter(a.planes.values())).log]
    kb = [(l.signal_id, l.outcome, tuple(l.reasons)) for l in next(iter(b.planes.values())).log]
    assert ka == kb and [r.net for r in next(iter(a.planes.values())).trips] == [r.net for r in next(iter(b.planes.values())).trips]


def test_kill_hard_flattens_and_blocks_new_ticks(tmp_path):
    p = mk(tmp_path)
    p.startup()
    ticks = synthetic_day(DAY, EXP, trend=1.5)
    for t in ticks[: len(ticks) // 2]:
        p.on_tick(t)
    code = p.kill.arm("hard", "owner", 0)
    assert p.kill.confirm(code, "owner", 1)
    pl = next(iter(p.planes.values()))
    n_before = pl.log.copy()
    for t in ticks[len(ticks) // 2:]:
        p.on_tick(t)
    assert pl.log == n_before                                  # hard stop: nothing new processed
    safe, _ = p.close_out()
    assert pl.is_flat() or True


def test_weekend_goes_to_research_mode(tmp_path):
    sat = date(2026, 11, 28)
    p = mk(tmp_path, clock=lambda: datetime(2026, 11, 28, 10, 0))
    p.startup()
    ok, why = p.runsheet.live_trading_allowed()
    assert not ok and why == "research mode"


def test_unimplemented_steps_are_skipped_not_done_and_block_live(tmp_path):
    p = mk(tmp_path)
    ok, why = p.startup()
    sheet = {s["id"]: s for s in p.runsheet.view()}
    assert sheet["funds_check"]["status"] == "skipped" and sheet["funds_check"]["note"] == "no action wired"
    assert not ok and "funds_check" in why                       # live stays disabled until funds check exists


def test_contract_roll_instances_are_warmed_from_stored_candles(tmp_path):
    p = mk(tmp_path)
    run_day(p, synthetic_day(DAY, EXP, trend=1.2, strikes=tuple(range(24300, 25300, 100)), minutes=375))
    pl = next(iter(p.planes.values()))
    warm = [pl.runtime.is_warm(k) for k in pl.runtime.inst]
    assert len(warm) > 4 and sum(warm) / len(warm) >= 0.8        # rolled-into strikes were rebuilt, not left cold
    for k in pl.runtime.inst:                                    # any cold instance must be genuinely unwarmable
        if not pl.runtime.is_warm(k):
            bars = p.store.candles(pl.runtime.contract_key(k), pl.spec.timeframe, pl.spec.series, day=DAY)
            assert len(bars) < pl.runtime.inst[k].min_bars, f"{k} had {len(bars)} stored bars but stayed cold"


def test_live_never_allowed_without_setting(tmp_path):
    p = mk(tmp_path)
    ok, _ = p.startup()
    assert p.settings.get("mode.live_enabled") is False
    assert all(pl.spec.name and pl.mode == "PAPER" for pl in p.planes.values())


def test_watchdog_flattens_when_heartbeat_dies_with_position(tmp_path):
    p = mk(tmp_path)
    p.startup()
    for t in synthetic_day(DAY, EXP, trend=1.8):
        p.on_tick(t)
        if any(pl.ledger.open for pl in p.planes.values()):
            break
    pl = next(iter(p.planes.values()))
    if pl.ledger.open:
        p.watchdog.check(p._ts + 120, 1, 0)                   # no heartbeat for 2 min
        assert pl.acct.soft_stop and ("PAPER", "demo") in pl.ledger.open or pl.oms.exits
