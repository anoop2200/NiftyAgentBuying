"""Provider-agnostic LLM routing (10.7, D45, V14). Sensitive data stays local; Gemini only for non-sensitive tasks.
Agent failures NEVER propagate to trading: `call` returns None on any error."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

SENSITIVE_TASKS = {"generate", "tune", "postmortem", "evaluate"}        # touch owner strategies or trade data -> local
NONSENSITIVE_TASKS = {"explain_ops", "summarize_public", "calendar_context"}


@dataclass
class Provider:
    name: str
    fn: Callable[[str], str]
    local: bool
    cost_per_call: float = 0.0


@dataclass
class LLMRouter:
    providers: dict[str, Provider] = field(default_factory=dict)
    routing: dict[str, str] = field(default_factory=lambda: {"sensitive": "ollama", "nonsensitive": "gemini"})
    monthly_cap: float = 0.0
    spent: float = 0.0
    log: list[dict] = field(default_factory=list)

    def route(self, task: str) -> Provider | None:
        sensitive = task not in NONSENSITIVE_TASKS            # default-deny: unknown tasks are treated as sensitive
        p = self.providers.get(self.routing["sensitive" if sensitive else "nonsensitive"])
        if p is None or (sensitive and not p.local):
            return None
        return p

    def call(self, task: str, prompt: str, prompt_version: str = "v1") -> str | None:
        p = self.route(task)
        if p is None:
            self.log.append({"task": task, "ok": False, "why": "no_provider_or_policy"})
            return None
        if not p.local and self.spent + p.cost_per_call > self.monthly_cap > 0:
            self.log.append({"task": task, "ok": False, "why": "budget_cap"})
            return None
        try:
            out = p.fn(prompt)
            self.spent += p.cost_per_call
            self.log.append({"task": task, "ok": True, "provider": p.name, "pv": prompt_version})
            return out
        except Exception as e:                                  # never block trading
            self.log.append({"task": task, "ok": False, "why": repr(e)})
            return None
