"""Paper plane for one strategy: runtime -> risk engine -> OMS(SimBroker) -> ledger -> position manager (3.3, P11).

Same pipeline the live plane uses; only the broker behind the OMS differs. Records every decision with reason codes
(skipped signals included, with hypothetical outcomes) and a full trade dossier per round trip (8.4, 11.4, 13.3).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time

from ..core.audit import AuditLog
from ..core.instruments import InstrumentProfile
from ..core.session import Window
from ..core.tags import TagTable
from ..exec.broker import Quote, SimBroker
from ..exec.costs import CostConfig
from ..exec.ledger import Ledger, Position, RoundTrip
from ..exec.oms import OMS
from ..exec.position_manager import Managed, on_tick, open_managed
from ..risk.engine import AccountState, Decision, Limits, OpenPos, OrderIntent, RiskDecision, RiskEngine
from ..strategy.model import StrategySpec
from ..strategy.runtime import StrategyRuntime
from .dossier import Dossier, Hypothetical
from .state import StateStore

PATH_EVERY_S = 10.0
SPOT_EVERY_S = 30.0
PERSIST_EVERY_S = 30.0               # throttle for position snapshots while holding (fills and closes always persist)
NON_INFORMATIVE = {"NO_QUOTE", "BAD_QUOTE", "NO_DECLARED_STOP"}


def _levels(cand, plan, ask: float) -> tuple[float | None, float | None]:
    """(stop, target) premium levels: the signal's chart levels when it gives them, else the exit plan's distances."""
    if getattr(cand, "stop", None) is not None:
        return cand.stop, cand.target
    if plan.stop_distance is None:
        return None, None
    return ask - plan.stop_distance, (ask + plan.target_distance if plan.target_distance else None)



@dataclass
class PendingSignal:
    """A detected signal waiting for its risk decision. Held by the platform so simultaneous signals can be arbitrated."""
    cand: object
    intent: OrderIntent
    quote: Quote
    now_ts: float
    now_t: time
    data_healthy: bool
    regime_unknown: bool
    regime_confidence: float
    expiry_day: bool
    ctx: dict


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts)


@dataclass
class Decisionlog:
    ts: float
    strategy: str
    signal_id: str
    outcome: str            # SUBMITTED | REJECTED | ABANDONED
    reasons: list[str] = field(default_factory=list)


class PaperPlane:
    def __init__(self, spec: StrategySpec, profile: InstrumentProfile, expiry: date, equity: float, *,
                 limits: Limits | None = None, window: Window | None = None, costs: CostConfig | None = None,
                 audit: AuditLog | None = None, mode: str = "PAPER", arrival_fill: bool = False, plane_name: str = "PAPER",
                 state: StateStore | None = None, tags_path: str = ":memory:"):
        self.spec, self.profile = spec, profile
        self.window = window or Window()
        self.costs = costs or CostConfig()
        self.audit = audit or AuditLog()
        self.runtime = StrategyRuntime(spec, profile, expiry)
        self.broker = SimBroker(latency_ticks=0, arrival_fill=arrival_fill)
        self.ledger = Ledger()
        self.plane_name = plane_name                             # "PAPER" (virtual equity twin) | "GATED" (shared portfolio account)
        self.state = state                                       # durable account/position/intent store (None = ephemeral)
        self.key = f"{plane_name}:{self.runtime.version}"
        # tags must stay unique ACROSS restarts, so the tag table is a file when state is durable
        self.oms = OMS(self.broker, TagTable(tags_path), self.ledger, self.audit, self.costs, plane=plane_name,
                       cancel_after_s=60.0, state=state)
        self.risk = RiskEngine(limits or Limits(), self.window, self.costs)
        self.acct = AccountState(equity=equity, peak_equity=equity)
        self.gate = None                                         # set by PortfolioGate.register (then acct is SHARED)
        self.evidence_score = 0.0                                # arbitration key when limits bind (Lab evidence)
        self._halted = False
        self._last_persist = -1e18
        self._prior_orders: list[dict] = []                      # order events recorded before a restart (kept in the dossier)
        self.mode = mode
        self.managed: Managed | None = None
        self.log: list[Decisionlog] = []
        self.quotes: dict[str, Quote] = {}
        self.trips: list[RoundTrip] = []
        self.dossiers: list[Dossier] = []
        self.hypotheticals: list[Hypothetical] = []
        self._pending: dict | None = None          # context captured at submit, completed at fill
        self._open: Dossier | None = None
        self._ev_start = 0
        self._abandons = 0
        self._last_path = self._last_spot = -1e18
        self._n = 0
        self._seen_hyp = 0

    # ---- bar close (signals): TWO phases so a portfolio gate can arbitrate simultaneous signals before any is decided
    def on_bar(self, key, bar: tuple, spot: float, now_ts: float, **kw) -> RiskDecision | None:
        ps = self.signal_phase(key, bar, spot, now_ts, **kw)
        return self.decide_phase(ps) if ps is not None else None

    def _acct_view(self) -> AccountState:
        if self.gate is not None:                                # filled + pending positions of ALL gated strategies
            return self.gate.view(self)
        return self.acct

    def signal_phase(self, key, bar: tuple, spot: float, now_ts: float, *, data_healthy=True,
                     regime_unknown=False, regime_confidence=1.0, expiry_day=False, ctx: dict | None = None
                     ) -> "PendingSignal | None":
        """Update the instance, detect a signal and build the intent. No risk decision, no order."""
        ctx = ctx or {}
        self.runtime.holding = bool(self.ledger.open or self.oms.pending or self.oms.exits)
        # bar-close exit signals feed the position manager
        if self.managed and self.runtime.exit_requested(key) and \
                self.runtime.contract_key(key) == self._held_contract():
            self._flip = True
        n_hyp = len(self.runtime.missed_hypothetical)
        cand = self.runtime.on_bar_close(key, bar, spot)
        if len(self.runtime.missed_hypothetical) > n_hyp:        # signal skipped because we hold a position
            self._hypothetical(self.runtime.missed_hypothetical[-1], "IN_POSITION", _dt(now_ts))
        if cand is None:
            return None
        q = self.quotes.get(cand.contract)
        if q is None:
            self.log.append(Decisionlog(now_ts, self.spec.name, cand.signal_id, "REJECTED", ["NO_QUOTE"]))
            return None
        plan = self.spec.exit
        stop_px, tgt_px = _levels(cand, plan, q.ask)
        if stop_px is None:
            self.log.append(Decisionlog(now_ts, self.spec.name, cand.signal_id, "REJECTED", ["NO_DECLARED_STOP"]))
            return None
        if stop_px >= q.ask:                                       # chart stop already above the price we would pay
            self.log.append(Decisionlog(now_ts, self.spec.name, cand.signal_id, "REJECTED", ["STOP_ABOVE_ASK"]))
            return None
        it = OrderIntent(self.spec.name, self.runtime.version, self.plane_name, cand.contract, cand.side, q.ask, q.bid,
                         stop_px, tgt_px,
                         cand.signal_id, self.profile.lot_size, self.profile.freeze_qty, plan.time_stop,
                         cand.confidence, cand.rationale, mode=self.mode, evidence_score=self.evidence_score, ts=now_ts)
        return PendingSignal(cand, it, q, now_ts, bar[6].time(), data_healthy, regime_unknown, regime_confidence,
                             expiry_day, ctx)

    def skip_signal(self, ps: "PendingSignal", reason: str) -> None:
        """A filter (the take/skip model) declined the signal before the risk decision. Logged, and its hypothetical
        outcome is tracked like any rejection, so the cost of filtering stays measurable."""
        cand, q, it = ps.cand, ps.quote, ps.intent
        self.log.append(Decisionlog(ps.now_ts, self.spec.name, cand.signal_id, "REJECTED", [reason]))
        self.audit.append("ml.skip", "ml", {"signal": cand.signal_id, "reason": reason})
        self._hypothetical(cand, reason, _dt(ps.now_ts), q.ask, it.stop_price, it.target_price)

    def decide_phase(self, ps: "PendingSignal") -> RiskDecision:
        """Risk decision on the (portfolio) account view, then the order. Call order = arbitration order."""
        cand, it, q, now_ts = ps.cand, ps.intent, ps.quote, ps.now_ts
        ctx, expiry_day = ps.ctx, ps.expiry_day
        d = self.risk.evaluate(it, self._acct_view(), ps.now_t, now_ts, data_healthy=ps.data_healthy,
                               regime_unknown=ps.regime_unknown, regime_confidence=ps.regime_confidence,
                               expiry_day=expiry_day)
        self.audit.append("risk.decision", "risk", {"signal": cand.signal_id, "decision": d.decision.value,
                                                    "lots": d.lots, "reasons": d.reasons})
        if d.decision == Decision.REJECT:
            self.log.append(Decisionlog(now_ts, self.spec.name, cand.signal_id, "REJECTED", d.reasons))
            if not (set(d.reasons) & NON_INFORMATIVE):           # measure the cost of the limits
                self._hypothetical(cand, ",".join(d.reasons), _dt(now_ts), q.ask, it.stop_price, it.target_price)
            return d
        self.oms.submit_entry(strategy=self.spec.name, version=self.runtime.version, contract=cand.contract,
                              side=cand.side, signal_id=cand.signal_id, lots=d.lots, lot_size=self.profile.lot_size,
                              signal_ask=q.ask, stop=it.stop_price, target=it.target_price,
                              planned_risk=d.planned_risk, now_ts=now_ts)
        self._ev_start = len(self.oms.events) - 1                  # the entry_sent event just recorded
        self._pending = {"cand": cand, "ask": q.ask, "stop": it.stop_price, "target": it.target_price,
                         "levels": (it.stop_price, it.target_price) if cand.stop is not None else None,
                         "risk": {"decision": d.decision.value, "lots": d.lots, "reasons": d.reasons,
                                  "planned_risk": d.planned_risk, "sizing": d.detail},
                         "regime": ctx.get("regime") or {}, "dte": ctx.get("dte"), "expiry_day": expiry_day,
                         "signal_ts": now_ts}
        self.runtime.holding = True
        self.log.append(Decisionlog(now_ts, self.spec.name, cand.signal_id, "SUBMITTED", d.reasons))
        return d

    def _hypothetical(self, cand, reason: str, ts: datetime, ask: float | None = None, stop: float | None = None,
                      target: float | None = None) -> None:
        q = self.quotes.get(cand.contract)
        plan = self.spec.exit
        if q is None or _levels(cand, plan, q.ask)[0] is None:
            return
        ask = ask or q.ask
        if stop is None and getattr(cand, "stop", None) is not None:
            stop, target = _levels(cand, plan, ask)
        self.hypotheticals.append(Hypothetical(
            self.spec.name, self.runtime.version, cand.signal_id, cand.contract, reason, self.plane_name, ts, ask,
            stop if stop is not None else ask - plan.stop_distance,
            target if target is not None else (ask + plan.target_distance if plan.target_distance else None),
            self.profile.lot_size))

    _flip = False

    def halt(self, soft: bool = True) -> None:
        """Kill-switch soft stop: no new entries (P5: moving toward safety needs no owner). A gated plane shares its
        account with other strategies, so it halts only ITSELF (the global kill halts every plane)."""
        if self.gate is None:
            self.acct.soft_stop = soft
        else:
            self._halted = soft

    def flatten(self, now_ts: float, reason: str = "KILL") -> None:
        """Hard stop: abandon pending entries, exit any open position via the normal escalation path."""
        self.halt(True)
        for key, st in list(self.oms.pending.items()):
            self.broker.cancel(st.order.order_id)
            self.oms.abandoned.append(key)
            del self.oms.pending[key]
        pos = self.ledger.open.get((self.plane_name, self.spec.name))
        q = self.quotes.get(pos.contract) if pos else None
        if pos and q and self.spec.name not in self.oms.exits:
            self.oms.start_exit(self.spec.name, reason, q.bid, now_ts)

    def is_flat(self) -> bool:
        return not (self.ledger.open or self.oms.pending or self.oms.exits)

    def _held_contract(self) -> str | None:
        p = self.ledger.open.get((self.plane_name, self.spec.name))
        return p.contract if p else None

    def note_spot(self, spot: float, now_ts: float) -> None:
        """Underlying sample for the dossier's side-by-side chart."""
        if self._open is not None and now_ts - self._last_spot >= SPOT_EVERY_S:
            self._open.underlying.append((_dt(now_ts).isoformat(timespec="seconds"), spot))
            self._last_spot = now_ts

    # ---- quotes (ticks)
    def on_quote(self, contract: str, q: Quote, now_t: time, now_ts: float, atr: float | None = None) -> list[RoundTrip]:
        self.quotes[contract] = q
        self.broker.on_quote(contract, q)
        for h in self.hypotheticals:
            if not h.resolved and h.contract == contract:
                h.update(q.bid, _dt(now_ts), self.window.flat_by)
        n_aband = len(self.oms.abandoned)
        for pos in self.oms.manage_entries(now_ts, {c: x.ask for c, x in self.quotes.items()}):
            lv = (self._pending or {}).get("levels")
            self.managed = Managed(pos.entry_px, lv[0], lv[1], self.spec.exit, pos.entry_px, 0, lv[0]) if lv                 else open_managed(pos.entry_px, self.spec.exit, atr)
            pos.stop, pos.target = self.managed.stop, self.managed.target
            pos.initial_stop = self.managed.stop           # the stop actually enforced, not the one at signal time
            self.acct.open_positions.append(OpenPos(pos.strategy, pos.contract, pos.side, pos.qty, pos.entry_px,
                                                    pos.stop, self.profile.lot_size, owner=self.runtime.version))
            self._start_dossier(pos, now_ts)
            self._persist(now_ts, force=True)                    # a fill is never lost to a crash
        if len(self.oms.abandoned) > n_aband:
            self._abandons += len(self.oms.abandoned) - n_aband
            self._pending = None if not self.ledger.open else self._pending
            self.log.append(Decisionlog(now_ts, self.spec.name, self.oms.abandoned[-1], "ABANDONED", ["ENTRY_TIMEOUT"]))
        pos = self.ledger.open.get((self.plane_name, self.spec.name))
        if pos and self.managed and pos.contract == contract and self.spec.name not in self.oms.exits:
            self.ledger.mark(self.plane_name, self.spec.name, q.bid)
            reason, _ = on_tick(self.managed, q.bid, now_t, self.window, atr, self._flip)
            if self._open is not None and now_ts - self._last_path >= PATH_EVERY_S:
                self._open.path.append((_dt(now_ts).isoformat(timespec="seconds"), q.bid, self.managed.stop))
                self._last_path = now_ts
            if reason:
                self.oms.start_exit(self.spec.name, reason, q.bid, now_ts)
                self._flip = False
            self._persist(now_ts)                                # throttled: the ratcheting stop/high-water survive a crash
        force = now_t >= self.window.escalate_market_by
        closed = self.oms.manage_exits(now_ts, {c: x.bid for c, x in self.quotes.items()}, force_market=force)
        for rt in closed:
            self._on_closed(rt, now_ts)
        return closed

    def _start_dossier(self, pos, now_ts: float) -> None:
        p = self._pending or {}
        cand = p.get("cand")
        n = self._next_seq()
        self._open = Dossier(
            id=("" if self.plane_name == "PAPER" else self.plane_name.lower() + "-") + f"{self.runtime.version[:6]}-{n:04d}",
            plane=self.plane_name, strategy=pos.strategy,
            version=self.runtime.version, contract=pos.contract, side=pos.side,
            strike=cand.strike if cand else 0.0, depth=cand.depth if cand else -1, dte=p.get("dte"),
            expiry_day=bool(p.get("expiry_day")), signal_id=cand.signal_id if cand else "", sub_type=cand.sub_type if cand else "",
            rationale=cand.rationale if cand else "", regime=p.get("regime", {}), risk=p.get("risk", {}),
            qty=pos.qty, lot_size=self.profile.lot_size, stop_initial=pos.stop, stop_final=pos.stop, target=pos.target,
            entry_ts=_dt(now_ts), entry_ref_ask=p.get("ask", pos.entry_px), entry_px=pos.entry_px,
            planned_risk=p.get("risk", {}).get("planned_risk", 0.0), deployed=pos.entry_px * pos.qty,
            timeouts=self._abandons)
        self._abandons = 0
        self._last_path = self._last_spot = -1e18

    def _on_closed(self, rt: RoundTrip, now_ts: float) -> None:
        a = self.acct
        a.equity += rt.net
        a.peak_equity = max(a.peak_equity, a.equity)
        a.day_pnl += rt.net
        a.week_pnl += rt.net
        a.open_positions = [p for p in a.open_positions if (p.owner or p.strategy) != self.runtime.version]
        if rt.net < 0:
            a.consecutive_losses += 1
            a.strategy_loss_today[rt.strategy] = a.strategy_loss_today.get(rt.strategy, 0.0) - rt.net
            a.cooldown_until_ts = now_ts + self.risk.limits.cooldown_after_loss_s
        else:
            a.consecutive_losses = 0
        d = self._open
        if d is not None:
            evs = self.oms.events[self._ev_start:]
            started = next((e for e in reversed(evs) if e["kind"] == "exit_started"), None)
            d.exit_ts, d.exit_px, d.reason = _dt(now_ts), rt.exit_px, rt.reason
            d.exit_ref_bid = started["px"] if started else rt.exit_px
            d.gross, d.costs, d.planned_risk, d.mae, d.mfe = rt.gross, rt.costs, rt.planned_risk or d.planned_risk, rt.mae, rt.mfe
            d.stop_final = self.managed.stop if self.managed else d.stop_final
            d.orders = self._prior_orders + [{**e, "ts": _dt(e["ts"]).isoformat(timespec="seconds")} for e in evs]
            d.order_tags = sorted({e["tag"] for e in d.orders if "tag" in e})
            d.order_ids = sorted({e["order_id"] for e in d.orders if "order_id" in e})
            self.dossiers.append(d)
            self._open = self._pending = None
            self._prior_orders = []
        self.managed = None
        self.trips.append(rt)
        self.audit.append("trade.closed", "engine", {"strategy": rt.strategy, "net": rt.net, "reason": rt.reason,
                                                     "r": rt.r})
        self._persist(now_ts, force=True)                        # new equity/streak/cooldown; position and open dossier cleared

    # ------------------------------------------------------------------ durability (8.1, 9.2, 5.9)
    def _next_seq(self) -> int:
        """Dossier numbering must continue across restarts or a new trade would overwrite an old dossier."""
        if self.state is None:
            self._n += 1
            return self._n
        n = int(self.state.kv_get(f"seq:{self.key}", 0)) + 1
        self.state.kv_set(f"seq:{self.key}", n)
        return n

    def _account_dict(self) -> dict:
        a = self.acct
        return {"equity": a.equity, "peak": a.peak_equity, "week_pnl": a.week_pnl, "day_pnl": a.day_pnl,
                "consecutive_losses": a.consecutive_losses, "cooldown_until_ts": a.cooldown_until_ts,
                "strategy_loss_today": a.strategy_loss_today, "drawdown_paused": a.drawdown_paused}

    def _apply_account(self, d: dict) -> None:
        a = self.acct
        a.equity, a.peak_equity, a.week_pnl, a.day_pnl = d["equity"], d["peak"], d["week_pnl"], d["day_pnl"]
        a.consecutive_losses, a.cooldown_until_ts = d["consecutive_losses"], d["cooldown_until_ts"]
        a.strategy_loss_today, a.drawdown_paused = d["strategy_loss_today"], d["drawdown_paused"]

    def _persist(self, now_ts: float, force: bool = False) -> None:
        if self.state is None or (not force and now_ts - self._last_persist < PERSIST_EVERY_S):
            return
        self._last_persist = now_ts
        day = _dt(now_ts).date()
        with self.state.tx():
            if self.gate is not None:
                self.gate.persist(day)                           # one shared account snapshot for the whole gate
            else:
                self.state.save_account(self.key, self._account_dict(), day)
            pos = self.ledger.open.get((self.plane_name, self.spec.name))
            if pos is not None and self.managed is not None:
                m = self.managed
                self.state.save_position(self.key, {
                    "position": asdict(pos),
                    "managed": {"entry": m.entry, "stop": m.stop, "target": m.target, "high_water": m.high_water,
                                "mods_used": m.mods_used, "broker_stop": m.broker_stop}})
                if self._open is not None:
                    self._open.orders = self._prior_orders + [{**e, "ts": _dt(e["ts"]).isoformat(timespec="seconds")}
                                                              for e in self.oms.events[self._ev_start:]]
                    self.state.save_open_dossier(self.key, self._open.to_state())
            else:
                self.state.save_position(self.key, None)
                self.state.save_open_dossier(self.key, None)

    def restore(self, today: date) -> dict:
        """Re-adopt durable state after a restart (5.9): account, the open position with its managed stop/target, the
        in-progress dossier. Entries that were sent but never filled are ABANDONED (entries are optional, P10) and keep their
        duplicate-guard key. A position whose exit was in flight simply resumes: the position manager re-evaluates it on the
        next tick and exits at once if its stop is already breached."""
        out = {"account": False, "position": False, "abandoned_entries": 0}
        if self.state is None:
            return out
        if self.gate is None:
            d = self.state.load_account(self.key, today)
            if d:
                self._apply_account(d)
                out["account"] = True
        snap = self.state.load_position(self.key)
        if snap:
            p = Position(**snap["position"])
            self.ledger.open[(self.plane_name, self.spec.name)] = p
            m = snap["managed"]
            self.managed = Managed(m["entry"], m["stop"], m["target"], self.spec.exit, m["high_water"], m["mods_used"], m["broker_stop"])
            self.acct.open_positions.append(OpenPos(p.strategy, p.contract, p.side, p.qty, p.entry_px, self.managed.stop,
                                                    self.profile.lot_size, owner=self.runtime.version))
            od = self.state.load_open_dossier(self.key)
            if od:
                self._open = Dossier.from_state(od)
                self._prior_orders = list(self._open.orders)
            out["position"] = True
            self.audit.append("state.position_readopted", "engine", {"v": self.runtime.version, "contract": p.contract, "qty": p.qty})
        for k, _, _ in self.state.intents(f"{self.plane_name}:{self.runtime.version}:", "SENT"):
            self.state.intent_status(k, "ABANDONED_RESTART")
            out["abandoned_entries"] += 1
        if any(out.values()):
            self.audit.append("state.restored", "engine", {"v": self.runtime.version, **out})
        return out


