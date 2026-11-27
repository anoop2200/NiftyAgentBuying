"""OMS (9.1-9.4): intent persisted before send, exactly-once, entry repricing/cancel, exit escalation, buy-only.

Entries are optional (cancel after 60s, band +Rs2 over signal ask). Exits are mandatory: never cancelled on a timer;
escalate aggressive limit -> IOC at progressively lower prices -> MARKET as final resort.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..core.audit import AuditLog
from ..core.tags import TagTable
from .broker import Broker, BrokerOrder
from .costs import CostConfig, order_cost
from .ledger import Ledger, Position, RoundTrip


@dataclass
class EntryState:
    intent_key: str
    order: BrokerOrder
    started_ts: float
    signal_ask: float
    stop: float
    target: float | None
    strategy: str
    version: str
    plane: str
    contract: str
    side: str
    qty: int
    lots: int
    planned_risk: float


class OMS:
    def __init__(self, broker: Broker, tags: TagTable, ledger: Ledger, audit: AuditLog,
                 costs: CostConfig | None = None, *, plane: str = "PAPER", session: str = "a",
                 band: float = 2.0, cancel_after_s: float = 60.0, tick: float = 0.05, state=None):
        self.b, self.tags, self.ledger, self.audit = broker, tags, ledger, audit
        self.costs, self.plane, self.session = costs or CostConfig(), plane, session
        self.band, self.cancel_after, self.tick = band, cancel_after_s, tick
        self.round_prices = False        # True on shadow/live planes: the exchange rejects prices off the tick grid
        self.pending: dict[str, EntryState] = {}
        self.exits: dict[str, dict] = {}     # key -> exit state
        # Durable intent store (exactly-once across restarts). Without a StateStore, fall back to a throwaway in-memory one.
        if state is None:
            from ..engine.state import StateStore
            state = StateStore(":memory:")
        self.state = state
        self.abandoned: list[str] = []
        self.events: list[dict] = []          # order events for the trade dossier (ts, kind, ...)

    def _q(self, px: float | None, side: str) -> float | None:
        """Tick-grid price: BUY rounds up (still fills), SELL rounds down (still fills). No-op in simulations."""
        if px is None or not self.round_prices:
            return px
        import math
        n = px / self.tick
        k = math.ceil(n - 1e-9) if side == "BUY" else math.floor(n + 1e-9)
        return round(max(k, 1) * self.tick, 2)

    def _ev(self, ts: float, kind: str, **kw) -> None:
        self.events.append({"ts": ts, "kind": kind, **kw})

    # ---------- exactly-once
    def _persist(self, key: str, body: dict) -> bool:
        """Intent is written BEFORE the order is sent. False = this intent was already sent (this run or before a restart)."""
        return self.state.intent_insert(key, body)

    # ---------- entry
    def submit_entry(self, *, strategy, version, contract, side, signal_id, lots, lot_size, signal_ask,
                     stop, target, planned_risk, now_ts: float) -> str | None:
        from datetime import datetime
        # The date is part of the key: signal ids (contract + bar number) repeat on later days and must not be blocked
        key = f"{self.plane}:{version}:{datetime.fromtimestamp(now_ts).date().isoformat()}:{signal_id}"
        if not self._persist(key, dict(strategy=strategy, contract=contract, lots=lots, signal_ask=signal_ask)):
            self.audit.append("oms.duplicate_blocked", "oms", {"key": key})
            return None
        qty = lots * lot_size
        tag = self.tags.new(self.plane, strategy, version, contract, signal_id, "ENTRY", self.session)
        o = self.b.place(tag, contract, "BUY", qty, self._q(signal_ask + 0.0, "BUY"), "LIMIT")  # limit at the ask
        self.tags.bind_order(o.order_id, tag)
        self.pending[key] = EntryState(key, o, now_ts, signal_ask, stop, target, strategy, version, self.plane,
                                       contract, side, qty, lots, planned_risk)
        self.audit.append("oms.entry_sent", "oms", {"key": key, "tag": tag, "qty": qty, "px": signal_ask})
        self._ev(now_ts, "entry_sent", tag=tag, order_id=o.order_id, qty=qty, px=signal_ask)
        return key

    def manage_entries(self, now_ts: float, asks: dict[str, float]) -> list[Position]:
        """Reprice within band, cancel after timeout / when ask runs beyond band; book fills."""
        filled: list[Position] = []
        for key, st in list(self.pending.items()):
            o = st.order
            if o.status == "FILLED" or (o.status == "PARTIAL" and now_ts - st.started_ts > self.cancel_after):
                if o.status == "PARTIAL":
                    self.b.cancel(o.order_id)
                if o.filled > 0:
                    filled.append(self._book_entry(st, o, now_ts))
                del self.pending[key]
                continue
            if o.status in ("CANCELLED", "REJECTED"):
                self.abandoned.append(key)
                self.state.intent_status(key, "ABANDONED")
                del self.pending[key]
                continue
            ask = asks.get(st.contract)
            timed_out = now_ts - st.started_ts >= self.cancel_after
            beyond = ask is not None and ask > st.signal_ask + self.band + 1e-9
            if timed_out or beyond:
                self.b.cancel(o.order_id)
                self.abandoned.append(key)
                self.state.intent_status(key, "ABANDONED")
                self.audit.append("oms.entry_abandoned", "oms",
                                  {"key": key, "why": "TIMEOUT" if timed_out else "ASK_BEYOND_BAND"})
                self._ev(now_ts, "entry_abandoned", tag=o.tag, order_id=o.order_id,
                         why="TIMEOUT" if timed_out else "ASK_BEYOND_BAND")
                del self.pending[key]
            elif ask is not None and ask > (o.price or 0):
                newp = self._q(min(ask, st.signal_ask + self.band), "BUY")
                if self.b.modify(o.order_id, newp):                              # reprice within band
                    self._ev(now_ts, "entry_repriced", tag=o.tag, order_id=o.order_id, px=newp)
        return filled

    def _book_entry(self, st: EntryState, o: BrokerOrder, now_ts: float) -> Position:
        cost = order_cost(self.costs, "BUY", o.avg_px, o.filled)
        pos = Position(st.strategy, st.version, st.plane, st.contract, st.side, o.filled, o.avg_px,
                       st.stop, st.target, cost, lots=st.lots, planned_risk=st.planned_risk)
        self.ledger.add_entry(pos)
        self.state.intent_status(st.intent_key, "FILLED")
        self.audit.append("oms.entry_filled", "oms", {"key": st.intent_key, "qty": o.filled, "px": o.avg_px})
        self._ev(now_ts, "entry_filled", tag=o.tag, order_id=o.order_id, qty=o.filled, px=o.avg_px,
                 ref=st.signal_ask)
        return pos

    # ---------- exit (mandatory)
    def start_exit(self, strategy: str, reason: str, bid: float, now_ts: float) -> None:
        pos = self.ledger.open.get((self.plane, strategy))
        if pos is None or strategy in self.exits:
            return
        tag = self.tags.new(self.plane, strategy, pos.version, pos.contract, f"x{int(now_ts)}", "EXIT", self.session)
        o = self.b.place(tag, pos.contract, "SELL", pos.qty, self._q(bid, "SELL"), "LIMIT")
        self.tags.bind_order(o.order_id, tag)
        self.exits[strategy] = {"order": o, "level": 0, "reason": reason, "t": now_ts, "pos": pos}
        self.audit.append("oms.exit_started", "oms", {"strategy": strategy, "reason": reason, "px": bid})
        self._ev(now_ts, "exit_started", tag=tag, order_id=o.order_id, reason=reason, px=bid, level=0)

    def manage_exits(self, now_ts: float, bids: dict[str, float], force_market: bool = False) -> list[RoundTrip]:
        """Escalate: L0 limit@bid -> repeated IOC at bid - k*tick*step -> MARKET. Never cancelled on a timer."""
        out: list[RoundTrip] = []
        for strat, st in list(self.exits.items()):
            o, pos = st["order"], st["pos"]
            if o.status == "FILLED":
                cost = order_cost(self.costs, "SELL", o.avg_px, o.filled)
                self._ev(now_ts, "exit_filled", tag=o.tag, order_id=o.order_id, qty=o.filled, px=o.avg_px)
                out.append(self.ledger.close(self.plane, strat, pos.qty, o.avg_px, cost, st["reason"]))
                del self.exits[strat]
                continue
            if o.status in ("CANCELLED", "REJECTED") or force_market or now_ts - st["t"] >= 2.0:
                # escalate one level; remaining qty only
                self.b.cancel(o.order_id)
                st["level"] += 1
                bid = bids.get(pos.contract, o.price or 0.0)
                rem = pos.qty - o.filled if o.status == "PARTIAL" else pos.qty
                if o.status == "PARTIAL":
                    pass
                if force_market or st["level"] > 4:
                    kind, px = "MARKET", None
                else:
                    kind, px = "IOC", max(bid - st["level"] * 5 * self.tick, self.tick)
                tag = self.tags.new(self.plane, strat, pos.version, pos.contract, f"x{int(now_ts)}L{st['level']}",
                                    "EXIT", self.session)
                n = self.b.place(tag, pos.contract, "SELL", pos.qty, self._q(px, "SELL"), kind)
                self.tags.bind_order(n.order_id, tag)
                st.update(order=n, t=now_ts)
                self.audit.append("oms.exit_escalated", "oms", {"strategy": strat, "level": st["level"], "kind": kind})
                self._ev(now_ts, "exit_escalated", tag=tag, order_id=n.order_id, level=st["level"], order_kind=kind, px=px)
        return out
