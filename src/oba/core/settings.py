"""DB-backed settings service (12.4, D49).

- Every change audited (secrets as hash only).
- Risk limits obey P4: tightening immediate, loosening queued for next session.
- Each setting flagged hot-reloadable or restart-required.
- Secrets masked on read; encryption is delegated to a pluggable `SecretBox`
  (Windows credential store backend to be wired at deploy; default is a local Fernet-less XOR-free
  passthrough *only for tests* — see `PlainBox`).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from .audit import AuditLog


class SecretBox(Protocol):
    def seal(self, plain: str) -> str: ...
    def open(self, sealed: str) -> str: ...


class PlainBox:
    """Test-only box. Production must supply a credential-store backed implementation."""

    def seal(self, plain: str) -> str:
        return "plain:" + plain

    def open(self, sealed: str) -> str:
        return sealed.removeprefix("plain:")


@dataclass(frozen=True)
class Spec:
    default: Any
    secret: bool = False
    hot: bool = True
    # for risk limits: direction in which a numeric change is a *tightening*; None = not a limit
    tighten: str | None = None  # "down" (smaller is safer) | "up" (larger is safer)


# Locked limits (design 8.1) and operational defaults (9.5, 9.2).
SPECS: dict[str, Spec] = {
    "risk.per_trade_pct": Spec(3.2, tighten="down"),
    "risk.daily_loss_pct": Spec(6.4, tighten="down"),
    "risk.weekly_loss_pct": Spec(10.0, tighten="down"),
    "risk.drawdown_pause_pct": Spec(15.0, tighten="down"),
    "risk.aggregate_open_risk_pct": Spec(6.4, tighten="down"),
    "risk.premium_deployed_pct": Spec(50.0, tighten="down"),
    "risk.max_concurrent": Spec(2, tighten="down"),
    "risk.entry_slippage_rs": Spec(2.0, tighten="down"),
    "window.entry_start": Spec("09:30"),
    "window.entry_end": Spec("15:00", tighten="up"),  # earlier end is safer -> handled by comparing times
    "window.forced_exit_start": Spec("15:10"),
    "window.escalate_market_by": Spec("15:13"),
    "window.flat_by": Spec("15:15"),
    "broker.auto_squareoff": Spec("15:25"),
    "exec.entry_cancel_after_s": Spec(60, tighten="down"),
    "exec.entry_cancel_max_s": Spec(120),
    "mode.live_enabled": Spec(False, hot=False),
    "capital.equity": Spec(50000.0),                 # account equity the platform sizes against (owner sets at setup)
    "calendar.holidays": Spec(""),                   # comma-separated YYYY-MM-DD exchange holidays (also written by hist-fetch)
    "instrument.freeze_qty": Spec(1800),             # NSE freeze quantity (not in the master file; confirm on the circular)
    "instrument.freeze_qty_confirmed": Spec(False),  # health check warns until the owner confirms the freeze quantity
    "live.strikes_each_side": Spec(10),              # option strikes (100-grid) subscribed on each side of spot
    "live.chain_poll_s": Spec(10),                   # option-chain snapshot interval (Dhan allows 1 request / 3 s)
    "live.shadow_poll_s": Spec(15),                  # read-only broker book poll interval
    "dhan.client_id": Spec("", secret=True),
    "dhan.access_token": Spec("", secret=True),
    "dhan.token_expiry": Spec(""),
    "telegram.bot_token": Spec("", secret=True),
    "telegram.chat_id": Spec("", secret=True),
    "telegram.enabled": Spec(False),
    "telegram.daily_report": Spec(True),             # owner asked (28 Nov 2026): send the 15:30 daily P&L report over Telegram                 # opt-in: no alert is ever sent until the owner turns this on
    "ml.filter_mode": Spec("auto"),
    "book.enabled": Spec(True),                      # Strategy Book (U1, PB, Q1-Q8) paper trading in the live session                  # take/skip model in PAPER: auto (after a positive shadow test) | on | off
    "lab.llm_enabled": Spec(False),                  # opt-in: local-Ollama narratives/spec generation (slow on CPU)
    "lab.screen_candidates": Spec(False),            # generated candidates must pass a Dhan-history screen before paper trading
    "lab.paper_strategies": Spec(True),              # False: only the Strategy Book (U1, PB, Q1-Q8, N1-N8) trades in paper; no Lab/sample strategies
    "lab.auto_generate": Spec(False),                # generator may start paper trials on its own, but only if enabled
    "lab.generate_count": Spec(5),
    "lab.market_hours_budget_s": Spec(20),           # research time slice during market hours (low priority)
    "lab.offhours_budget_s": Spec(1800),
    "gemini.api_key": Spec("", secret=True),
    "gemini.model": Spec("gemini-3.1-flash-lite"),
    "ollama.base_url": Spec("http://localhost:11434"),
    "ollama.model": Spec("gemma4:e2b"),
    "llm.routing": Spec({"sensitive": "ollama:qwen", "nonsensitive": "gemini"}),
    "llm.monthly_cap_inr": Spec(0.0, tighten="down"),
    "cost.brokerage_per_order": Spec(20.0),
    "cost.stt_sell_pct": Spec(0.15),
    "cost.exch_txn_pct": Spec(0.0356),  # conflicting sources (V11) -> config, confirm on rate card
    "cost.gst_pct": Spec(18.0),
    "cost.stamp_buy_pct": Spec(0.003),
    "cost.sebi_per_crore": Spec(10.0),
}


class _LockedDB:
    """Serialises every use of one sqlite connection (a shared connection used from several threads raises
    InterfaceError). execute() returns fully fetched rows' cursor-equivalent so no cursor outlives the lock."""
    def __init__(self, conn):
        self._c, self._lk = conn, threading.RLock()

    def execute(self, sql, params=()):
        with self._lk:
            cur = self._c.execute(sql, params)
            rows = cur.fetchall() if cur.description else []
        return _Rows(rows)

    def commit(self):
        with self._lk:
            self._c.commit()


