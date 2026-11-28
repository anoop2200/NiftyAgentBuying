"""Lab automation (section 10, 12.1): resumable background jobs with checkpoints, run by a LOW-PRIORITY worker.

Jobs: evaluate (evidence + promotion proposals + fast elimination), generate (declarative specs only), tune (new versions
inside bounds, walk-forward), postmortem (read-only). Agents add safety only: nothing here promotes or touches live; a
passing candidate becomes a PROPOSAL the owner approves in the UI (P5, D41).
"""
from __future__ import annotations

import time as _time
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Callable, Iterator

import numpy as np

from ..core.audit import AuditLog
from ..risk.sizing import capital_adequacy
from ..strategy.model import SIGNAL_REGISTRY, StrategySpec, spec_from_dict, spec_to_dict
from . import permissions
from .evaluation import TradeRec
from .generator import Generator, STOP_RANGE, TARGET_RANGE
from .llm import LLMRouter
from .postmortem import report as postmortem_report
from .promotion import MIN_DAYS, MIN_TRADES, Registry, is_clear_loser, promotion_gate
from .store import LabStore
from .trials import TrialLedger
from .tuner import propose_version

MIN_TUNE_TRADES = 60
BLOCK_GRIDS = {"ema_vwap_cross": {"params.fast": [5, 9], "params.slow": [13, 21]}}
EXIT_GRID = {"exit.stop_distance": [10, 12, 14], "exit.target_distance": [24, 30, 40]}


@dataclass
class LabContext:
    store: LabStore
    trials: TrialLedger
    registry: Registry
    audit: AuditLog
    rows: Callable[[], list[dict]]                  # dossier rows (all planes)
    equity: float = 50_000.0
    risk_pct: float = 3.2
    lot_size: int = 65
    router: LLMRouter | None = None
    history_days: Callable[[], int] = lambda: 0
    history_rows: Callable[[], int] = lambda: 0
    settings: object = None                         # set by open_lab (worker time budgets)
    hist_dir: str | None = None                     # Dhan-only backtest cache (data/hist)
    allow_fixture: bool = False                     # unit tests ONLY: production never reads non-Dhan data
    screen: bool = False                            # new candidates must pass a historical screen before paper trading


def rows_to_trades(rows: list[dict]) -> list[TradeRec]:
    return [TradeRec(net=r["net"], gross=r["gross"], costs=r["costs"], r=r["r"], regime=r.get("regime") or "UNKNOWN",
                     hour=r.get("hour") or 10, expiry_day=bool(r.get("expiry_day")), mae=r.get("mae", 0.0),
                     mfe=r.get("mfe", 0.0), hold_min=r.get("hold_min", 0.0), entry_slip=r.get("entry_slip", 0.0),
                     exit_slip=r.get("exit_slip", 0.0), planned_risk=r.get("planned_risk", 0.0), day=r.get("date") or "")
            for r in rows]


def paper_rows(ctx: LabContext, version: str) -> list[dict]:
    return sorted((r for r in ctx.rows() if r["version"] == version and r["plane"] == "PAPER"), key=lambda r: r.get("entry_ts") or "")


