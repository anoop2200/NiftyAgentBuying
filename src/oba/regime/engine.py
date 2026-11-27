"""Regime Engine (section 6): market-state vector M(t), Method A rule-based classification (live),
confidence, unknown handling (risk veto input), compact JSON snapshot, event-triggered early snapshot.

Direction (-1..+1) and strength (0..100) are separate for Trend, Momentum, Structure (D14).
Options positioning / Breadth carry a single 0-100 score for now (O6 open); `bias` is reserved and unused.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np

from ..features.catalogue import FEATURE_VERSION, FeatureInput, compute
from ..features.normalize import FeatureValue

nan = np.nan


def _v(f: dict, fid: str, field_: str = "raw") -> float:
    x = f.get(fid)
    return getattr(x, field_) if x is not None else nan


def _q(f: dict, ids: list[str]) -> float:
    qs = [f[i].quality for i in ids if i in f]
    return float(np.mean(qs)) if qs else 0.0


def _clip(x, lo, hi):
    return max(lo, min(hi, x))


def _nz(x, d=0.0):
    return d if x is None or (isinstance(x, float) and math.isnan(x)) else x


@dataclass
class Dimension:
    name: str
    direction: float | None      # -1..+1 or None when not directional
    strength: float              # 0..100
    state: str
    quality: float
    delta: float = 0.0           # change from prior observation


@dataclass
class Snapshot:
    ts: datetime
    instrument: str
    feature_version: str
    dims: dict[str, Dimension]
    regime: str
    cluster_id: int | None
    transition: str | None
    confidence: float
    stability: float
    unknown: bool
    data_quality: float
    reasons: list[str] = field(default_factory=list)
    early: bool = False

    def compact(self) -> str:
        """Compact JSON for LLM agents / consumers (agents never compute features, 6.7)."""
        return json.dumps({
            "ts": self.ts.isoformat(timespec="seconds"), "inst": self.instrument, "fv": self.feature_version,
            "regime": self.regime, "conf": round(self.confidence, 2), "stab": round(self.stability, 2),
            "unknown": self.unknown, "dq": round(self.data_quality, 2), "early": self.early,
            "dims": {k: {"d": None if v.direction is None else round(v.direction, 2), "s": round(v.strength),
                         "state": v.state, "q": round(v.quality, 2)} for k, v in self.dims.items()},
            "cluster": self.cluster_id, "transition": self.transition, "why": self.reasons[:5]},
            separators=(",", ":"))


# ---------------------------------------------------------------- dimension scoring
def trend_dim(f) -> Dimension:
    align, slope, sep, adx = _v(f, "TR02"), _v(f, "TR03"), _v(f, "TR04"), _v(f, "TR05")
    parts = [x for x in (align, math.tanh(slope * 3) if not math.isnan(slope) else nan,
                         math.tanh(sep) if not math.isnan(sep) else nan) if not math.isnan(x)]
    d = float(np.mean(parts)) if parts else nan
    st = _clip(_nz(adx, nan) * 2.0, 0, 100) if not math.isnan(adx) else nan  # ADX 50 -> 100
    q = _q(f, ["TR02", "TR03", "TR04", "TR05"])
    if math.isnan(d) or math.isnan(st):
        return Dimension("T", None, 0, "unknown", 0.0)
    state = "strong" if st >= 60 else "weak" if st < 35 else "moderate"
    return Dimension("T", _clip(d, -1, 1), st, f"{state}_{'up' if d > 0.15 else 'down' if d < -0.15 else 'flat'}", q)


def vol_dim(f) -> Dimension:
    p, chg, bw = _v(f, "VO03"), _v(f, "VO04"), _v(f, "VO07", "pct")
    q = _q(f, ["VO01", "VO03", "VO04", "VO07"])
    if math.isnan(p):
        return Dimension("V", None, 0, "unknown", 0.0)
    s = float(np.nanmean([p, bw])) if not math.isnan(bw) else p
    state = "expanding" if (s >= 65 and _nz(chg) > 0) else "contracting" if (s <= 35 and _nz(chg) <= 0) else \
        "elevated" if s >= 65 else "quiet" if s <= 35 else "normal"
    return Dimension("V", None, s, state, q)


def mom_dim(f) -> Dimension:
    rsi, macd, roc = _v(f, "MO01"), _v(f, "MO04"), _v(f, "MO03")
    q = _q(f, ["MO01", "MO03", "MO04"])
    comps = []
    if not math.isnan(rsi):
        comps.append(_clip((rsi - 50) / 25, -1, 1))
    if not math.isnan(macd):
        comps.append(math.tanh(macd))
    if not math.isnan(roc):
        comps.append(math.tanh(roc * 100))
    if not comps:
        return Dimension("M", None, 0, "unknown", 0.0)
    d = float(np.mean(comps))
    return Dimension("M", d, abs(d) * 100, "bull" if d > 0.2 else "bear" if d < -0.2 else "neutral", q)


def struct_dim(f) -> Dimension:
    vw, pos, orb = _v(f, "ST10"), _v(f, "ST01"), _v(f, "ST02")
    q = _q(f, ["ST01", "ST02", "ST10"])
    comps = []
    if not math.isnan(vw):
        comps.append(math.tanh(vw))
    if not math.isnan(pos):
        comps.append((pos - 0.5) * 2)
    if not math.isnan(orb):
        comps.append(orb)
    if not comps:
        return Dimension("S", None, 0, "unknown", 0.0)
    d = float(np.mean(comps))
    st = abs(d) * 100
    label = "breakout_up" if orb > 0 else "breakout_down" if orb < 0 else "inside_range"
    return Dimension("S", d, st, label, q)


def opt_dim(f) -> Dimension:
    pcr, iv = _v(f, "OP01"), _v(f, "IV02", "pct")
    q = _q(f, ["OP01", "IV02"])
    if math.isnan(pcr) and math.isnan(iv):
        return Dimension("O", None, 0, "unknown", 0.0)
    ext = abs(pcr - 1.0) * 50 if not math.isnan(pcr) else 0.0   # crowded positioning
    s = _clip(float(np.nanmean([ext, iv])) if not math.isnan(iv) else ext, 0, 100)
    return Dimension("O", None, s, "stretched" if s >= 65 else "balanced", q)


def liq_dim(f) -> Dimension:
    lv, sp = _v(f, "LI04"), _v(f, "LI06", "pct")
    q = _q(f, ["LI04", "LI06"])
    comps = []
    if not math.isnan(lv):
        comps.append(_clip(lv * 50, 0, 100))
    if not math.isnan(sp):
        comps.append(100 - sp)
    if not comps:
        return Dimension("L", None, 0, "unknown", 0.0)
    s = float(np.mean(comps))
    return Dimension("L", None, s, "thin" if s < 35 else "deep" if s > 65 else "normal", q)


def breadth_dim(f) -> Dimension:
    r, vx = _v(f, "BR01"), _v(f, "BR05", "pct")
    q = _q(f, ["BR01", "BR05"])
    if math.isnan(r):
        return Dimension("B", None, 0, "unknown", 0.0)
    s = _clip(r / (1 + r) * 100, 0, 100)
    return Dimension("B", None, s, "broad_up" if s > 65 else "broad_down" if s < 35 else "mixed", q)


def time_dim(f) -> Dimension:
    m = _v(f, "TM01")
    ph = "opening" if m < 30 else "closing" if m > 330 else "mid"
    return Dimension("X", None, _clip(m / 375 * 100, 0, 100), ph, 1.0)


# ---------------------------------------------------------------- Method A rules
def classify(d: dict[str, Dimension], dte: int | None) -> tuple[str, list[str]]:
    T, V, M, S = d["T"], d["V"], d["M"], d["S"]
    if T.state == "unknown" or V.state == "unknown":
        return "UNKNOWN", ["core dimensions missing"]
    why = []
    td, md = (T.direction or 0), (M.direction or 0)
    if T.strength >= 55 and abs(td) >= 0.3 and (td * md) < -0.1 and M.strength >= 25:
        return "TREND_EXHAUSTION", [f"trend {td:+.2f} vs momentum {md:+.2f}"]
    if V.state == "expanding":
        why.append("vol expanding")
        if T.strength >= 50 and abs(td) >= 0.3:
            return ("STRONG_TREND_UP" if td > 0 else "STRONG_TREND_DOWN"), why + ["trend strong"]
        return "VOLATILITY_EXPANSION", why
    if T.strength >= 55 and abs(td) >= 0.3:
        return ("STRONG_TREND_UP" if td > 0 else "STRONG_TREND_DOWN"), [f"ADX-based strength {T.strength:.0f}"]
    if V.state in ("contracting", "quiet") and T.strength < 40:
        return "VOLATILITY_CONTRACTION", ["quiet and trendless"]
    if T.strength < 35:
        return "RANGE", [f"weak trend {T.strength:.0f}"]
    if abs(S.direction or 0) < 0.15 and abs(md) < 0.15:
        return "UNSTABLE", ["no structure or momentum agreement"]
    return "MIXED", ["no rule matched cleanly"]


def confidence(d, regime, f, prev_labels: list[str], stability: float) -> tuple[float, float]:
    """Combines feature agreement, persistence, data quality, stability (6.6). Returns (confidence, data_quality)."""
    dq = float(np.mean([x.quality for x in d.values()]))
    signs = [np.sign(x.direction) for x in (d["T"], d["M"], d["S"]) if x.direction is not None and abs(x.direction) > 0.1]
    agree = abs(sum(signs)) / len(signs) if signs else 0.0
    persist = (sum(1 for p in prev_labels[-3:] if p == regime) / max(len(prev_labels[-3:]), 1)) if prev_labels else 0.5
    conf = 0.35 * agree + 0.25 * persist + 0.25 * dq + 0.15 * stability
    return float(_clip(conf, 0, 1)), dq


class RegimeEngine:
    def __init__(self, instrument: str = "NIFTY", unknown_conf: float = 0.35, min_dq: float = 0.55,
                 early_jump: float = 2.5):
        self.inst, self.unknown_conf, self.min_dq, self.early_jump = instrument, unknown_conf, min_dq, early_jump
        self.labels: list[str] = []
        self.prev: dict[str, Dimension] | None = None
        self.change_scores: list[float] = []

    def snapshot(self, inp: FeatureInput, *, cluster_id: int | None = None, transition: str | None = None,
                 change_score: float = 0.0, early: bool = False) -> Snapshot:
        f = compute(inp)
        dims = {"T": trend_dim(f), "V": vol_dim(f), "M": mom_dim(f), "S": struct_dim(f), "O": opt_dim(f),
                "L": liq_dim(f), "B": breadth_dim(f), "X": time_dim(f)}
        if self.prev:
            for k, dm in dims.items():
                dm.delta = dm.strength - self.prev[k].strength
        regime, why = classify(dims, inp.dte)
        stability = float(_clip(1 - change_score / 5.0, 0, 1)) if change_score else 0.8
        conf, dq = confidence(dims, regime, f, self.labels, stability)
        # unknown: out-of-range features, low confidence, or poor data (6.6)
        zs = [abs(x.z) for x in f.values() if not math.isnan(x.z)]
        reasons = list(why)
        unknown = regime == "UNKNOWN"
        if zs and max(zs) > 5:
            unknown = True; reasons.append("feature outside training range")
        if conf < self.unknown_conf:
            unknown = True; reasons.append("low confidence")
        if dq < self.min_dq:
            unknown = True; reasons.append("insufficient data quality")
        if unknown and regime != "UNKNOWN":
            regime_out = "UNKNOWN"      # never force an unknown regime into a known one
        else:
            regime_out = regime
        dims["Q"] = Dimension("Q", None, stability * 100, "stable" if stability > 0.6 else "unstable", 1.0)
        self.labels.append(regime_out)
        self.prev = dims
        return Snapshot(inp.ts, self.inst, FEATURE_VERSION, dims, regime_out, cluster_id, transition, conf,
                        stability, unknown, dq, reasons, early)

    def early_trigger(self, change_score: float, price_jump_atr: float = 0.0, vix_jump: float = 0.0,
                      iv_jump: float = 0.0) -> bool:
        """Event-triggered early snapshot (6.4): do not wait for the next bar. Exits/risk never wait for this clock."""
        return change_score >= self.early_jump or price_jump_atr >= 2.0 or vix_jump >= 1.0 or iv_jump >= 1.5


def risk_view(s: Snapshot) -> dict:
    """What the Risk Engine consumes: unknown/low-confidence is a veto-capable input (D16)."""
    return {"regime_unknown": s.unknown, "regime_confidence": s.confidence,
            "expiry_day": False, "regime": s.regime}
