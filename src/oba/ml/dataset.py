"""Labelled signal dataset (ML step 1).

Every signal a strategy's block fires on cached DHAN 1-minute history becomes one row:
  * point-in-time FEATURES: only data with a timestamp at or before the signal bar's close (no look-ahead, P8);
  * a triple-barrier LABEL: stop / target / time barrier walked forward on the contract's own 1-minute bars.
It labels ALL signals, not only the ones the platform would take: taken, rejected (contract rule, filters) and the
ones skipped while in position. `eligible` says whether the contract rule and filters would have allowed it, so
meta-labeling ("should I take this signal?") and the strategy itself can both be studied.

Label conventions (the backtest's, kept honest):
  * entry at the NEXT 1-minute bar's open plus a modelled half-spread (signal at the close, trade at the next open);
  * stop/target: the signal's chart levels when it gives them, else the exit plan's distances, else a 20% premium stop;
  * inside a bar the order is adverse-first (open, low, high, close): a bar touching both barriers is a STOP;
    a gap through a barrier fills at the open;
  * time barrier: min(15:10 forced exit, the spec's time_stop); filled at that minute's open;
  * stop/time exits sell at the bid (mid - half-spread); a target is a resting limit and fills at the target.
  * r_net is in R (risk = entry ask - stop); brokerage/taxes are NOT in it (they are per order, not per rupee).
Strategy-driven exits (bar_close_exit) are not modelled: the label is the standard triple barrier.
"""
from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from ..app.backfill import derive_completed
from ..core.instruments import InstrumentProfile
from ..strategy.model import SIGNAL_REGISTRY, StrategySpec

ENTRY_START, ENTRY_END, FORCED_EXIT = time(9, 30), time(15, 0), time(15, 10)
DEFAULT_STOP_PCT = 0.20


@dataclass(frozen=True)
class LabelConfig:
    min_half_spread: float = 0.05
    spread_pct: float = 0.25          # half-spread = max(min, px * pct/100), as the backtest
    near_points: float = 600.0        # contracts within this distance of the day's spot range
    strike_grid: int = 100

    def hs(self, px: float) -> float:
        return max(self.min_half_spread, px * self.spread_pct / 100)


