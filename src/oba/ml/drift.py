"""Drift detector (ML step 2b): is the market, or a strategy's edge, different from what it was?

Three checks, all on data already in data/ml (no new fetch):
  1. MARKET drift: PSI (population stability index) of the 15-minute bar features (vol, efficiency, |return|), recent
     sessions vs the reference before them (PSI < 0.10 stable, 0.10-0.25 WATCH, >= 0.25 SHIFT); session-level values
     (day vol, day move, gap) are ONE value per session, so they are compared by percentile, not by PSI.
  2. REGIME mix: share of time in each learned regime, recent vs reference (same PSI).
  3. EDGE drift per strategy: one-sided CUSUM on the R of its eligible signals (labelled dataset) looking for a DROP in
     the mean against the reference mean; alarms name the session where the decline started. Also recent vs reference
     average R by regime, so "works in TREND, fails in RANGE" is visible.
The detector only FLAGS (a safety action an agent may take unaided). Pausing or retuning stays the owner's decision.
"""
from __future__ import annotations

import math
from collections import defaultdict

import numpy as np

BAR_FEATURES = ("log_vol", "efficiency", "abs_ret")
PSI_WATCH, PSI_SHIFT = 0.10, 0.25


def psi(ref: list[float], cur: list[float], bins: int = 10) -> float | None:
    ref = [x for x in ref if x is not None and math.isfinite(x)]
    cur = [x for x in cur if x is not None and math.isfinite(x)]
    if len(ref) < 50 or len(cur) < 20:
        return None
    edges = np.unique(np.quantile(ref, np.linspace(0, 1, bins + 1)[1:-1]))
    r = np.bincount(np.searchsorted(edges, ref), minlength=len(edges) + 1) / len(ref)
    c = np.bincount(np.searchsorted(edges, cur), minlength=len(edges) + 1) / len(cur)
    r, c = np.clip(r, 1e-4, None), np.clip(c, 1e-4, None)
    return round(float(((c - r) * np.log(c / r)).sum()), 4)


def level(p: float | None) -> str:
    return "n/a" if p is None else "SHIFT" if p >= PSI_SHIFT else "WATCH" if p >= PSI_WATCH else "stable"


def cusum_drop(xs: list[float], mu0: float, sd: float, k: float = 0.5, h: float = 5.0) -> tuple[bool, int | None, float]:
    """Page's one-sided CUSUM for a fall in the mean of standardised xs. Returns (alarm, index where the run began, max S)."""
    s, start, smax, alarm_start = 0.0, None, 0.0, None
    for i, x in enumerate(xs):
        z = (mu0 - x) / sd
        prev = s
        s = max(0.0, s + z - k)
        if prev == 0.0 and s > 0:
            start = i
        if s == 0.0:
            start = None
        smax = max(smax, s)
        if s > h and alarm_start is None:
            alarm_start = start if start is not None else i
    return alarm_start is not None, alarm_start, round(smax, 2)


