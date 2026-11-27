"""ML step 2 job: walk-forward regimes + drift report. Reads the Dhan history cache and data/ml/signals.parquet,
writes data/ml/regime_bars.parquet, data/ml/regime_model.json (for live/tomorrow) and data/ml/drift.json."""
from __future__ import annotations

import json
from bisect import bisect_right
from datetime import datetime
from pathlib import Path

from .drift import detect
from .regime import walk_forward


def attach_regime(signals: list[dict], regime_rows: list[dict]) -> None:
    """Adds hmm_state / hmm_conf to each signal: the regime known at the signal's bar close (same session only)."""
    if not regime_rows:                                   # no regime model output yet: leave the rows as they are
        return
    by_day: dict[str, list] = {}
    for r in regime_rows:
        by_day.setdefault(r["date"], []).append(r)
    for rs in by_day.values():
        rs.sort(key=lambda r: r["bar_end"])
    for s in signals:
        rs = by_day.get(s["date"], [])
        i = bisect_right([r["bar_end"] for r in rs], s["signal_ts"]) - 1
        s["hmm_state"], s["hmm_conf"] = (rs[i]["state"], rs[i]["conf"]) if i >= 0 else (None, None)


def regime_and_drift(source, ml_dir, recent_days: int = 10) -> dict:
    import pyarrow as pa
    import pyarrow.parquet as pq
    ml = Path(ml_dir)
    ml.mkdir(parents=True, exist_ok=True)
    rows, model = walk_forward(source)
    if rows:
        pq.write_table(pa.Table.from_pylist(rows), ml / "regime_bars.parquet")
    if model is not None:
        (ml / "regime_model.json").write_text(json.dumps({**model.to_dict(), "fitted_at": datetime.now().isoformat(timespec="seconds"),
                                                          "sessions_to": source.days()[-1].isoformat()}, indent=1))
    sig_path = ml / "signals.parquet"
    signals = pq.read_table(sig_path).to_pylist() if sig_path.exists() else []
    attach_regime(signals, rows)
    rep = detect(signals, rows, recent_days)
    rep["regime_bars"] = len(rows)
    rep["model"] = model.to_dict()["means_raw"] if model is not None else None
    rep["built_at"] = datetime.now().isoformat(timespec="seconds")
    (ml / "drift.json").write_text(json.dumps(rep, indent=1, default=str))
    return rep


def meta_label(ml_dir, filter_mode: str = "auto") -> dict:
    """ML step 3: purged walk-forward evaluation of the take/skip model + a model fitted on everything, then the paper
    filter rule (ml/filter.py): the model skips PAPER signals only after its live shadow test is positive."""
    import pyarrow.parquet as pq
    from .meta import MetaModel, evaluate, walk_forward as meta_wf
    ml = Path(ml_dir)
    sig_p, reg_p = ml / "signals.parquet", ml / "regime_bars.parquet"
    if not sig_p.exists():
        return {"ok": False, "note": "no labelled dataset yet (step 1 job)"}
    signals = [r for r in pq.read_table(sig_p).to_pylist() if r.get("r_net") is not None]
    regime = pq.read_table(reg_p).to_pylist() if reg_p.exists() else []
    attach_regime(signals, regime)
    oos = meta_wf(signals)
    rep = evaluate(oos)
    model = MetaModel.train(signals)
    rep["top_weights"] = model.top_weights()
    from .live_score import live_evidence, read_scores
    rep["live"] = live_evidence(read_scores(ml), signals)            # shadow scores of real sessions, joined to outcomes
    rep["built_at"] = datetime.now().isoformat(timespec="seconds")
    prev = ml / "meta_model.json"
    champion = json.loads(prev.read_text()).get("status") == "APPROVED" if prev.exists() else False
    out = ml / ("meta_model_challenger.json" if champion else "meta_model.json")
    out.write_text(json.dumps({**model.to_dict(), "status": "CANDIDATE", "oos": {k: rep.get(k) for k in
                               ("verdict", "gain_r", "gain_ci90", "auc", "take_rate", "signals", "sessions")}}, indent=1))
    from . import filter as paper_filter
    rep["filter"] = paper_filter.update(ml, filter_mode, read_scores(ml), signals, rep.get("verdict"),
                                        datetime.now().date().isoformat())
    (ml / "meta_report.json").write_text(json.dumps(rep, indent=1, default=str))
    return rep


