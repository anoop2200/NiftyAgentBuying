"""Agent permission matrix (11.1, 11.2): agents call a typed allow-listed tool API; they never hold broker credentials.
Deterministic services validate every request. Agents may add safety unaided, never risk."""
from __future__ import annotations

MATRIX = {
    "generator": {"read": {"features", "evaluations", "trial_ledger"}, "write": {"draft_spec"}},
    "tuner": {"read": {"trades", "mae_mfe", "evaluations"}, "write": {"draft_version"}},
    "postmortem": {"read": {"trades", "regime", "logs"}, "write": {"report"}},
    "market_context": {"read": {"news", "events"}, "write": {"event_flag_llm"}},
    "ops_assistant": {"read": {"run_sheet", "logs"}, "write": {"explanation"}},
}
SAFETY_ACTIONS = {"flag_risk", "pause_strategy", "reduce_size"}           # may be taken unaided
RISK_ADDING = {"promote", "loosen_limit", "switch_live", "change_setting", "handover", "increase_size"}


def allowed(agent: str, op: str, resource: str) -> bool:
    return resource in MATRIX.get(agent, {}).get(op, set())


def authorize_action(agent: str, action: str, owner_approved: bool = False) -> bool:
    if action in RISK_ADDING:
        return owner_approved                      # P5: anything that adds risk needs the owner
    return action in SAFETY_ACTIONS and agent in MATRIX


def untrusted_text_isolated(agent: str) -> bool:
    """Rule 4: an agent that reads external text may not write anything that feeds live trading."""
    reads_external = bool(MATRIX.get(agent, {}).get("read", set()) & {"news", "events"})
    writes_live_input = bool(MATRIX.get(agent, {}).get("write", set()) & {"draft_spec", "draft_version", "setting"})
    return not (reads_external and writes_live_input)
