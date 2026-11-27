"""Trade dossier (11.4, 13.3): a replayable chain per trade, recorded AT TRADE TIME (it cannot be reconstructed later).

market snapshot (feature version, regime) -> strategy version hash -> signal -> risk decision + reason codes ->
order events -> fills with slippage vs reference -> price/stop path -> exit reason -> P&L -> planned vs realized risk.
Also records hypothetical outcomes for skipped signals (the paper twin of a signal that was not taken).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime


@dataclass
class Dossier:
    id: str
    plane: str
    strategy: str
    version: str
    contract: str
    side: str
    strike: float
    depth: int                      # 0 ATM, 1 ITM1, 2 ITM2 at entry
    dte: int | None
    expiry_day: bool
    signal_id: str
    sub_type: str
    rationale: str
    regime: dict                    # compact snapshot at entry (label, confidence, unknown, fv, dims)
    risk: dict                      # decision, lots, reasons, planned_risk, sizing detail
    qty: int = 0
    lot_size: int = 0
    stop_initial: float = 0.0
    stop_final: float = 0.0
    target: float | None = None
    entry_ts: datetime | None = None
    entry_ref_ask: float = 0.0
    entry_px: float = 0.0
    exit_ts: datetime | None = None
    exit_ref_bid: float = 0.0
    exit_px: float = 0.0
    reason: str = ""
    gross: float = 0.0
    costs: float = 0.0
    planned_risk: float = 0.0
    mae: float = 0.0
    mfe: float = 0.0
    orders: list[dict] = field(default_factory=list)
    path: list[tuple] = field(default_factory=list)          # (iso ts, bid, stop) sampled <= 1/10s
    underlying: list[tuple] = field(default_factory=list)    # (iso ts, spot)
    deployed: float = 0.0
    timeouts: int = 0
    tags: list[str] = field(default_factory=list)
    notes: str = ""
    order_ids: list[str] = field(default_factory=list)       # for free-text search on tag / order id
    order_tags: list[str] = field(default_factory=list)

    # ---- durable snapshot of a trade IN PROGRESS (survives a restart; completed on exit)
    def to_state(self) -> dict:
        d = asdict(self)
        for k in ("entry_ts", "exit_ts"):
            d[k] = d[k].isoformat() if d[k] else None
        return d

    @classmethod
    def from_state(cls, d: dict) -> "Dossier":
        d = dict(d)
        for k in ("entry_ts", "exit_ts"):
            d[k] = datetime.fromisoformat(d[k]) if d.get(k) else None
        d["path"] = [tuple(x) for x in d.get("path", [])]
        d["underlying"] = [tuple(x) for x in d.get("underlying", [])]
        return cls(**d)

    # ---- derived
    @property
    def net(self) -> float:
        return self.gross - self.costs

    @property
    def r(self) -> float:
        return self.net / self.planned_risk if self.planned_risk else 0.0

    @property
    def realized_risk(self) -> float:
        """Realized loss on a losing trade (0 for winners): compared with planned risk (8.6)."""
        return max(-self.net, 0.0)

    @property
    def hold_min(self) -> float:
        return (self.exit_ts - self.entry_ts).total_seconds() / 60 if self.entry_ts and self.exit_ts else 0.0

    @property
    def entry_slip(self) -> float:
        return self.entry_px - self.entry_ref_ask

    @property
    def exit_slip(self) -> float:
        return self.exit_ref_bid - self.exit_px

    @property
    def stop_distance(self) -> float:
        return self.entry_px - self.stop_initial

    def anomalies(self) -> list[str]:
        out = []
        if self.planned_risk and self.realized_risk > self.planned_risk * 1.2:
            out.append("REALIZED_RISK_EXCEEDED_PLAN")
        if self.entry_slip > 2.0 + 1e-9:
            out.append("ENTRY_SLIPPAGE_OVER_TOLERANCE")
        if self.exit_slip > 3.0:
            out.append("LARGE_EXIT_SLIPPAGE")
        if any(o.get("kind") == "exit_escalated" and o.get("level", 0) >= 4 for o in self.orders):
            out.append("EXIT_ESCALATED_TO_MARKET")
        return out

    def row(self) -> dict:
        """Flat row for tables/filters (no heavy arrays)."""
        e = self.entry_ts
        reg = self.regime or {}
        dims = reg.get("dims", {})
        return {
            "id": self.id, "plane": self.plane, "strategy": self.strategy, "version": self.version,
            "contract": self.contract, "leg": self.side, "strike": self.strike, "depth": self.depth,
            "moneyness": {0: "ATM", 1: "ITM1", 2: "ITM2"}.get(self.depth, f"ITM{self.depth}"),
            "dte": self.dte, "expiry_day": self.expiry_day, "signal_id": self.signal_id, "sub_type": self.sub_type,
            "entry_ts": e.isoformat() if e else None, "exit_ts": self.exit_ts.isoformat() if self.exit_ts else None,
            "hour": e.hour if e else None, "weekday": e.strftime("%a") if e else None, "date": e.date().isoformat() if e else None,
            "entry_px": self.entry_px, "exit_px": self.exit_px, "qty": self.qty,
            "gross": self.gross, "costs": self.costs, "net": self.net, "r": self.r,
            "planned_risk": self.planned_risk, "realized_risk": self.realized_risk,
            "stop_initial": self.stop_initial, "stop_final": self.stop_final, "stop_distance": self.stop_distance,
            "stop_distance_pct": self.stop_distance / self.entry_px * 100 if self.entry_px else 0.0,
            "reason": self.reason, "hold_min": self.hold_min, "mae": self.mae, "mfe": self.mfe,
            "entry_slip": self.entry_slip, "exit_slip": self.exit_slip, "timeouts": self.timeouts,
            "deployed": self.deployed, "regime": reg.get("regime"), "regime_conf": reg.get("conf"),
            "regime_unknown": reg.get("unknown"), "trend_dir": (dims.get("T") or {}).get("d"),
            "trend_strength": (dims.get("T") or {}).get("s"), "vol_state": (dims.get("V") or {}).get("state"),
            "anomalies": self.anomalies(), "tags": self.tags, "order_tags": self.order_tags, "order_ids": self.order_ids,
        }

    def full(self) -> dict:
        d = self.row()
        d.update(regime_snapshot=self.regime, risk=self.risk, orders=self.orders, path=self.path,
                 underlying=self.underlying, notes=self.notes, rationale=self.rationale, target=self.target,
                 lot_size=self.lot_size, entry_ref_ask=self.entry_ref_ask, exit_ref_bid=self.exit_ref_bid)
        return d


@dataclass
class Hypothetical:
    """Paper-twin outcome for a signal that was NOT traded (skipped by a rule, the gate, risk or not-warm)."""
    strategy: str
    version: str
    signal_id: str
    contract: str
    reason: str                     # why it was skipped
    plane: str
    ts: datetime
    entry_ask: float
    stop: float
    target: float | None
    lot_size: int
    resolved: bool = False
    exit_px: float = 0.0
    outcome: str = ""               # TARGET | STOP | FORCED_EXIT
    pts: float = 0.0

    def update(self, bid: float, ts: datetime, flat_by) -> None:
        if self.resolved:
            return
        if bid <= self.stop:
            self._done(bid, "STOP")
        elif self.target is not None and bid >= self.target:
            self._done(bid, "TARGET")
        elif ts.time() >= flat_by:
            self._done(bid, "FORCED_EXIT")

    def _done(self, px: float, why: str) -> None:
        self.resolved, self.exit_px, self.outcome, self.pts = True, px, why, px - self.entry_ask

    def row(self) -> dict:
        d = asdict(self)
        d["ts"] = self.ts.isoformat()
        d["hypothetical_pnl"] = self.pts * self.lot_size if self.resolved else None
        return d
