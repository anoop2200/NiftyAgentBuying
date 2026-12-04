"""Strategy Book: indicator semantics, exit state machine, option choice, spec validation and parity bookkeeping."""
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from oba.book import indicators as ind
from oba.book.execution import ExitState, OptBar, option_key, pick_option
from oba.book.jobs import parity
from oba.book.rules import BOOK

DAY = 20000 * 1440                     # an arbitrary day, epoch minutes
T = lambda hh, mm: DAY + hh * 60 + mm  # noqa: E731


def test_book_has_ten_named_strategies():
    assert list(BOOK)[:10] == ["U1", "PB", "Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8"]
    assert list(BOOK)[10:] == [f"N{i}" for i in range(1, 9)]
    assert BOOK["U1"].label == "Pivot Breakout Call · U1"
    assert len({s.name for s in BOOK.values()}) == 18
    assert all((s.side == "CE") == s.name.endswith("Call") for s in BOOK.values())


def test_rolling_is_nan_until_window_full_and_wilder_seeds_first_value():
    x = np.arange(1.0, 6.0)
    m = ind.rmean(x, 3)
    assert np.isnan(m[:2]).all() and m[2] == 2.0 and m[4] == 4.0
    w = ind.wilder(np.array([10.0, 20.0]), 2)
    assert w[0] == 10.0 and w[1] == 15.0
    assert ind.rsi(np.full(30, 100.0))[-1] == 50.0          # flat series: documented fill value


def test_supertrend_turns_down_on_a_collapse():
    c = np.r_[np.linspace(100, 130, 40), np.linspace(130, 90, 20)]
    d = ind.supertrend(c + 0.5, c - 0.5, c)
    assert d[39] == 1 and d[-1] == -1


def test_exit_stop_then_trail_and_square_off():
    st = ExitState(100.0, "X1")                              # stop 85, trail arms at 115, 15% under the high
    assert st.on_bar(OptBar(T(10, 0), 100, 101, 99, 100)) is None
    assert st.on_bar(OptBar(T(10, 1), 100, 120, 100, 119)) is None
    assert st.armed and st.stop == pytest.approx(102.0)
    assert st.on_bar(OptBar(T(10, 2), 110, 111, 101, 101)) == (pytest.approx(102.0), "TRAIL_SL")
    gap = ExitState(100.0, "X2")
    gap.on_bar(OptBar(T(10, 0), 100, 100, 100, 100))
    assert gap.on_bar(OptBar(T(10, 1), 80, 81, 79, 80)) == (80, "SL")   # gap through the stop fills at the open
    late = ExitState(100.0, "E5")
    assert late.on_bar(OptBar(T(15, 15), 104, 105, 103, 104)) == (104, "SQUARE_OFF")


def test_exit_breakeven_and_kill_and_flip():
    st = ExitState(100.0, "E5")
    st.on_bar(OptBar(T(10, 0), 100, 121, 100, 120))
    assert st.stop == 100.0 and not st.armed                # +20%: stop to entry, trail not yet armed
    assert st.on_bar(OptBar(T(10, 1), 110, 112, 109, 111), kill=True) == (110, "KILL")
    fl = ExitState(100.0, "X1", flip_min=T(10, 5))
    fl.on_bar(OptBar(T(10, 4), 100, 101, 99, 100))
    assert fl.on_bar(OptBar(T(10, 5), 98, 99, 97, 98)) == (98, "ST_FLIP")


def test_pick_option_nearest_premium_inside_band():
    exp = date(2026, 12, 1)
    bars = {option_key(exp, k, "CE"): [OptBar(T(10, 6), px, px, px, px)] for k, px in [(24000, 260.0), (24050, 230.0), (24100, 205.0)]}
    got = pick_option(bars, exp, "CE", 24010.0, T(10, 5), 220.0, range(-9, 5), 150, 350)
    assert got[:2] == (option_key(exp, 24050, "CE"), 24050) and got[3] == 230.0
    assert pick_option(bars, exp, "CE", 24010.0, T(10, 5), 220.0, range(-9, 5), 300, 350) is None   # outside the band


