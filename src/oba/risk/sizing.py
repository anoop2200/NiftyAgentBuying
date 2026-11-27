"""Position sizing and capital adequacy (8.2, 8.3). Never rounds up; lots < 1 -> REJECT."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..exec.costs import CostConfig, round_trip_cost


@dataclass
class SizingInput:
    equity: float
    risk_pct: float                 # per-trade ceiling, % of current equity (3.2)
    lot_size: int
    ask: float                      # ask at signal
    stop_price: float               # protective stop on premium
    entry_slippage: float = 2.0     # worst-case entry = ask + this
    exit_slippage: float = 2.0
    deployment_pct: float = 50.0
    deployed_now: float = 0.0       # premium already deployed by open positions
    liquidity_cap_lots: int | None = None
    freeze_qty: int | None = None
    available_funds: float | None = None
    multipliers: dict[str, float] = field(default_factory=dict)  # only reduce: each in (0,1]
    costs: CostConfig = field(default_factory=CostConfig)
    multipliers_min_lots: int = 2   # multipliers apply only when the unmultiplied size is at least this many lots


@dataclass
class SizingResult:
    lots: int
    reject: str | None
    risk_per_lot: float
    risk_budget: float
    planned_risk: float
    detail: dict


def risk_per_lot(i: SizingInput) -> float:
    worst_entry = i.ask + i.entry_slippage
    per_unit_loss = (worst_entry - i.stop_price) + i.exit_slippage
    gross = i.lot_size * per_unit_loss
    fees = round_trip_cost(i.costs, worst_entry, max(i.stop_price - i.exit_slippage, 0.05), i.lot_size)
    return gross + fees


def size(i: SizingInput) -> SizingResult:
    budget = i.equity * i.risk_pct / 100.0
    worst_entry = i.ask + i.entry_slippage
    if i.stop_price >= worst_entry or i.stop_price <= 0:
        return SizingResult(0, "INVALID_STOP", 0, budget, 0, {})
    rpl = risk_per_lot(i)
    premium_per_lot = worst_entry * i.lot_size
    caps = {
        "risk": budget / rpl,
        "deployment": max(i.equity * i.deployment_pct / 100.0 - i.deployed_now, 0.0) / premium_per_lot,
    }
    if i.liquidity_cap_lots is not None:
        caps["liquidity"] = float(i.liquidity_cap_lots)
    if i.freeze_qty:
        caps["freeze"] = float(i.freeze_qty // i.lot_size)
    if i.available_funds is not None:
        caps["funds"] = i.available_funds / premium_per_lot
    mult = 1.0
    for m in i.multipliers.values():
        mult *= min(max(m, 0.0), 1.0)  # multipliers can only reduce
    binding = min(caps, key=caps.get)
    base_lots = math.floor(caps[binding] + 1e-9)    # floor, never round up
    skipped = False
    if base_lots >= i.multipliers_min_lots:
        lots = max(1, math.floor(caps[binding] * mult + 1e-9))   # multipliers shrink size but never veto a 2+ lot trade
    else:
        lots, skipped = base_lots, mult < 1.0       # owner decision: below 2 lots multipliers do not apply (1 lot is the unit)
    detail = {"caps": caps, "binding": binding, "multiplier": mult, "premium_per_lot": premium_per_lot,
              "multiplier_skipped": skipped, "base_lots": base_lots}
    if lots < 1:
        return SizingResult(0, f"LOTS_LT_1:{binding}", rpl, budget, 0.0, detail)
    return SizingResult(lots, None, rpl, budget, lots * rpl, detail)


def capital_adequacy(equity: float, risk_pct: float, lot_size: int, ask: float, stop_distance: float,
                     entry_slippage: float = 2.0, exit_slippage: float = 2.0,
                     costs: CostConfig | None = None) -> dict:
    """Gate before going live: can ONE lot be sized with the strategy's declared stop? (8.3)

    Returns max usable stop distance per unit and whether the declared stop fits.
    """
    costs = costs or CostConfig()
    budget = equity * risk_pct / 100.0
    fee = round_trip_cost(costs, ask + entry_slippage, max(ask - stop_distance, 0.05), lot_size)
    per_unit_allow = (budget - fee) / lot_size - entry_slippage - exit_slippage
    ok = stop_distance <= per_unit_allow and per_unit_allow > 0
    return {"budget": budget, "fees": fee, "max_stop_distance": max(per_unit_allow, 0.0),
            "declared_stop_distance": stop_distance, "adequate": ok,
            "pct_of_premium": (per_unit_allow / ask * 100) if ask else 0.0,
            "message": "OK" if ok else "Stop too wide for capital: stays in paper"}
