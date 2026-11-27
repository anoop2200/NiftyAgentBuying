import json
import threading
from datetime import date, time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from oba.__main__ import build
from oba.api.app import AppState, create_app, hash_pin
from oba.core.audit import AuditLog
from oba.lab.automation import (HANDLERS, LabContext, LabRunner, h_evaluate, plan_after_close, tune_search, whatif_nets)
from oba.lab.llm import LLMRouter, Provider
from oba.lab.promotion import Registry
from oba.lab.store import LabStore
from oba.lab.trials import TrialLedger
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec, spec_from_dict, spec_to_dict

SPEC = StrategySpec("t", "ema_vwap_cross", {"fast": 5, "slow": 13}, exit=ExitPlan(stop_distance=16, target_distance=30,
                                                                                   bar_close_exit=True, time_stop=time(14, 45)),
                    hypothesis="trend continuation")


def mkrows(version, n, edge, seed=3, days=30, mae=-3.0, mfe=8.0, entry_px=100.0):
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        r = float(rng.normal(edge, 0.8))
        net = r * 900
        out.append({"version": version, "plane": "PAPER", "entry_ts": f"2026-10-{1 + i % days:02d}T10:{i % 60:02d}:00",
                    "date": f"2026-10-{1 + i % days:02d}", "net": net, "gross": net + 60, "costs": 60.0, "r": r,
                    "regime": ("TREND", "RANGE", "VOL")[i % 3], "hour": 10 + i % 4, "expiry_day": False, "mae": mae, "mfe": mfe,
                    "hold_min": 5.0, "entry_slip": 0.5, "exit_slip": 0.5, "planned_risk": 900.0, "entry_px": entry_px,
                    "stop_distance": 12.0, "qty": 65, "reason": "TARGET" if net > 0 else "STOP"})
    return out


def mkctx(tmp_path=None, rows=None, router=None):
    db = lambda n: str(tmp_path / n) if tmp_path else ":memory:"
    audit, trials, store = AuditLog(db("a.db")), TrialLedger(db("t.db")), LabStore(db("l.db"))
    reg = Registry(audit, trials, store)
    holder = {"rows": rows or []}
    ctx = LabContext(store, trials, reg, audit, lambda: holder["rows"], router=router)
    ctx.holder = holder
    return ctx


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows priority classes")
def test_worker_really_lowers_its_process_priority_and_restores_it():
    import ctypes
    from oba.lab.automation import lower_process_priority
    k = ctypes.WinDLL("kernel32")
    k.GetCurrentProcess.restype = ctypes.c_void_p
    k.GetPriorityClass.argtypes = [ctypes.c_void_p]; k.GetPriorityClass.restype = ctypes.c_uint32
    k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    h = k.GetCurrentProcess()
    before = k.GetPriorityClass(h)
    try:
        assert lower_process_priority() is True
        assert k.GetPriorityClass(h) == 0x00004000                        # BELOW_NORMAL: the trading path wins the CPU
    finally:
        k.SetPriorityClass(h, before)


# ------------------------------------------------------------------ spec persistence
def test_spec_round_trip_keeps_the_version_hash():
    d = spec_to_dict(SPEC)
    json.dumps(d)                                                   # JSON-safe (time objects serialized)
    back = spec_from_dict(json.loads(json.dumps(d)))
    assert back.version() == SPEC.version() and back.exit.time_stop == time(14, 45) and back.contract.itm_depths == (1, 2)


# ------------------------------------------------------------------ durable, cross-process-safe state
def test_job_queue_dedupe_priority_and_atomic_claim_across_connections(tmp_path):
    a, b = LabStore(str(tmp_path / "l.db")), LabStore(str(tmp_path / "l.db"))          # two "processes"
    j1 = a.enqueue("generate", {"x": 1}, priority=5)
    assert a.enqueue("generate", {"x": 1}) is None                                       # identical queued job: no duplicate
    j2 = a.enqueue("evaluate", {}, priority=1)
    got = [a.claim_next(), b.claim_next(), a.claim_next()]
    assert [g["id"] if g else None for g in got] == [j2, j1, None]                       # priority order, each job claimed once
    a.requeue(j1, {"done": [1]})
    assert b.claim_next()["checkpoint"] == {"done": [1]}                                  # resumes from its checkpoint
    assert a.cancel(j1) and a.is_cancelled(j1)
    a.enqueue("tune", {}); a.claim_next()
    assert a.recover_running() >= 1                                                       # crash recovery