def test_parity_compares_paper_with_backtest():
    t = {"day": "2026-10-12", "sid": "U1", "strike": 25200, "entry_time": "10:05", "exit_time": "11:00", "entry": 200.0,
         "exit": 230.0, "reason": "TRAIL_SL", "pnl": 1800.0}
    assert parity([t], [t], {"2026-10-12"})["status"] == "MATCH"
    r = parity([t], [{**t, "exit": 231.0, "pnl": 1865.0}], {"2026-10-12"})
    assert r["status"] == "DIFFERS" and "exit" in r["rows"][0]["diff"]
    assert parity([], [t], set())["status"] == "NO PAPER TRADES"


@pytest.mark.skipif(not Path("data/hist").exists(), reason="needs the local Dhan history cache")
def test_spec_validation_trades_reproduced_on_cached_history():
    from oba.backtest.sources import ParquetSource
    from oba.book.backtest import run
    rep = run(ParquetSource("data/hist"), warm_days=10)
    covered = [v for v in rep["validation"] if v["status"] != "NOT COVERED"]
    assert covered and all(v["status"] in ("MATCH", "DATA GAP") for v in covered), [(v["sid"], v["status"], v.get("checks")) for v in covered]
    assert sum(v["status"] == "MATCH" for v in covered) >= 9


def test_n_indicators_match_reference_semantics():
    from oba.book import nfeatures as N
    h = np.array([10, 11, 12, 13, 12, 11, 10, 9, 10, 11], float)
    l = h - 1
    ps = N.psar(h, l)
    assert ps[0] == 1 and -1 in ps                              # turns bearish on the way down
    assert np.isnan(N.wma(np.arange(5.0), 3)[:2]).all() and N.wma(np.arange(5.0), 3)[2] == pytest.approx((0 + 2 + 6) / 6)
    ha = N.heikin(h - 0.2, h, l, h - 0.1)
    assert ha[0] == 0 and set(ha) <= {-1, 0, 1}
    y = np.arange(60.0) * 2 + 5
    lr, slope = N.linreg_end(y, 50)
    assert slope[-1] == pytest.approx(2.0) and lr[-1] == pytest.approx(y[-1])
    k = N.kama(np.full(40, 100.0))
    assert np.allclose(k, 100.0)


def test_n_costs_use_dated_stt_and_floor():
    from oba.book.execution import costs_n
    c = costs_n(200.0, 240.0, 1000, 1000, "2026-10-15")
    assert c["cost"] >= 85.0
    cheap = costs_n(20.0, 20.0, 1000, 1000, "2026-10-15")
    assert cheap["cost"] == 85.0


def test_daily_pnl_report_combines_books_and_names_the_app():
    from oba.reports.pnl import build, save, telegram_text
    t = {"sid": "N3", "name": "Camarilla Breakout Call", "day": "2026-10-15", "side": "CE", "strike": 22700, "entry": 160.0,
         "exit": 302.65, "entry_time": "09:30", "exit_time": "14:50", "reason": "ST_FLIP", "cost": 85.0, "pnl": 9187.25}
    q = {**t, "sid": "Q1", "name": "Momentum Burst Call", "pnl": -1500.0, "reason": "SL"}
    view = {"trades": [t, q], "strategies": [{"sid": "U1", "name": "Pivot Breakout Call", "trade": None, "position": None,
                                              "signals": [{"time": "10:00", "result": "no option in the premium band"}]}]}
    rep = build(date(2026, 10, 15), view, [t, q], [], [], {})
    assert rep["combined"]["net"] == pytest.approx(7687.25) and rep["combined"]["trades"] == 2
    assert rep["books"]["PARALLEL"]["net"] == pytest.approx(9187.25) and rep["books"]["BOOK"]["net"] == -1500.0
    txt = telegram_text(rep)
    assert txt.startswith("📊 Options Control Room — Daily P&L") and "N3 Camarilla Breakout Call" in txt
    assert "Supertrend flip" in txt and "U1 Pivot Breakout Call: 10:00 no option" in txt and len(txt) < 3500
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        assert save(rep, Path(d)).name == "OptionsControlRoom_Daily_PnL_2026-10-15.txt"


