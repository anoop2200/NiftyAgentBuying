"""Kill switch (8.7, D31, D56). Two-step, soft stop (no new entries) and hard stop (cancel + flatten).

Dhan's Kill Switch API is a day-long lockout that works only when flat; it is NOT a flatten tool and would lock out
the owner's other systems, so it is never called without explicit owner approval (`dhan_lockout_approved`).
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from typing import Callable

from ..core.audit import AuditLog


@dataclass
class KillSwitch:
    audit: AuditLog
    flatten: Callable[[], None]                 # cancel pending + exit everything via OMS escalation
    cancel_entries: Callable[[], None] = lambda: None
    confirm_ttl_s: float = 30.0
    soft: bool = False
    hard: bool = False
    persist: Callable[[dict], None] = lambda s: None     # called on every change: a hard stop must survive a restart
    _armed: dict = field(default_factory=dict)

    def load(self, state: dict | None) -> None:
        """Re-apply a persisted state at startup. Only the owner can clear it (reset)."""
        if state:
            self.soft, self.hard = bool(state.get("soft")), bool(state.get("hard"))

    def arm(self, kind: str, actor: str, now: float) -> str:
        """Step 1: returns a one-time confirmation code."""
        if kind not in ("soft", "hard"):
            raise ValueError(kind)
        code = secrets.token_hex(3)
        self._armed = {"kind": kind, "code": code, "t": now, "actor": actor}
        self.audit.append("kill.armed", actor, {"kind": kind})
        return code

    def confirm(self, code: str, actor: str, now: float) -> bool:
        a = self._armed
        if not a or a["code"] != code or now - a["t"] > self.confirm_ttl_s:
            self.audit.append("kill.confirm_failed", actor, {})
            return False
        self._armed = {}
        self.trigger(a["kind"], actor, "manual")
        return True

    def trigger(self, kind: str, actor: str, why: str) -> None:
        """Direct trigger path for automated safety actions (watchdog, limits): moving toward safety needs no owner."""
        self.soft = True
        self.cancel_entries()
        if kind == "hard":
            self.hard = True
            self.flatten()
        self.persist({"soft": self.soft, "hard": self.hard})
        self.audit.append("kill.triggered", actor, {"kind": kind, "why": why})

    def reset(self, actor: str) -> bool:
        """Resuming adds risk -> owner only."""
        if actor != "owner":
            self.audit.append("kill.reset_denied", actor, {})
            return False
        self.soft = self.hard = False
        self.persist({"soft": False, "hard": False})
        self.audit.append("kill.reset", actor, {})
        return True

    def dhan_lockout(self, owner_approved: bool, is_flat: bool, client) -> str:
        if not owner_approved:
            return "denied: owner approval required (locks out other systems on the account)"
        if not is_flat:
            return "denied: Dhan requires all positions closed and no pending orders; flatten first"
        client._call("nontrading", "POST", "/killswitch?killSwitchStatus=ACTIVATE")
        self.audit.append("kill.dhan_lockout", "owner", {})
        return "activated"
