"""Meta-labeling (ML step 3): "the strategy fired, should we take THIS signal?"

The strategy (primary model) decides direction and timing; this model only scores each signal's chance of being a
winner from the context it fired in (premium behaviour, spot trend/vol, time, expiry cycle, learned regime).

Model: L2-regularised logistic regression on standardised features, fitted by Newton steps. Deliberately simple:
~3,000 usable, highly correlated signals over a few months cannot support a flexible model without overfitting.
Pure numpy, coefficients are readable.

Evaluation (the only numbers that count are out of sample):
  * purged walk-forward: test blocks of 5 sessions; the model for a block is fitted only on sessions that ended at least
    one session BEFORE the block (embargo), so nothing from the test days or the day before leaks in;
  * decision rule fixed in advance (no tuning on test data): take a signal when its predicted win chance is at least
    the training win rate (the model must say "better than this strategy's average");
  * reported on ELIGIBLE signals (the ones the platform could actually take): avg R of all vs taken, take rate,
    avg R by predicted-probability quintile (monotonic = real signal), and a day-block bootstrap CI of the gain.
The verdict is advice. Using the filter in paper trading is a separate, owner-approved step (P5).
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np

NUMERIC = ("itm_strikes", "dte", "minute", "stop_dist_pct", "rr", "prem", "prem_ret3", "prem_ret10", "prem_atr_pct",
           "bar_range_pct", "bar_body_pct", "vol_z", "vwap_dist", "oi_chg10", "spot_rv30", "day_range_pct", "hmm_conf")
DIRECTIONAL = ("spot_ret15", "spot_ret60", "spot_from_open", "gap", "day_range_pos")   # sign-adjusted to the trade side
CATEGORICAL = ("side", "hmm_state", "strategy", "expiry_day")
# Placebo-test bar for USEFUL. Calibrated on simulated pure noise (120 runs): at p < 0.05 about 9% of noise runs passed,
# at 0.025 about 5%. Few test blocks make the shuffle slightly optimistic, so the stricter bar is used.
P_USEFUL = 0.025


def _f(x):
    return float(x) if x is not None and isinstance(x, (int, float)) and math.isfinite(x) else None


def raw_features(r: dict) -> dict:
    """Numbers the model sees for one signal. Directional spot features are expressed FOR the trade (a call wants up,
    a put wants down), so one coefficient serves both sides."""
    sgn = 1.0 if r.get("side") == "CE" else -1.0
    out = {k: _f(r.get(k)) for k in NUMERIC}
    m = _f(r.get("minute"))
    out["opening_bar"] = 1.0 if m is not None and m <= 15 else 0.0          # signal on the 09:30 bar (first 15 minutes)
    for k in DIRECTIONAL:
        v = _f(r.get(k))
        if v is not None:
            v = (v - 0.5) * sgn if k == "day_range_pos" else v * sgn
        out[k] = v
    return out


@dataclass
class Encoder:
    num: list[str] = field(default_factory=list)
    lo: dict = field(default_factory=dict)
    hi: dict = field(default_factory=dict)
    med: dict = field(default_factory=dict)
    mu: dict = field(default_factory=dict)
    sd: dict = field(default_factory=dict)
    cats: dict = field(default_factory=dict)            # column -> levels (first level is the baseline, dropped)

    def fit(self, rows: list[dict]) -> "Encoder":
        F = [raw_features(r) for r in rows]
        self.num = list(NUMERIC) + ["opening_bar"] + list(DIRECTIONAL)
        for k in self.num:
            v = np.array([f[k] for f in F if f[k] is not None], float)
            if len(v) < 10:
                self.lo[k] = self.hi[k] = self.med[k] = self.mu[k] = 0.0; self.sd[k] = 1.0
                continue
            self.lo[k], self.hi[k] = float(np.quantile(v, 0.01)), float(np.quantile(v, 0.99))
            c = np.clip(v, self.lo[k], self.hi[k])
            self.med[k], self.mu[k], self.sd[k] = float(np.median(c)), float(c.mean()), float(c.std()) or 1.0
        for c in CATEGORICAL:
            lv = sorted({str(r.get(c)) for r in rows})
            self.cats[c] = lv
        return self

    def names(self) -> list[str]:
        return (self.num + [f"{k}_missing" for k in self.num]
                + [f"{c}={l}" for c in CATEGORICAL for l in self.cats.get(c, [])[1:]])

    def transform(self, rows: list[dict]) -> np.ndarray:
        X = np.zeros((len(rows), len(self.names())))
        n = len(self.num)
        for i, r in enumerate(rows):
            f = raw_features(r)
            for j, k in enumerate(self.num):
                v = f[k]
                if v is None:
                    X[i, n + j] = 1.0
                    v = self.med[k]
                X[i, j] = (min(max(v, self.lo[k]), self.hi[k]) - self.mu[k]) / self.sd[k]
            col = 2 * n
            for c in CATEGORICAL:
                lv = self.cats.get(c, [])
                v = str(r.get(c))
                for l in lv[1:]:
                    X[i, col] = 1.0 if v == l else 0.0
                    col += 1
        return X

    def to_dict(self):
        return dict(num=self.num, lo=self.lo, hi=self.hi, med=self.med, mu=self.mu, sd=self.sd, cats=self.cats)

    @classmethod
    def from_dict(cls, d):
        return cls(**d)


def fit_logistic(X: np.ndarray, y: np.ndarray, l2: float = 5.0, iters: int = 50) -> np.ndarray:
    """Newton/IRLS with an L2 penalty (intercept unpenalised). Returns weights [intercept, w...]."""
    Xb = np.hstack([np.ones((len(X), 1)), X])
    w = np.zeros(Xb.shape[1])
    P = np.eye(Xb.shape[1]) * l2
    P[0, 0] = 0.0
    for _ in range(iters):
        p = 1 / (1 + np.exp(-np.clip(Xb @ w, -30, 30)))
        g = Xb.T @ (p - y) + P @ w
        H = (Xb * (p * (1 - p))[:, None]).T @ Xb + P + 1e-9 * np.eye(len(w))
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-6:
            break
    return w


def predict(w: np.ndarray, X: np.ndarray) -> np.ndarray:
    return 1 / (1 + np.exp(-np.clip(w[0] + X @ w[1:], -30, 30)))


@dataclass
class MetaModel:
    enc: Encoder
    w: np.ndarray
    base_rate: float                                    # training win rate = the take threshold
    trained_on: list[str] = field(default_factory=list)

    @classmethod
    def train(cls, rows: list[dict], l2: float = 5.0) -> "MetaModel":
        rows = [r for r in rows if r.get("r_net") is not None]
        enc = Encoder().fit(rows)
        y = np.array([1.0 if r["r_net"] > 0 else 0.0 for r in rows])
        w = fit_logistic(enc.transform(rows), y, l2)
        return cls(enc, w, float(y.mean()), sorted({r["date"] for r in rows}))

    def p_win(self, rows: list[dict]) -> np.ndarray:
        return predict(self.w, self.enc.transform(rows)) if rows else np.zeros(0)

    def take(self, rows: list[dict]) -> np.ndarray:
        return self.p_win(rows) >= self.base_rate

    def top_weights(self, n: int = 12) -> list[tuple[str, float]]:
        nm = self.enc.names()
        idx = np.argsort(-np.abs(self.w[1:]))[:n]
        return [(nm[i], round(float(self.w[1 + i]), 3)) for i in idx if abs(self.w[1 + i]) > 1e-4]

    def to_dict(self):
        return {"enc": self.enc.to_dict(), "w": self.w.tolist(), "base_rate": self.base_rate,
                "trained_from": self.trained_on[0] if self.trained_on else None,
                "trained_to": self.trained_on[-1] if self.trained_on else None, "sessions": len(self.trained_on)}

    @classmethod
    def from_dict(cls, d):
        return cls(Encoder.from_dict(d["enc"]), np.array(d["w"]), d["base_rate"])


# ------------------------------------------------------------------------------------------- walk-forward
def walk_forward(rows: list[dict], min_train: int = 20, block: int = 5, embargo: int = 1, l2: float = 5.0) -> list[dict]:
    """Out-of-sample predictions for every labelled row in a test block. Each block's model never sees the block, the
    `embargo` sessions just before it, or anything after it."""
    rows = [r for r in rows if r.get("r_net") is not None]
    days = sorted({r["date"] for r in rows})
    out = []
    for s in range(min_train + embargo, len(days), block):
        test_days = set(days[s:s + block])
        train_days = set(days[:s - embargo])
        tr = [r for r in rows if r["date"] in train_days]
        te = [r for r in rows if r["date"] in test_days]
        if not tr or not te:
            continue
        m = MetaModel.train(tr, l2)
        p = m.p_win(te)
        for r, pi in zip(te, p):
            out.append({**r, "p_win": float(pi), "take": bool(pi >= m.base_rate), "block": days[s]})
    return out


def evaluate(oos: list[dict], n_boot: int = 2000, seed: int = 0) -> dict:
    """Eligible signals only. Gain = avg R of taken - avg R of all; CI by resampling whole sessions."""
    el = [r for r in oos if r.get("eligible")]
    if len(el) < 50:
        return {"ok": False, "note": f"only {len(el)} out-of-sample eligible signals"}
    allr = np.array([r["r_net"] for r in el])
    tk = [r for r in el if r["take"]]
    res = {"ok": True, "signals": len(el), "sessions": len({r["date"] for r in el}),
           "from": min(r["date"] for r in el), "to": max(r["date"] for r in el),
           "all_avg_r": round(float(allr.mean()), 3), "all_win": round(float((allr > 0).mean()), 3),
           "take_rate": round(len(tk) / len(el), 3),
           "taken_avg_r": round(float(np.mean([r["r_net"] for r in tk])), 3) if tk else None,
           "taken_win": round(float(np.mean([r["r_net"] > 0 for r in tk])), 3) if tk else None,
           "skipped_avg_r": _avg([r["r_net"] for r in el if not r["take"]]),
           "auc": _auc([r["p_win"] for r in el], [r["r_net"] > 0 for r in el])}
    q = np.quantile([r["p_win"] for r in el], [0.2, 0.4, 0.6, 0.8])
    qb = defaultdict(list)
    for r in el:
        qb[int(np.searchsorted(q, r["p_win"]))].append(r["r_net"])
    res["by_quintile"] = [{"q": k + 1, "n": len(v), "avg_r": _avg(v), "win": round(float(np.mean([x > 0 for x in v])), 3)}
                          for k, v in sorted(qb.items())]
    by_day = defaultdict(list)                       # resample whole TEST BLOCKS: every day in a block was scored by the
    for r in el:                                     # same fitted model, so days inside a block are not independent
        by_day[r.get("block", r["date"])].append(r)
    ds = list(by_day)
    rng = np.random.default_rng(seed)
    gains = []
    for _ in range(n_boot):
        pick = [x for d in rng.choice(len(ds), len(ds)) for x in by_day[ds[d]]]
        t = [x["r_net"] for x in pick if x["take"]]
        if t:
            gains.append(np.mean(t) - np.mean([x["r_net"] for x in pick]))
    lo, hi = (np.quantile(gains, [0.05, 0.95]) if gains else (np.nan, np.nan))
    res["gain_r"] = round((res["taken_avg_r"] or 0) - res["all_avg_r"], 3)
    res["gain_ci90"] = [round(float(lo), 3), round(float(hi), 3)]
    per = defaultdict(list)
    for r in el:
        per[r["strategy"]].append(r)
    res["per_strategy"] = {k: {"n": len(v), "all_avg_r": _avg([x["r_net"] for x in v]),
                               "take_rate": round(float(np.mean([x["take"] for x in v])), 3),
                               "taken_avg_r": _avg([x["r_net"] for x in v if x["take"]])} for k, v in sorted(per.items())}
    mono = [b["avg_r"] for b in res["by_quintile"]]
    res["placebo_p"] = placebo_p(el, lambda x: x["take"])
    res["verdict"] = ("USEFUL" if res["placebo_p"] < P_USEFUL and mono[-1] > mono[0] else
                      "PROMISING" if res["gain_r"] > 0 and res["placebo_p"] < 0.2 else "NO EDGE")
    res["verdict_rule"] = ("USEFUL = a random pick of the same size per test block beats it under 2.5% of the time (placebo p < 0.025)"
                           " and the top quintile beats the bottom; PROMISING = positive gain, placebo p < 0.2")
    return res


def _avg(x):
    return round(float(np.mean(x)), 3) if len(x) else None


def _auc(p, y) -> float | None:
    p, y = np.asarray(p), np.asarray(y, bool)
    if y.all() or not y.any():
        return None
    order = np.argsort(p)
    ranks = np.empty(len(p)); ranks[order] = np.arange(1, len(p) + 1)
    return round(float((ranks[y].sum() - y.sum() * (y.sum() + 1) / 2) / (y.sum() * (~y).sum())), 3)


def placebo_p(el: list[dict], wkey, n_perm: int = 2000, seed: int = 1) -> float:
    """One-sided p-value: how often a RANDOM selection with the same weights, shuffled within each test block (same
    risk per block), earns at least the model's R per unit of risk. Needs no refit, so thousands of draws are cheap."""
    rng = np.random.default_rng(seed)
    blocks = defaultdict(list)
    for r in el:
        blocks[r.get("block", r["date"])].append(r)
    rs = [np.array([x["r_net"] for x in b]) for b in blocks.values()]
    ws = [np.array([float(wkey(x)) for x in b]) for b in blocks.values()]
    tot_w = sum(w.sum() for w in ws)
    if not tot_w:
        return 1.0
    obs = sum((w * r).sum() for w, r in zip(ws, rs)) / tot_w
    hits = 0
    for _ in range(n_perm):
        s = sum((rng.permutation(w) * r).sum() for w, r in zip(ws, rs)) / tot_w
        hits += s >= obs
    return round((hits + 1) / (n_perm + 1), 4)
