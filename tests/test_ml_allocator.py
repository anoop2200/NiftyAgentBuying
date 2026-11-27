"""ML step 4: regime allocator. Shrinks small cells, only cuts (never sizes up), walk-forward never sees the test block."""
import json
from datetime import date, datetime, timedelta

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from oba.ml.allocator import W_SKIP, RegimeAllocator, evaluate, walk_forward


def days(n, start=date(2026, 8, 3)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def rows(n_days=40, per_day=24, seed=0, edge=True):
    """Strategy 'a' wins in CALM and loses in WILD; 'b' is flat everywhere (with edge=False everything is noise)."""
    r = np.random.default_rng(seed)
    out = []
    for d in days(n_days):
        for j in range(per_day):
            v, st = ("a" if j % 2 else "b"), ("CALM" if j % 3 else "WILD")
            mu = (0.4 if st == "CALM" else -0.6) if (v == "a" and edge) else 0.0
            out.append({"date": d, "signal_ts": datetime.fromisoformat(d) + timedelta(minutes=600 + j), "version": v,
                        "strategy": v, "signal_id": f"{v}:{d}:{j}", "hmm_state": st, "eligible": True,
                        "r_net": float(mu + r.normal(0, 1.2))})
    return out


def test_weights_follow_the_regime_edge_and_never_exceed_one():
    a = RegimeAllocator.fit(rows())
    assert a.weight("a", "CALM")[0] == 1.0 and a.weight("a", "WILD")[0] == 0.0
    assert all(0 <= c["weight"] <= 1 for c in a.table())
    assert all(c["weight"] == 0 or c["weight"] >= W_SKIP for c in a.table())
    assert a.weight("new-strategy", "CALM") == (1.0, 0.5, "no history")              # unknown: normal size, never more
    assert a.weight("a", None)[2] == "strategy"                                        # regime unknown: strategy level
    b = RegimeAllocator.from_dict(json.loads(json.dumps(a.to_dict())))
    assert b.weight("a", "WILD") == a.weight("a", "WILD")


def test_small_cells_are_shrunk_toward_the_strategy():
    rs = rows(30, 24)
    rs += [{**rs[0], "hmm_state": "RARE", "r_net": -3.0, "signal_id": "x"}]          # one awful trade in a new regime
    a = RegimeAllocator.fit(rs)
    c = a.cells[f"{rs[0]['version']}|RARE"]
    assert c["n"] == 1 and c["raw"] == -3.0 and c["mean"] > -0.3                       # one trade cannot condemn a regime


def test_walk_forward_only_uses_earlier_sessions():
    rs = rows(35, 12)
    oos = walk_forward(rs, min_train=20, block=5, embargo=1)
    late = [r for r in rs if r["date"] >= days(35)[-5:][0]]
    corrupted = [r for r in rs if r not in late] + [{**r, "r_net": r["r_net"] * -10} for r in late]
    oos2 = walk_forward(corrupted, min_train=20, block=5, embargo=1)
    early = lambda o: [(r["signal_id"], r["w"]) for r in o if r["date"] < days(35)[-5:][0]]
    assert early(oos) == early(oos2) and oos                                           # later data never changes earlier weights


def test_planted_regime_edge_cuts_drawdown_and_noise_does_not_pass():
    good = evaluate(walk_forward(rows(45, 24)), n_boot=300)
    assert good["gain_per_risk_r"] > 0.1 and good["alloc_max_dd_r"] < good["base_max_dd_r"] and good["verdict"] == "USEFUL"
    noise = [evaluate(walk_forward(rows(45, 24, seed=s, edge=False)), n_boot=50)["verdict"] for s in range(12)]
    assert noise.count("USEFUL") <= 2                                                  # false positives stay rare on pure noise


def test_allocate_job_reports_stacking_and_keeps_an_approved_champion(tmp_path):
    from oba.ml.jobs import allocate
    rs = rows(30, 24)
    for r in rs:
        r.update({"side": "CE", "prem": 100.0, "minute": 60})
    pq.write_table(pa.Table.from_pylist(rs), tmp_path / "signals.parquet")
    rep = allocate(tmp_path)
    assert rep["ok"] and "stacked" in rep and "recommendation" in rep and rep["table"]
    m = json.loads((tmp_path / "allocator.json").read_text())
    assert m["status"] == "CANDIDATE"
    m["status"] = "APPROVED"
    (tmp_path / "allocator.json").write_text(json.dumps(m))
    allocate(tmp_path)
    assert json.loads((tmp_path / "allocator.json").read_text())["status"] == "APPROVED"
    assert (tmp_path / "allocator_challenger.json").exists()
