"""Strategy Book research job: backtest on the Dhan history cache, spec validation, paper-vs-backtest parity."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from .backtest import run

PARITY_KEYS = ("strike", "entry_time", "exit_time", "entry", "exit", "reason")


def parity(paper: list[dict], backtest: list[dict], covered: set[str]) -> dict:
    """Paper trades of days the history cache covers must equal the backtest of those days (same fills, same exits)."""
    days = sorted({t["day"] for t in paper} | {t["day"] for t in backtest if t["day"] in {p["day"] for p in paper}})
    rows, bad = [], 0
    for d in days:
        if d not in covered:
            rows.append({"day": d, "status": "NOT COVERED"})
            continue
        for sid in sorted({t["sid"] for t in paper + backtest if t["day"] == d}):
            p = next((t for t in paper if t["day"] == d and t["sid"] == sid), None)
            b = next((t for t in backtest if t["day"] == d and t["sid"] == sid), None)
            diff = [k for k in PARITY_KEYS if (p or {}).get(k) != (b or {}).get(k)] if p and b else ["missing in " + ("paper" if b else "backtest")]
            if p and b and abs(p["pnl"] - b["pnl"]) > 1:
                diff.append("pnl")
            bad += bool(diff)
            rows.append({"day": d, "sid": sid, "status": "MATCH" if not diff else "DIFFERS", "diff": diff,
                         "paper_pnl": (p or {}).get("pnl"), "backtest_pnl": (b or {}).get("pnl")})
    checked = [r for r in rows if r["status"] != "NOT COVERED"]
    return {"status": "NO PAPER TRADES" if not checked else ("MATCH" if not bad else "DIFFERS"), "rows": rows,
            "checked": len(checked), "differs": bad}


def book_report(data_dir: Path, warm_days: int = 10) -> dict:
    from ..backtest.sources import ParquetSource
    data_dir = Path(data_dir)
    rep = run(ParquetSource(str(data_dir / "hist")), warm_days=warm_days)
    if not rep.get("ok"):
        return rep
    out = data_dir / "book"
    out.mkdir(parents=True, exist_ok=True)
    paper = []
    f = out / "paper_trades.jsonl"
    if f.exists():
        paper = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
    lo, hi = date.fromisoformat(rep["from"]), date.fromisoformat(rep["to"])
    covered = {t["day"] for t in paper if lo <= date.fromisoformat(t["day"]) <= hi}
    rep["parity"] = parity(paper, rep["trades"], covered)
    rep["paper"] = {"trades": len(paper), "net": round(sum(t["pnl"] for t in paper), 0)}
    (out / "backtest.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return rep
