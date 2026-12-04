"""Tamper-evident, append-only, hash-chained audit log (design 11.4, D47)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone

GENESIS = "0" * 64


def _h(prev: str, ts: str, kind: str, actor: str, payload: str) -> str:
    return hashlib.sha256(f"{prev}|{ts}|{kind}|{actor}|{payload}".encode()).hexdigest()


class AuditLog:
    def __init__(self, path: str = ":memory:"):
        # isolation_level=None + explicit BEGIN IMMEDIATE: the read-previous-hash/insert pair is serialized ACROSS
        # PROCESSES too (the Lab worker and the platform both append), so the hash chain can never fork.
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._lock = threading.Lock()
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT,"
            " actor TEXT, payload TEXT, prev TEXT, hash TEXT)"
        )

    def append(self, kind: str, actor: str, payload: dict, ts: str | None = None) -> str:
        ts = ts or datetime.now(timezone.utc).isoformat()
        body = json.dumps(payload, sort_keys=True, default=str)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
                prev = row[0] if row else GENESIS
                h = _h(prev, ts, kind, actor, body)
                self._db.execute(
                    "INSERT INTO audit(ts,kind,actor,payload,prev,hash) VALUES(?,?,?,?,?,?)",
                    (ts, kind, actor, body, prev, h),
                )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return h

    def verify(self) -> tuple[bool, int | None]:
        """Return (ok, first_bad_seq)."""
        prev = GENESIS
        with self._lock:
            allrows = self._db.execute("SELECT seq,ts,kind,actor,payload,prev,hash FROM audit ORDER BY seq").fetchall()
        for seq, ts, kind, actor, payload, p, h in allrows:
            if p != prev or _h(prev, ts, kind, actor, payload) != h:
                return False, seq
            prev = h
        return True, None

    def rows(self, kind: str | None = None) -> list[dict]:
        q = "SELECT seq,ts,kind,actor,payload FROM audit" + (" WHERE kind=?" if kind else "") + " ORDER BY seq"
        with self._lock:
            cur = self._db.execute(q, (kind,) if kind else ()).fetchall()
        return [dict(seq=s, ts=t, kind=k, actor=a, payload=json.loads(p)) for s, t, k, a, p in cur]