# ----------------------------------------------------------------------------------------------- label
def triple_barrier(bars: list, entry_idx: int, stop: float, target: float | None, t_exit: time, cfg: LabelConfig) -> dict:
    """bars: 1-minute Candles of ONE contract (today), entry at bars[entry_idx].o. Adverse-first inside each bar."""
    e = bars[entry_idx]
    mid0 = e.o
    ask = mid0 + cfg.hs(mid0)
    out = {"entry_ts": e.start, "entry_mid": mid0, "entry_ask": round(ask, 2), "stop": stop, "target": target}
    if stop >= ask:
        return {**out, "outcome": "INVALID", "exit_px": None, "r_gross": None, "r_net": None,
                "hold_min": 0, "mfe_r": None, "mae_r": None}
    hi, lo, x, why, xi = mid0, mid0, None, None, entry_idx
    for i in range(entry_idx, len(bars)):
        b = bars[i]
        if b.start.time() >= t_exit:                                   # time barrier: out at this minute's open
            x, why, xi = b.o, "TIME", i
            break
        o = b.o if i > entry_idx else mid0
        if o <= stop:
            x, why, xi = o, "STOP", i
        elif target is not None and o >= target:
            x, why, xi = o, "TARGET", i
        elif b.l <= stop:
            lo = min(lo, b.l)
            x, why, xi = stop, "STOP", i
        elif target is not None and b.h >= target:
            hi = max(hi, b.h)
            x, why, xi = target, "TARGET", i
        if x is not None:
            lo, hi = min(lo, o), max(hi, o)
            break
        hi, lo = max(hi, b.h), min(lo, b.l)
    if x is None:                                                      # data ended (contract stopped trading)
        xi = len(bars) - 1
        x, why = bars[xi].c, "TIME"
    risk_mid, risk = mid0 - stop, ask - stop
    sell = x if why == "TARGET" else x - cfg.hs(x)
    return {**out, "outcome": why, "exit_px": round(x, 2), "exit_ts": bars[xi].start,
            "r_gross": round((x - mid0) / risk_mid, 4), "r_net": round((sell - ask) / risk, 4),
            "hold_min": int((bars[xi].start - e.start).total_seconds() // 60),
            "mfe_r": round((hi - mid0) / risk_mid, 4), "mae_r": round((mid0 - lo) / risk_mid, 4)}


def levels(spec: StrategySpec, sig, c: float, atr: float | None) -> tuple[float, float | None]:
    """Signal chart levels > exit-plan distances > ATR stop > default 20% premium stop (relative to the signal close)."""
    if sig.stop is not None:
        return float(sig.stop), (float(sig.target) if sig.target is not None else None)
    ex = spec.exit
    if ex.stop_distance is not None:
        stop = c - ex.stop_distance
    elif ex.stop_atr_mult and atr:
        stop = c - ex.stop_atr_mult * atr
    else:
        stop = c * (1 - DEFAULT_STOP_PCT)
    return round(stop, 2), (round(c + ex.target_distance, 2) if ex.target_distance else None)


# ----------------------------------------------------------------------------------------------- features
def _ret(xs: list[float], n: int) -> float | None:
    return xs[-1] / xs[-1 - n] - 1 if len(xs) > n and xs[-1 - n] > 0 else None


def premium_features(tfb: list, c1_today: list, upto: datetime) -> dict:
    """tfb: this contract's tf-bars up to and including the signal bar. c1_today: its 1m bars of today (any length:
    only those that closed by `upto` are read)."""
    cs = [b.c for b in tfb]
    last = tfb[-1]
    trs = [max(b.h - b.l, abs(b.h - p.c), abs(b.l - p.c)) for p, b in zip(tfb[-15:-1], tfb[-14:])]
    atr = sum(trs) / len(trs) if trs else None
    vs = [b.v for b in tfb[-21:-1]]
    mu = sum(vs) / len(vs) if vs else 0.0
    sd = math.sqrt(sum((v - mu) ** 2 for v in vs) / len(vs)) if vs else 0.0
    seen = [b for b in c1_today if b.start + timedelta(minutes=1) <= upto]
    pv = sum((b.h + b.l + b.c) / 3 * b.v for b in seen)
    vol = sum(b.v for b in seen)
    oi = [b.oi for b in seen if b.oi]
    return {"prem": last.c, "prem_ret3": _ret(cs, 3), "prem_ret10": _ret(cs, 10),
            "prem_atr_pct": atr / last.c if atr and last.c else None, "atr": atr,
            "bar_range_pct": (last.h - last.l) / last.c if last.c else None,
            "bar_body_pct": (last.c - last.o) / last.c if last.c else None,
            "vol_z": (last.v - mu) / sd if sd else None,
            "vwap_dist": last.c / (pv / vol) - 1 if vol else None,
            "oi_chg10": oi[-1] / oi[-11] - 1 if len(oi) > 10 and oi[-11] else None}


def spot_features(spot1: list, spot_starts: list, upto: datetime, prev_close: float | None) -> dict:
    k = bisect_right(spot_starts, upto - timedelta(minutes=1))
    seen = spot1[:k]
    if not seen:
        return {"spot": None}
    cs = [b.c for b in seen]
    lr = [math.log(b / a) for a, b in zip(cs[-31:-1], cs[-30:]) if a > 0 and b > 0]
    rv = math.sqrt(sum(x * x for x in lr) / len(lr)) * math.sqrt(375) if lr else None
    hi, lo = max(b.h for b in seen), min(b.l for b in seen)
    o = seen[0].o
    return {"spot": cs[-1], "spot_ret15": _ret(cs, 15), "spot_ret60": _ret(cs, 60), "spot_rv30": rv,
            "spot_from_open": cs[-1] / o - 1, "gap": o / prev_close - 1 if prev_close else None,
            "day_range_pos": (cs[-1] - lo) / (hi - lo) if hi > lo else 0.5, "day_range_pct": (hi - lo) / o}


# ----------------------------------------------------------------------------------------------- builder
def _bar_tuple(b, tf: int):
    return (b.o, b.h, b.l, b.c, b.v, b.start.date().isoformat(), b.start + timedelta(minutes=tf))


def build(source, specs: dict[str, StrategySpec], days: list[date] | None = None, cfg: LabelConfig = LabelConfig(),
          warm_days: int = 2, progress=None) -> list[dict]:
    """specs: version -> spec. As live: a fresh block per contract per session, warmed on the previous `warm_days`
    sessions of that contract (so a signal here is a signal the platform would have seen). Returns rows."""
    from ..backtest.sources import KEY
    all_days = source.days()
    want = set(days or all_days)
    first = min(want) if want else None
    run_days = [d for d in all_days if first and d >= first]
    pre = [d for d in all_days if first and d < first][-warm_days:]
    hist: dict[tuple[str, int], list] = {}                      # (contract, tf) -> tf bars of the last sessions
    rows: list[dict] = []
    prev_close = None
    expiries = source.expiries()
    tfs = sorted({s.timeframe for s in specs.values()})
    for d in pre + run_days:
        label_day = d in want
        spot1 = source.spot_bars(d)
        opts = source.option_bars(d)
        expiry = source.expiry_for(d)
        if not spot1 or expiry is None:
            continue
        prof = InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, expiries, strike_grid=cfg.strike_grid)
        spot_starts = [b.start for b in spot1]
        lo, hi = min(b.l for b in spot1) - cfg.near_points, max(b.h for b in spot1) + cfg.near_points
        end = datetime(d.year, d.month, d.day, 15, 30)
        live = set()
        for inst, c1 in opts.items():
            m = KEY.match(inst)
            k, side = int(m.group(2)), m.group(3)
            if datetime.strptime(m.group(1), "%Y%m%d").date() != expiry or k % cfg.strike_grid or not lo <= k <= hi:
                continue
            live.add(inst)
            starts = [b.start for b in c1]
            for tf in tfs:
                h = hist.setdefault((inst, tf), [])
                sessions = sorted({b.start.date() for b in h})[-warm_days:]
                del h[:next((i for i, b in enumerate(h) if b.start.date() in sessions), len(h))]
                prior, n0 = list(h), len(h)
                h += derive_completed(c1, tf, end)
                if not label_day:
                    continue
                for ver, spec in specs.items():
                    if spec.timeframe != tf:
                        continue
                    # as the live platform: a fresh block per session, warmed on the previous sessions' bars (D22)
                    blk = SIGNAL_REGISTRY[spec.signal_id](side=side, **spec.params)
                    for b in prior:
                        blk.on_bar(*_bar_tuple(b, tf))
                    for j in range(n0, len(h)):
                        b = h[j]
                        bt = _bar_tuple(b, tf)
                        sig = blk.on_bar(*bt)
                        bar_end = bt[6]
                        if sig is None or not (ENTRY_START <= bar_end.time() < ENTRY_END):
                            continue
                        if not getattr(blk, "warm", len(getattr(blk, "c", [])) >= getattr(blk, "min_bars", 0)):
                            continue
                        ei = bisect_right(starts, bar_end - timedelta(seconds=1))   # first 1m bar starting at/after close
                        if ei >= len(c1):
                            continue
                        rows.append(_row(ver, spec, sig, inst, side, k, expiry, d, b, bar_end, h[max(0, j - 199):j + 1], c1, ei,
                                         spot1, spot_starts, prev_close, prof, cfg))
        for key in [k for k in hist if k[0] not in live]:
            del hist[key]
        prev_close = spot1[-1].c
        if progress and label_day:
            progress(d, len(rows))
    return rows


