"""Durable trading state (8.1, 9.2, 5.9). Everything a restart must NOT forget:

- account state per plane or per portfolio gate: equity, peak, weekly/daily P&L, loss streak, cooldown, per-strategy loss;
- the open position (and its managed stop/target/high-water/modification count) and the in-progress trade dossier;
- order intents (exactly-once: a signal that was sent before a crash can never be sent again);
- the kill-switch state (a hard stop must survive a restart; only the owner resets it).

SQLite, cross-process safe, every multi-row write in one IMMEDIATE transaction. Day and week roll-over happen at LOAD time:
the daily fields reset on a new trading day, the weekly P&L on a new ISO week, equity/peak/streak carry over.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date
from typing import Any


def _j(o: Any) -> str:
    return json.dumps(o, sort_keys=True, default=str)


def week_key(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


class StateStore:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        from ..core.sqlsafe import locked
        self.db = locked(path, isolation_level=None, timeout=30)
        for ddl in (
            "CREATE TABLE IF NOT EXISTS accounts(key TEXT PRIMARY KEY, json TEXT)",
            "CREATE TABLE IF NOT EXISTS positions(key TEXT PRIMARY KEY, json TEXT)",
            "CREATE TABLE IF NOT EXISTS dossiers_open(key TEXT PRIMARY KEY, json TEXT)",
            "CREATE TABLE IF NOT EXISTS intents(key TEXT PRIMARY KEY, body TEXT, status TEXT)",
            "CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)",
        ):
            self.db.execute(ddl)

    @contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    # ---------------------------------------------------------------- accounts (with day/week roll at load)
    def save_account(self, key: str, d: dict, day: date) -> None:
        self.db.execute("INSERT OR REPLACE INTO accounts VALUES(?,?)",
                        (key, _j({**d, "day": day.isoformat(), "week": week_key(day)})))

    def load_account(self, key: str, today: date) -> dict | None:
        r = self.db.execute("SELECT json FROM accounts WHERE key=?", (key,)).fetchone()
        if not r:
            return None
        d = json.loads(r[0])
        if d.get("day") != today.isoformat():             # new trading day: daily fields reset, equity/peak/streak carry over
            d.update(day_pnl=0.0, strategy_loss_today={}, cooldown_until_ts=0.0)
        if d.get("week") != week_key(today):               # new ISO week: weekly P&L resets
            d["week_pnl"] = 0.0
        return d

    # ---------------------------------------------------------------- open position + open dossier
    def save_position(self, key: str, d: dict | None) -> None:
        if d is None:
            self.db.execute("DELETE FROM positions WHERE key=?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO positions VALUES(?,?)", (key, _j(d)))

    def load_position(self, key: str) -> dict | None:
        r = self.db.execute("SELECT json FROM positions WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else None

    def save_open_dossier(self, key: str, d: dict | None) -> None:
        if d is None:
            self.db.execute("DELETE FROM dossiers_open WHERE key=?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO dossiers_open VALUES(?,?)", (key, _j(d)))

    def load_open_dossier(self, key: str) -> dict | None:
        r = self.db.execute("SELECT json FROM dossiers_open WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else None

    # ---------------------------------------------------------------- order intents (exactly-once across restarts)
    def intent_insert(self, key: str, body: dict) -> bool:
        try:
            self.db.execute("INSERT INTO intents VALUES(?,?,?)", (key, _j(body), "SENT"))
            return True
        except sqlite3.IntegrityError:
            return False

    def intent_status(self, key: str, status: str) -> None:
        self.db.execute("UPDATE intents SET status=? WHERE key=?", (status, key))

    def intents(self, prefix: str = "", status: str | None = None) -> list[tuple[str, dict, str]]:
        q, a = "SELECT key,body,status FROM intents WHERE key LIKE ?", [prefix + "%"]
        if status:
            q += " AND status=?"; a.append(status)
        return [(k, json.loads(b), s) for k, b, s in self.db.execute(q, a)]

    # ---------------------------------------------------------------- key/value (kill switch)
    def kv_set(self, k: str, v: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, _j(v)))

    def kv_get(self, k: str, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default