def test_registry_modes_survive_restart_and_other_process_changes(tmp_path):
    audit, trials = AuditLog(str(tmp_path / "a.db")), TrialLedger(str(tmp_path / "t.db"))
    r1 = Registry(audit, trials, LabStore(str(tmp_path / "l.db")))
    r1.add("v1"); r1.mode["v1"] = "PROBATION"; r1.probation["v1"] = {"trades": 3, "pnl": 120.0}
    r2 = Registry(audit, trials, LabStore(str(tmp_path / "l.db")))                        # restart / the Lab worker process
    assert r2.mode["v1"] == "PROBATION" and r2.probation["v1"]["trades"] == 3
    r2.add("v2"); r2.eliminate("v2", "test")
    r1.reload()
    assert r1.mode["v2"] == "ELIMINATED"
    r1.on_live_trade("v1", 50.0, 1600, [])
    r2.reload(); assert r2.probation["v1"]["trades"] == 4                                 # inner-dict mutation persisted too


def test_eliminate_never_touches_live_or_proposed_strategies(tmp_path):
    ctx = mkctx(tmp_path)
    for m in ("PROBATION", "FULL", "PROPOSED", "PAUSED"):
        ctx.registry.mode["x"] = m
        assert ctx.registry.eliminate("x", "nope") is False and ctx.registry.mode["x"] == m


def test_audit_chain_stays_valid_with_concurrent_writers_on_one_file(tmp_path):
    p = str(tmp_path / "audit.db")
    def writer(tag):
        a = AuditLog(p)
        for i in range(40):
            a.append("k", tag, {"i": i})
    ts = [threading.Thread(target=writer, args=(t,)) for t in ("lab-worker", "platform")]
    [t.start() for t in ts]; [t.join() for t in ts]
    a = AuditLog(p)
    assert len(a.rows()) == 80 and a.verify() == (True, None)                             # no forked chain


# ------------------------------------------------------------------ runner: budget, resume, isolation
def test_runner_pauses_on_budget_checkpoints_and_resumes_without_redoing_work(tmp_path):
    ctx = mkctx(tmp_path)
    t = [0.0]
    seen = []

    def slow(job, c):
        done = list(job["checkpoint"].get("done", []))
        for i in range(5):
            if i in done:
                continue
            seen.append(i); t[0] += 10; done.append(i)
            yield {"done": done}
        return {"all": len(done)}

    runner = LabRunner(ctx, {"slow": slow}, clock=lambda: t[0])
    jid = ctx.store.enqueue("slow", {})
    r1 = runner.run(25)                                                # budget for ~3 steps
    assert r1[-1]["status"] == "paused" and ctx.store.job(jid)["status"] == "queued" and len(ctx.store.job(jid)["checkpoint"]["done"]) == 3
    r2 = runner.run(1000)
    assert r2[-1]["status"] == "done" and seen == [0, 1, 2, 3, 4]       # steps 0-2 were NOT repeated
    assert ctx.store.job(jid)["result"] == {"all": 5}


def test_a_failing_or_unknown_job_never_blocks_the_others(tmp_path):
    ctx = mkctx(tmp_path)
    def boom(job, c):
        raise RuntimeError("bad data")
        yield
    def ok(job, c):
        yield {"x": 1}
        return {"fine": True}
    runner = LabRunner(ctx, {"boom": boom, "ok": ok})
    a, b, c_ = ctx.store.enqueue("boom", {}, 1), ctx.store.enqueue("mystery", {}, 2), ctx.store.enqueue("ok", {}, 3)
    res = runner.run(60)
    st = {r["id"]: r["status"] for r in res}
    assert st == {a: "failed", b: "failed", c_: "done"} and "bad data" in ctx.store.job(a)["error"]


def test_a_cancelled_job_stops_between_steps(tmp_path):
    ctx = mkctx(tmp_path)
    jid = [None]
    def cancels(job, c):
        yield {"s": 1}
        ctx.store.cancel(job["id"])
        yield {"s": 2}
        return {"never": True}
    runner = LabRunner(ctx, {"c": cancels})
    jid = ctx.store.enqueue("c", {})
    res = runner.run(60)
    assert res[-1]["status"] == "cancelled" and ctx.store.job(jid)["status"] == "cancelled" and ctx.store.job(jid)["result"] is None


