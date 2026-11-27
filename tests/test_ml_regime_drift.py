"""ML step 2: learned regimes (walk-forward HMM, causal filter) and the drift detector."""
from datetime import date, datetime, timedelta

import numpy as np

from oba.data.schema import Candle
from oba.ml.drift import cusum_drop, detect, psi
from oba.ml.jobs import attach_regime
from oba.ml.regime import GaussianHMM, bar_features, walk_forward


def session(d: date, vol: float, drift: float, seed: int, n=375):
    r = np.random.default_rng(seed)
    px, out = 25000.0, []
    t0 = datetime(d.year, d.month, d.day, 9, 15)
    for i in range(n):
        nx = px * (1 + drift + r.normal(0, vol))
        out.append(Candle("NIFTY", 1, t0 + timedelta(minutes=i), px, max(px, nx) + 1, min(px, nx) - 1, nx, 0))
        px = nx
    return out


class Src:
    def __init__(self, sessions):
        self.s = sessions

    def days(self):
        return sorted(self.s)

    def spot_bars(self, d):
        return self.s[d]


def days(n, start=date(2026, 8, 3)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_bar_features_are_15_minute_and_complete_only():
    f = bar_features(session(date(2026, 11, 24), 2e-4, 0, 1))
    assert len(f) == 25 and f[0][0] == datetime(2026, 11, 24, 9, 30)
    assert len(bar_features(session(date(2026, 11, 24), 2e-4, 0, 1, n=40))) == 2      # the half-built third bar is not used


def test_hmm_separates_calm_from_fast_sessions_and_names_them():
    seqs = [np.array([x for _, x in bar_features(session(d, v, dr, i))])
            for i, (d, v, dr) in enumerate((d, 1e-4 if i % 2 else 8e-4, 0.0 if i % 2 else 3e-4) for i, d in enumerate(days(20)))]
    m = GaussianHMM().fit(seqs)
    assert sorted(m.names) == ["CHOP", "FAST-MOVE", "QUIET-TREND"]
    share = lambda q: np.mean([m.names[j] == "FAST-MOVE" for j in m.filter(q).argmax(1)])
    assert share(seqs[0]) > 0.3 and share(seqs[1]) == 0                  # even sessions are the fast ones; calm never "fast"
    assert m.from_dict(m.to_dict()).filter(seqs[1]).round(6).tolist() == m.filter(seqs[1]).round(6).tolist()


def test_filter_is_causal():
    seqs = [np.array([x for _, x in bar_features(session(d, 3e-4, 0, i))]) for i, d in enumerate(days(10))]
    m = GaussianHMM().fit(seqs)
    x = seqs[0].copy()
    a = m.filter(x)
    x[15:] *= 50                                                          # wildly different LATER bars
    assert np.allclose(m.filter(x)[:15], a[:15])


def test_walk_forward_uses_only_earlier_sessions():
    ds = days(20)
    base = {d: session(d, 1e-4 if i % 3 else 6e-4, 0, i) for i, d in enumerate(ds)}
    rows, model = walk_forward(Src(base), min_train=15)
    assert {r["date"] for r in rows} == {d.isoformat() for d in ds[15:]} and model is not None
    changed = dict(base)
    changed[ds[-1]] = session(ds[-1], 5e-3, 1e-3, 99)                     # the last session is replaced
    rows2, _ = walk_forward(Src(changed), min_train=15)
    early = lambda rs: [r for r in rs if r["date"] < ds[-1].isoformat()]
    assert early(rows) == early(rows2)                                    # earlier labels cannot see later data


def test_psi_and_cusum():
    r = np.random.default_rng(0)
    a = r.normal(0, 1, 2000).tolist()
    assert psi(a, r.normal(0, 1, 500).tolist()) < 0.05
    assert psi(a, r.normal(1.5, 1, 500).tolist()) > 0.25
    assert psi(a[:10], a[:10]) is None                                    # too little data: no verdict
    assert not cusum_drop(r.normal(0.2, 1, 60).tolist(), 0.2, 1.0)[0]
    alarm, start, _ = cusum_drop([0.2] * 20 + [-1.5] * 15, 0.2, 1.0)
    assert alarm and 19 <= start <= 21


def test_attach_regime_is_point_in_time():
    t = datetime(2026, 11, 24, 10, 0)
    reg = [{"date": "2026-11-24", "bar_end": t, "state": "CHOP", "conf": 0.9},
           {"date": "2026-11-24", "bar_end": t + timedelta(minutes=15), "state": "FAST-MOVE", "conf": 0.8}]
    s = [{"date": "2026-11-24", "signal_ts": t + timedelta(minutes=14)}, {"date": "2026-11-24", "signal_ts": t - timedelta(minutes=1)},
         {"date": "2026-11-24", "signal_ts": t + timedelta(minutes=15)}]
    attach_regime(s, reg)
    assert [x["hmm_state"] for x in s] == ["CHOP", None, "FAST-MOVE"]


def test_detect_flags_a_strategy_whose_edge_collapsed():
    ds = [d.isoformat() for d in days(30)]
    sig = []
    for i, d in enumerate(ds):
        for j in range(6):
            good = i < 20
            sig.append({"date": d, "signal_ts": datetime.fromisoformat(d) + timedelta(hours=10, minutes=j), "version": "v",
                        "strategy": "s", "eligible": True, "r_net": (2.0 if j % 2 else -1.0) if good else -1.0, "hmm_state": "CHOP"})
    rep = detect(sig, [], recent_days=10)
    s = rep["strategies"]["v"]
    assert rep["ok"] and s["cusum_alarm"] and s["edge"] == "FALLING" and s["decline_from"] == ds[20]
    assert any("edge falling" in f for f in rep["flags"])
    assert detect(sig[:30], [], 10)["ok"] is False                        # too few sessions: no verdict, says why