def allocate(ml_dir) -> dict:
    """ML step 4: walk-forward evaluation of the regime allocator, alone and stacked on the take/skip model, and the
    allocator fitted on everything (CANDIDATE; paper-shadow only, it changes no size until the owner approves)."""
    import numpy as np
    import pyarrow.parquet as pq
    from .allocator import RegimeAllocator, _max_dd, evaluate as alloc_eval, walk_forward as alloc_wf
    from .meta import walk_forward as meta_wf
    ml = Path(ml_dir)
    sig_p, reg_p = ml / "signals.parquet", ml / "regime_bars.parquet"
    if not sig_p.exists():
        return {"ok": False, "note": "no labelled dataset yet (step 1 job)"}
    signals = [r for r in pq.read_table(sig_p).to_pylist() if r.get("r_net") is not None]
    attach_regime(signals, pq.read_table(reg_p).to_pylist() if reg_p.exists() else [])
    oos = alloc_wf(signals)
    rep = alloc_eval(oos)
    if rep.get("ok"):                                   # stacked: meta filter decides take/skip, allocator sizes what is taken
        take = {(r["version"], r["signal_id"]): r["take"] for r in meta_wf(signals)}
        el = sorted([r for r in oos if r.get("eligible") and (r["version"], r["signal_id"]) in take], key=lambda r: r["signal_ts"])
        if el:
            pnl = [r["w"] * r["r_net"] if take[(r["version"], r["signal_id"])] else 0.0 for r in el]
            risk = sum(r["w"] for r in el if take[(r["version"], r["signal_id"])])
            meta_only = [r["r_net"] if take[(r["version"], r["signal_id"])] else 0.0 for r in el]
            meta_risk = sum(1 for r in el if take[(r["version"], r["signal_id"])])
            rep["stacked"] = {"signals": len(el),
                              "meta_only": {"total_r": round(sum(meta_only), 1), "r_per_risk": round(sum(meta_only) / meta_risk, 3) if meta_risk else None,
                                            "max_dd_r": _max_dd(meta_only), "risk_used": round(meta_risk / len(el), 3)},
                              "meta_plus_alloc": {"total_r": round(sum(pnl), 1), "r_per_risk": round(sum(pnl) / risk, 3) if risk else None,
                                                  "max_dd_r": _max_dd(pnl), "risk_used": round(risk / len(el), 3)}}
            mo, mp = rep["stacked"]["meta_only"], rep["stacked"]["meta_plus_alloc"]
            adds = (mp["r_per_risk"] or -9) > (mo["r_per_risk"] or -9)
            rep["stacked"]["adds_value"] = adds
            rep["recommendation"] = ("use with the take/skip model: it improves R per unit of risk" if adds else
                                     "do not stack on the take/skip model: that model already uses the regime, and adding the"
                                     " allocator lowers R per unit of risk; useful only for strategies the model does not cover")
    a = RegimeAllocator.fit([r for r in signals if r.get("eligible")])
    rep["table"] = a.table()
    rep["built_at"] = datetime.now().isoformat(timespec="seconds")
    prev = ml / "allocator.json"
    champion = json.loads(prev.read_text()).get("status") == "APPROVED" if prev.exists() else False
    out = ml / ("allocator_challenger.json" if champion else "allocator.json")
    out.write_text(json.dumps({**a.to_dict(), "status": "CANDIDATE", "trained_to": max((r["date"] for r in signals), default=None),
                               "oos": {k: rep.get(k) for k in ("verdict", "gain_per_risk_r", "gain_ci90", "alloc_max_dd_r", "base_max_dd_r")}}, indent=1))
    (ml / "allocator_report.json").write_text(json.dumps(rep, indent=1, default=str))
    _ = np
    return rep