# ------------------------------------------------------------------ evaluate: evidence, proposals, elimination
def test_evaluate_records_evidence_proposes_winners_eliminates_losers_and_never_promotes():
    ctx = mkctx(rows=mkrows("win", 150, 0.6) + mkrows("lose", 60, -1.0, seed=9) + mkrows("young", 20, 0.5, seed=5, days=5))
    for v in ("win", "lose", "young"):
        ctx.registry.add(v)
    runner = LabRunner(ctx)
    ctx.store.enqueue("evaluate", {})
    res = runner.run(60)
    assert res[-1]["status"] == "done" and res[-1]["result"]["evaluated"] == 3
    ev = ctx.store.latest_evidence()
    assert ev["win"]["trades"] == 150 and ev["win"]["passed"] and ev["win"]["trades_pct"] == 100 and ev["win"]["days_pct"] == 100
    assert ctx.registry.mode["win"] == "PROPOSED"                                       # a proposal for the OWNER, not a promotion
    assert ctx.registry.mode["lose"] == "ELIMINATED" and ctx.audit.rows("lab.eliminated")
    assert ctx.registry.mode["young"] == "PAPER" and ev["young"]["trades_pct"] == 20 and not ev["young"]["passed"]
    assert any("trades" in f for f in ev["young"]["failures"])
    assert "PROBATION" not in ctx.registry.mode.values() and "FULL" not in ctx.registry.mode.values()
    assert ev["win"]["low_confidence"] is True                                           # history_days default 0 < 30


def test_evaluate_is_resumable_per_strategy():
    ctx = mkctx(rows=mkrows("a", 20, 0.1) + mkrows("b", 20, 0.1, seed=4))
    ctx.registry.add("a"); ctx.registry.add("b")
    t = [0.0]
    def tick_handler(job, c):                                   # evaluate, but each step costs 10 virtual seconds
        gen = h_evaluate(job, c)
        try:
            while True:
                t[0] += 10
                yield next(gen)
        except StopIteration as e:
            return e.value
    runner = LabRunner(ctx, {"evaluate": tick_handler}, clock=lambda: t[0])
    jid = ctx.store.enqueue("evaluate", {})
    assert runner.run(10)[-1]["status"] == "paused"
    assert runner.run(1000)[-1]["result"]["evaluated"] == 1                              # only the remaining strategy was evaluated


# ------------------------------------------------------------------ generate
def test_generate_persists_specs_counts_trials_and_flags_short_history():
    ctx = mkctx()
    jid = ctx.store.enqueue("generate", {"goal": "g", "blocks": ["ema_vwap_cross"], "count": 4, "seed": 1, "window": ["2026-01-01", "2026-11-01"]})
    r = LabRunner(ctx).run(60)[-1]
    assert r["status"] == "done" and r["result"]["produced"] == 4
    specs = ctx.store.specs(origin="generator")
    assert len(specs) == 4 and ctx.trials.count() == 4
    assert all(spec_from_dict(d).version() == v for v, d, _ in specs)                   # persisted spec reproduces its version
    run = ctx.store.runs()[0]
    assert run["low_confidence"] is True and run["history_days"] == 0 and run["seed"] == 1 and run["window"] == ["2026-01-01", "2026-11-01"]
    assert run["window_hash"]


def test_generate_refuses_unapproved_blocks_and_respects_the_candidate_cap():
    ctx = mkctx()
    ctx.store.enqueue("generate", {"blocks": ["evil_block"], "count": 3})
    r = LabRunner(ctx).run(60)[-1]
    assert r["result"]["produced"] == 0 and "no approved signal block" in str(ctx.store.runs()[0]["rejected"])
    for i in range(15):
        ctx.trials.register(f"x{i}", "n", "generator")
    ctx.store.enqueue("generate", {"blocks": ["ema_vwap_cross"], "count": 5, "seed": 2})
    assert LabRunner(ctx).run(60)[-1]["result"]["produced"] == 0                         # 15 active paper candidates: capped


def test_generate_via_local_llm_validates_and_rejects_bad_specs():
    good = {"name": "g", "signal_id": "ema_vwap_cross", "params": {"fast": 5, "slow": 13}, "timeframe": 3,
            "hypothesis": "h", "exit": {"stop_distance": 12, "target_distance": 30}}
    out = json.dumps([good, {**good, "name": "bad", "exit": {"stop_distance": 500}}])
    router = LLMRouter({"ollama": Provider("ollama", lambda p: out, True)}, {"sensitive": "ollama", "nonsensitive": "ollama"})
    ctx = mkctx(router=router)
    ctx.store.enqueue("generate", {"mode": "llm", "blocks": ["ema_vwap_cross"], "goal": "g", "model": "local"})
    r = LabRunner(ctx).run(60)[-1]
    assert r["result"] == {"produced": 1, "rejected": 1, "capacity_left": 14}


