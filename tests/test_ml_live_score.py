"""ML step 3b: live shadow scoring. Same features as the offline dataset, recorded only, never changes a decision."""
import json
from datetime import date, datetime, timedelta

import pytest

from bt_helpers import write_fixture_days
from oba.backtest.engine import BacktestConfig, run_backtest
from oba.core.instruments import InstrumentProfile
from oba.data.store import Store
from oba.ml.dataset import build
from oba.ml.live_score import LiveScorer, live_evidence, read_scores
from oba.ml.meta import NUMERIC, DIRECTIONAL, MetaModel
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec
from oba.strategy.runtime import Candidate

EXP = date(2026, 12, 1)
DAYS = [date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 19)]
SPEC = StrategySpec("t", "ema_vwap_cross", {"fast": 5, "slow": 13}, exit=ExitPlan(stop_distance=12, target_distance=30))


@pytest.fixture(scope="module")
def hist(tmp_path_factory):
    d = tmp_path_factory.mktemp("hist")
    return write_fixture_days(d, DAYS, EXP)


def _store_with(src, tmp_path):
    """The platform's store as the live session would have it: 1-minute bars (with OI) and derived tf bars."""
    from oba.data.candles import aggregate
    st = Store(str(tmp_path / "m.duckdb"), tmp_path / "a")
    for d in DAYS:
        for inst, bars in [("NIFTY", src.spot_bars(d))] + list(src.option_bars(d).items()):
            for b in bars:
                st.add_candle(b)
            for c in aggregate(bars, SPEC.timeframe):
                if not c.partial:
                    c.closed = True
                    st.add_candle(c)
    st.flush_candles()
    return st


def test_live_features_equal_the_dataset_features(hist, tmp_path):
    rows = [r for r in build(hist, {"v": SPEC}) if r["date"] == DAYS[-1].isoformat()]
    assert rows
    st = _store_with(hist, tmp_path)
    prof = InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, [EXP], strike_grid=100)
    sc = LiveScorer(tmp_path / "ml")
    checked = 0
    for r in rows[:25]:
        side, strike = r["side"], r["strike"]
        cand = Candidate(side, 1, strike, r["contract"], r["signal_id"], r["sub_type"], 1.0, "", None, None)
        end = r["signal_ts"]
        tfb = [c for c in st.candle_objs(r["contract"], SPEC.timeframe, end.date()) if c.start + timedelta(minutes=3) == end][0]
        bar = (tfb.o, tfb.h, tfb.l, tfb.c, tfb.v, end.date().isoformat(), end)
        live = sc.features(version="v", spec=SPEC, cand=cand, bar=bar, store=st, spot_inst="NIFTY", profile=prof, expiry=EXP)
        for k in list(NUMERIC) + list(DIRECTIONAL) + ["signal_id", "stop", "target", "side", "eligible"]:
            if k == "hmm_conf":
                continue
            a, b = live.get(k), r.get(k)
            assert (a == b) or (isinstance(a, float) and b is not None and abs(a - b) < 1e-9), (k, a, b)
        checked += 1
    assert checked >= 5


def test_scoring_records_but_never_changes_a_decision(hist, monkeypatch, tmp_path):
    calls = []
    model = MetaModel.train([{**r, "r_net": (1.0 if i % 3 else -1.0)} for i, r in enumerate(build(hist, {"v": SPEC}))])

    def fake_ready(self):
        self.meta, self.meta_info = model, {"status": "CANDIDATE"}
        return True
    real_score = LiveScorer.score

    def spy(self, **kw):
        rec = real_score(self, **kw)
        calls.append((kw["path"], rec))
        return rec
    base = run_backtest(hist, {"v": SPEC}, BacktestConfig())
    monkeypatch.setattr(LiveScorer, "ready", fake_ready)
    monkeypatch.setattr(LiveScorer, "score", spy)
    scored = run_backtest(hist, {"v": SPEC}, BacktestConfig())
    assert calls and all(rec is not None and 0 <= rec["p_win"] <= 1 for _, rec in calls)
    key = lambda res: [(r["date"], r.get("contract"), r.get("entry_ts"), round(r["net"], 6)) for r in res.rows["v"]]
    assert key(scored) == key(base) and base.rows["v"]                            # identical trades: the score is never read


def test_a_broken_model_never_breaks_trading(tmp_path):
    (tmp_path / "meta_model.json").write_text("{not json")
    sc = LiveScorer(tmp_path)
    assert sc.score(version="v", spec=SPEC, cand=None, bar=(), store=None, spot_inst="NIFTY", profile=None, expiry=EXP,
                    plane="PAPER", path="x") is None and sc.errors == 1


def test_live_evidence_joins_scores_with_outcomes(tmp_path):
    (tmp_path / "live_scores.jsonl").write_text("\n".join(json.dumps(x) for x in [
        {"version": "v", "signal_id": "a", "take": True, "date": "2026-11-27"},
        {"version": "v", "signal_id": "b", "take": False, "date": "2026-11-27"},
        {"version": "v", "signal_id": "b", "take": False, "date": "2026-11-27"},     # duplicate line counted once
        {"version": "v", "signal_id": "c", "take": True, "date": "2026-11-27"}]) + "\nbroken line\n")
    lab = [{"version": "v", "signal_id": "a", "r_net": 2.0}, {"version": "v", "signal_id": "b", "r_net": -1.0}]
    ev = live_evidence(read_scores(tmp_path), lab)
    assert ev["with_outcome"] == 2 and ev["awaiting_outcome"] == 1 and ev["taken_avg_r"] == 2.0 and ev["skipped_avg_r"] == -1.0