def detect(signals: list[dict], regime_rows: list[dict], recent_days: int = 10) -> dict:
    days = sorted({r["date"] for r in signals} | {r["date"] for r in regime_rows})
    if len(days) < recent_days + 15:
        return {"ok": False, "note": f"need {recent_days + 15} sessions, have {len(days)}", "sessions": len(days)}
    cut = days[-recent_days]
    ref_s = [r for r in signals if r["date"] < cut]
    cur_s = [r for r in signals if r["date"] >= cut]
    rb = [r for r in regime_rows if r["date"] < cut]
    cb = [r for r in regime_rows if r["date"] >= cut]
    val = lambda r, f: abs(r["ret"]) if f == "abs_ret" else r[f]
    feats = {f: {"psi": (p := psi([val(r, f) for r in rb], [val(r, f) for r in cb])), "level": level(p),
                 "ref_median": _med([val(r, f) for r in rb]), "recent_median": _med([val(r, f) for r in cb])}
             for f in BAR_FEATURES}
    sessions = _session_stats(regime_rows)
    for f in ("day_vol", "day_move", "gap"):
        ref_v = [v[f] for d, v in sessions.items() if d < cut and v.get(f) is not None]
        cur_v = [v[f] for d, v in sessions.items() if d >= cut and v.get(f) is not None]
        if len(ref_v) >= 10 and cur_v:
            pct = round(100 * sum(x <= float(np.median(cur_v)) for x in ref_v) / len(ref_v))
            feats[f] = {"recent_median": _med(cur_v), "ref_median": _med(ref_v), "percentile_in_ref": pct,
                        "level": "SHIFT" if pct <= 5 or pct >= 95 else "WATCH" if pct <= 15 or pct >= 85 else "stable"}
    ref_g = [r["state"] for r in regime_rows if r["date"] < cut]
    cur_g = [r["state"] for r in regime_rows if r["date"] >= cut]
    mix = {}
    if ref_g and cur_g:
        names = sorted(set(ref_g) | set(cur_g))
        rp = np.array([ref_g.count(n) / len(ref_g) for n in names])
        cp = np.array([cur_g.count(n) / len(cur_g) for n in names])
        rp_, cp_ = np.clip(rp, 1e-4, None), np.clip(cp, 1e-4, None)
        p = round(float(((cp_ - rp_) * np.log(cp_ / rp_)).sum()), 4)
        mix = {"psi": p, "level": level(p), "reference": dict(zip(names, rp.round(3).tolist())),
               "recent": dict(zip(names, cp.round(3).tolist()))}
    strategies = {}
    by_v = defaultdict(list)
    for r in signals:
        if r.get("eligible") and r.get("r_net") is not None:
            by_v[r["version"]].append(r)
    for v, rs in by_v.items():
        rs.sort(key=lambda r: r["signal_ts"])
        ref = [r["r_net"] for r in rs if r["date"] < cut]
        cur = [r["r_net"] for r in rs if r["date"] >= cut]
        out = {"name": rs[0]["strategy"], "n_ref": len(ref), "n_recent": len(cur),
               "ref_avg_r": _avg(ref), "recent_avg_r": _avg(cur)}
        if len(ref) >= 30 and cur:
            sd = float(np.std(ref)) or 1.0
            alarm, start, smax = cusum_drop(cur, float(np.mean(ref)), sd)
            t = (float(np.mean(cur)) - float(np.mean(ref))) / (sd / math.sqrt(len(cur)))
            out.update({"cusum_alarm": alarm, "cusum_max": smax, "t_recent_vs_ref": round(t, 2),
                        "edge": "FALLING" if alarm else "WATCH" if t <= -2 else "stable",
                        "decline_from": [r["date"] for r in rs if r["date"] >= cut][start] if alarm and start is not None else None})
        else:
            out.update({"cusum_alarm": False, "edge": "n/a", "note": "too few signals for a drift test"})
        byreg = defaultdict(list)
        for r in rs:
            if r.get("hmm_state"):
                byreg[r["hmm_state"]].append(r["r_net"])
        out["by_regime"] = {k: {"n": len(x), "avg_r": _avg(x), "win": round(sum(y > 0 for y in x) / len(x), 3)} for k, x in sorted(byreg.items())}
        strategies[v] = out
    flags = [f"market {f}: {d['level']} (" + (f"PSI {d['psi']}" if "psi" in d else f"recent median at the {d['percentile_in_ref']}th percentile")
             + f"; recent {d['recent_median']} vs {d['ref_median']})" for f, d in feats.items() if d["level"] in ("WATCH", "SHIFT")]
    if mix and mix["level"] != "stable":
        flags.append(f"regime mix: {mix['level']} (PSI {mix['psi']})")
    flags += [f"{s['name']}: edge falling since {s.get('decline_from')} (recent avg R {s['recent_avg_r']} vs {s['ref_avg_r']})"
              for s in strategies.values() if s.get("cusum_alarm")]
    flags += [f"{s['name']}: WATCH, recent avg R {s['recent_avg_r']} vs {s['ref_avg_r']} (t {s['t_recent_vs_ref']})"
              for s in strategies.values() if s.get("edge") == "WATCH"]
    return {"ok": True, "sessions": len(days), "reference": [days[0], days[-recent_days - 1]], "recent": [cut, days[-1]],
            "features": feats, "regime_mix": mix, "strategies": strategies, "flags": flags}


def _avg(x):
    return round(float(np.mean(x)), 3) if x else None


def _med(x):
    x = [v for v in x if v is not None and math.isfinite(v)]
    return round(float(np.median(x)), 5) if x else None


def _session_stats(regime_rows: list[dict]) -> dict[str, dict]:
    """One row per session from its 15-minute bars: realised day vol, |net move| and the opening gap (first bar's
    return is measured from the previous close only when it exists, so the gap is the first bar's open vs prior close)."""
    by: dict[str, list] = defaultdict(list)
    for r in regime_rows:
        by[r["date"]].append(r)
    out = {}
    for d, rs in by.items():
        rs.sort(key=lambda r: r["bar_end"])
        out[d] = {"day_vol": round(math.sqrt(sum(math.exp(r["log_vol"]) ** 2 for r in rs)), 5),
                  "day_move": round(abs(sum(r["ret"] for r in rs)), 5), "gap": rs[0].get("gap")}
    return out
