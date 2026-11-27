"""Live broker: implements the same `Broker` port as SimBroker over DhanClient (P11).

Guards: live must be enabled in settings; buy-only invariant (SELL only closes a ledger-owned long, enforced by
OMS/ledger and re-checked here); tag <=30 chars; modification cap 25 per order (V7).
"""
from __future__ import annotations

from ...exec.broker import BrokerOrder
from .client import DhanClient, DhanError

STATUS = {"TRANSIT": "OPEN", "PENDING": "OPEN", "OPEN": "OPEN", "PART_TRADED": "PARTIAL", "TRADED": "FILLED",
          "CANCELLED": "CANCELLED", "REJECTED": "REJECTED", "EXPIRED": "CANCELLED"}


class LiveBroker:
    def __init__(self, client: DhanClient, contract_to_sid: dict[str, str], live_enabled, owned_qty=lambda c: 0):
        self.c, self.map = client, contract_to_sid
        self.live_enabled = live_enabled          # callable -> bool (settings 'mode.live_enabled')
        self.owned_qty = owned_qty                # callable(contract) -> qty our ledger owns
        self.orders: dict[str, BrokerOrder] = {}
        self.mods: dict[str, int] = {}

    def place(self, tag, contract, side, qty, price, kind="LIMIT") -> BrokerOrder:
        if not self.live_enabled():
            raise PermissionError("live trading disabled")
        if side == "SELL" and qty > self.owned_qty(contract):
            raise PermissionError("BUY_ONLY: SELL exceeds ledger-owned quantity")
        otype = "MARKET" if kind == "MARKET" or price is None else "LIMIT"
        validity = "IOC" if kind == "IOC" else "DAY"
        try:
            r = self.c.place_order(security_id=self.map[contract], side=side, qty=qty, order_type=otype,
                                   price=price, tag=tag, validity=validity)
            o = BrokerOrder(str(r.get("orderId")), tag, contract, side, qty, price, kind)
        except DhanError as e:
            o = BrokerOrder(f"REJ-{tag}", tag, contract, side, qty, price, kind, status="REJECTED", reason=str(e))
        self.orders[o.order_id] = o
        return o

    def cancel(self, order_id: str) -> bool:
        try:
            self.c.cancel_order(order_id)
            if order_id in self.orders:
                self.orders[order_id].status = "CANCELLED"
            return True
        except DhanError:
            return False

    def modify(self, order_id: str, price: float) -> bool:
        if self.mods.get(order_id, 0) >= 25:
            return False
        try:
            self.c.modify_order(order_id, price=price)
            self.mods[order_id] = self.mods.get(order_id, 0) + 1
            self.orders[order_id].price = price
            return True
        except DhanError:
            return False

    def poll(self) -> list[BrokerOrder]:
        """Refresh from the order book (fallback when the order websocket is down)."""
        for row in self.c.order_book():
            o = self.orders.get(str(row.get("orderId")))
            if o:
                o.status = STATUS.get(row.get("orderStatus", ""), o.status)
                o.filled = int(row.get("filledQty", o.filled) or 0)
                o.avg_px = float(row.get("averageTradedPrice", o.avg_px) or 0)
        return list(self.orders.values())