# ============================================================================ evaluate
def h_evaluate(job: dict, ctx: LabContext) -> Iterator[dict]:
    """Per-strategy evidence: trades toward 100, days toward 28, the gate, proposals and fast elimination."""
    done: list[str] = list(job["checkpoint"].get("done", []))
    ctx.registry.reload()
    summary = {"evaluated": 0, "proposed": [], "eliminated": []}
    for v in [v for v, m in ctx.registry.mode.items() if m in ("PAPER", "PROBATION", "FULL") and v not in done]:
        rows = paper_rows(ctx, v)                                       # the paper twin always provides the evidence
        trades = rows_to_trades(rows)
        days = len({r["date"] for r in rows if r.get("date")})
        adequacy = None
        if rows:
            last = rows[-1]
            adequacy = capital_adequacy(ctx.equity, ctx.risk_pct, ctx.lot_size, last["entry_px"], last["stop_distance"])
        gate, rep = promotion_gate(trades, days, ctx.trials, adequacy)
        o = rep["overall"]
        ev = {"trades": len(trades), "days": days, "trades_pct": min(len(trades) / MIN_TRADES * 100, 100),
              "days_pct": min(days / MIN_DAYS * 100, 100), "passed": gate.passed, "failures": gate.failures(),
              "expectancy_r": o["expectancy_r"], "ci_lo": o["ci_lo"], "ci_hi": o["ci_hi"], "net": o["net"],
              "low_confidence": ctx.history_days() < 30, "mode": ctx.registry.mode.get(v)}
        ctx.store.add_evidence(v, ev)
        summary["evaluated"] += 1
        if ctx.registry.mode.get(v) == "PAPER":
            if is_clear_loser(trades, ctx.trials) and ctx.registry.eliminate(v, "clear loser: CI upper bound below zero"):
                summary["eliminated"].append(v); ctx.store.set_spec_status(v, "ELIMINATED")
            elif gate.passed and ctx.registry.propose(v, gate):
                summary["proposed"].append(v)
        done.append(v)
        yield {"done": done}
        if ctx.store.is_cancelled(job["id"]):
            return {**summary, "cancelled": True}
    return summary


