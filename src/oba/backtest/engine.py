"""Historical backtest/screen engine (10.1, P11): replays 1-minute bars as synthetic ticks through the SAME pipeline the
paper and live planes use (collector -> candles -> strategy runtime -> risk engine -> OMS/SimBroker -> position manager ->
dossier). There is no second implementation of the trading logic.

ALL orders are matched against the quote current when they are placed (arrival fill). Synthetic ticks are 15 s apart, so
matching the next tick would let a stop exit fill at a price that appeared long after it triggered, and let an entry fill at the
bar's LOW (adverse-first puts the low before the high, which flatters a buyer: measured at ~4.8 points per entry on real data).
So an entry fills at the next bar's OPEN ask: the standard conservative rule "signal at the close, trade at the next open".
Known remaining optimism: entries always fill (real limit orders can miss when price runs away): paper trading measures that.
Honest limits (all repeated in the report): 1-minute bars have no bid/ask or depth, so quotes come from a spread MODEL;
intrabar order is assumed adverse-first (open, low, high, close: a stop is hit before a target when a bar touches both);
no regime veto by default (VIX/breadth/chain history is not in the cache); each day is a fresh platform session so
indicator state restarts at the open and weekly/drawdown limits are only approximated by carrying equity and streaks.
A backtest can ELIMINATE clear losers cheaply; it is never promotion evidence (that needs 4+ weeks of live paper trading).
"""
from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from ..app.platform import Platform
from ..core.instruments import InstrumentProfile
from ..data.schema import Candle, Tick
from ..strategy.model import StrategySpec

OFFSETS_S = (5, 20, 35, 50)          # open, low, high, close inside each minute


@dataclass
class BacktestConfig:
    equity: float = 50_000.0
    lot_size: int = 65
    freeze_qty: int = 1800
    strike_grid: int = 100
    spread_pct: float = 0.25            # half-spread as % of premium (calibrate from real quotes; default conservative-ish)
    min_half_spread: float = 0.05       # one tick
    spread_mult: float = 1.0            # 2.0 = the slippage stress run
    regime_veto: bool = False           # see module docstring
    near_distance: float = 500.0        # feed contracts within this many points of the day's spot range
    grid_only: bool = True              # strategies select on the 100-grid, so feed only those strikes


@dataclass
class DayResult:
    day: date
    rows: list[dict] = field(default_factory=list)
    equity: dict[str, float] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    ticks: int = 0
    unsettled: int = 0


@dataclass
class BacktestResult:
    days: list[date]
    rows: dict[str, list[dict]]                  # version -> dossier rows (all days)
    equity: dict[str, list[float]]               # version -> end-of-day equity curve
    skipped: dict[str, int]
    coverage: dict
    cfg: BacktestConfig
    ticks: int = 0
    unsettled: int = 0


def bars_to_ticks(inst: str, bars: list[Candle], cfg: BacktestConfig, is_spot: bool = False) -> list[Tick]:
    """4 ticks per bar in ADVERSE-FIRST order (open, low, high, close), quotes from the spread model."""
    out: list[Tick] = []
    cum = 0
    for b in bars:
        px = (b.o, b.l, b.h, b.c)
        for i, (p, s) in enumerate(zip(px, OFFSETS_S)):
            ts = b.start.replace(second=0, microsecond=0) + timedelta(seconds=s)
            if i == 3:
                cum += int(b.v)
            if is_spot:
                bid = ask = p
            else:
                half = max(cfg.min_half_spread, p * cfg.spread_pct / 100.0 * cfg.spread_mult)
                bid, ask = max(round(p - half, 2), 0.05), round(p + half, 2)
            out.append(Tick(inst, ts, ts, p, bid, ask, 1_000_000, 1_000_000, cum, int(b.oi)))
    return out


def feed_for_day(source, day: date, cfg: BacktestConfig) -> list[Tick]:
    spot = source.spot_bars(day)
    if not spot:
        return []
    lo, hi = min(b.l for b in spot) - cfg.near_distance, max(b.h for b in spot) + cfg.near_distance
    ticks = bars_to_ticks("NIFTY", spot, cfg, is_spot=True)
    from .sources import KEY
    for inst, bars in source.option_bars(day).items():
        k = int(KEY.match(inst).group(2))
        if (cfg.grid_only and k % cfg.strike_grid) or not (lo <= k <= hi):
            continue
        ticks += bars_to_ticks(inst, bars, cfg)
    # spot first at identical timestamps so the strategy sees the index before the options it selects
    ticks.sort(key=lambda t: (t.ts_exch, 0 if t.inst == "NIFTY" else 1, t.inst))
    return ticks


