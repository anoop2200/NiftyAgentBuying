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
    assert list(BOOK) == ["U1", "PB", "Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7", "Q8"]
    assert BOOK["U1"].label == "Pivot Breakout Call · U1"
    assert len({s.name for s in BOOK.values()}) == 10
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
    assert covered and all(v["status"] == "MATCH" for v in covered), [(v["sid"], v["status"], v.get("checks")) for v in covered]