def test_peak_capital_counts_only_overlapping_positions():
    from oba.reports.pnl import history_capital, peak_capital
    a = {"id": "Q1", "day": "2026-10-15", "entry_time": "09:30", "exit_time": "10:30", "entry": 200.0}
    b = {"id": "N3", "day": "2026-10-15", "entry_time": "10:00", "exit_time": "11:00", "entry": 150.0}
    c = {"id": "Q6", "day": "2026-10-15", "entry_time": "13:00", "exit_time": "13:30", "entry": 250.0}
    p = peak_capital([a, b, c])
    assert p["peak"] == (200 + 150) * 65 and p["time"] == "10:00" and p["open"] == ["Q1", "N3"] and p["max_positions"] == 2
    h = history_capital([{**x, "sid": x["id"]} for x in (a, b, c)] + [{"sid": "U1", "day": "2026-10-16", "entry_time": "09:20",
                                                                        "exit_time": "09:40", "entry": 300.0}])
    assert h["worst_day"] == "2026-10-15" and h["worst_peak"] == 350 * 65 and h["days"] == 2


def test_platform_with_book_runs_a_day_and_builds_the_close_report(tmp_path):
    from oba.__main__ import build, run_day
    from oba.app.synthetic import synthetic_day
    d, exp = date(2026, 11, 24), date(2026, 12, 1)
    p = build(tmp_path, d, exp)
    p.enable_book()
    safe, out = run_day(p, synthetic_day(d, exp))
    assert safe and out == []
    rep = p.last_report["pnl"]
    assert rep["app"] == "Options Control Room" and rep["date"] == "2026-11-24"
    assert p.book.errors == 0 and (tmp_path / "reports" / "OptionsControlRoom_Daily_PnL_2026-11-24.txt").exists()


def test_collector_survives_a_failing_store_and_keeps_the_ticks(tmp_path):
    from datetime import datetime
    from oba.data.schema import Tick
    from oba.data.bus import InProcessBus
    from oba.data.collector import Collector
    from oba.data.store import Store

    class Broken(Store):
        fail = True

        def add_ticks(self, ticks):
            if Broken.fail:
                raise RuntimeError("connection has an unfinished result")
            super().add_ticks(ticks)

    st = Broken(str(tmp_path / "m.duckdb"), tmp_path / "arch")
    col = Collector(InProcessBus(), st, flush_every=3)
    t0 = datetime(2026, 12, 4, 9, 30)
    for i in range(10):
        col.on_tick(Tick("X", t0, t0, 100.0 + i, 0, 0, 0, 0, 0, 0, (), ()))
    assert col.flush_failures >= 1 and len(col._buf) >= 3          # nothing lost, and no retry on every tick
    Broken.fail = False
    col._retry_at = 0
    col.flush()
    assert col._buf == [] and st.count("ticks") >= 3


def test_store_one_leaves_no_open_result_and_candles_survive_a_failed_insert(tmp_path):
    from oba.data.store import Store
    st = Store(str(tmp_path / "m.duckdb"), tmp_path / "arch")
    assert st.one("SELECT COUNT(*) FROM candles")[0] == 0
    st.db.execute("SELECT 1 UNION ALL SELECT 2").fetchone()           # leaves the cursor mid-result, as the live bug did
    from datetime import datetime
    from oba.data.schema import Candle
    st.add_candle(Candle("X", 1, datetime(2026, 12, 4, 9, 30), 1, 2, 0.5, 1.5, 10, 0, "trade", False))
    st.flush_candles()                                                  # heals the cursor instead of failing
    assert st.one("SELECT COUNT(*) FROM candles")[0] == 1


def test_lab_paper_strategies_can_be_switched_off(tmp_path):
    from oba.__main__ import build
    from oba.strategy.model import ExitPlan, StrategySpec
    p = build(tmp_path, date(2026, 11, 24), date(2026, 12, 1))
    spec = StrategySpec("cand", "ema_vwap_cross", {"fast": 5, "slow": 13}, exit=ExitPlan(stop_distance=12, target_distance=30))
    v = p.add_strategy(spec)
    p.planes.clear()                                                    # a new session: nothing loaded yet
    p.settings.set("lab.paper_strategies", False, "owner")
    assert p.load_candidates() == [] and not p.planes
    p.settings.set("lab.paper_strategies", True, "owner")
    assert p.load_candidates() == [v]
