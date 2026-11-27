"""Post-mortem analyst (10.6, D44): read-only. Numbers are deterministic (P13); optional LLM narrative is labelled."""
from __future__ import annotations

from collections import Counter

from .evaluation import TradeRec, evaluate
from .llm import LLMRouter


def facts(trades: list[TradeRec], exit_reasons: list[str] | None = None) -> dict:
    rep = evaluate(trades)
    o = rep["overall"]
    worst_regime = min(rep.get("by_regime", {}).items(), key=lambda kv: kv[1]["expectancy_r"], default=(None, None))
    worst_hour = min(rep.get("by_hour", {}).items(), key=lambda kv: kv[1]["expectancy_r"], default=(None, None))
    return {"trades": o["n"], "net": o["net"], "expectancy_r": o["expectancy_r"], "win_rate": o["win_rate"],
            "worst_regime": worst_regime[0], "worst_hour": worst_hour[0],
            "costs": o["costs"], "cost_to_gross": o["costs"] / max(abs(o["net"]) + o["costs"], 1e-9),
            "exit_reasons": dict(Counter(exit_reasons or [])),
            "mae_mfe": rep.get("mae_mfe"), "execution": rep.get("execution")}


def report(trades: list[TradeRec], router: LLMRouter | None = None, exit_reasons: list[str] | None = None) -> dict:
    f = facts(trades, exit_reasons)
    out = {"facts": f, "narrative": None}
    if router and trades:                                  # nothing to explain without trades (and no slow model call)
        txt = router.call("postmortem", f"Explain in plain language, use only these numbers: {f}")
        if txt:
            out["narrative"] = {"text": txt, "label": "LLM-generated narrative; numbers above are authoritative"}
    return out
