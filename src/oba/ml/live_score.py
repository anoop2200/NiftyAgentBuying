"""Live shadow scoring (ML step 3b): every signal a paper strategy fires gets the take/skip model's score, and it is
RECORDED only. Nothing is filtered: the decision path does not read the score (P5: using it needs owner approval).

Same numbers as offline by construction: features come from `dataset.signal_features` (the code that built the
training data) and the regime from the saved walk-forward HMM, filtered over today's spot bars up to the signal.
Inputs are the platform's own stored candles (1-minute with OI, plus the strategy timeframe).

Known difference, recorded with every score: live candles are built from the tick feed while the model was trained on
Dhan's historical bars, so volume-based features (vol_z, vwap_dist) can differ slightly.
Scores go to data/ml/live_scores.jsonl (append-only). The nightly meta job joins them with the labelled dataset by
signal id, so even SKIPPED live signals get an outcome: that is the live evidence for or against the model.
A failure here never touches trading: it is counted and the signal proceeds unscored.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from .dataset import signal_features
from .meta import MetaModel
from .regime import GaussianHMM, bar_features


class LiveScorer:
    def __init__(self, ml_dir, clock=time.time):
        self.dir = Path(ml_dir)
        self.out = self.dir / "live_scores.jsonl"
        self._mtime: dict[str, float] = {}
        self.meta: MetaModel | None = None
        self.meta_info: dict = {}
        self.hmm: GaussianHMM | None = None
        self.alloc = None
        self.alloc_info: dict = {}
        self.filter: dict | None = None             # ml/filter.json: may the model skip PAPER signals
        self.errors = 0
        self.scored = 0
        self._clock = clock
        self._last_check = 0.0

    # ------------------------------------------------------------------ models (reloaded when the nightly job rewrites them)
    def _load(self) -> None:
        if self._clock() - self._last_check < 60:
            return
        self._last_check = self._clock()
        try:
            self.filter = json.loads((self.dir / "filter.json").read_text())
        except Exception:
            self.filter = None
        for name in ("meta_model.json", "regime_model.json", "allocator.json"):
            f = self.dir / name
            try:
                mt = f.stat().st_mtime
            except OSError:
                continue
            if self._mtime.get(name) == mt:
                continue
            d = json.loads(f.read_text())
            if name == "allocator.json":
                from .allocator import RegimeAllocator
                self.alloc = RegimeAllocator.from_dict(d)
                self.alloc_info = {"status": d.get("status"), "trained_to": d.get("trained_to")}
            elif name == "meta_model.json":
                self.meta = MetaModel.from_dict(d)
                self.meta_info = {"status": d.get("status"), "trained_to": d.get("trained_to"),
                                  "verdict": (d.get("oos") or {}).get("verdict")}
            else:
                self.hmm = GaussianHMM.from_dict(d)
            self._mtime[name] = mt

    def filter_active(self) -> bool:
        """True when the take/skip model may skip PAPER signals (ml/filter.py decided it after the close)."""
        self._load()
        return bool(self.filter and self.filter.get("active")) and self.meta is not None

    def ready(self) -> bool:
        self._load()
        return self.meta is not None

    # ------------------------------------------------------------------ scoring
    def regime_at(self, spot1: list, ts: datetime) -> tuple[str | None, float | None]:
        if self.hmm is None:
            return None, None
        f = [(e, x) for e, x in bar_features(spot1) if e <= ts]
        if not f:
            return None, None
        p = self.hmm.filter(np.array([x for _, x in f]))[-1]
        j = int(np.argmax(p))
        return self.hmm.names[j], round(float(p[j]), 3)

    def _alloc(self, version: str, state: str | None) -> dict:
        if self.alloc is None:
            return {}
        w, pp, basis = self.alloc.weight(version, state)
        return {"alloc_weight": w, "alloc_p_pos": pp, "alloc_basis": basis, "alloc_model": self.alloc_info}

    def features(self, *, version, spec, cand, bar, store, spot_inst, profile, expiry) -> dict:
        """The model's input row for a live signal, from the platform's stored candles (same function as the dataset)."""
        from ..data.schema import Candle
        bar_end = bar[6]
        d, tf = bar_end.date(), spec.timeframe
        tfb = [c for c in store.candle_objs(cand.contract, tf, d, spec.series) if c.start + timedelta(minutes=tf) <= bar_end]
        if not tfb or tfb[-1].start + timedelta(minutes=tf) != bar_end:      # the signal bar itself, if not stored yet
            tfb.append(Candle(cand.contract, tf, bar_end - timedelta(minutes=tf), *bar[:5]))
        back = 1
        while len(tfb) < 25 and back <= 6:                # as the dataset: earlier sessions precede today's bars
            tfb = store.candle_objs(cand.contract, tf, d - timedelta(days=back), spec.series) + tfb
            back += 1
        c1 = store.candle_objs(cand.contract, 1, d)
        spot1 = [c for c in store.candle_objs(spot_inst, 1, d) if c.start + timedelta(minutes=1) <= bar_end]
        prev_close = store.last_close_before(spot_inst, d)
        row = signal_features(version, spec, cand, cand.contract, cand.side, int(cand.strike), expiry, d, tfb[-1], bar_end,
                              tfb[-200:], c1, spot1, [c.start for c in spot1], prev_close, profile)
        row["hmm_state"], row["hmm_conf"] = self.regime_at(spot1, bar_end)
        return row


    def score(self, *, version: str, spec, cand, bar: tuple, store, spot_inst: str, profile, expiry, plane: str,
              path: str) -> dict | None:
        """cand: runtime Candidate. bar: (o,h,l,c,v,session,bar_end). Returns the record written, or None."""
        try:
            if not self.ready():
                return None
            row = self.features(version=version, spec=spec, cand=cand, bar=bar, store=store, spot_inst=spot_inst,
                                profile=profile, expiry=expiry)
            bar_end, d = bar[6], bar[6].date()
            p = float(self.meta.p_win([row])[0])
            rec = {"ts": datetime.now().isoformat(timespec="seconds"), "signal_id": row["signal_id"], "version": version,
                   "strategy": spec.name, "plane": plane, "path": path, "date": d.isoformat(), "signal_ts": bar_end.isoformat(),
                   "contract": cand.contract, "p_win": round(p, 4), "threshold": round(self.meta.base_rate, 4),
                   "take": p >= self.meta.base_rate, "hmm_state": row["hmm_state"], "model": self.meta_info,
                   **self._alloc(version, row["hmm_state"]),
                   "missing": sorted(k for k in ("spot_ret15", "spot_ret60", "oi_chg10", "vol_z", "prem_ret10") if row.get(k) is None),
                   "source": "live-ticks", "filter_active": self.filter_active()}
            self.dir.mkdir(parents=True, exist_ok=True)
            with self.out.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            self.scored += 1
            return rec
        except Exception:
            self.errors += 1
            return None


def read_scores(ml_dir) -> list[dict]:
    f = Path(ml_dir) / "live_scores.jsonl"
    if not f.exists():
        return []
    out = []
    for line in f.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def live_evidence(scores: list[dict], labelled: list[dict]) -> dict:
    """Join live scores with labelled outcomes (same signal id + version). Taken vs all, on live-scored signals only."""
    lab = {(r.get("version"), r.get("signal_id")): r for r in labelled if r.get("r_net") is not None and r.get("signal_id")}
    seen, rows = set(), []
    for s in scores:
        k = (s["version"], s["signal_id"])
        if k in lab and k not in seen:
            seen.add(k)
            rows.append({**s, "r_net": lab[k]["r_net"]})
    pending = len({(s["version"], s["signal_id"]) for s in scores}) - len(rows)
    if not rows:
        return {"scored": len(scores), "with_outcome": 0, "awaiting_outcome": pending}
    tk = [r["r_net"] for r in rows if r["take"]]
    wr = [r for r in rows if r.get("alloc_weight") is not None]
    wsum = sum(r["alloc_weight"] for r in wr)
    sk = [r["r_net"] for r in rows if not r["take"]]
    avg = lambda x: round(float(np.mean(x)), 3) if x else None
    return {"scored": len(scores), "with_outcome": len(rows), "awaiting_outcome": pending,
            "sessions": len({r["date"] for r in rows}), "all_avg_r": avg([r["r_net"] for r in rows]),
            "taken": len(tk), "taken_avg_r": avg(tk), "skipped": len(sk), "skipped_avg_r": avg(sk),
            "alloc_r_per_risk": round(sum(r["alloc_weight"] * r["r_net"] for r in wr) / wsum, 3) if wsum else None,
            "alloc_risk_used": round(wsum / len(wr), 3) if wr else None,
            "first": min(r["date"] for r in rows), "last": max(r["date"] for r in rows)}
