"""Screen verdicts and backtest reports. A backtest SCREENS candidates (removes clear losers cheaply, 10.1); it is never
promotion evidence: that needs 4+ weeks and 100+ trades of live paper trading (10.2, D40)."""
from __future__ import annotations

from ..lab.automation import rows_to_trades
from ..lab.evaluation import evaluate
from ..lab.trials import TrialLedger

MIN_SCREEN_TRADES = 30

ASSUMPTIONS = [
    "Dhan 1-minute bars only (no bid/ask or depth): quotes come from a spread model (half-spread % of premium, one-tick floor).",
    "Intrabar order assumed adverse-first (open, low, high, close): a stop is hit before a target when one bar touches both.",
    "Fills use the same conservative simulator as paper (buy at ask, sell at bid, limit entries at the signal ask, IOC exit escalation) and full costs.",
    "No regime veto: VIX, breadth and chain history are not in the Dhan cache. Regime labels are recorded but do not block entries.",
    "Each day is a fresh session: indicators restart at the open; weekly/drawdown limits are approximated by carrying equity and loss streaks.",
    "Expired-option expiries are approximated (nearest Tuesday; holiday shifts ignored): this labels contracts/DTE only.",
    "A screen can ELIMINATE clear losers; a pass is NOT evidence. Promotion needs live paper trading.",
]


def verdict(rows: list[dict], trials: TrialLedger, stress_rows: list[dict] | None = None) -> dict:
    """INCONCLUSIVE (too few trades) | FAIL (CI upper bound below zero, trial-adjusted) | MARGINAL (positive at 1x spread but
    not at 2x) | PASS. Only FAIL removes a candidate."""
    trades = rows_to_trades(rows)
    rep = evaluate(trades, trials.adjusted_pct_lo())
    o = rep["overall"]
    stress_e = None
    if stress_rows is not None:
        stress_e = evaluate(rows_to_trades(stress_rows), trials.adjusted_pct_lo())["overall"]["expectancy_r"] if stress_rows else None
    if o["n"] < MIN_SCREEN_TRADES:
        v, why = "INCONCLUSIVE", f"only {o['n']} trades (need {MIN_SCREEN_TRADES} to screen)"
    elif o["ci_hi"] < 0:
        v, why = "FAIL", f"expectancy {o['expectancy_r']:.2f}R with adjusted CI upper bound {o['ci_hi']:.2f}R below zero"
    elif o["expectancy_r"] > 0 and (stress_e is None or stress_e > 0):
        v, why = "PASS", f"expectancy {o['expectancy_r']:.2f}R" + (f", {stress_e:.2f}R at 2x spread" if stress_e is not None else "")
    else:
        v, why = "MARGINAL", f"expectancy {o['expectancy_r']:.2f}R" + (f" but {stress_e:.2f}R at 2x spread" if stress_e is not None else "")
    return {"verdict": v, "reason": why, "overall": o, "stress_expectancy_r": stress_e,
            "by_regime": rep.get("by_regime", {}), "by_hour": rep.get("by_hour", {})}


def build_report(version: str, rows: list[dict], curve: list[float], days: list[str], coverage: dict, cfg: dict,
                 trials: TrialLedger, stress_rows: list[dict] | None, skipped: dict, unsettled: int) -> dict:
    v = verdict(rows, trials, stress_rows)
    by_day: dict[str, float] = {}
    for r in rows:
        by_day[r["date"]] = by_day.get(r["date"], 0.0) + r["net"]
    return {**v, "version": version, "days": days, "n_days": len(days), "equity_curve": curve,
            "pnl_by_day": by_day, "coverage": coverage, "config": cfg, "skipped": skipped, "unsettled": unsettled,
            "sources": coverage.get("sources", []), "assumptions": ASSUMPTIONS, "status": "SCREEN_ONLY_NOT_EVIDENCE"}
