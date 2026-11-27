"""Shadow live broker: the REAL order path with the last step removed.

Every order the OMS places is turned into the exact Dhan request body, validated the way the exchange/broker would reject it,
journaled, and then filled by the conservative simulator so the strategy lifecycle (and the Portfolio Gate) behave normally.
NOTHING IS EVER TRANSMITTED: this class has no reference to a client that can send, only a payload builder.

What shadow mode buys: it catches the failures that would otherwise happen on the first live order (a tag over 30 chars, a
quantity that is not a lot multiple, a price off the tick grid, a missing security id, a SELL we do not own, a quantity over
the freeze limit) while risking nothing.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable

from ...exec.broker import BrokerOrder, Quote, SimBroker


@dataclass
class ShadowRules:
    lot_size: int = 65
    tick: float = 0.05
    freeze_qty: int = 1800
    max_modifications: int = 25
    segment: str = "NSE_FNO"
    product: str = "INTRADAY"


def on_tick_grid(price: float, tick: float) -> bool:
    return abs(round(price / tick) * tick - price) < 1e-6


def validate_order(rules: ShadowRules, *, tag: str, security_id: str | None, side: str, qty: int, price: float | None,
                   kind: str, owned_qty: int, sid_check: bool) -> list[str]:
    """Reasons the broker/exchange would reject this order (empty = would be accepted)."""
    p: list[str] = []
    if not tag or len(tag) > 30:
        p.append("TAG_LENGTH")
    if side not in ("BUY", "SELL"):
        p.append("BAD_SIDE")
    if qty <= 0 or qty % rules.lot_size:
        p.append("QTY_NOT_LOT_MULTIPLE")
    if qty > rules.freeze_qty:
        p.append("QTY_OVER_FREEZE_NEEDS_SLICING")
    if kind != "MARKET" and price is not None and not on_tick_grid(price, rules.tick):
        p.append("PRICE_OFF_TICK_GRID")
    if kind != "MARKET" and (price is None or price <= 0):
        p.append("LIMIT_WITHOUT_PRICE")
    if sid_check and not security_id:
        p.append("NO_SECURITY_ID")
    if side == "SELL" and qty > owned_qty:
        p.append("BUY_ONLY_VIOLATION_SELL_EXCEEDS_OWNED")
    return p


@dataclass
class ShadowBroker:
    """Implements the Broker port. `payload` builds the request body (DhanClient.order_payload); `journal` receives every
    would-be order. `sid_map` maps our contract keys to Dhan security ids (empty = master not attached: ids unchecked)."""
    sim: SimBroker
    payload: Callable[..., dict]
    journal: Callable[[dict], None]
    sid_map: dict[str, str] = field(default_factory=dict)
    rules: ShadowRules = field(default_factory=ShadowRules)
    owned_qty: Callable[[str], int] = lambda contract: 0
    sent: int = 0                                           # always 0: asserted by tests

    def __getattr__(self, name):                            # anything else the plane reads comes from the simulator
        if name == "sim":
            raise AttributeError(name)
        return getattr(self.sim, name)

    # ---- passthrough used by the plane
    @property
    def quotes(self) -> dict[str, Quote]:
        return self.sim.quotes

    @property
    def orders(self):
        return self.sim.orders

    def on_quote(self, contract: str, q: Quote):
        return self.sim.on_quote(contract, q)

    def poll(self):
        return self.sim.poll()

    def cancel(self, order_id: str) -> bool:
        ok = self.sim.cancel(order_id)
        o = self.sim.orders.get(order_id)
        self.journal({"op": "CANCEL", "order_id": order_id, "tag": o.tag if o else None, "accepted": ok, "transmitted": False})
        return ok

    def modify(self, order_id: str, price: float) -> bool:
        o = self.sim.orders.get(order_id)
        probs = [] if o is None else validate_order(self.rules, tag=o.tag, security_id="x", side=o.side, qty=o.qty, price=price,
                                                    kind=o.kind, owned_qty=10**9, sid_check=False)
        if self.sim.mods.get(order_id, 0) >= self.rules.max_modifications:
            probs.append("MODIFICATION_CAP_25")
        self.journal({"op": "MODIFY", "order_id": order_id, "tag": o.tag if o else None, "price": price, "problems": probs,
                      "transmitted": False})
        return False if probs else self.sim.modify(order_id, price)

    def place(self, tag, contract, side, qty, price, kind="LIMIT") -> BrokerOrder:
        sid = self.sid_map.get(contract)
        probs = validate_order(self.rules, tag=tag, security_id=sid, side=side, qty=qty, price=price, kind=kind,
                               owned_qty=self.owned_qty(contract), sid_check=bool(self.sid_map))
        otype = "MARKET" if kind == "MARKET" or price is None else "LIMIT"
        body = None
        if len(tag) <= 30:
            body = self.payload(security_id=sid or "UNMAPPED", side=side, qty=qty, order_type=otype, price=price, tag=tag,
                                validity="IOC" if kind == "IOC" else "DAY", product=self.rules.product, segment=self.rules.segment)
        self.journal({"op": "PLACE", "tag": tag, "contract": contract, "side": side, "qty": qty, "price": price, "kind": kind,
                      "payload": body, "problems": probs, "sid_checked": bool(self.sid_map), "transmitted": False})
        if probs:                                           # the real broker would refuse it: so does the shadow
            o = BrokerOrder(f"SHADOW-REJ-{tag}", tag, contract, side, qty, price, kind, status="REJECTED", reason=",".join(probs))
            self.sim.orders[o.order_id] = o
            return o
        return self.sim.place(tag, contract, side, qty, price, kind)

    def would_transmit(self) -> bool:
        return False


def journal_to_state(state, key: str = "shadow:orders", keep: int = 500) -> Callable[[dict], None]:
    """Durable journal in the StateStore's kv table (bounded). The UI reads it; nothing here can send anything."""
    import time

    def write(entry: dict) -> None:
        rows = state.kv_get(key, [])
        rows.append({"t": time.time(), **entry})
        state.kv_set(key, rows[-keep:])
    return write
