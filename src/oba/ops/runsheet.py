"""Run Sheet: dependency-ordered (P14), never fails silently, Safe-to-shut-down banner (12.1, 12.2, D48)."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable


class S(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


@dataclass
class Step:
    id: str
    phase: str                       # PRE | MARKET | CLOSE | RESEARCH
    needs: list[str] = field(default_factory=list)
    run: Callable[[], str | None] | None = None   # returns None on success, or a blocking reason
    critical: bool = True
    mandatory_close: bool = False
    status: S = S.PENDING
    note: str = ""


PRE_STEPS = ["token", "instrument_master", "calendar_check", "funds_check", "eod_catchup", "health_checks",
             "collector_connect", "regime_context", "strategy_warmup"]
CLOSE_STEPS = ["confirm_flat", "reconcile", "close_ledger", "archive_ticks", "retention_move", "backup", "reports"]


def default_sheet(actions: dict[str, Callable[[], str | None]] | None = None) -> "RunSheet":
    a = actions or {}
    steps: list[Step] = []
    prev = None
    for sid in PRE_STEPS:
        steps.append(Step(sid, "PRE", [prev] if prev else [], a.get(sid)))
        prev = sid
    prev = None
    for sid in CLOSE_STEPS:
        steps.append(Step(sid, "CLOSE", [prev] if prev else [], a.get(sid), mandatory_close=True))
        prev = sid
    for sid in ("evaluation_updates", "generator", "tuner", "post_mortems"):
        steps.append(Step(sid, "RESEARCH", [], a.get(sid), critical=False))
    return RunSheet(steps)


class RunSheet:
    def __init__(self, steps: list[Step]):
        self.steps = {s.id: s for s in steps}
        self.order = [s.id for s in steps]
        self.research_mode = False

    def enter_research_mode(self) -> None:
        """Weekend/holiday/after close: skip trading sequence (12.3)."""
        self.research_mode = True
        for s in self.steps.values():
            if s.phase in ("PRE", "MARKET"):
                s.status, s.note = S.SKIPPED, "research mode"

    def run_phase(self, phase: str) -> None:
        for sid in self.order:
            s = self.steps[sid]
            if s.phase != phase or s.status in (S.DONE, S.SKIPPED):
                continue
            blocker = next((n for n in s.needs if self.steps[n].status not in (S.DONE, S.SKIPPED)), None)
            if blocker:
                s.status, s.note = S.BLOCKED, f"waiting for {blocker}"
                continue
            if s.run is None:
                # Never claim "done" for a step nobody implemented. Paper can proceed; live cannot (needs DONE).
                s.status, s.note = S.SKIPPED, "no action wired"
                continue
            s.status = S.RUNNING
            try:
                reason = s.run() if s.run else None
            except Exception as e:  # never fail silently
                reason = f"error: {e!r}"
            if reason:
                s.status, s.note = S.BLOCKED, reason
            else:
                s.status, s.note = S.DONE, ""

    def live_trading_allowed(self) -> tuple[bool, str]:
        """If any critical pre-market check fails, live stays disabled and the sheet says why."""
        if self.research_mode:
            return False, "research mode"
        for sid in self.order:
            s = self.steps[sid]
            if s.phase == "PRE" and s.critical and s.status != S.DONE:
                return False, f"{sid}: {s.note or s.status.value}"
        return True, ""

    def safe_to_shut_down(self) -> tuple[bool, list[str]]:
        out = [f"{s.id}: {s.note or s.status.value}" for s in self.steps.values()
               if s.mandatory_close and s.status != S.DONE]
        return (not out), out

    def view(self) -> list[dict]:
        return [dict(id=s.id, phase=s.phase, status=s.status.value, note=s.note) for s in self.steps.values()]


def token_check(token: str, expiry_iso: str, now_iso: str) -> str | None:
    """Blocking step: 'refresh the token first' when missing or expired."""
    if not token:
        return "refresh the token first (missing)"
    if expiry_iso and expiry_iso <= now_iso:
        return "refresh the token first (expired)"
    return None


def token_warning(expiry_iso: str, close_iso: str) -> str | None:
    return "token expires before 15:30" if expiry_iso and expiry_iso < close_iso else None
