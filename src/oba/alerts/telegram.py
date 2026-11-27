"""Telegram alerts (13.4, D54): outbound only (no open ports), no files, approvals stay in-app.
Optional remote kill requires a confirmation reply. HTTP transport is injected."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

EVENTS = {"fill", "exit", "stop_move", "limit_hit", "kill", "health", "approval_pending", "daily", "weekly"}


@dataclass
class Notifier:
    send_fn: Callable[[str], bool]             # (text) -> ok ; wraps Bot API sendMessage
    enabled: bool = True
    sent: list[str] = field(default_factory=list)

    def notify(self, event: str, text: str) -> bool:
        if not self.enabled or event not in EVENTS:
            return False
        msg = f"[{event.upper()}] {text}"
        try:
            ok = bool(self.send_fn(msg))
        except Exception:
            ok = False                          # alert failure never blocks trading
        if ok:
            self.sent.append(msg)
        return ok


def httpx_post(url: str, body: dict) -> bool:
    """Real transport for make_sender. Never raises and never logs the URL (it contains the bot token)."""
    try:
        import httpx
        return httpx.post(url, json=body, timeout=5.0).status_code == 200
    except Exception:
        return False


def make_sender(bot_token: str, chat_id: str, post: Callable[[str, dict], bool]) -> Callable[[str], bool]:
    """Outbound-only Bot API sender (no open ports). `post(url, json)` is injected. The token sits in the URL path
    (Telegram's design), so callers must never log the URL."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    return lambda text: post(url, {"chat_id": chat_id, "text": text[:3500], "disable_web_page_preview": True})


@dataclass
class RemoteKill:
    """/kill -> bot asks 'reply CONFIRM <code>' -> only then trigger. Chat id must match the configured owner chat."""
    owner_chat_id: str
    arm: Callable[[], str]
    confirm: Callable[[str], bool]
    enabled: bool = False                       # optional feature, off by default

    def handle(self, chat_id: str, text: str) -> str:
        if not self.enabled or str(chat_id) != str(self.owner_chat_id):
            return ""
        t = text.strip()
        if t.lower() == "/kill":
            return f"Reply CONFIRM {self.arm()} within 30s to flatten and stop."
        m = re.fullmatch(r"CONFIRM ([0-9a-f]{6})", t)
        if m:
            return "Kill triggered." if self.confirm(m.group(1)) else "Confirmation failed."
        return ""
