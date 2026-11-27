"""'Combined portfolio under the Gate' (14.1): paper strategies each trade their own virtual equity, so nothing stops them
all being long calls at once. This deterministic replay (P13) takes their recorded trades in time order and admits each one
only if the Portfolio Gate would have: same-side block, concurrency, aggregate open planned risk, premium deployed and the
shared daily loss limit. The gap between all trades and admitted trades is the measured COST OF THE LIMITS (8.4).

Approximations (stated in the report): one fixed equity base (no compounding inside the day), trades are replayed with
the lots they actually took (no re-sizing), and ties at the same entry time are taken first-signal-first.
"""
from __future__ import annotations

from ..risk.engine import Limits


def portfolio_replay(rows: list[dict], equity: float, limits: Limits | None = None) -> dict:
    L = limits or Limits()
    todo = sorted((r for r in rows if r.get("entry_ts") and r.get("exit_ts")), key=lambda r: (r["entry_ts"], r["id"]))
    active: list[dict] = []
    closed_today: dict[str, float] = {}                      # date -> realised net so far (for the shared daily loss limit)
    admitted, skipped = [], []
    for r in todo:
        day = r["entry_ts"][:10]
        # settle every admitted trade that exited before this entry
        still = []
        for a in active:
            if a["exit_ts"] <= r["entry_ts"]:
                closed_today[a["entry_ts"][:10]] = closed_today.get(a["entry_ts"][:10], 0.0) + a["net"]
            else:
                still.append(a)
        active = still
        reasons = []
        if -closed_today.get(day, 0.0) >= equity * L.daily_loss_pct / 100:
            reasons.append("DAILY_LOSS_LIMIT")
        if any(a["leg"] == r["leg"] for a in active):
            reasons.append("SAME_SIDE_BLOCK")
        if len(active) >= L.max_concurrent:
            reasons.append("MAX_CONCURRENT")
        if sum(a["planned_risk"] for a in active) + r["planned_risk"] > equity * L.aggregate_open_risk_pct / 100 + 1e-9:
            reasons.append("AGGREGATE_OPEN_RISK")
        if sum(a["deployed"] for a in active) + r["deployed"] > equity * L.premium_deployed_pct / 100 + 1e-9:
            reasons.append("PREMIUM_DEPLOYED")
        if reasons:
            skipped.append({"id": r["id"], "strategy": r["strategy"], "entry_ts": r["entry_ts"], "net": r["net"], "reasons": reasons})
        else:
            admitted.append(r)
            active.append(r)
    net_all = sum(r["net"] for r in todo)
    net_adm = sum(r["net"] for r in admitted)
    peak_dep = peak_risk = 0.0
    for r in admitted:                                        # peak concurrent exposure among admitted trades
        live = [a for a in admitted if a["entry_ts"] <= r["entry_ts"] < a["exit_ts"]]
        peak_dep = max(peak_dep, sum(a["deployed"] for a in live))
        peak_risk = max(peak_risk, sum(a["planned_risk"] for a in live))
    by_reason: dict[str, int] = {}
    for s in skipped:
        for x in s["reasons"]:
            by_reason[x] = by_reason.get(x, 0) + 1
    return {"trades": len(todo), "admitted": len(admitted), "skipped": len(skipped), "skipped_by_reason": by_reason,
            "net_all_paper": net_all, "net_under_gate": net_adm, "cost_of_limits": net_all - net_adm,
            "peak_deployed": peak_dep, "peak_deployed_pct": peak_dep / equity * 100 if equity else 0.0,
            "peak_open_risk": peak_risk, "skipped_detail": skipped[:50],
            "assumptions": ["fixed equity base", "lots as traded (no re-sizing)", "first signal first at equal entry time"]}