def _prior_loader(source, day: date, n_days: int = 2):
    """Earlier sessions' bars per contract so slow indicators are warm at the open, as on a chart (each backtest day
    otherwise starts from a cold platform). Returns (contract, tf) -> [(o,h,l,c,v,session,bar_end)]."""
    from ..app.backfill import derive_completed
    prev = [d for d in source.days() if d < day][-n_days:]
    raw: dict[str, list[Candle]] = {}
    for d in prev:
        for inst, bars in source.option_bars(d).items():
            raw.setdefault(inst, []).extend(bars)
    cache: dict = {}

    def get(contract: str, tf: int) -> list:
        if (contract, tf) not in cache:
            out = []
            for d in prev:
                c1 = [b for b in raw.get(contract, []) if b.start.date() == d]
                end = datetime(d.year, d.month, d.day, 15, 30)
                bars = derive_completed(c1, tf, end) if tf != 1 else c1
                out += [(b.o, b.h, b.l, b.c, b.v, d.isoformat(), b.start + timedelta(minutes=tf)) for b in bars]
            cache[(contract, tf)] = out
        return cache[(contract, tf)]
    return get


def run_day(source, day: date, specs: dict[str, StrategySpec], state: dict[str, dict], cfg: BacktestConfig,
            expiries: list[date]) -> DayResult:
    expiry = source.expiry_for(day)
    res = DayResult(day)
    if expiry is None or not source.spot_bars(day):
        return res
    prior = _prior_loader(source, day)
    ticks = feed_for_day(source, day, cfg)
    prof = InstrumentProfile("NIFTY", cfg.lot_size, 0.05, 50, cfg.freeze_qty, sorted(set(expiries) | {expiry}),
                             strike_grid=cfg.strike_grid)
    close_dt = datetime(day.year, day.month, day.day, 15, 40)
    with tempfile.TemporaryDirectory(prefix="oba_bt_", ignore_cleanup_errors=True) as tmp:
        p = Platform(prof, expiry, cfg.equity, Path(tmp), now=lambda: close_dt, regime_veto=cfg.regime_veto,
                     arrival_fill=True)
        p.prior_bars = prior
        versions: dict[str, str] = {}
        for ver, spec in specs.items():
            v = p.add_strategy(spec)
            versions[v] = ver
            st = state.setdefault(ver, {"equity": cfg.equity, "peak": cfg.equity, "losses": 0, "week": 0.0})
            a = p.planes[v].acct
            a.equity, a.peak_equity, a.consecutive_losses = st["equity"], st["peak"], st["losses"]
            a.week_pnl = st["week"] if day.weekday() != 0 else 0.0           # weekly limit resets on Monday
        p.startup()
        for t in ticks:
            p.on_tick(t)
        p.close_out()
        for v, ver in versions.items():
            pl = p.planes[v]
            res.rows += [{**d.row(), "version": ver} for d in pl.dossiers]
            a = pl.acct
            state[ver] = {"equity": a.equity, "peak": a.peak_equity, "losses": a.consecutive_losses, "week": a.week_pnl}
            res.equity[ver] = a.equity
            res.unsettled += len(pl.ledger.open)
        for s in p.skipped:
            res.skipped[s["reason"]] = res.skipped.get(s["reason"], 0) + 1
        res.ticks = len(ticks)
        p.store.close()
    return res


def run_backtest(source, specs: dict[str, StrategySpec], cfg: BacktestConfig | None = None, days: list[date] | None = None,
                 on_day=None, state: dict | None = None, done_days: set[date] | None = None) -> BacktestResult:
    """specs: label -> spec. `on_day(DayResult, state)` lets the Lab job checkpoint after every day (resumable)."""
    cfg = cfg or BacktestConfig()
    days = days or source.days()
    state = state if state is not None else {}
    expiries = source.expiries() if hasattr(source, "expiries") else []
    rows: dict[str, list[dict]] = {k: [] for k in specs}
    curves: dict[str, list[float]] = {k: [] for k in specs}
    skipped: dict[str, int] = {}
    n_ticks = unsettled = 0
    for d in days:
        if done_days and d in done_days:
            continue
        r = run_day(source, d, specs, state, cfg, expiries)
        for ver in specs:
            rows[ver] += [x for x in r.rows if x["version"] == ver]
            curves[ver].append(r.equity.get(ver, state.get(ver, {}).get("equity", cfg.equity)))
        for k, n in r.skipped.items():
            skipped[k] = skipped.get(k, 0) + n
        n_ticks += r.ticks
        unsettled += r.unsettled
        if on_day:
            on_day(r, state)
    return BacktestResult(days, rows, curves, skipped, source.coverage() if hasattr(source, "coverage") else {}, cfg, n_ticks, unsettled)

