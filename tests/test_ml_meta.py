"""ML step 3: take/skip (meta-label) model: learns a planted edge, finds none in noise, never trains on test days."""
import json
from datetime import date, datetime, timedelta

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from oba.ml import meta
from oba.ml.meta import Encoder, MetaModel, evaluate, fit_logistic, predict, raw_features, walk_forward


def days(n, start=date(2026, 8, 3)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def rows(n_days=45, per_day=40, edge=True, seed=0):
    """vol_z carries the edge when `edge`: high-volume signals win more often; everything else is noise."""
    r = np.random.default_rng(seed)
    out = []
    for d in days(n_days):
        for j in range(per_day):
            vz = float(r.normal())
            p = 1 / (1 + np.exp(-(-0.8 + (1.2 * vz if edge else 0.0))))
            win = r.random() < p
            out.append({"date": d, "signal_ts": datetime.fromisoformat(d) + timedelta(minutes=600 + j), "version": "v",
                        "strategy": "s" if j % 2 else "t", "side": "CE" if j % 3 else "PE", "eligible": True,
                        "vol_z": vz, "prem": float(r.uniform(50, 200)), "minute": 60 + j, "spot_ret15": float(r.normal(0, 1e-3)),
                        "hmm_state": ["CHOP", "FAST-MOVE", None][j % 3], "expiry_day": j % 5 == 0,
                        "r_net": 2.0 if win else -1.0})
    return out


def test_directional_features_are_expressed_for_the_trade():
    up = {"side": "CE", "spot_ret15": 0.01, "day_range_pos": 0.9}
    dn = {"side": "PE", "spot_ret15": -0.01, "day_range_pos": 0.1}
    a, b = raw_features(up), raw_features(dn)
    assert a["spot_ret15"] == b["spot_ret15"] == 0.01 and abs(a["day_range_pos"] - b["day_range_pos"]) < 1e-12


def test_logistic_recovers_a_planted_coefficient():
    r = np.random.default_rng(1)
    X = r.normal(size=(4000, 3))
    y = (r.random(4000) < 1 / (1 + np.exp(-(0.3 + 1.5 * X[:, 0])))).astype(float)
    w = fit_logistic(X, y, l2=1.0)
    assert abs(w[1] - 1.5) < 0.2 and abs(w[2]) < 0.15 and abs(w[3]) < 0.15
    assert predict(w, X).shape == (4000,)


def test_encoder_handles_missing_and_unseen_categories():
    rs = rows(5, 20)
    enc = Encoder().fit(rs)
    odd = [{"side": "XX", "strategy": "new", "hmm_state": "ALIEN", "r_net": 1.0}]   # nothing known, all missing
    X = enc.transform(odd)
    assert X.shape == (1, len(enc.names())) and np.isfinite(X).all()
    m = MetaModel.train(rs)
    assert MetaModel.from_dict(json.loads(json.dumps(m.to_dict()))).p_win(rs[:5]).round(9).tolist() == m.p_win(rs[:5]).round(9).tolist()


def test_walk_forward_never_trains_on_test_or_embargo_days(monkeypatch):
    seen = []
    real = MetaModel.train.__func__

    def spy(cls, tr, l2=5.0):
        seen.append({r["date"] for r in tr})
        return real(cls, tr, l2)
    monkeypatch.setattr(MetaModel, "train", classmethod(spy))
    rs = rows(35, 10)
    oos = walk_forward(rs, min_train=20, block=5, embargo=1)
    blocks = sorted({r["block"] for r in oos})
    ds = sorted({r["date"] for r in rs})
    assert len(seen) == len(blocks) == 3
    for trained, b in zip(seen, blocks):
        test = {r["date"] for r in oos if r["block"] == b}
        assert max(trained) < ds[ds.index(b) - 1] and not trained & test     # embargo: the session before b is excluded


def test_planted_edge_is_found_and_noise_is_not():
    good = evaluate(walk_forward(rows(45, 40, edge=True)), n_boot=300)
    assert good["verdict"] == "USEFUL" and good["gain_r"] > 0.3 and good["by_quintile"][-1]["avg_r"] > good["by_quintile"][0]["avg_r"]
    noise = evaluate(walk_forward(rows(45, 40, edge=False, seed=5)), n_boot=300)
    assert noise["verdict"] != "USEFUL"


def test_meta_job_writes_a_candidate_and_respects_an_approved_champion(tmp_path):
    from oba.ml.jobs import meta_label
    rs = rows(30, 30)
    pq.write_table(pa.Table.from_pylist(rs), tmp_path / "signals.parquet")
    rep = meta_label(tmp_path)
    assert rep["ok"] and (tmp_path / "meta_report.json").exists()
    m = json.loads((tmp_path / "meta_model.json").read_text())
    assert m["status"] == "CANDIDATE" and m["oos"]["verdict"] == rep["verdict"]
    m["status"] = "APPROVED"                                                 # owner approved it: never overwritten
    (tmp_path / "meta_model.json").write_text(json.dumps(m))
    meta_label(tmp_path)
    assert json.loads((tmp_path / "meta_model.json").read_text())["status"] == "APPROVED"
    assert json.loads((tmp_path / "meta_model_challenger.json").read_text())["status"] == "CANDIDATE"
    assert meta_label(tmp_path / "none")["ok"] is False
