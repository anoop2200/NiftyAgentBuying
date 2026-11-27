"""Portfolio Gate (8.4, D27-D28): aggregate controls ACROSS strategies.

All strategies under the gate share ONE AccountState (one equity pool, one daily/weekly loss, one drawdown, one loss streak,
one list of open positions), so the risk engine's existing checks become portfolio checks:
  aggregate open planned risk <= 6.4% | premium deployed <= 50% | concurrent <= 2 | same-side block | daily loss limit shared.
PENDING entries (sent, not yet filled) count as exposure, otherwise two strategies could both be approved in the gap before
the first fill. When limits bind, simultaneous signals are arbitrated: live strategies above probation, then evidence score,
then first signal. Strategies still in PAPER keep their own virtual equity and are NOT under the gate (design 3.3, 14.1);
`reports.gate_replay` shows what the gate would have done to them.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date

from .engine import AccountState, OpenPos, OrderIntent

GATED_MODES = ("PROBATION", "FULL")                       # the strategies that trade (or will trade) real orders


def priority_key(it: OrderIntent) -> tuple:
    rank = {"FULL": 0, "PROBATION": 1, "PAPER": 2}
    return (rank.get(it.mode, 3), -it.evidence_score, it.ts)


class PortfolioGate:
    KEY = "GATE:portfolio"

    def __init__(self, acct: AccountState, state=None):
        self.acct, self.state = acct, state
        self.planes: list = []

    def register(self, plane) -> None:
        plane.acct, plane.gate = self.acct, self           # the shared account REPLACES the plane's own
        self.planes.append(plane)

    def pending_exposure(self, exclude=None) -> list[OpenPos]:
        """Entries that are sent but not yet filled, from every gated plane (including the deciding one)."""
        out: list[OpenPos] = []
        for p in self.planes:
            for st in p.oms.pending.values():
                out.append(OpenPos(st.strategy, st.contract, st.side, st.qty, st.signal_ask, st.stop, p.profile.lot_size,
                                   owner=p.runtime.version))
        return out

    def view(self, plane) -> AccountState:
        """What the Risk Engine sees for one decision: filled + pending positions of ALL gated strategies."""
        a = self.acct
        return replace(a, open_positions=list(a.open_positions) + self.pending_exposure(),
                       soft_stop=a.soft_stop or getattr(plane, "_halted", False))

    # ---- durability: one shared account snapshot for the whole gate
    def account_dict(self) -> dict:
        a = self.acct
        return {"equity": a.equity, "peak": a.peak_equity, "week_pnl": a.week_pnl, "day_pnl": a.day_pnl,
                "consecutive_losses": a.consecutive_losses, "cooldown_until_ts": a.cooldown_until_ts,
                "strategy_loss_today": a.strategy_loss_today, "drawdown_paused": a.drawdown_paused}

    def persist(self, day: date) -> None:
        if self.state is not None:
            self.state.save_account(self.KEY, self.account_dict(), day)

    def restore(self, today: date) -> bool:
        if self.state is None:
            return False
        d = self.state.load_account(self.KEY, today)
        if not d:
            return False
        a = self.acct
        a.equity, a.peak_equity, a.week_pnl, a.day_pnl = d["equity"], d["peak"], d["week_pnl"], d["day_pnl"]
        a.consecutive_losses, a.cooldown_until_ts = d["consecutive_losses"], d["cooldown_until_ts"]
        a.strategy_loss_today, a.drawdown_paused = d["strategy_loss_today"], d["drawdown_paused"]
        return True
