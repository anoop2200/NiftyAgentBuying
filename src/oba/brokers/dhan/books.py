"""Broker books and funds (read-only). VERIFIED on 2026-11-24: GET /fundlimit returns availabelBalance (Dhan's own spelling),
sodLimit, collateralAmount, receiveableAmount, utilizedAmount, blockedPayoutAmount, withdrawableBalance. The order/trade/position
books were empty during testing, so their row field names are read tolerantly (see ops/reconcile.py)."""
from __future__ import annotations

from dataclasses import dataclass, field

from .client import DhanClient, DhanError


def available_balance(fund: dict) -> float | None:
    """Tolerant of the typo being fixed one day: availabelBalance or availableBalance."""
    for k in ("availabelBalance", "availableBalance", "available_balance"):
        if k in fund and fund[k] is not None:
            return float(fund[k])
    return None


@dataclass
class Books:
    orders: list = field(default_factory=list)
    trades: list = field(default_factory=list)
    positions: list = field(default_factory=list)
    funds: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)

    def summary(self) -> dict:
        """Counts and one number only: no order contents, no balances beyond what the funds check needs."""
        return {"orders": len(self.orders), "trades": len(self.trades), "positions": len(self.positions),
                "available_balance": available_balance(self.funds), "errors": list(self.errors)}


def fetch_books(client: DhanClient) -> Books:
    """Four read-only GETs. A failing endpoint is recorded, never guessed."""
    b = Books()
    for attr, fn in (("orders", client.order_book), ("trades", client.trade_book), ("positions", client.positions),
                     ("funds", client.fund_limit)):
        try:
            v = fn()
            setattr(b, attr, v if attr == "funds" else (v.get("data", []) if isinstance(v, dict) else v or []))
        except DhanError as e:
            b.errors.append(f"{attr}: HTTP {e.status}")
    return b
