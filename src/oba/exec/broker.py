"""Broker port + conservative paper simulator (9.7, P11). Same interface for Dhan live adapter (to be added)."""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class BrokerOrder:
    order_id: str
    tag: str
    contract: str
    side: str            # BUY | SELL
    qty: int
    price: float | None  # None = MARKET
    kind: str = "LIMIT"  # LIMIT | IOC | MARKET
    status: str = "OPEN" # OPEN | FILLED | PARTIAL | CANCELLED | REJECTED
    filled: int = 0
    avg_px: float = 0.0
    reason: str = ""


@dataclass
class Quote:
    bid: float
    ask: float
    ltp: float
    bid_qty: int = 10**9
    ask_qty: int = 10**9


class Broker(Protocol):
    def place(self, tag: str, contract: str, side: str, qty: int, price: float | None, kind: str) -> BrokerOrder: ...
    def cancel(self, order_id: str) -> bool: ...
    def modify(self, order_id: str, price: float) -> bool: ...
    def poll(self) -> list[BrokerOrder]: ...


class SimBroker:
    """Buy at ask / sell at bid (never LTP); limits fill only when the market trades through them;
    thin books reject; configurable latency in ticks (calls to `on_quote`)."""

    def __init__(self, latency_ticks: int = 1, rejects_thin: bool = True, arrival_fill: bool = False):
        # arrival_fill: orders are matched against the quote that was current when they were PLACED, not the next one.
        # Needed for backtests built from 1-minute bars, where synthetic ticks are 15 s apart. Matching the NEXT tick is
        # wrong in both directions: a stop exit could "fill" at a price that appeared long after it triggered, and an entry
        # could fill at the bar's low (adverse-first ordering puts the low before the high, which flatters a BUYER). Both bugs
        # were found by checking real results, and the second one was larger than the whole reported profit.
        self.arrival_fill = arrival_fill
        self._ids = itertools.count(1)
        self.orders: dict[str, BrokerOrder] = {}
        self.quotes: dict[str, Quote] = {}
        self._age: dict[str, int] = {}
        self.latency = latency_ticks
        self.rejects_thin = rejects_thin
        self.mods: dict[str, int] = {}
        self.mod_cap = 25     # V7 cap per order

    def on_quote(self, contract: str, q: Quote) -> list[BrokerOrder]:
        self.quotes[contract] = q
        done = []
        for o in self.orders.values():
            if o.contract != contract or o.status not in ("OPEN", "PARTIAL"):
                continue
            self._age[o.order_id] = self._age.get(o.order_id, 0) + 1
            if self._age[o.order_id] <= self.latency:
                continue
            if self._try_fill(o, q):
                done.append(o)
        return done

    def _try_fill(self, o: BrokerOrder, q: Quote) -> bool:
        px, avail = (q.ask, q.ask_qty) if o.side == "BUY" else (q.bid, q.bid_qty)
        if px <= 0:
            return False
        crosses = o.price is None or (o.side == "BUY" and o.price >= q.ask) or (o.side == "SELL" and o.price <= q.bid)
        if not crosses:
            if o.kind == "IOC":
                o.status, o.reason = "CANCELLED", "IOC_NOT_MARKETABLE"
                return True
            return False
        remaining = o.qty - o.filled
        fill = min(remaining, avail)
        if fill <= 0 or (self.rejects_thin and avail < remaining and o.kind == "IOC" and fill == 0):
            o.status, o.reason = "REJECTED", "THIN_BOOK"
            return True
        o.avg_px = (o.avg_px * o.filled + px * fill) / (o.filled + fill)
        o.filled += fill
        o.status = "FILLED" if o.filled >= o.qty else ("CANCELLED" if o.kind == "IOC" else "PARTIAL")
        return True

    def place(self, tag, contract, side, qty, price, kind="LIMIT") -> BrokerOrder:
        oid = f"S{next(self._ids)}"
        o = BrokerOrder(oid, tag, contract, side, qty, price, kind)
        self.orders[oid] = o
        if self.arrival_fill and contract in self.quotes:
            self._try_fill(o, self.quotes[contract])
        return o

    def cancel(self, order_id: str) -> bool:
        o = self.orders.get(order_id)
        if o and o.status in ("OPEN", "PARTIAL"):
            o.status = "CANCELLED"
            return True
        return False

    def modify(self, order_id: str, price: float) -> bool:
        o = self.orders.get(order_id)
        if not o or o.status not in ("OPEN", "PARTIAL"):
            return False
        if self.mods.get(order_id, 0) >= self.mod_cap:
            return False
        self.mods[order_id] = self.mods.get(order_id, 0) + 1
        o.price = price
        return True

    def poll(self) -> list[BrokerOrder]:
        return list(self.orders.values())

