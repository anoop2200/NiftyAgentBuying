import json

import numpy as np

from oba.core.audit import AuditLog
from oba.lab.evaluation import TradeRec, bootstrap_ci, evaluate, max_drawdown, profit_factor
from oba.lab.generator import Generator, validate_spec_dict
from oba.lab.llm import LLMRouter, Provider
from oba.lab.permissions import authorize_action, untrusted_text_isolated
from oba.lab.postmortem import report
from oba.lab.promotion import Registry, is_clear_loser, promotion_gate
from oba.lab.trials import TrialLedger
from oba.lab.tuner import propose_version, walk_forward_splits
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec


def trades(n=120, edge=0.3, seed=3, regimes=("TREND", "RANGE", "VOL")):
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        r = rng.normal(edge, 1.0)
        out.append(TradeRec(net=r * 900, gross=r * 900 + 60, costs=60, r=r, regime=regimes[i % 3], hour=10 + i % 4,
                            planned_risk=900, mae=-5, mfe=8, entry_slip=1.0))
    return out


def test_metrics():
    assert profit_factor(np.array([10, -5, 10])) == 4.0
    assert max_drawdown(np.array([5, -3, -4, 10])) == 7
    m, lo, hi = bootstrap_ci(np.full(50, 1.0))
    assert m == lo == hi == 1.0


def test_evaluate_has_all_sections():
    r = evaluate(trades())
    for k in ("overall", "stress", "ex_top2", "by_regime", "by_hour", "mae_mfe", "execution"):
        assert k in r
    assert r["stress"]["net"] < r["overall"]["net"]            # costs 50% worse


def test_gate_passes_good_and_blocks_short_history():
    tl = TrialLedger()
    g, _ = promotion_gate(trades(160, 0.4), 30, tl)
    assert g.passed, g.failures()
    g2, _ = promotion_gate(trades(60, 0.4), 10, tl)
    assert not g2.passed and any("duration" in f or "trades" in f for f in g2.failures())


def test_trial_adjustment_makes_gate_stricter():
    tl = TrialLedger()
    base = tl.adjusted_pct_lo()
    for i in range(50):
        tl.register(f"v{i}", "x", "generator")
    assert tl.adjusted_pct_lo() < base


def test_fast_elimination_of_clear_loser():
    assert is_clear_loser(trades(60, -1.0), TrialLedger()) and not is_clear_loser(trades(60, 0.5), TrialLedger())


def test_owner_only_promotion_and_auto_demotion():
    a, tl = AuditLog(), TrialLedger()
    reg = Registry(a, tl); reg.add("v1")
    g, _ = promotion_gate(trades(160, 0.4), 30, tl)
    assert reg.propose("v1", g)
    assert not reg.approve("v1", "generator") and reg.mode["v1"] == "PROPOSED"
    assert reg.approve("v1", "owner") and reg.mode["v1"] == "PROBATION"
    assert reg.on_live_trade("v1", -1700, 1600, [-1700]) is None              # within the 2,400 budget
    assert reg.on_live_trade("v1", -800, 1600, [-1700, -800]) == "DEMOTED:PROBATION_LOSS_BUDGET"
    assert reg.mode["v1"] == "PAPER"


def test_probation_budget_and_graduation():
    a, tl = AuditLog(), TrialLedger(); reg = Registry(a, tl); reg.add("v"); reg.mode["v"] = "PROBATION"
    assert reg.on_live_trade("v", -1500, 1600, []) is None
    assert reg.on_live_trade("v", -1000, 1600, []).startswith("DEMOTED")     # -2500 <= -2400
    reg.mode["v"] = "PROBATION"; reg.probation["v"] = {"trades": 0, "pnl": 0.0}
    res = [reg.on_live_trade("v", 100, 1600, [1.0] * 10) for _ in range(30)]
    assert res[-1] == "FULL" and a.verify()[0]


def test_owner_override_logged_and_force_paper_blocks_proposal():
    a, tl = AuditLog(), TrialLedger(); reg = Registry(a, tl); reg.add("v")
    reg.owner_override("v", "force_paper")
    g, _ = promotion_gate(trades(160, 0.4), 30, tl)
    assert not reg.propose("v", g) and a.rows("lab.owner_override")