def _row(ver, spec, sig, inst, side, strike, expiry, d, bar, bar_end, tfb, c1, ei, spot1, spot_starts, prev_close, prof, cfg):
    row = signal_features(ver, spec, sig, inst, side, strike, expiry, d, bar, bar_end, tfb, c1, spot1, spot_starts,
                          prev_close, prof, cfg)
    t_exit = min(FORCED_EXIT, spec.exit.time_stop) if spec.exit.time_stop else FORCED_EXIT
    lab = triple_barrier(c1, ei, row["stop"], row["target"], t_exit, cfg)
    return {**row, **lab, "win": (lab["r_net"] or 0) > 0 if lab["r_net"] is not None else None}


def signal_features(ver, spec, sig, inst, side, strike, expiry, d, bar, bar_end, tfb, c1, spot1, spot_starts, prev_close,
                    prof, cfg=LabelConfig()) -> dict:
    """Everything known at the signal bar's close. Used by the dataset AND by the live scorer (same code = same
    numbers). `sig` needs .stop/.target/.signal_id/.sub_type (a Signal or a runtime Candidate)."""
    pf = premium_features(tfb, c1, bar_end)
    sf = spot_features(spot1, spot_starts, bar_end, prev_close)
    stop, target = levels(spec, sig, bar.c, pf.pop("atr"))
    spot = sf.get("spot")
    g = cfg.strike_grid
    itm = ((spot - strike) if side == "CE" else (strike - spot)) / g if spot else None
    elig_strikes = {prof.contract_strike(spot, side, dd) for dd in spec.contract.itm_depths} if spot else set()
    f = spec.filters
    filt_ok = not ((f.start and bar_end.time() < f.start) or (f.end and bar_end.time() >= f.end))
    risk = bar.c - stop
    sid = sig.signal_id if str(sig.signal_id).startswith(f"{spec.name}:") else f"{spec.name}:{inst}:{sig.signal_id}"
    return {"version": ver, "strategy": spec.name, "signal_id": sid, "stop": stop, "target": target,
            "sub_type": sig.sub_type, "date": d.isoformat(), "signal_ts": bar_end, "contract": inst, "side": side,
            "strike": strike, "itm_strikes": round(itm, 2) if itm is not None else None,
            "eligible": strike in elig_strikes and filt_ok, "contract_rule_ok": strike in elig_strikes, "filter_ok": filt_ok,
            "dte": (expiry - d).days, "expiry_day": expiry == d, "minute": bar_end.hour * 60 + bar_end.minute - 555,
            "weekday": d.weekday(), "tf": spec.timeframe,
            "stop_dist_pct": risk / bar.c if bar.c else None,
            "rr": (target - bar.c) / risk if target is not None and risk > 0 else None,
            **pf, **sf}


