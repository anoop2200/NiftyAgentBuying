"""ML step 1: triple-barrier labels (adverse-first, gaps, time barrier) and point-in-time features."""
from datetime import datetime, time, timedelta

from oba.data.schema import Candle
from oba.ml.dataset import LabelConfig, premium_features, spot_features, summarize, triple_barrier

CFG = LabelConfig(min_half_spread=0.0, spread_pct=0.0)          # no spread: exact arithmetic
T0 = datetime(2026, 11, 24, 10, 0)


def bars(ohlc, start=T0, inst="X"):
    return [Candle(inst, 1, start + timedelta(minutes=i), o, h, l, c, 100, 1000 + i) for i, (o, h, l, c) in enumerate(ohlc)]


def test_target_hit():
    r = triple_barrier(bars([(100, 101, 99, 100), (100, 121, 99, 120)]), 0, 90, 120, time(15, 10), CFG)
    assert r["outcome"] == "TARGET" and r["r_net"] == 2.0 and r["hold_min"] == 1


def test_bar_touching_both_is_a_stop():
    r = triple_barrier(bars([(100, 101, 99, 100), (100, 125, 89, 110)]), 0, 90, 120, time(15, 10), CFG)
    assert r["outcome"] == "STOP" and r["r_net"] == -1.0


def test_gap_through_stop_fills_at_open():
    r = triple_barrier(bars([(100, 101, 99, 100), (85, 86, 80, 82)]), 0, 90, 120, time(15, 10), CFG)
    assert r["outcome"] == "STOP" and r["exit_px"] == 85 and r["r_net"] == -1.5


def test_time_barrier_and_mfe_mae():
    b = bars([(100, 104, 97, 100), (100, 106, 98, 103), (103, 104, 102, 103)], start=datetime(2026, 11, 24, 15, 8))
    r = triple_barrier(b, 0, 90, 130, time(15, 10), CFG)
    assert r["outcome"] == "TIME" and r["exit_px"] == 103 and r["r_net"] == 0.3
    assert r["mfe_r"] == 0.6 and r["mae_r"] == 0.3


def test_stop_above_entry_is_invalid_not_labelled():
    r = triple_barrier(bars([(100, 101, 99, 100)]), 0, 100.5, 120, time(15, 10), CFG)
    assert r["outcome"] == "INVALID" and r["r_net"] is None


def test_spread_costs_r():
    cfg = LabelConfig(min_half_spread=0.5, spread_pct=0.0)
    r = triple_barrier(bars([(100, 101, 99, 100), (100, 101, 89, 95)]), 0, 90, None, time(15, 10), cfg)
    assert r["entry_ask"] == 100.5 and abs(r["r_net"] - (89.5 - 100.5) / 10.5) < 1e-3       # stop sells at the bid


def test_features_ignore_the_future():
    c1 = bars([(100 + i, 101 + i, 99 + i, 100 + i) for i in range(60)])
    upto = T0 + timedelta(minutes=30)
    tf = [b for b in c1 if b.start < upto]
    a = premium_features(tf, c1, upto)
    future = c1[:30] + bars([(500, 900, 1, 700)] * 30, start=upto)   # wildly different bars AFTER the signal
    assert premium_features(tf, future, upto) == a
    s1 = bars([(20000 + i, 20001 + i, 19999 + i, 20000 + i) for i in range(60)], inst="NIFTY")
    s2 = s1[:30] + bars([(1, 2, 0.5, 1)] * 30, start=upto, inst="NIFTY")
    assert spot_features(s1, [b.start for b in s1], upto, 19900) == spot_features(s2, [b.start for b in s2], upto, 19900)
    assert spot_features(s1, [b.start for b in s1], upto, 19900)["spot"] == 20029


def test_summary_counts_eligible_separately():
    rows = [{"version": "v", "strategy": "s", "outcome": "TARGET", "r_net": 2.0, "eligible": True},
            {"version": "v", "strategy": "s", "outcome": "STOP", "r_net": -1.0, "eligible": False},
            {"version": "v", "strategy": "s", "outcome": "INVALID", "r_net": None, "eligible": True}]
    s = summarize(rows)["v"]
    assert s["signals"] == 3 and s["labelled"] == 2 and s["avg_r"] == 0.5 and s["elig_avg_r"] == 2.0


# ------------------------------------------------------------------ end to end on fixture history
from datetime import date  # noqa: E402

from bt_helpers import write_fixture_days  # noqa: E402
from oba.ml.dataset import build  # noqa: E402
from oba.strategy import signals  # noqa: E402,F401
from oba.strategy.model import ExitPlan, StrategySpec, spec_to_dict  # noqa: E402

DAYS = [date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 19)]
SPEC = StrategySpec("t", "ema_vwap_cross", {"fast": 5, "slow": 13}, exit=ExitPlan(stop_distance=12, target_distance=30))


def test_build_labels_signals_point_in_time(tmp_path):
    src = write_fixture_days(tmp_path, DAYS, date(2026, 12, 1))
    rows = build(src, {"v": SPEC})
    assert rows and {r["date"] for r in rows} <= {d.isoformat() for d in DAYS}
    for r in rows:
        assert time(9, 30) <= r["signal_ts"].time() < time(15, 0)
        assert r["entry_ts"] >= r["signal_ts"]                                   # trade at the next open, never before
        assert r["outcome"] in ("TARGET", "STOP", "TIME", "INVALID")
        if r["outcome"] != "INVALID":
            assert r.get("exit_ts") is None or r["exit_ts"] >= r["entry_ts"]
    assert any(r["eligible"] for r in rows) and any(not r["eligible"] for r in rows)   # rejected signals are kept too


def test_lab_job_writes_then_only_adds_new_sessions(tmp_path):
    from oba.lab.automation import LabRunner
    from test_lab_automation import mkctx
    hist = tmp_path / "hist"
    write_fixture_days(hist, DAYS[:2], date(2026, 12, 1))
    ctx = mkctx(tmp_path)
    ctx.hist_dir, ctx.allow_fixture = str(hist), True
    ctx.store.save_spec(SPEC.version(), spec_to_dict(SPEC), "owner")
    ctx.store.set_spec_status(SPEC.version(), "PAPER")
    ctx.store.enqueue("dataset", {"day": "a"})
    r1 = LabRunner(ctx).run(120)[0]
    assert r1["status"] == "done" and r1["result"]["rows"] > 0 and (tmp_path / "ml" / "signals.parquet").exists()
    write_fixture_days(hist, DAYS, date(2026, 12, 1))                            # a new session arrives
    ctx.store.enqueue("dataset", {"day": "b"})
    r2 = LabRunner(ctx).run(120)[0]["result"]
    assert r2["last"] == DAYS[2].isoformat() and r2["rows"] == r1["result"]["rows"] + r2["added"]
    ctx.store.enqueue("dataset", {"day": "c"})
    assert LabRunner(ctx).run(120)[0]["result"]["added"] == 0                    # nothing new: nothing relabelled
    assert not ctx.store.busy()
