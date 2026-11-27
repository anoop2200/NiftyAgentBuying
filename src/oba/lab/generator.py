"""Generator agent (10.5, D42): writes DECLARATIVE specs from approved blocks only; never code, never touches live.
Pre-registration: parameters frozen by content hash before paper trading. Trial ledger counts all. Rate-limited."""
from __future__ import annotations

import hashlib
import itertools
import json
import random
from dataclasses import dataclass, field
from datetime import time

from ..strategy.model import SIGNAL_REGISTRY, ContractRule, ExitPlan, Filters, StrategySpec
from .llm import LLMRouter
from .trials import TrialLedger

MAX_CONCURRENT = 15
MAX_PER_RUN = 20
ALLOWED_DEPTHS = (0, 1, 2)
ALLOWED_TF = (1, 3)
STOP_RANGE = (5.0, 40.0)
TARGET_RANGE = (5.0, 120.0)


@dataclass
class RunRecord:
    seed: int
    window_hash: str
    model: str
    prompt_version: str
    goal: str
    produced: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)


def window_hash(data_window: tuple[str, str], n_rows: int) -> str:
    return hashlib.sha256(f"{data_window}|{n_rows}".encode()).hexdigest()[:12]


def validate_spec_dict(d: dict) -> tuple[StrategySpec | None, str]:
    """Grammar/allow-list check for LLM-proposed specs. Anything outside the approved blocks is rejected."""
    try:
        if d["signal_id"] not in SIGNAL_REGISTRY:
            return None, "unknown signal block"
        ex = d.get("exit", {})
        sd, td = ex.get("stop_distance"), ex.get("target_distance")
        if sd is None or not (STOP_RANGE[0] <= sd <= STOP_RANGE[1]):
            return None, "stop out of range / missing"
        if td is not None and not (TARGET_RANGE[0] <= td <= TARGET_RANGE[1]):
            return None, "target out of range"
        depths = tuple(d.get("contract", {}).get("itm_depths", (1, 2)))
        if not set(depths) <= set(ALLOWED_DEPTHS):
            return None, "depth not allowed"
        tf = d.get("timeframe", 3)
        if tf not in ALLOWED_TF:
            return None, "timeframe not allowed"
        ts = ex.get("time_stop")
        spec = StrategySpec(
            name=d["name"], signal_id=d["signal_id"], params=dict(d.get("params", {})), timeframe=tf,
            contract=ContractRule(int(d.get("contract", {}).get("strike_grid", 100)), depths),
            exit=ExitPlan(stop_distance=sd, target_distance=td, trail_jump=ex.get("trail_jump"),
                          bar_close_exit=bool(ex.get("bar_close_exit", False)),
                          time_stop=time(*map(int, ts.split(":"))) if ts else None),
            hypothesis=d.get("hypothesis", ""))
        if not spec.hypothesis:
            return None, "missing hypothesis"
        return spec, ""
    except Exception as e:
        return None, f"malformed: {e!r}"


class Generator:
    def __init__(self, trials: TrialLedger, router: LLMRouter | None = None, model: str = "local", on_admit=None):
        self.trials, self.router, self.model = trials, router, model
        self.on_admit = on_admit            # called with each ADMITTED spec so it can be persisted and run as a paper twin
        self.runs: list[RunRecord] = []

    def capacity(self) -> int:
        return max(0, MAX_CONCURRENT - self.trials.active_paper())

    def sweep(self, base: dict, grid: dict[str, list], goal: str, seed: int, window: tuple[str, str], n_rows: int,
              n: int = 10) -> RunRecord:
        """Programmatic search (parameter sweeps / recombination) complements the LLM."""
        rec = RunRecord(seed, window_hash(window, n_rows), "programmatic", "n/a", goal)
        combos = list(itertools.product(*grid.values()))
        random.Random(seed).shuffle(combos)
        budget = min(n, MAX_PER_RUN, self.capacity())
        for combo in combos:
            if len(rec.produced) >= budget:
                break
            d = json.loads(json.dumps(base))
            for k, v in zip(grid, combo):
                node = d
                *path, leaf = k.split(".")
                for p in path:
                    node = node.setdefault(p, {})
                node[leaf] = v
            d["name"] = f"{base['name']}-{'-'.join(str(c) for c in combo)}"
            self._admit(d, rec)
        self.runs.append(rec)
        return rec

    def from_llm(self, goal: str, blocks: list[str], seed: int, window: tuple[str, str], n_rows: int,
                 prompt_version: str = "v1") -> RunRecord:
        rec = RunRecord(seed, window_hash(window, n_rows), self.model, prompt_version, goal)
        if self.router is None:
            self.runs.append(rec); return rec
        prompt = f"goal={goal}; blocks={blocks}; return JSON list of strategy spec dicts with hypothesis; seed={seed}"
        out = self.router.call("generate", prompt, prompt_version)        # local model: touches owner strategies
        if out:
            try:
                for d in json.loads(out)[: min(MAX_PER_RUN, self.capacity())]:
                    self._admit(d, rec)
            except Exception:
                rec.rejected.append("unparseable output")
        self.runs.append(rec)
        return rec

    def _admit(self, d: dict, rec: RunRecord) -> None:
        spec, why = validate_spec_dict(d)
        if spec is None:
            rec.rejected.append(f"{d.get('name', '?')}: {why}")
            return
        v = spec.version()                                  # pre-registration: params frozen by hash
        if self.trials.register(v, spec.name, "generator", spec.hypothesis, f"seed={rec.seed}"):
            rec.produced.append(v)
            if self.on_admit:
                self.on_admit(spec)
        else:
            rec.rejected.append(f"{spec.name}: duplicate")