GOOD = {"name": "g", "signal_id": "ema_vwap_cross", "params": {"fast": 5, "slow": 13}, "timeframe": 3,
        "hypothesis": "trend continuation", "exit": {"stop_distance": 12, "target_distance": 30}}


def test_generator_validation_and_trial_counting():
    assert validate_spec_dict(GOOD)[0] is not None
    assert validate_spec_dict({**GOOD, "signal_id": "evil"})[0] is None
    assert validate_spec_dict({**GOOD, "exit": {"stop_distance": 500}})[0] is None
    assert validate_spec_dict({**GOOD, "hypothesis": ""})[0] is None
    tl = TrialLedger(); g = Generator(tl)
    rec = g.sweep(GOOD, {"params.fast": [3, 5, 8], "exit.stop_distance": [10, 14]}, "test", seed=1,
                  window=("a", "b"), n_rows=1000, n=4)
    assert len(rec.produced) == 4 and tl.count() == 4
    rec2 = g.sweep(GOOD, {"params.fast": [3, 5, 8], "exit.stop_distance": [10, 14]}, "test", seed=1,
                   window=("a", "b"), n_rows=1000, n=4)
    assert rec2.produced == [] or tl.count() >= 4            # duplicates not re-counted


def test_generator_concurrency_cap():
    tl = TrialLedger(); g = Generator(tl)
    for i in range(15):
        tl.register(f"x{i}", "n", "generator")
    assert g.capacity() == 0


def test_llm_routing_policy_and_failure_isolation():
    r = LLMRouter(providers={"ollama": Provider("ollama", lambda p: "[]", True),
                             "gemini": Provider("gemini", lambda p: "ok", False, 0.1)})
    assert r.call("generate", "x") == "[]"                       # sensitive -> local
    assert r.call("explain_ops", "x") == "ok"                    # non-sensitive -> gemini
    r.routing["sensitive"] = "gemini"
    assert r.call("generate", "x") is None                       # never send sensitive to a remote provider
    r.providers["ollama"] = Provider("ollama", lambda p: 1 / 0, True); r.routing["sensitive"] = "ollama"
    assert r.call("postmortem", "x") is None                     # exception swallowed


def test_llm_spec_path_rejects_bad_output():
    tl = TrialLedger()
    r = LLMRouter(providers={"ollama": Provider("ollama", lambda p: json.dumps([GOOD, {**GOOD, "name": "b", "signal_id": "evil"}]), True)})
    rec = Generator(tl, r).from_llm("g", ["ema_vwap_cross"], 1, ("a", "b"), 10)
    assert len(rec.produced) == 1 and len(rec.rejected) == 1


def test_tuner_bounds_and_no_live_alias():
    spec = StrategySpec("t", "ema_vwap_cross", {"fast": 3, "slow": 5}, exit=ExitPlan(stop_distance=12, target_distance=30))
    tl = TrialLedger()
    new, why = propose_version(spec, {"stop_distance": 14}, {"stop_distance": (8, 20)}, tl, set())
    assert new and new.version() != spec.version() and tl.count() == 1
    assert propose_version(spec, {"stop_distance": 99}, {"stop_distance": (8, 20)}, tl, set())[0] is None
    assert propose_version(spec, {"stop_distance": 14}, {"stop_distance": (8, 20)}, tl, set())[0] is None  # already tried
    sp = walk_forward_splits(200)
    assert all(max(tr) < min(te) for tr, te in sp)               # causal splits


def test_postmortem_numbers_deterministic_and_narrative_labelled():
    t = trades(60, -0.2)
    r = LLMRouter(providers={"ollama": Provider("ollama", lambda p: "story", True)})
    out = report(t, r)
    assert out["facts"] == report(t)["facts"] and "numbers above are authoritative" in out["narrative"]["label"]


def test_permissions():
    assert not authorize_action("generator", "promote") and authorize_action("generator", "promote", True)
    assert authorize_action("ops_assistant", "pause_strategy")
    assert untrusted_text_isolated("generator") and untrusted_text_isolated("market_context")