# ------------------------------------------------------------------ tune
def losers_cap_rows(n=100, version="v0"):
    rows = []
    for i in range(n):
        win = i % 2 == 0
        rows.append({"version": version, "plane": "PAPER", "entry_ts": f"2026-10-{1 + i % 30:02d}T10:{i % 60:02d}:00", "date": f"2026-10-{1 + i % 30:02d}",
                     "net": 15 * 65 - 60 if win else -25 * 65 - 60, "gross": 15 * 65 if win else -25 * 65, "costs": 60.0,
                     "r": 0.5 if win else -1.5, "mae": -2.0 if win else -30.0, "mfe": 20.0 if win else 1.0, "qty": 65,
                     "entry_px": 100.0, "stop_distance": 16.0, "planned_risk": 900.0, "reason": "X", "regime": "R", "hour": 10})
    return rows


def test_whatif_math_and_conservative_assumption():
    r = {"mae": -30.0, "mfe": 25.0, "gross": 0.0, "costs": 60.0, "qty": 65}
    assert whatif_nets([r], 14, 20) == [-14 * 65 - 60]                                   # both touched -> stop assumed first
    assert whatif_nets([{**r, "mae": -2.0}], 14, 20) == [20 * 65 - 60]                   # target only
    assert whatif_nets([{**r, "mae": -2.0, "mfe": 5.0, "gross": 130.0}], 14, 20) == [130.0 - 60]   # neither: actual result


def test_tune_search_finds_a_tighter_stop_out_of_sample_and_filters_unsizeable_stops():
    res = tune_search(losers_cap_rows(), 16, 30, 50_000, 3.2, 65)
    assert res and res["improves"] and res["stop"] < 16 and res["oos_tuned"] > res["oos_base"]
    assert tune_search(losers_cap_rows(30), 16, 30, 50_000, 3.2, 65) is None            # too few trades
    assert tune_search(losers_cap_rows(), 16, 30, 5_000, 3.2, 65) is None               # no stop is sizeable at 1 lot


def test_tune_job_creates_a_new_paper_version_and_never_edits_or_touches_live():
    ctx = mkctx(rows=losers_cap_rows(version=SPEC.version()))
    v0 = SPEC.version()
    ctx.store.save_spec(v0, spec_to_dict(SPEC), "owner"); ctx.registry.add(v0)
    ctx.store.enqueue("tune", {})
    r = LabRunner(ctx).run(60)[-1]
    assert r["result"]["created"] and len(r["result"]["created"]) == 1
    nv = r["result"]["created"][0]
    assert nv != v0 and ctx.store.get_spec(nv)["exit"]["stop_distance"] < 16 and ctx.store.get_spec(v0) == spec_to_dict(SPEC)
    assert ctx.registry.mode[v0] == "PAPER" and ctx.audit.rows("lab.tuned")
    # live versions are skipped entirely
    ctx2 = mkctx(rows=losers_cap_rows(version=v0))
    ctx2.store.save_spec(v0, spec_to_dict(SPEC), "owner"); ctx2.registry.add(v0); ctx2.registry.mode[v0] = "FULL"
    ctx2.store.enqueue("tune", {})
    assert LabRunner(ctx2).run(60)[-1]["result"]["created"] == []


# ------------------------------------------------------------------ post-mortem + planner
def test_postmortem_after_elimination_has_deterministic_facts_and_labelled_narrative():
    router = LLMRouter({"ollama": Provider("ollama", lambda p: "plain story", True)}, {"sensitive": "ollama", "nonsensitive": "ollama"})
    ctx = mkctx(rows=mkrows("lose", 60, -1.0, seed=9), router=router)
    ctx.registry.add("lose")
    ctx.store.enqueue("evaluate", {}); LabRunner(ctx).run(60)
    assert ctx.registry.mode["lose"] == "ELIMINATED"
    ctx.store.enqueue("postmortem", {})
    LabRunner(ctx).run(60)
    rep = ctx.store.reports("postmortem")[0]
    assert rep["version"] == "lose" and rep["facts"]["trades"] == 60 and "authoritative" in rep["narrative"]["label"]
    ctx.store.enqueue("postmortem", {"again": 1}); LabRunner(ctx).run(60)
    assert len(ctx.store.reports("postmortem")) == 1                                     # one report per version


