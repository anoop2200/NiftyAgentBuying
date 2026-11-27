"""Daily and weekly reports (section 14). Every figure comes from deterministic queries over trades (P13).
Weekly report is triggered on the weekly expiry day read from the calendar, never hard-coded."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime

from ..core.instruments import InstrumentProfile


@dataclass
class CapitalTracker:
    """Samples (ts, deployed premium, planned risk, positions) for peak/average capital-usage metrics (14.1)."""
    equity: float
    samples: list[tuple[datetime, float, float, int]] = field(default_factory=list)

    def sample(self, ts: datetime, premium: float, planned_risk: float, n: int) -> None:
        self.samples.append((ts, premium, planned_risk, n))

    def summary(self) -> dict:
        if not self.samples:
            return {"peak_premium": 0, "peak_premium_ts": None, "peak_premium_pct": 0, "peak_positions": 0,
                    "peak_open_risk": 0, "avg_deployed": 0, "time_in_market_pct": 0}
        pk = max(self.samples, key=lambda s: s[1])
        n = len(self.samples)
        return {"peak_premium": pk[1], "peak_premium_ts": pk[0].isoformat(), "peak_premium_pct": pk[1] / self.equity * 100,
                "peak_positions": max(s[3] for s in self.samples), "peak_open_risk": max(s[2] for s in self.samples),
                "avg_deployed": sum(s[1] for s in self.samples) / n,
                "time_in_market_pct": sum(1 for s in self.samples if s[3] > 0) / n * 100}


def _agg(trips) -> dict:
    n = len(trips)
    gross, costs = sum(t.gross for t in trips), sum(t.costs for t in trips)
    net = gross - costs
    wins = sum(1 for t in trips if t.net > 0)
    return {"trades": n, "gross": gross, "costs": costs, "net": net, "win_rate": wins / n if n else 0.0,
            "avg_r": sum(t.r for t in trips) / n if n else 0.0}


def _per_strategy(trips) -> dict:
    by = defaultdict(list)
    for t in trips:
        by[t.strategy].append(t)
    return {k: _agg(v) for k, v in by.items()}


def daily_report(day: date, live_trips: list, paper_trips: list, skipped: list[dict], capital_live: CapitalTracker | None,
                 capital_paper: dict[str, CapitalTracker] | None = None, execution: dict | None = None,
                 context: dict | None = None, combined_gate: dict | None = None) -> dict:
    live_by, paper_by = _per_strategy(live_trips), _per_strategy(paper_trips)
    versus = {}
    for strat in set(live_by) & set(paper_by):
        gap = paper_by[strat]["net"] - live_by[strat]["net"]
        gate_skipped = sum(1 for s in skipped if s["strategy"] == strat and s["plane"] == "LIVE"
                           and s["reason"] in ("SAME_SIDE_BLOCK", "MAX_CONCURRENT", "AGGREGATE_OPEN_RISK"))
        versus[strat] = {"pnl_gap": gap, "gate_skipped_live": gate_skipped,
                         "fill_quality_gap": gap if gate_skipped == 0 else None,   # exact split needs per-signal pairing
                         "note": "fill_quality_gap is residual when no gate skips" if gate_skipped == 0 else "split requires signal pairing"}
    reasons = defaultdict(int)
    for s in skipped:
        reasons[s["reason"]] += 1
    return {"date": day.isoformat(), "live": {"by_strategy": live_by, "total": _agg(live_trips)},
            "paper": {"by_strategy": paper_by, "total": _agg(paper_trips)}, "live_vs_paper": versus,
            "capital": {"live": capital_live.summary() if capital_live else None,
                        "paper": {k: v.summary() for k, v in (capital_paper or {}).items()}},
            "execution": execution or {}, "skipped": dict(reasons), "context": context or {}, "combined_gate": combined_gate}


def is_weekly_report_day(d: date, profile: InstrumentProfile) -> bool:
    """Trigger on each weekly expiry day from the exchange calendar (follows holiday shifts)."""
    return profile.is_expiry_day(d)


def weekly_report(d: date, profile: InstrumentProfile, trips_by_day: dict[date, list], prev_expiry: date | None) -> dict:
    days = sorted(x for x in trips_by_day if (prev_expiry is None or x > prev_expiry) and x <= d)
    daily = {x.isoformat(): _agg(trips_by_day[x]) for x in days}
    allt = [t for x in days for t in trips_by_day[x]]
    eq, peak, dd = 0.0, 0.0, 0.0
    curve = []
    for x in days:
        eq += sum(t.net for t in trips_by_day[x]); peak = max(peak, eq); dd = max(dd, peak - eq)
        curve.append((x.isoformat(), eq))
    exp_days = [t for x in days if profile.is_expiry_day(x) for t in trips_by_day[x]]
    other = [t for x in days if not profile.is_expiry_day(x) for t in trips_by_day[x]]
    return {"period": [days[0].isoformat(), days[-1].isoformat()] if days else None, "daily": daily, "total": _agg(allt),
            "equity_curve": curve, "max_drawdown": dd, "expiry_day": _agg(exp_days), "other_days": _agg(other),
            "by_strategy": _per_strategy(allt),
            "costs": {"total": sum(t.costs for t in allt)}}


def telegram_summary(rep: dict) -> str:
    L, P = rep["live"]["total"], rep["paper"]["total"]
    return (f"{rep['date']}  LIVE net {L['net']:.0f} ({L['trades']}t)  PAPER net {P['net']:.0f} ({P['trades']}t)  "
            f"skipped {sum(rep['skipped'].values())}")
