"""Trading History engine (13.3): filters, summary bar, group-by pivot, compare mode, pairing. Pure functions over
dossier rows (`Dossier.row()`); every number is a deterministic computation (P13)."""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

import numpy as np

# filter name -> (row field, kind). kind: eq | in | min | max | text
RANGE_FIELDS = ["net", "gross", "r", "hold_min", "stop_distance", "stop_distance_pct", "entry_slip", "exit_slip",
                "mae", "mfe", "deployed", "regime_conf", "trend_strength", "dte", "planned_risk", "realized_risk",
                "timeouts", "hour"]
EQ_FIELDS = ["plane", "strategy", "version", "leg", "contract", "moneyness", "sub_type", "reason", "regime",
             "weekday", "date", "vol_state"]
GROUP_KEYS = ["strategy", "leg", "hour", "dte", "regime", "reason", "expiry_day", "moneyness", "weekday", "plane"]


def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def _csv(v: Any) -> list[str]:
    return [x for x in str(v).split(",") if x != ""]


def filter_rows(rows: list[dict], p: dict) -> list[dict]:
    """p: flat query params. `<field>` (comma = any-of) for equality fields; `<field>_min` / `<field>_max` for ranges;
    outcome=win|loss|breakeven; expiry_day=1|0; regime_unknown=1|0; anomaly=1; date_from/date_to (ISO date);
    q=free text on contract / order tag / order id / signal id."""
    out = []
    for r in rows:
        ok = True
        for f in EQ_FIELDS:
            if p.get(f) not in (None, ""):
                ok &= str(r.get(f)).lower() in [x.lower() for x in _csv(p[f])]
        for f in RANGE_FIELDS:
            for suf, cmp in (("_min", lambda a, b: a >= b), ("_max", lambda a, b: a <= b)):
                lim = _num(p.get(f + suf))
                if lim is not None:
                    v = _num(r.get(f))
                    ok &= v is not None and cmp(v, lim)
        oc = p.get("outcome")
        if oc:
            n = r["net"]
            ok &= {"win": n > 0, "loss": n < 0, "breakeven": n == 0}.get(oc, True)
        for f in ("expiry_day", "regime_unknown"):
            if p.get(f) not in (None, ""):
                ok &= bool(r.get(f)) == (str(p[f]) in ("1", "true", "True"))
        if p.get("anomaly") in ("1", "true", 1, True):
            ok &= bool(r.get("anomalies"))
        if p.get("date_from"):
            ok &= (r.get("date") or "") >= p["date_from"]
        if p.get("date_to"):
            ok &= (r.get("date") or "") <= p["date_to"]
        q = (p.get("q") or "").strip().lower()
        if q:
            hay = " ".join([r.get("contract", ""), r.get("signal_id", ""), *r.get("order_tags", []),
                            *r.get("order_ids", [])]).lower()
            ok &= q in hay
        if ok:
            out.append(r)
    return out


def summary(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"count": 0, "win_rate": 0.0, "net": 0.0, "expectancy_r": 0.0, "profit_factor": 0.0, "avg_win": 0.0,
                "avg_loss": 0.0, "max_drawdown": 0.0, "avg_hold_min": 0.0, "costs": 0.0, "avg_slippage": 0.0}
    net = np.array([r["net"] for r in rows])
    w, l = net[net > 0], net[net < 0]
    eq = np.cumsum(net)
    dd = float((np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:] - eq).max())
    pf = float("inf") if (len(l) == 0 and len(w)) else (float(w.sum() / -l.sum()) if len(l) else 0.0)
    return {"count": n, "win_rate": float((net > 0).mean()), "net": float(net.sum()),
            "expectancy_r": float(np.mean([r.get("r", 0.0) for r in rows])), "profit_factor": None if math.isinf(pf) else pf,
            "avg_win": float(w.mean()) if len(w) else 0.0, "avg_loss": float(l.mean()) if len(l) else 0.0,
            "max_drawdown": dd, "avg_hold_min": float(np.mean([r.get("hold_min", 0.0) for r in rows])),
            "costs": float(sum(r.get("costs", 0.0) for r in rows)),
            "avg_slippage": float(np.mean([r.get("entry_slip", 0.0) + r.get("exit_slip", 0.0) for r in rows]))}


def group_by(rows: list[dict], key: str) -> list[dict]:
    if key not in GROUP_KEYS:
        raise ValueError(f"cannot group by {key}")
    g: dict[Any, list[dict]] = defaultdict(list)
    for r in rows:
        g[r.get(key)].append(r)
    return [{"key": k, **summary(v)} for k, v in sorted(g.items(), key=lambda kv: str(kv[0]))]


def compare(rows: list[dict], a: dict, b: dict) -> dict:
    ra, rb = filter_rows(rows, a), filter_rows(rows, b)
    sa, sb = summary(ra), summary(rb)
    return {"a": sa, "b": sb, "delta": {k: (sb[k] - sa[k]) if isinstance(sa[k], (int, float)) and isinstance(sb[k], (int, float)) else None
                                        for k in sa}}


def pair_live_paper(rows: list[dict], row: dict, window_s: float = 240.0) -> dict | None:
    """Paired live-vs-paper view: the same strategy version, contract and (near) entry time on the other plane."""
    from datetime import datetime
    other = "LIVE" if row["plane"] == "PAPER" else "PAPER"
    if not row.get("entry_ts"):
        return None
    t0 = datetime.fromisoformat(row["entry_ts"])
    best, bd = None, window_s + 1
    for r in rows:
        if r["plane"] != other or r["version"] != row["version"] or r["contract"] != row["contract"] or not r.get("entry_ts"):
            continue
        d = abs((datetime.fromisoformat(r["entry_ts"]) - t0).total_seconds())
        if d < bd:
            best, bd = r, d
    if best is None or bd > window_s:
        return None
    return {"other": best, "net_gap": row["net"] - best["net"], "entry_slip_gap": row["entry_slip"] - best["entry_slip"],
            "exit_slip_gap": row["exit_slip"] - best["exit_slip"]}


def skipped_rows(hyps: list[dict]) -> list[dict]:
    return sorted(hyps, key=lambda h: h["ts"])
