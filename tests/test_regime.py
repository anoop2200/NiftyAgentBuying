import json
from datetime import datetime, timedelta

import numpy as np

from oba.features.catalogue import Bars, FeatureInput, compute
from oba.features.normalize import norm
from oba.regime.engine import RegimeEngine, risk_view
from oba.regime.shadow import ShadowKMeans, cusum_change_score, transition_label

T0 = datetime(2026, 11, 24, 9, 15)


def bars(closes, vol=1000.0, jitter=0.5):
    c = np.asarray(closes, float)
    n = len(c)
    rng = np.random.default_rng(1)
    h = c + jitter + rng.random(n) * 0.2
    l = c - jitter - rng.random(n) * 0.2
    o = np.concatenate(([c[0]], c[:-1]))
    ts = [T0 + timedelta(minutes=3 * i) for i in range(n)]
    return Bars(o, h, l, c, np.full(n, vol), ["d"] * n, ts)


def inp(closes, **kw):
    b = bars(closes)
    return FeatureInput(ts=b.ts[-1], bars={3: b}, fut_bars=b, vix_hist=np.linspace(12, 14, 60),
                        chain={"pcr_oi": 1.1, "pcr_vol": 1.0, "atm_iv": 0.14, "straddle": 200.0},
                        breadth={"adv": 35, "dec": 15}, spread_hist=np.full(30, 0.5), dte=2, **kw)


def test_norm_is_causal():
    h = np.arange(1.0, 101.0)
    a = norm(h, 20)
    b = norm(np.concatenate((h, [1e9])), 20)            # future value must not change past result
    assert a.pct == 100.0 and norm(h[:-1], 20).raw == 99.0 and b.raw == 1e9


def test_missing_data_explicit_and_isolated():
    f = compute(FeatureInput(ts=T0 + timedelta(hours=1), bars={}, dte=3))
    assert np.isnan(f["TR05"].raw) and f["TR05"].quality == 0.0 and f["TM09"].raw == 3


def test_uptrend_classified_strong_up_and_deterministic():
    up = 100 + np.arange(120) * 0.8 + np.sin(np.arange(120)) * 0.3
    e1, e2 = RegimeEngine(), RegimeEngine()
    s1, s2 = e1.snapshot(inp(up)), e2.snapshot(inp(up))
    assert s1.dims["T"].direction > 0.3 and s1.dims["T"].strength > 40
    assert s1.compact() == s2.compact()                  # deterministic for identical inputs/versions
    j = json.loads(s1.compact())
    assert j["fv"] == "1" and "T" in j["dims"]


def test_sideways_is_range_or_contraction():
    side = 100 + np.sin(np.arange(120) * 0.9) * 0.4
    s = RegimeEngine().snapshot(inp(side))
    assert s.regime in ("RANGE", "VOLATILITY_CONTRACTION", "UNKNOWN", "UNSTABLE", "MIXED")
    assert s.regime not in ("STRONG_TREND_UP", "STRONG_TREND_DOWN")


def test_unknown_when_data_missing_and_veto_view():
    s = RegimeEngine().snapshot(FeatureInput(ts=T0 + timedelta(hours=1), bars={}, dte=1))
    assert s.regime == "UNKNOWN" and s.unknown
    rv = risk_view(s)
    assert rv["regime_unknown"] and rv["regime_confidence"] < 0.5


def test_early_trigger_and_shadow():
    e = RegimeEngine()
    assert e.early_trigger(3.0) and not e.early_trigger(0.5) and e.early_trigger(0.0, vix_jump=1.2)
    calm = np.random.default_rng(0).normal(0, 1, 60)
    shift = np.concatenate((calm[:30], calm[30:] + 6))
    assert cusum_change_score(shift) > cusum_change_score(calm) + 3
    assert transition_label([10] * 5, [10, 10, 10, 10, 40]) == "VOL_EXPANSION"
    X = np.vstack([np.random.default_rng(1).normal(m, 0.2, (30, 2)) for m in (0, 5, 10)])
    km = ShadowKMeans(3).fit(X)
    assert km.predict([5.1, 4.9])[1] < 1 and km.predict([50, 50])[1] > 20   # far from any cluster -> unknown signal