# ============================================================================ generate
def h_generate(job: dict, ctx: LabContext) -> Iterator[dict]:
    """Manual trigger or automatic. Inputs: goal, blocks, data window, count, model, seed (all recorded)."""
    p = job["params"]
    assert permissions.allowed("generator", "write", "draft_spec")
    blocks = [b for b in p.get("blocks") or list(SIGNAL_REGISTRY) if b in SIGNAL_REGISTRY]        # approved blocks only
    goal, seed = p.get("goal", "explore"), int(p.get("seed", 1))
    window = tuple(p.get("window") or ("", ""))
    def admit(s):
        v = s.version()
        ctx.store.save_spec(v, spec_to_dict(s), "generator", "SCREEN" if ctx.screen else "PAPER")
        if ctx.screen:
            ctx.trials.set_status(v, "SCREEN")          # not an active paper candidate until it passes the screen

    gen = Generator(ctx.trials, ctx.router, model=p.get("model", "programmatic"), on_admit=admit)
    produced, rejected = [], []
    if not blocks:
        rejected.append("no approved signal block selected")
    elif p.get("mode", "sweep") == "llm":
        rec = gen.from_llm(goal, blocks, seed, window, ctx.history_rows())
        produced, rejected = rec.produced, rec.rejected
        yield {"mode": "llm"}
    else:
        per_block = max(1, int(p.get("count", 5)) // len(blocks))
        for i, b in enumerate(blocks):
            base = {"name": f"gen-{b}", "signal_id": b, "params": {}, "timeframe": 3, "hypothesis": goal,
                    "exit": {"stop_distance": 12.0, "target_distance": 30.0, "bar_close_exit": True}}
            grid = {**BLOCK_GRIDS.get(b, {}), **EXIT_GRID}
            rec = gen.sweep(base, grid, goal, seed + i, window, ctx.history_rows(), n=per_block)
            produced += rec.produced; rejected += rec.rejected
            yield {"blocks_done": i + 1}
            if ctx.store.is_cancelled(job["id"]):
                break
    if ctx.screen and produced:                          # queue the historical screen for exactly these candidates
        ctx.store.enqueue("backtest", {"versions": produced, "stress": True, "screen": True}, priority=3)
    hd = ctx.history_days()
    ctx.store.add_run({"goal": goal, "blocks": blocks, "window": list(window), "requested": p.get("count"), "seed": seed,
                       "model": p.get("model", "programmatic"), "produced": produced, "rejected": rejected[:50],
                       "history_days": hd, "low_confidence": hd < 30,
                       "window_hash": gen.runs[-1].window_hash if gen.runs else "", "prompt_version": "v1"})
    ctx.audit.append("lab.generated", "generator", {"produced": len(produced), "rejected": len(rejected), "goal": goal})
    return {"produced": len(produced), "rejected": len(rejected), "capacity_left": gen.capacity()}


# ============================================================================ tune (MAE/MFE what-if + walk-forward)
def whatif_nets(rows: list[dict], stop: float, target: float | None) -> list[float]:
    """Net P&L per trade if this stop/target had been used, from recorded MAE/MFE. APPROXIMATION: ignores path order
    (assumes the stop hit first when both levels were touched: conservative) and slippage beyond the level."""
    out = []
    for r in rows:
        q = max(r.get("qty", 0), 1)
        if abs(r["mae"]) >= stop:
            pts = -stop
        elif target is not None and r["mfe"] >= target:
            pts = target
        else:
            pts = r["gross"] / q
        out.append(pts * q - r["costs"])
    return out


def tune_search(rows: list[dict], stop0: float, target0: float | None, equity: float, risk_pct: float,
                lot: int, folds: int = 3) -> dict | None:
    """Grid around the current plan; choose on TRAIN, score on the next block (expanding window, causal)."""
    n = len(rows)
    if n < MIN_TUNE_TRADES:
        return None
    stops = sorted({round(min(max(stop0 * m, STOP_RANGE[0]), STOP_RANGE[1]), 1) for m in (0.6, 0.8, 1.0, 1.2, 1.4)})
    targets = [None] if target0 is None else sorted({round(min(max(target0 * m, TARGET_RANGE[0]), TARGET_RANGE[1]), 1) for m in (0.7, 1.0, 1.4)})
    ask = float(np.median([r["entry_px"] for r in rows]))
    stops = [s for s in stops if capital_adequacy(equity, risk_pct, lot, ask, s)["adequate"]]      # must be sizeable at 1 lot
    if not stops:
        return None
    grid = [(s, t) for s in stops for t in targets]
    base = max(30, n // 2)
    step = max(1, (n - base) // folds)
    oos_tuned, oos_base = [], []
    for k in range(folds):
        tr, te = rows[: base + k * step], rows[base + k * step: base + (k + 1) * step]
        if not te:
            continue
        best = max(grid, key=lambda g: float(np.mean(whatif_nets(tr, *g))))
        oos_tuned += whatif_nets(te, *best)
        oos_base += [r["net"] for r in te]
    if not oos_tuned:
        return None
    best_all = max(grid, key=lambda g: float(np.mean(whatif_nets(rows, *g))))
    t_, b_ = float(np.mean(oos_tuned)), float(np.mean(oos_base))
    return {"stop": best_all[0], "target": best_all[1], "oos_tuned": t_, "oos_base": b_, "improves": t_ > b_ and t_ > 0}


def h_tune(job: dict, ctx: LabContext) -> Iterator[dict]:
    """Never edits a live version: creates a NEW version that re-enters paper and restarts its evidence clock."""
    assert permissions.allowed("tuner", "write", "draft_version")
    ctx.registry.reload()
    done: list[str] = list(job["checkpoint"].get("done", []))
    live = {v for v, m in ctx.registry.mode.items() if m in ("PROBATION", "FULL", "PROPOSED")}
    out = {"considered": 0, "created": [], "skipped": {}}
    for v, spec_d, _ in ctx.store.specs(status="PAPER"):
        if v in done or v in live or ctx.registry.mode.get(v) != "PAPER":
            continue
        rows = paper_rows(ctx, v)
        spec = spec_from_dict(spec_d)
        sd, td = spec.exit.stop_distance, spec.exit.target_distance
        res = tune_search(rows, sd, td, ctx.equity, ctx.risk_pct, ctx.lot_size) if sd else None
        out["considered"] += 1
        if res is None:
            out["skipped"][v] = f"needs {MIN_TUNE_TRADES}+ paper trades and a sizeable stop"
        elif not res["improves"]:
            out["skipped"][v] = "no out-of-sample improvement"
        else:
            bounds = {"stop_distance": (max(STOP_RANGE[0], sd * 0.6), min(STOP_RANGE[1], sd * 1.4))}
            changes = {"stop_distance": res["stop"]}
            if td is not None and res["target"] is not None:
                bounds["target_distance"] = (max(TARGET_RANGE[0], td * 0.7), min(TARGET_RANGE[1], td * 1.4))
                changes["target_distance"] = res["target"]
            new, why = propose_version(spec, changes, bounds, ctx.trials, live)
            if new is None:
                out["skipped"][v] = why
            else:
                nv = new.version()
                ctx.store.save_spec(nv, spec_to_dict(new), "tuner")
                ctx.audit.append("lab.tuned", "tuner", {"from": v, "to": nv, "changes": changes,
                                                       "oos_tuned": res["oos_tuned"], "oos_base": res["oos_base"]})
                out["created"].append(nv)
        done.append(v)
        yield {"done": done}
        if ctx.store.is_cancelled(job["id"]):
            break
    return out


# ============================================================================ post-mortem
def h_postmortem(job: dict, ctx: LabContext) -> Iterator[dict]:
    """Read-only: after a demotion/elimination, deterministic facts (+ labelled LLM narrative if a local model exists)."""
    assert permissions.allowed("postmortem", "write", "report")
    have = {r["version"] for r in ctx.store.reports("postmortem")}
    todo = []
    for kind in ("lab.demoted", "lab.eliminated"):
        for row in ctx.audit.rows(kind):
            v = row["payload"]["v"]
            if v not in have and v not in todo:
                todo.append(v)
    n = 0
    for v in todo:
        rows = paper_rows(ctx, v)
        ctx.store.add_report("postmortem", v, postmortem_report(rows_to_trades(rows), ctx.router, [r["reason"] for r in rows]))
        n += 1
        yield {"done": n}
    return {"reports": n}


# ============================================================================ backtest / historical screen
def h_backtest(job: dict, ctx: LabContext) -> Iterator[dict]:
    """Replay cached DHAN 1-minute history through the real pipeline for the chosen versions. Resumable day by day.
    With screen=True the candidates' status becomes PAPER (not clearly bad) or SCREEN_FAILED (clear loser)."""
    from ..backtest.engine import BacktestConfig, run_day
    from ..backtest.screen import MIN_SCREEN_TRADES, build_report
    from ..backtest.sources import ParquetSource
    p, cp = job["params"], job["checkpoint"]
    if not ctx.hist_dir:
        raise RuntimeError("no history cache configured")
    src = ParquetSource(ctx.hist_dir, allow_fixture=ctx.allow_fixture)        # enforces: Dhan data only
    days = [d for d in src.days() if (not p.get("date_from") or d.isoformat() >= p["date_from"])
            and (not p.get("date_to") or d.isoformat() <= p["date_to"])]
    if not days:
        raise RuntimeError("no cached Dhan history in range: run `python -m oba hist-fetch <from> <to>` first")
    versions = list(p.get("versions") or [v for v, _, _ in ctx.store.specs(status="SCREEN")])
    specs = {}
    for v in versions:
        d = ctx.store.get_spec(v)
        if d is None:
            raise RuntimeError(f"unknown strategy version {v}")
        specs[v] = spec_from_dict(d)
    expiries = src.expiries()
    base = dict(spread_pct=float(p.get("spread_pct", 0.25)))

    def phase(name: str, mult: float, subset: list[str]):
        c = cp.get(name) or {"done": [], "state": {}, "rows": []}
        sub = {v: specs[v] for v in subset}
        cfg = BacktestConfig(spread_mult=mult, equity=ctx.equity, lot_size=ctx.lot_size, **base)
        for d in days:
            if d.isoformat() in c["done"]:
                continue
            r = run_day(src, d, sub, c["state"], cfg, expiries)
            c["rows"] += r.rows
            c["done"].append(d.isoformat())
            cp[name] = c
            yield dict(cp)
            if ctx.store.is_cancelled(job["id"]):
                return
        return

    yield from phase("p1", 1.0, versions)
    if ctx.store.is_cancelled(job["id"]):
        return {"cancelled": True}
    rows1 = {v: [r for r in cp["p1"]["rows"] if r["version"] == v] for v in versions}
    stress_set = [v for v in versions if p.get("stress", True) and len(rows1[v]) >= MIN_SCREEN_TRADES
                  and sum(r["r"] for r in rows1[v]) > 0]                       # stress only what is positive at 1x
    if stress_set:
        yield from phase("p2", 2.0, stress_set)
    out = {"screened": {}, "days": len(days)}
    for v in versions:
        stress_rows = [r for r in cp.get("p2", {}).get("rows", []) if r["version"] == v] if v in stress_set else None
        by_day: dict[str, float] = {}
        eq = ctx.equity
        curve = []
        for d in days:
            eq += sum(r["net"] for r in rows1[v] if r["date"] == d.isoformat())
            curve.append(eq)
        rep = build_report(v, rows1[v], curve, [d.isoformat() for d in days], src.coverage(),
                           {"spread_pct": base["spread_pct"], "stress_mult": 2.0, "equity": ctx.equity}, ctx.trials, stress_rows, {}, 0)
        ctx.store.add_report("backtest", v, rep)
        out["screened"][v] = rep["verdict"]
        if p.get("screen") and ctx.store.get_spec(v) is not None:
            if rep["verdict"] == "FAIL":
                ctx.store.set_spec_status(v, "SCREEN_FAILED"); ctx.trials.set_status(v, "SCREEN_FAILED")
                ctx.audit.append("lab.screen_failed", "lab", {"v": v, "why": rep["reason"]})
            else:
                ctx.store.set_spec_status(v, "PAPER"); ctx.trials.set_status(v, "PAPER")
                ctx.audit.append("lab.screen_passed", "lab", {"v": v, "verdict": rep["verdict"], "why": rep["reason"]})
    return out


def h_dataset(job: dict, ctx: LabContext) -> Iterator[dict]:
    """ML step 1: rebuild the labelled signal dataset (data/ml/signals.parquet) for every PAPER strategy from the
    Dhan history cache. One uninterrupted step (block state is not checkpointed); it is queued after the close."""
    from ..backtest.sources import ParquetSource
    from ..ml.dataset import LabelConfig, update
    from pathlib import Path
    if not ctx.hist_dir:
        raise RuntimeError("no history cache configured")
    specs = {v: spec_from_dict(d) for v, d, _ in ctx.store.specs(status="PAPER")}
    if not specs:
        return {"rows": 0, "note": "no PAPER strategies"}
    cfg = LabelConfig()
    man = update(ParquetSource(ctx.hist_dir, allow_fixture=ctx.allow_fixture), specs, Path(ctx.hist_dir).parent / "ml", cfg)
    ctx.audit.append("ml.dataset_built", "lab", {"rows": man["rows"], "added": man["added"], "last": man["last"]})
    return {"rows": man["rows"], "added": man["added"], "first": man["first"], "last": man["last"],
            "per_strategy": {v: {k: s[k] for k in ("name", "signals", "win_rate", "avg_r", "elig_avg_r")} for v, s in man["summary"].items()}}
    yield {}                                                       # generator protocol (never reached)


def h_drift(job: dict, ctx: LabContext) -> Iterator[dict]:
    """ML step 2: walk-forward learned regimes + drift report. FLAGS only (audit + report); never pauses or changes a
    strategy by itself: that stays the owner's decision (P5)."""
    from pathlib import Path
    from ..backtest.sources import ParquetSource
    from ..ml.jobs import regime_and_drift
    if not ctx.hist_dir:
        raise RuntimeError("no history cache configured")
    rep = regime_and_drift(ParquetSource(ctx.hist_dir, allow_fixture=ctx.allow_fixture), Path(ctx.hist_dir).parent / "ml")
    ctx.store.add_report("drift", "market", rep)
    if rep.get("flags"):
        ctx.audit.append("ml.drift_flagged", "lab", {"flags": rep["flags"][:20]})
    return {"ok": rep.get("ok"), "flags": rep.get("flags", [])[:10], "note": rep.get("note")}
    yield {}                                                       # generator protocol (never reached)


def h_meta(job: dict, ctx: LabContext) -> Iterator[dict]:
    """ML step 3: walk-forward evaluation of the take/skip (meta-label) model; saves a CANDIDATE model and re-evaluates
    the PAPER filter rule (skip-only, after a positive live shadow test, with notice: ml/filter.py)."""
    from pathlib import Path
    from ..ml.jobs import meta_label
    if not ctx.hist_dir:
        raise RuntimeError("no history cache configured")
    mode = ctx.settings.get("ml.filter_mode") if ctx.settings is not None else "auto"
    rep = meta_label(Path(ctx.hist_dir).parent / "ml", mode)
    flt = rep.get("filter") or {}
    if flt.get("changed"):
        ctx.audit.append("auto.ml_filter_" + ("on" if flt["active"] else "off"), "lab", {"reason": flt.get("reason")})
    ctx.store.add_report("meta", "all", rep)
    ctx.audit.append("ml.meta_evaluated", "lab", {k: rep.get(k) for k in ("verdict", "gain_r", "gain_ci90", "auc", "signals")})
    return {k: rep.get(k) for k in ("ok", "verdict", "gain_r", "gain_ci90", "take_rate", "auc", "note")}
    yield {}                                                       # generator protocol (never reached)


def h_alloc(job: dict, ctx: LabContext) -> Iterator[dict]:
    """ML step 4: regime allocator (walk-forward, alone and stacked on the take/skip model). Paper shadow only: it
    records weights; changing any size needs the owner's approval (P5)."""
    from pathlib import Path
    from ..ml.jobs import allocate
    if not ctx.hist_dir:
        raise RuntimeError("no history cache configured")
    rep = allocate(Path(ctx.hist_dir).parent / "ml")
    ctx.store.add_report("alloc", "all", {k: v for k, v in rep.items() if k != "table"})
    ctx.audit.append("ml.alloc_evaluated", "lab", {k: rep.get(k) for k in ("verdict", "gain_per_risk_r", "gain_ci90")})
    return {k: rep.get(k) for k in ("ok", "verdict", "gain_per_risk_r", "gain_ci90", "alloc_max_dd_r", "base_max_dd_r", "note")}
    yield {}                                                       # generator protocol (never reached)


def h_book(job: dict, ctx: LabContext) -> Iterator[dict]:
    """Strategy Book: backtest on the Dhan history, the spec's validation trades, and paper-vs-backtest parity."""
    from pathlib import Path
    from ..book.jobs import book_report
    if not ctx.hist_dir:
        raise RuntimeError("no history cache configured")
    rep = book_report(Path(ctx.hist_dir).parent)
    ctx.audit.append("book.evaluated", "lab", {"net": (rep.get("stats") or {}).get("ALL", {}).get("net"),
                                               "validation": [v["status"] for v in rep.get("validation", [])],
                                               "parity": (rep.get("parity") or {}).get("status")})
    return {"ok": rep.get("ok"), "trades": len(rep.get("trades", [])), "parity": (rep.get("parity") or {}).get("status")}
    yield {}                                                       # generator protocol (never reached)


HANDLERS: dict[str, Callable[[dict, LabContext], Iterator[dict]]] = {
    "evaluate": h_evaluate, "generate": h_generate, "tune": h_tune, "postmortem": h_postmortem, "backtest": h_backtest,
    "dataset": h_dataset, "drift": h_drift, "meta": h_meta, "alloc": h_alloc, "book": h_book}


# ============================================================================ runner + planner
class LabRunner:
    """Executes queued jobs within a TIME BUDGET; a job that does not finish is checkpointed and requeued (resumable).
    Run it in a separate low-priority process so research can never slow the trading path (P1, 12.5)."""

    def __init__(self, ctx: LabContext, handlers=None, clock: Callable[[], float] = _time.monotonic):
        self.ctx, self.handlers, self.clock = ctx, handlers or HANDLERS, clock

    def run(self, budget_s: float, kinds: list[str] | None = None) -> list[dict]:
        t_end, out = self.clock() + budget_s, []
        while self.clock() < t_end:
            job = self.ctx.store.claim_next(kinds)
            if job is None:
                break
            h = self.handlers.get(job["kind"])
            if h is None:
                self.ctx.store.fail(job["id"], f"unknown job kind {job['kind']}")
                out.append({"id": job["id"], "status": "failed"}); continue
            gen, last = h(job, self.ctx), job["checkpoint"]
            try:
                while True:
                    last = next(gen)
                    self.ctx.store.checkpoint(job["id"], last)
                    if self.ctx.store.is_cancelled(job["id"]):
                        break
                    if self.clock() >= t_end:                         # budget used: pause, never lose work
                        self.ctx.store.requeue(job["id"], last)
                        out.append({"id": job["id"], "kind": job["kind"], "status": "paused"})
                        return out
            except StopIteration as e:
                if self.ctx.store.is_cancelled(job["id"]):
                    out.append({"id": job["id"], "status": "cancelled"}); continue
                self.ctx.store.finish(job["id"], e.value or {})
                out.append({"id": job["id"], "kind": job["kind"], "status": "done", "result": e.value})
                continue
            except Exception as ex:                                   # a failing job never blocks trading or other jobs
                self.ctx.store.fail(job["id"], f"{type(ex).__name__}: {ex}")
                out.append({"id": job["id"], "kind": job["kind"], "status": "failed", "error": str(ex)})
                continue
            out.append({"id": job["id"], "status": "cancelled"})
        return out


def plan_after_close(store: LabStore, day: date, expiry_day: bool, auto_generate: bool, generate_count: int = 5) -> list[int | None]:
    """What to queue after the mandatory close-out. Duplicates are ignored by the queue."""
    ids = [store.enqueue("evaluate", {"day": day.isoformat()}, priority=1),
           store.enqueue("postmortem", {"day": day.isoformat()}, priority=3),
           store.enqueue("dataset", {"day": day.isoformat()}, priority=2),
           store.enqueue("drift", {"day": day.isoformat()}, priority=2),
           store.enqueue("meta", {"day": day.isoformat()}, priority=2),
           store.enqueue("alloc", {"day": day.isoformat()}, priority=2)]
    if expiry_day:
        ids.append(store.enqueue("tune", {"day": day.isoformat()}, priority=4))
    if auto_generate:
        ids.append(store.enqueue("generate", {"goal": "scheduled exploration", "count": generate_count,
                                              "seed": day.toordinal(), "mode": "sweep"}, priority=5))
    return ids


def lower_process_priority() -> bool:
    """Windows: BELOW_NORMAL for the research worker so the trading path always wins the CPU (12.5)."""
    try:
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetCurrentProcess.restype = ctypes.c_void_p            # a 64-bit pseudo-handle: default int would truncate it
        k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k.SetPriorityClass.restype = ctypes.c_int
        k.GetPriorityClass.argtypes = [ctypes.c_void_p]
        k.GetPriorityClass.restype = ctypes.c_uint32
        h = k.GetCurrentProcess()
        return bool(k.SetPriorityClass(h, 0x00004000)) and k.GetPriorityClass(h) == 0x00004000
    except Exception:
        return False


def open_lab(data_dir, equity: float = 50_000.0, lot_size: int = 65) -> tuple[LabContext, LabRunner]:
    """Open the shared Lab state from a data directory WITHOUT the trading stack (used by the separate worker process)."""
    from pathlib import Path
    from ..core.secretbox import default_box
    from ..core.settings import SettingsService
    from ..engine.dossier_store import DossierStore
    d = Path(data_dir)
    audit = AuditLog(str(d / "audit.db"))
    settings = SettingsService(audit, str(d / "settings.db"), default_box())
    trials, store = TrialLedger(str(d / "trials.db")), LabStore(str(d / "lab.db"))
    reg = Registry(audit, trials, store)
    router = None
    try:                                              # local Ollama only (opt-in): strategy/trade data never leaves this PC
        if not settings.get("lab.llm_enabled"):
            raise RuntimeError("LLM disabled")
        from .providers import httpx_json_post, ollama_provider
        router = LLMRouter({"ollama": ollama_provider(settings.get("ollama.base_url"), settings.get("ollama.model"), httpx_json_post)},
                           {"sensitive": "ollama", "nonsensitive": "ollama"})
    except Exception:
        pass
    dossiers = DossierStore(str(d / "dossiers.db"))
    ctx = LabContext(store, trials, reg, audit, dossiers.rows, equity, settings.get("risk.per_trade_pct"), lot_size, router)
    ctx.settings = settings                           # worker reads its time budgets from here
    ctx.hist_dir, ctx.screen = str(d / "hist"), bool(settings.get("lab.screen_candidates"))
    return ctx, LabRunner(ctx)