def test_plan_after_close_queues_the_right_jobs_without_duplicates():
    s = LabStore()
    ids = plan_after_close(s, date(2026, 11, 24), expiry_day=False, auto_generate=False)
    assert all(ids) and len(ids) == 6
    assert plan_after_close(s, date(2026, 11, 24), False, False) == [None] * 6         # same day again: nothing duplicated
    kinds = sorted(j["kind"] for j in s.jobs())
    assert kinds == ["alloc", "dataset", "drift", "evaluate", "meta", "postmortem"]
    s2 = LabStore()
    plan_after_close(s2, date(2026, 12, 1), expiry_day=True, auto_generate=True)
    assert sorted(j["kind"] for j in s2.jobs()) == ["alloc", "dataset", "drift", "evaluate", "generate", "meta", "postmortem", "tune"]


# ------------------------------------------------------------------ platform + API integration
D, E = date(2026, 11, 24), date(2026, 12, 1)


def test_platform_loads_lab_candidates_halts_eliminated_and_wires_research_steps(tmp_path):
    p = build(tmp_path, D, E)
    own = p.add_strategy(SPEC)
    assert p.lab.get_spec(own) == spec_to_dict(SPEC)                                     # owner specs persist too
    cand = StrategySpec("c1", "ema_vwap_cross", {"fast": 3, "slow": 8}, exit=ExitPlan(stop_distance=12, target_distance=30), hypothesis="h")
    p.lab.save_spec(cand.version(), spec_to_dict(cand), "generator"); p.trials.register(cand.version(), "c1", "generator")
    assert p.load_candidates() == [cand.version()] and cand.version() in p.planes
    assert p.registry.eliminate(cand.version(), "test")
    p.apply_registry_state()
    assert p.planes[cand.version()].acct.soft_stop and not p.planes[own].acct.soft_stop
    ok, _ = p.startup()
    assert {s["id"]: s["status"] for s in p.runsheet.view()}["evaluation_updates"] == "pending"      # deferrable: not run at startup
    p.run_research()
    sheet = {s["id"]: s for s in p.runsheet.view()}
    assert sheet["evaluation_updates"]["status"] == "done" and sheet["post_mortems"]["status"] == "done"
    assert sheet["generator"]["status"] == "skipped" and sheet["generator"]["note"] == "no action wired"   # auto_generate is off
    p.close_out()
    assert {"evaluate", "postmortem"} <= {j["kind"] for j in p.lab.jobs()}                  # research queued, close-out did not wait


def test_api_generate_validation_listing_and_cancel(tmp_path):
    p = build(tmp_path, D, E)
    p.add_strategy(SPEC)
    st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin("1234"), platform=p)
    c = TestClient(create_app(st))
    assert c.post("/lab/generate", json={}).status_code == 401
    h = {"Authorization": "Bearer " + c.post("/login", json={"pin": "1234"}).json()["token"]}
    assert c.post("/lab/generate", json={"blocks": ["nope"]}, headers=h).status_code == 400
    assert c.post("/lab/generate", json={"count": 99}, headers=h).status_code == 400
    assert c.post("/lab/generate", json={"mode": "wild"}, headers=h).status_code == 400
    body = {"goal": "find trend", "blocks": ["ema_vwap_cross"], "count": 3, "window_from": "2026-01-01", "window_to": "2026-11-01"}
    r = c.post("/lab/generate", json=body, headers=h).json()
    assert r["queued"] and c.post("/lab/generate", json=body, headers=h).json()["queued"] is False   # no duplicate work
    lab = c.get("/lab", headers=h).json()
    assert "ema_vwap_cross" in lab["blocks"] and lab["need"] == {"trades": 100, "days": 28} and lab["jobs"][0]["kind"] == "generate"
    assert c.post(f"/lab/jobs/{r['job']}/cancel", headers=h).json()["cancelled"] is True
    jid = c.post("/lab/generate", json={**body, "seed": 7}, headers=h).json()["job"]
    res = c.post("/lab/run", headers=h).json()["results"]
    assert res and res[-1]["status"] == "done" and c.get("/lab", headers=h).json()["runs"][0]["seed"] == 7
