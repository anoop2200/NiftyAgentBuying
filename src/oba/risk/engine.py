"""Risk Engine + Portfolio Gate (section 8, P2-P5, D26-D31). Deterministic; every decision has reason codes.

Nothing reaches the OMS without passing `RiskEngine.evaluate`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from enum import Enum

from ..core.session import Window
from .sizing import SizingInput, size


class Decision(str, Enum):
    APPROVE = "APPROVE"
    MODIFY = "MODIFY"
    REJECT = "REJECT"


@dataclass
class OrderIntent:
    strategy: str
    version: str
    plane: str                    # PAPER | LIVE
    contract: str
    side: str                     # CE | PE (always a BUY, P3)
    ask: float
    bid: float
    stop_price: float
    target_price: float | None
    signal_id: str
    lot_size: int
    freeze_qty: int | None = None
    time_stop: time | None = None
    confidence: float = 1.0
    rationale: str = ""
    liquidity_cap_lots: int | None = None
    mode: str = "FULL"            # strategy mode: PROBATION | FULL | PAPER
    evidence_score: float = 0.0
    ts: float = 0.0               # tie-break: first signal


@dataclass
class OpenPos:
    strategy: str
    contract: str
    side: str
    qty: int
    entry: float
    stop: float
    lot_size: int
    owner: str = ""             # strategy VERSION that owns it: two versions can share a name, the gate must tell them apart

    @property
    def planned_risk(self) -> float:
        return max(self.entry - self.stop, 0.0) * self.qty

    @property
    def premium(self) -> float:
        return self.entry * self.qty


@dataclass
class AccountState:
    equity: float
    peak_equity: float
    day_pnl: float = 0.0
    week_pnl: float = 0.0
    consecutive_losses: int = 0
    cooldown_until_ts: float = 0.0
    open_positions: list[OpenPos] = field(default_factory=list)
    available_funds: float | None = None
    strategy_loss_today: dict[str, float] = field(default_factory=dict)
    drawdown_paused: bool = False
    soft_stop: bool = False       # no new entries
    hard_stop: bool = False


@dataclass
class Limits:
    per_trade_pct: float = 3.2
    daily_loss_pct: float = 6.4
    weekly_loss_pct: float = 10.0
    drawdown_pause_pct: float = 15.0
    aggregate_open_risk_pct: float = 6.4
    premium_deployed_pct: float = 50.0
    max_concurrent: int = 2
    entry_slippage: float = 2.0
    exit_slippage: float = 2.0
    probation_budget_mult: float = 1.5       # x per-trade ceiling (~Rs2,400)
    cooldown_after_loss_s: float = 900.0
    max_spread_rs: float = 3.0

    @classmethod
    def from_settings(cls, s) -> "Limits":
        return cls(s.get("risk.per_trade_pct"), s.get("risk.daily_loss_pct"), s.get("risk.weekly_loss_pct"),
                   s.get("risk.drawdown_pause_pct"), s.get("risk.aggregate_open_risk_pct"),
                   s.get("risk.premium_deployed_pct"), s.get("risk.max_concurrent"),
                   s.get("risk.entry_slippage_rs"))


@dataclass
class RiskDecision:
    decision: Decision
    lots: int = 0
    reasons: list[str] = field(default_factory=list)
    planned_risk: float = 0.0
    detail: dict = field(default_factory=dict)


class RiskEngine:
    def __init__(self, limits: Limits, window: Window, costs=None):
        self.limits, self.window, self.costs = limits, window, costs

    def evaluate(self, it: OrderIntent, acct: AccountState, now_t: time, now_ts: float, *,
                 data_healthy: bool = True, regime_unknown: bool = False, regime_confidence: float = 1.0,
                 vix_elevated: bool = False, expiry_day: bool = False) -> RiskDecision:
        L, why = self.limits, []

        # --- P3 buy-only invariant
        if it.side not in ("CE", "PE"):
            return RiskDecision(Decision.REJECT, reasons=["BUY_ONLY_VIOLATION"])
        # --- system / session
        if acct.hard_stop or acct.soft_stop:
            why.append("KILL_SOFT_STOP")
        if acct.drawdown_paused and it.plane == "LIVE":
            why.append("DRAWDOWN_PAUSE")
        if not data_healthy:
            why.append("DATA_UNHEALTHY")
        if not self.window.entries_allowed(now_t) or (it.time_stop and now_t >= it.time_stop):
            why.append("OUTSIDE_ENTRY_WINDOW")
        if acct.equity <= 0:
            why.append("NO_EQUITY")
        # --- session/account limits
        if -acct.day_pnl >= acct.equity * L.daily_loss_pct / 100:
            why.append("DAILY_LOSS_LIMIT")
        if -acct.week_pnl >= acct.equity * L.weekly_loss_pct / 100:
            why.append("WEEKLY_LOSS_LIMIT")
        if acct.peak_equity > 0 and (acct.peak_equity - acct.equity) / acct.peak_equity * 100 >= L.drawdown_pause_pct:
            why.append("DRAWDOWN_PAUSE")
        if now_ts < acct.cooldown_until_ts:
            why.append("COOLDOWN_AFTER_LOSS")
        # --- pre-trade
        if it.ask <= 0 or it.bid <= 0 or it.ask < it.bid:
            why.append("BAD_QUOTE")
        elif it.ask - it.bid > L.max_spread_rs:
            why.append("SPREAD_TOO_WIDE")
        if it.stop_price >= it.ask:
            why.append("STOP_NOT_BELOW_ENTRY")
        # strategy loss budget (probation tighter)
        budget = acct.equity * L.per_trade_pct / 100
        sb = budget * (L.probation_budget_mult if it.mode == "PROBATION" else 4.0)
        if it.mode in ("PROBATION", "FULL") and acct.strategy_loss_today.get(it.strategy, 0.0) >= sb:
            why.append("STRATEGY_LOSS_BUDGET")
        # --- portfolio gate (8.4)
        gate = self.portfolio_gate(it, acct)
        why += gate
        if why:
            return RiskDecision(Decision.REJECT, reasons=sorted(set(why)))

        # --- sizing
        mult: dict[str, float] = {}
        if regime_unknown or regime_confidence < 0.5:
            mult["regime"] = 0.5
        if expiry_day:
            mult["expiry_day"] = 0.75
        if vix_elevated:
            mult["vix"] = 0.75
        if acct.drawdown_paused:
            mult["drawdown"] = 0.5
        if acct.consecutive_losses >= 2:
            mult["losses"] = 0.75
        deployed = sum(p.premium for p in acct.open_positions)
        res = size(SizingInput(
            equity=acct.equity, risk_pct=L.per_trade_pct, lot_size=it.lot_size, ask=it.ask,
            stop_price=it.stop_price, entry_slippage=L.entry_slippage, exit_slippage=L.exit_slippage,
            deployment_pct=L.premium_deployed_pct, deployed_now=deployed,
            liquidity_cap_lots=it.liquidity_cap_lots, freeze_qty=it.freeze_qty,
            available_funds=acct.available_funds, multipliers=mult,
            costs=self.costs or SizingInput.__dataclass_fields__["costs"].default_factory()))
        if res.reject:
            return RiskDecision(Decision.REJECT, reasons=[res.reject], detail=res.detail)
        # D16: a genuinely UNKNOWN regime keeps its veto when size cannot be reduced (single lot)
        if regime_unknown and res.detail.get("multiplier_skipped") is not None and res.detail["base_lots"] < 2:
            return RiskDecision(Decision.REJECT, reasons=["REGIME_UNKNOWN_NO_REDUCIBLE_SIZE"], detail=res.detail)
        # aggregate open planned risk after this trade
        agg = sum(p.planned_risk for p in acct.open_positions) + res.planned_risk
        cap = acct.equity * L.aggregate_open_risk_pct / 100
        if agg > cap + 1e-9:
            return RiskDecision(Decision.REJECT, reasons=["AGGREGATE_OPEN_RISK"], detail={"agg": agg, "cap": cap})
        reasons = ["MULTIPLIERS:" + ",".join(mult) + ("(skipped:1lot)" if res.detail["multiplier_skipped"] else "")] if mult else []
        return RiskDecision(Decision.APPROVE, res.lots, reasons, res.planned_risk, res.detail)

    def portfolio_gate(self, it: OrderIntent, acct: AccountState) -> list[str]:
        out = []
        ops = acct.open_positions
        if any((p.owner or p.strategy) == (it.version or it.strategy) for p in ops):
            out.append("ONE_POSITION_PER_STRATEGY")
        if len(ops) >= self.limits.max_concurrent:
            out.append("MAX_CONCURRENT")
        if any(p.side == it.side for p in ops):
            out.append("SAME_SIDE_BLOCK")
        return out


def gate_priority(intents: list[OrderIntent]) -> list[OrderIntent]:
    """When limits bind: live strategies above probation first, then evidence score, then first signal (8.4)."""
    rank = {"FULL": 0, "PROBATION": 1, "PAPER": 2}
    return sorted(intents, key=lambda i: (rank.get(i.mode, 3), -i.evidence_score, i.ts))


def tighten_only(old: float, new: float) -> float:
    """P4 helper for runtime limit changes: returns the tighter of the two (smaller is safer)."""
    return min(old, new)
