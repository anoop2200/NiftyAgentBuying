"""Strategy Runtime (7.4, 7.5, D22, D23).

One instance of the signal block runs per candidate contract (CE/PE x depth), all warm from session open.
A signal counts only if its instance's contract matches the contract rule NOW. One position per strategy:
a signal while holding is a logged missed signal. Not-warm instances may not enter.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..core.instruments import InstrumentProfile
from .model import SIGNAL_REGISTRY, Signal, StrategySpec


@dataclass
class Missed:
    strategy: str
    signal_id: str
    reason: str      # IN_POSITION | NOT_WARM | CONTRACT_MISMATCH | FILTERED:<x>
    contract: str = ""


@dataclass
class Candidate:
    side: str
    depth: int
    strike: float
    contract: str
    signal_id: str
    sub_type: str
    confidence: float
    rationale: str
    stop: float | None = None                 # chart-level stop/target from the signal block (None = use the exit plan)
    target: float | None = None


class StrategyRuntime:
    def __init__(self, spec: StrategySpec, profile: InstrumentProfile, expiry):
        self.spec, self.profile, self.expiry = spec, profile, expiry
        self.version = spec.version()
        self.inst: dict[tuple[str, float], object] = {}        # (side, strike) -> block: ONE instance per contract (D22)
        self.holding = False
        self.missed: list[Missed] = []
        self.missed_hypothetical: list[Candidate] = []

    # --- instance management. Keyed by contract, NOT depth: the same strike can be ITM1 now and ITM2 later, and it
    # must remain a single warm instance that receives every bar.
    def eligible_strikes(self, side: str, spot: float) -> dict[float, int]:
        """strike -> depth for the contracts the rule selects right now."""
        out: dict[float, int] = {}
        for d in self.spec.contract.itm_depths:
            out.setdefault(self.profile.contract_strike(spot, side, d), d)
        return out

    def ensure_instances(self, spot: float) -> list[tuple[str, float]]:
        keys = []
        for side in ("CE", "PE"):
            for strike in self.eligible_strikes(side, spot):
                k = (side, strike)
                if k not in self.inst:
                    self.inst[k] = SIGNAL_REGISTRY[self.spec.signal_id](side=side, **self.spec.params)
                keys.append(k)
        return keys

    def warm_up(self, key: tuple[str, int, float], bars: list[tuple]) -> None:
        """Replay history (rebuild by replay after restart/contract roll). bars: (o,h,l,c,v,session,ts)."""
        blk = self.inst[key]
        for b in bars:
            blk.on_bar(*b)

    def is_warm(self, key) -> bool:
        blk = self.inst.get(key)
        return bool(blk and getattr(blk, "warm", len(getattr(blk, "c", [])) >= blk.min_bars))

    def contract_key(self, key) -> str:
        side, strike = key
        return f"{self.profile.name}-{self.expiry:%Y%m%d}-{int(strike)}-{side}"

    def on_bar_close(self, key, bar: tuple, spot: float, regime_ok: bool = True) -> Candidate | None:
        """Feed a closed bar to one instance; returns a Candidate if it should become an order intent."""
        blk = self.inst[key]
        sig: Signal | None = blk.on_bar(*bar)
        if sig is None:
            return None
        side, strike = key
        depth = self.eligible_strikes(side, spot).get(strike, -1)
        contract = self.contract_key(key)
        # Unique per contract+bar: bar index alone collides across instances and would trip the OMS duplicate guard
        cand = Candidate(side, depth, strike, contract, f"{self.spec.name}:{contract}:{sig.signal_id}",
                         sig.sub_type, sig.confidence, sig.rationale, sig.stop, sig.target)
        # contract rule match at THIS moment: the strike must be one the rule selects for the current spot
        if depth < 0:
            self.missed.append(Missed(self.spec.name, cand.signal_id, "CONTRACT_MISMATCH", cand.contract))
            return None
        if not self.is_warm(key):
            self.missed.append(Missed(self.spec.name, cand.signal_id, "NOT_WARM", cand.contract))
            return None
        f = self.spec.filters
        t = bar[6].time() if hasattr(bar[6], "time") else None
        if t and ((f.start and t < f.start) or (f.end and t >= f.end)):
            self.missed.append(Missed(self.spec.name, cand.signal_id, "FILTERED:SESSION", cand.contract))
            return None
        if not regime_ok:
            self.missed.append(Missed(self.spec.name, cand.signal_id, "FILTERED:REGIME", cand.contract))
            return None
        if self.holding:  # paper twin records hypothetical outcome
            self.missed.append(Missed(self.spec.name, cand.signal_id, "IN_POSITION", cand.contract))
            self.missed_hypothetical.append(cand)
            return None
        return cand

    def exit_requested(self, key) -> bool:
        return self.spec.exit.bar_close_exit and bool(self.inst[key].exit_signal())
