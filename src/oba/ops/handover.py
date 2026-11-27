"""Handover state machine for the shared Dhan account (9.6, D37) + foreign-activity detector."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..core.tags import TagTable

NEXT = {"IDLE": {"PRE_FLIGHT"}, "PRE_FLIGHT": {"LIVE", "IDLE"}, "LIVE": {"DRAINING"},
        "DRAINING": {"FLAT"}, "FLAT": {"RELEASED"}, "RELEASED": {"IDLE", "PRE_FLIGHT"}}


@dataclass
class Handover:
    state: str = "IDLE"
    entries_paused: bool = False
    log: list[str] = field(default_factory=list)

    def go(self, new: str) -> None:
        if new not in NEXT[self.state]:
            raise ValueError(f"illegal handover {self.state}->{new}")
        self.log.append(f"{self.state}->{new}")
        self.state = new
        if new == "DRAINING":
            self.entries_paused = True
        if new in ("PRE_FLIGHT", "IDLE"):
            self.entries_paused = False

    @staticmethod
    def preflight(foreign_orders: list[dict], foreign_positions: list[dict], tradable_contracts: set[str],
                  funds_free: float, funds_needed: float) -> list[str]:
        """No foreign open orders/positions on contracts we may trade, and allocated funds free."""
        problems = [f"foreign open order on {o['contract']}" for o in foreign_orders
                    if o["contract"] in tradable_contracts]
        problems += [f"foreign position on {p['contract']}" for p in foreign_positions
                     if p["contract"] in tradable_contracts and p.get("qty", 0) != 0]
        if funds_free < funds_needed:
            problems.append("allocated funds not free")
        return problems

    def start(self, problems: list[str]) -> bool:
        self.go("PRE_FLIGHT")
        if problems:
            self.log.append("preflight failed: " + "; ".join(problems))
            self.go("IDLE")
            return False
        self.go("LIVE")
        return True

    def drain(self) -> None:
        self.go("DRAINING")

    def on_flat(self) -> None:
        self.go("FLAT")
        self.go("RELEASED")


def foreign_activity(order_book: list[dict], nifty_prefix: str = "NIFTY") -> list[dict]:
    """Untagged orders/trades on Nifty options during our live window -> alert and pause entries."""
    return [o for o in order_book if o.get("contract", "").startswith(nifty_prefix)
            and not TagTable.is_ours(o.get("tag"))]
