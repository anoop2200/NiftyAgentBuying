"""Take/skip filter in PAPER: on only after a positive live shadow test, skip-only, switches itself off, fails open."""
import json

import pytest

from bt_helpers import write_fixture_days
from oba.backtest.engine import BacktestConfig, run_backtest
from oba.ml import filter as F
from oba.ml.dataset import build
from oba.ml.live_score import LiveScorer
from oba.ml.meta import MetaModel
from oba.strategy import signals  # noqa: F401
from test_ml_live_score import DAYS, EXP, SPEC

GOOD = {"sessions": 12, "taken": 40, "skipped": 60, "taken_avg_r": 0.2, "skipped_avg_r": -0.2, "all_avg_r": -0.04}


def test_rule_needs_ten_positive_sessions_and_a_useful_offline_verdict():
    off = lambda **kw: F.decide(None, "auto", {**GOOD, **kw}, {}, "USEFUL", True, "2026-12-10")["active"]
    assert off() is True
    assert off(sessions=9) is False and off(taken=10) is False
    assert off(taken_avg_r=-0.3) is False                                               # taken must beat skipped
    assert F.decide(None, "auto", GOOD, {}, "PROMISING", True, "d")["active"] is False
    assert F.decide(None, "auto", GOOD, {}, "USEFUL", False, "d")["active"] is False      # no model: nothing to filter
    assert F.decide(None, "off", GOOD, {}, "USEFUL", True, "d")["active"] is False
    assert F.decide(None, "on", {}, {}, None, True, "d")["active"] is True


def test_rule_switches_itself_off_when_recent_evidence_turns():
    on = F.decide(None, "auto", GOOD, {}, "USEFUL", True, "2026-12-10")
    assert on["changed"] and on["since"] == "2026-12-10"
    stay = F.decide(on, "auto", GOOD, {**GOOD, "taken_avg_r": 0.1}, "PROMISING", True, "2026-12-11")
    assert stay["active"] and not stay["changed"] and stay["since"] == "2026-12-10"     # hysteresis: one weak night is not enough
    gone = F.decide(stay, "auto", GOOD, {**GOOD, "taken_avg_r": -0.3}, "USEFUL", True, "2026-12-12")
    assert not gone["active"] and gone["changed"] and gone["since"] is None


def test_update_writes_state_the_live_scorer_reads(tmp_path):
    (tmp_path / "meta_model.json").write_text("{}")
    scores = [{"version": "v", "signal_id": f"s{i}", "take": i % 2 == 0, "date": f"2026-12-{1 + i % 12:02d}"} for i in range(120)]
    lab = [{"version": "v", "signal_id": f"s{i}", "r_net": 1.0 if i % 2 == 0 else -0.5} for i in range(120)]
    st = F.update(tmp_path, "auto", scores, lab, "USEFUL", "2026-12-13")
    assert st["active"] and F.read(tmp_path)["active"]


@pytest.fixture(scope="module")
def hist(tmp_path_factory):
    return write_fixture_days(tmp_path_factory.mktemp("hist"), DAYS, EXP)


def _model(hist, base_rate):
    m = MetaModel.train([{**r, "r_net": (1.0 if i % 3 else -1.0)} for i, r in enumerate(build(hist, {"v": SPEC}))])
    m.base_rate = base_rate                                    # 2.0: every signal scores below it, so every one is SKIP
    return m


def _patch(monkeypatch, model, active):
    def fake_ready(self):
        self.meta, self.meta_info = model, {"status": "CANDIDATE"}
        return True
    monkeypatch.setattr(LiveScorer, "ready", fake_ready)
    monkeypatch.setattr(LiveScorer, "filter_active", lambda self: active)


def test_active_filter_only_skips_and_an_inactive_one_changes_nothing(hist, monkeypatch):
    base = run_backtest(hist, {"v": SPEC}, BacktestConfig())
    assert base.rows["v"]
    _patch(monkeypatch, _model(hist, 2.0), False)
    same = run_backtest(hist, {"v": SPEC}, BacktestConfig())
    key = lambda res: [(r["date"], r.get("contract"), r.get("entry_ts"), round(r["net"], 6)) for r in res.rows["v"]]
    assert key(same) == key(base)
    _patch(monkeypatch, _model(hist, 2.0), True)
    assert not run_backtest(hist, {"v": SPEC}, BacktestConfig()).rows["v"]              # all skipped, none added
    _patch(monkeypatch, _model(hist, -1.0), True)                                         # model says TAKE everything
    assert key(run_backtest(hist, {"v": SPEC}, BacktestConfig())) == key(base)            # never more trades than without it


def test_a_broken_model_fails_open(hist, monkeypatch, tmp_path):
    base = run_backtest(hist, {"v": SPEC}, BacktestConfig())

    def broken(self):
        raise RuntimeError("bad model")
    monkeypatch.setattr(LiveScorer, "ready", broken)
    monkeypatch.setattr(LiveScorer, "filter_active", lambda self: True)
    assert len(run_backtest(hist, {"v": SPEC}, BacktestConfig()).rows["v"]) == len(base.rows["v"])