# ----------------------------------------------------------------------------------------------- persistence
def write(rows: list[dict], out_dir: str | Path, specs: dict[str, StrategySpec], cfg: LabelConfig) -> dict:
    import pyarrow as pa
    import pyarrow.parquet as pq
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cols = sorted({k for r in rows for k in r}) if rows else ["version"]
    tbl = pa.Table.from_pylist([{k: r.get(k) for k in cols} for r in rows]) if rows else pa.table({"version": pa.array([], pa.string())})
    tmp = out / "signals.parquet.tmp"
    pq.write_table(tbl, tmp)
    tmp.replace(out / "signals.parquet")
    code = _code_hash()
    man = {"built_at": datetime.now().isoformat(timespec="seconds"), "rows": len(rows),
           "first": min((r["date"] for r in rows), default=None), "last": max((r["date"] for r in rows), default=None),
           "label": {**cfg.__dict__, "entry": "next 1m open + half-spread", "intrabar": "adverse-first",
                     "time_barrier": "min(15:10, spec.time_stop)", "default_stop_pct": DEFAULT_STOP_PCT},
           "code_hash": code, "summary": summarize(rows),
           "specs": {v: s.name for v, s in specs.items()}}
    (out / "signals.manifest.json").write_text(json.dumps(man, indent=1, default=str))
    return man


def summarize(rows: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for r in rows:
        s = out.setdefault(r["version"], {"name": r["strategy"], "signals": 0, "eligible": 0, "labelled": 0, "wins": 0,
                                           "sum_r": 0.0, "elig_labelled": 0, "elig_wins": 0, "elig_sum_r": 0.0,
                                           "outcomes": {}})
        s["signals"] += 1
        s["outcomes"][r["outcome"]] = s["outcomes"].get(r["outcome"], 0) + 1
        if r["r_net"] is None:
            continue
        s["labelled"] += 1; s["wins"] += r["r_net"] > 0; s["sum_r"] += r["r_net"]
        if r["eligible"]:
            s["eligible"] += 1; s["elig_labelled"] += 1; s["elig_wins"] += r["r_net"] > 0; s["elig_sum_r"] += r["r_net"]
    for s in out.values():
        s["win_rate"] = round(s["wins"] / s["labelled"], 3) if s["labelled"] else None
        s["avg_r"] = round(s["sum_r"] / s["labelled"], 3) if s["labelled"] else None
        s["elig_win_rate"] = round(s["elig_wins"] / s["elig_labelled"], 3) if s["elig_labelled"] else None
        s["elig_avg_r"] = round(s["elig_sum_r"] / s["elig_labelled"], 3) if s["elig_labelled"] else None
        s["sum_r"] = round(s["sum_r"], 2); s["elig_sum_r"] = round(s["elig_sum_r"], 2)
    return out


def update(source, specs: dict[str, StrategySpec], out_dir: str | Path, cfg: LabelConfig = LabelConfig(), progress=None) -> dict:
    """Nightly path: label only sessions after the last one in the dataset, when the strategies, the label rules and
    this code are unchanged; otherwise rebuild everything. Keeps the after-close job short (owner shuts down by 16:00)."""
    import pyarrow.parquet as pq
    out = Path(out_dir)
    old: list[dict] = []
    days = source.days()
    try:
        man = json.loads((out / "signals.manifest.json").read_text())
        same = (sorted(man.get("specs", {})) == sorted(specs) and man.get("code_hash") == _code_hash()
                and {k: man["label"].get(k) for k in cfg.__dict__} == cfg.__dict__)
        if same and man.get("last"):
            old = pq.read_table(out / "signals.parquet").to_pylist()
            days = [d for d in days if d.isoformat() > man["last"]]
            if not days:
                return {**man, "added": 0}
    except (OSError, ValueError, KeyError):
        old = []
    new = build(source, specs, days, cfg, progress=progress)
    man = write(old + new, out, specs, cfg)
    return {**man, "added": len(new), "incremental": bool(old)}


def _code_hash() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