class _Rows(list):
    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return list(self)


class SettingsService:
    def __init__(self, audit: AuditLog, path: str = ":memory:", box: SecretBox | None = None):
        self.audit, self.box = audit, box or PlainBox()
        self._db = _LockedDB(sqlite3.connect(path, check_same_thread=False))   # API threads + the event loop share it
        self._db.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS pending(key TEXT PRIMARY KEY, value TEXT, effective_session TEXT)"
        )
        self._db.execute("CREATE TABLE IF NOT EXISTS snapshots(day TEXT PRIMARY KEY, config TEXT)")
        self._db.commit()

    # ---- read
    def get(self, key: str) -> Any:
        spec = SPECS[key]
        row = self._db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if not row:
            return spec.default
        v = json.loads(row[0])
        return self.box.open(v) if spec.secret and v else v

    def masked(self, key: str) -> Any:
        v = self.get(key)
        if SPECS[key].secret and v:
            return "•" * 6 + str(v)[-2:]
        return v

    def all_masked(self) -> dict[str, Any]:
        return {k: self.masked(k) for k in SPECS}

    # ---- write
    def _is_tightening(self, key: str, old: Any, new: Any) -> bool | None:
        spec = SPECS[key]
        if spec.tighten is None:
            return None
        if key == "window.entry_end":  # earlier is tighter
            return new <= old
        return new <= old if spec.tighten == "down" else new >= old

    def set(self, key: str, value: Any, actor: str, session_id: str = "") -> str:
        """Returns 'applied' or 'queued'."""
        if key not in SPECS:
            raise KeyError(key)
        spec, old = SPECS[key], self.get(key)
        tight = self._is_tightening(key, old, value)
        if tight is False:  # loosening a limit -> next session (P4)
            self._db.execute(
                "INSERT OR REPLACE INTO pending(key,value,effective_session) VALUES(?,?,?)",
                (key, json.dumps(value), session_id or "next"),
            )
            self._db.commit()
            self.audit.append("settings.loosen_queued", actor, {"key": key, "old": old, "new": value})
            return "queued"
        self._write(key, value)
        self._audit_change(key, old, value, actor, spec)
        return "applied"

    def _write(self, key: str, value: Any) -> None:
        spec = SPECS[key]
        stored = self.box.seal(value) if spec.secret and value else value
        self._db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, json.dumps(stored)))
        self._db.commit()

    def _audit_change(self, key, old, new, actor, spec):
        h = lambda v: hashlib.sha256(str(v).encode()).hexdigest()[:16]
        payload = {"key": key, "old": h(old) if spec.secret else old, "new": h(new) if spec.secret else new,
                   "hot": spec.hot}
        self.audit.append("settings.change", actor, payload)

    def pending(self) -> list[tuple[str, Any]]:
        """Queued loosenings that start at the next session (secrets masked)."""
        rows = self._db.execute("SELECT key,value FROM pending").fetchall()
        return [(k, "******" if SPECS[k].secret else json.loads(v)) for k, v in rows]

    def apply_pending(self, actor: str = "system") -> list[str]:
        """Called at the start of a new session: activates queued loosenings."""
        applied = []
        for key, val, _ in self._db.execute("SELECT key,value,effective_session FROM pending").fetchall():
            v = json.loads(val)
            old = self.get(key)
            self._write(key, v)
            self._audit_change(key, old, v, actor, SPECS[key])
            applied.append(key)
        self._db.execute("DELETE FROM pending")
        self._db.commit()
        return applied

    def snapshot(self, day: str) -> None:
        cfg = {k: (self.masked(k)) for k in SPECS}
        self._db.execute("INSERT OR REPLACE INTO snapshots(day,config) VALUES(?,?)", (day, json.dumps(cfg)))
        self._db.commit()

    def broker_deadline_warning(self) -> str | None:
        """Warn if platform flat-by is later than the broker's auto square-off (9.5)."""
        if self.get("window.flat_by") >= self.get("broker.auto_squareoff"):
            return "Platform flat-by time is not earlier than broker auto square-off"
        return None
