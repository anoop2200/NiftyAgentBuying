from datetime import date, datetime, time, timedelta

import numpy as np
import pytest

from oba.core.instruments import InstrumentProfile
from oba.core.session import Window
from oba.exec.position_manager import MOD_CAP, MOD_RESERVE, on_tick, open_managed
from oba.indicators import pine
from oba.strategy import signals  # noqa: F401  (registers blocks)
from oba.strategy.model import ExitPlan, StrategySpec
from oba.strategy.runtime import StrategyRuntime


def test_ema_seeded_with_sma_and_rma():
    x = np.arange(1.0, 21.0)
    e = pine.ema(x, 5)
    assert np.isnan(e[:4]).all() and e[4] == pytest.approx(3.0)
    assert e[5] == pytest.approx(2 / 6 * 6 + 4 / 6 * 3.0)
    r = pine.rma(x, 5)
    assert r[4] == pytest.approx(3.0) and r[5] == pytest.approx((3.0 * 4 + 6) / 5)


def test_stdev_population_and_atr_first_bar():
    assert pine.stdev([1, 2, 3, 4], 4)[-1] == pytest.approx(np.std([1, 2, 3, 4]))
    t = pine.tr([10, 12], [8, 9], [9, 11])
    assert t[0] == 2 and t[1] == 3


def test_vwap_resets_by_session():
    v = pine.vwap([10, 10, 20], [10, 10, 20], [10, 10, 20], [1, 1, 1], ["a", "a", "b"])
    assert v[1] == 10 and v[2] == 20


def test_crossover():
    assert pine.crossover([1, 3], [2, 2])[-1] and not pine.crossover([3, 4], [2, 2])[-1]


def test_rsi_bounds():
    r = pine.rsi(np.linspace(1, 50, 40), 14)
    assert r[-1] == 100.0 and np.isnan(r[0])


def _runtime(**kw):
    prof = InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, [date(2026, 12, 1)])
    spec = StrategySpec("t", "ema_vwap_cross", {"fast": 3, "slow": 5}, exit=ExitPlan(stop_distance=12, bar_close_exit=True), **kw)
    return StrategyRuntime(spec, prof, date(2026, 12, 1)), prof


def _bars(closes, t0=datetime(2026, 11, 24, 9, 15)):
    return [(c, c + 1, c - 1, c, 100, "d", t0 + timedelta(minutes=3 * i)) for i, c in enumerate(closes)]


def test_runtime_signal_matches_rule_and_one_position():
    rt, prof = _runtime()
    keys = rt.ensure_instances(24_537)
    ce1 = ("CE", 24_500.0)
    assert ce1 in keys
    bars = _bars([100] * 8 + [99, 98, 97, 100, 105, 110, 115])
    cand = None
    for b in bars:
        cand = rt.on_bar_close(ce1, b, 24_537) or cand
    assert cand and cand.contract.endswith("-24500-CE")
    # spot moved so ITM1 strike changed -> instance mismatch is logged, not traded
    rt2, _ = _runtime()
    k = ("CE", 24_500.0); rt2.ensure_instances(24_537)
    got = [rt2.on_bar_close(k, b, 24_950) for b in bars]
    assert not any(got) and any(m.reason == "CONTRACT_MISMATCH" for m in rt2.missed)
    # holding -> missed signal
    rt3, _ = _runtime(); rt3.holding = True
    k = ("CE", 24_500.0); rt3.ensure_instances(24_537)
    assert not any(rt3.on_bar_close(k, b, 24_537) for b in bars)
    assert any(m.reason == "IN_POSITION" for m in rt3.missed) and rt3.missed_hypothetical


def test_signal_ids_are_unique_across_contracts():
    rt, _ = _runtime()
    keys = rt.ensure_instances(24_537)
    bars = _bars([100] * 8 + [99, 98, 97, 100, 105, 110, 115])
    ids = []
    for k in keys:
        for b in bars:
            c = rt.on_bar_close(k, b, 24_537)
            if c:
                ids.append(c.signal_id)
    assert len(ids) > 1 and len(ids) == len(set(ids))
    assert all(i.startswith("t:NIFTY-20261201-") for i in ids)


def test_not_warm_blocked():
    rt, _ = _runtime()
    assert not rt.is_warm(rt.ensure_instances(24_500)[0])


def test_spec_version_changes_with_params():
    a, _ = _runtime(); b, _ = _runtime(timeframe=1)
    assert a.version != b.version


def test_position_manager_levels_trailing_and_window():
    w = Window()
    m = open_managed(100.0, ExitPlan(stop_distance=10, target_distance=30, trail_jump=8, trail_min_step=1))
    assert on_tick(m, 95, time(10), w) == (None, None)
    r, nb = on_tick(m, 115, time(10), w)
    assert r is None and nb == 107 and m.stop == 107
    assert on_tick(m, 106.5, time(10), w)[0] == "STOP"
    assert on_tick(open_managed(100, ExitPlan(stop_distance=10, target_distance=5)), 106, time(10), w)[0] == "TARGET"
    assert on_tick(open_managed(100, ExitPlan(stop_distance=10, time_stop=time(15, 30))), 100, time(15, 10), w)[0] == "FORCED_EXIT"
    with pytest.raises(ValueError):
        open_managed(100, ExitPlan())


def test_modification_budget_reserve():
    m = open_managed(100.0, ExitPlan(stop_distance=10, trail_jump=2, trail_min_step=0.5))
    sent = 0
    for i in range(1, 100):
        _, nb = on_tick(m, 100 + i, time(10), Window())
        sent += nb is not None
    assert sent == MOD_CAP - MOD_RESERVE and m.stop > m.broker_stop  # local stop still ratchets after budget used

