"""Broker reconciliation and the foreign-activity detector (9.4, 9.6, 9.8, D36-D37). Pure function over the broker's books.
Owner rule (2026-11-25): another system pauses new entries ONLY while it has an open position or a live (unfinished) order, and
only in LIVE mode (the caller decides; shadow mode just displays). Finished orders and past trades are information only.

In SHADOW mode nothing of ours is ever sent, so any order carrying our tag prefix at the broker is an anomaly (critical).
Orders/trades/positions that are not ours on NIFTY option contracts mean another system is trading the shared account:
new entries pause (the owner resumes). In LIVE mode it also checks our ledger against the broker (missing orders, short
positions). Field names of the broker rows are read tolerantly: order-book shape is only partly verified (see smoke test).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

OUR_PREFIX = "OBA-"
DONE_STATES = {"TRADED", "REJECTED", "CANCELLED", "EXPIRED"}      # an order in any other (or unknown) state is still live
SEVERITY = {"critical": 0, "warn": 1, "info": 2}


@dataclass
class Finding:
    code: str
    severity: str                 # critical | warn | info
    detail: str
    action: str                   # halt_live | pause_entries | alert | none
    ref: str = ""


def _g(row: dict, *names, default=None):
    for n in names:
        if n in row and row[n] not in (None, ""):
            return row[n]
    return default


def _rows(x) -> list[dict]:
    if isinstance(x, dict):
        x = x.get("data", [])
    return [r for r in (x or []) if isinstance(r, dict)]


def is_nifty_option(row: dict, option_sids: set[str], prefix: str = "NIFTY") -> bool:
    sid = str(_g(row, "securityId", "security_id", default=""))
    sym = str(_g(row, "tradingSymbol", "symbol", "customSymbol", default="")).upper()
    return sid in option_sids or (sym.startswith(prefix) and not sym.startswith("NIFTYBANK"))


def reconcile(*, orders, trades, positions, option_sids: set[str], known_tag: Callable[[str], bool] = lambda t: False,
              live_mode: bool = False, ledger_positions: list[tuple[str, str, int]] | None = None,
              ledger_open_orders: list[tuple[str, str]] | None = None) -> list[Finding]:
    """ledger_positions: (contract, security_id, qty). ledger_open_orders: (order_id, tag)."""
    out: list[Finding] = []
    orders, trades, positions = _rows(orders), _rows(trades), _rows(positions)
    tag_of_order: dict[str, str] = {}
    for r in orders:
        oid, tag = str(_g(r, "orderId", "order_id", default="")), str(_g(r, "correlationId", "tag", default="") or "")
        tag_of_order[oid] = tag
        if tag.startswith(OUR_PREFIX):
            if not live_mode:
                out.append(Finding("ORPHAN_OUR_TAG", "critical", f"order {oid} carries our tag {tag} but shadow mode sends nothing",
                                   "halt_live", oid))
            elif not known_tag(tag):
                out.append(Finding("ORPHAN_OUR_TAG", "critical", f"order {oid} carries our tag {tag} that is not in our tag table",
                                   "halt_live", oid))
        elif is_nifty_option(r, option_sids):
            status = str(_g(r, "orderStatus", "status", default="")).upper()
            side = _g(r, "transactionType", default="?")
            if status in DONE_STATES:                       # finished: shown for information, does NOT pause anything
                out.append(Finding("FOREIGN_ORDER_DONE", "info", f"another system's NIFTY option order {oid} is finished ({side} {status})",
                                   "none", oid))
            else:
                out.append(Finding("FOREIGN_ORDER", "warn", f"another system has a LIVE NIFTY option order {oid} ({side} {status or '?'})",
                                   "pause_entries", oid))
    for r in trades:
        oid = str(_g(r, "orderId", "order_id", default=""))
        if tag_of_order.get(oid, "").startswith(OUR_PREFIX):
            continue
        if is_nifty_option(r, option_sids):
            out.append(Finding("FOREIGN_TRADE", "info", f"earlier untagged NIFTY option trade (order {oid or '?'}): information only",
                               "none", oid))
    for r in positions:
        qty = float(_g(r, "netQty", "net_qty", "quantity", default=0) or 0)
        if qty and is_nifty_option(r, option_sids):
            out.append(Finding("FOREIGN_POSITION", "warn", f"another system holds an OPEN NIFTY option position of {qty:g}"
                               if not live_mode else f"broker position {qty:g} (checked against ledger below)", "pause_entries"
                               if not live_mode else "none", str(_g(r, "securityId", default=""))))
    if live_mode:
        net: dict[str, float] = {}
        for r in positions:
            net[str(_g(r, "securityId", default=""))] = float(_g(r, "netQty", "net_qty", "quantity", default=0) or 0)
        for contract, sid, qty in (ledger_positions or []):
            if net.get(sid, 0.0) < qty:
                out.append(Finding("QTY_MISMATCH", "critical", f"ledger holds {qty} of {contract} but the broker nets {net.get(sid, 0.0):g}",
                                   "halt_live", contract))
        present = set(tag_of_order)
        for oid, tag in (ledger_open_orders or []):
            if oid not in present:
                out.append(Finding("MISSING_AT_BROKER", "critical", f"our open order {oid} ({tag}) is not in the broker's order book",
                                   "halt_live", oid))
        out = [f for f in out if not (f.code == "FOREIGN_POSITION" and f.action == "none")]
    return sorted(out, key=lambda f: SEVERITY[f.severity])
