"""Tagged ledger (9.4): built ONLY from our tagged orders/trades, never from the broker's netted positions."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Position:
    strategy: str
    version: str
    plane: str
    contract: str
    side: str            # CE | PE
    qty: int
    entry_px: float
    stop: float
    target: float | None
    entry_cost: float = 0.0
    mae: float = 0.0     # worst unrealized per unit (negative)
    mfe: float = 0.0
    initial_stop: float = 0.0
    lots: int = 1
    planned_risk: float = 0.0    # what the Risk Engine budgeted (incl. slippage allowances and costs); R denominator


@dataclass
class RoundTrip:
    strategy: str
    version: str
    plane: str
    contract: str
    side: str
    qty: int
    entry_px: float
    exit_px: float
    gross: float
    costs: float
    reason: str
    planned_risk: float
    mae: float
    mfe: float

    @property
    def net(self) -> float:
        return self.gross - self.costs

    @property
    def r(self) -> float:
        return self.net / self.planned_risk if self.planned_risk else 0.0


class Ledger:
    def __init__(self):
        self.open: dict[tuple[str, str], Position] = {}   # (plane, strategy)
        self.closed: list[RoundTrip] = []

    def add_entry(self, p: Position) -> None:
        k = (p.plane, p.strategy)
        if k in self.open:
            raise ValueError("one position per strategy (D23)")
        p.initial_stop = p.initial_stop or p.stop
        self.open[k] = p

    def mark(self, plane: str, strategy: str, px: float) -> None:
        p = self.open.get((plane, strategy))
        if p:
            d = px - p.entry_px
            p.mae, p.mfe = min(p.mae, d), max(p.mfe, d)

    def close(self, plane: str, strategy: str, qty: int, exit_px: float, exit_cost: float, reason: str) -> RoundTrip:
        """P3: the only SELL is a close of a long we own, with matching quantity."""
        p = self.open.get((plane, strategy))
        if p is None:
            raise ValueError("BUY_ONLY: SELL without owned position")
        if qty != p.qty:
            raise ValueError(f"BUY_ONLY: SELL qty {qty} != owned {p.qty}")
        rt = RoundTrip(p.strategy, p.version, p.plane, p.contract, p.side, p.qty, p.entry_px, exit_px,
                       (exit_px - p.entry_px) * p.qty, p.entry_cost + exit_cost, reason,
                       p.planned_risk or max(p.entry_px - p.initial_stop, 0.0) * p.qty, p.mae, p.mfe)
        del self.open[(plane, strategy)]
        self.closed.append(rt)
        return rt

    def broker_sanity(self, broker_net: dict[str, int], plane: str = "LIVE") -> list[str]:
        """Broker net qty on a contract must be >= our ledger qty (9.4)."""
        bad = []
        for (pl, _), p in self.open.items():
            if pl == plane and broker_net.get(p.contract, 0) < p.qty:
                bad.append(p.contract)
        return bad
