"""Durable Lab state shared by the platform and the separate Lab worker process (SQLite, cross-process safe):
strategy specs, the resumable job queue, evidence snapshots, reports, generator run records, strategy modes."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _j(o) -> str:
    return json.dumps(o, sort_keys=True, default=str)


class LabStore:
    def __init__(self, path: str = ":memory:"):
        from ..core.sqlsafe import locked
        self.db = locked(path, isolation_level=None, timeout=30)
        for ddl in (
            "CREATE TABLE IF NOT EXISTS specs(version TEXT PRIMARY KEY, name TEXT, json TEXT, origin TEXT, status TEXT, created TEXT)",
            "CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, params TEXT, phash TEXT, priority INT,"
            " status TEXT, checkpoint TEXT, result TEXT, error TEXT, created TEXT, started TEXT, finished TEXT)",
            "CREATE TABLE IF NOT EXISTS evidence(version TEXT, ts TEXT, json TEXT)",
            "CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, version TEXT, ts TEXT, json TEXT)",
            "CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, json TEXT)",
            "CREATE TABLE IF NOT EXISTS registry(version TEXT PRIMARY KEY, mode TEXT, probation TEXT, forced INT)",
        ):
            self.db.execute(ddl)

    # ---------------------------------------------------------------- specs
    def save_spec(self, version: str, spec: dict, origin: str, status: str = "PAPER") -> None:
        self.db.execute("INSERT OR IGNORE INTO specs VALUES(?,?,?,?,?,?)", (version, spec["name"], _j(spec), origin, status, _now()))

    def get_spec(self, version: str) -> dict | None:
        r = self.db.execute("SELECT json FROM specs WHERE version=?", (version,)).fetchone()
        return json.loads(r[0]) if r else None

    def specs(self, status: str | None = None, origin: str | None = None) -> list[tuple[str, dict, str]]:
        q, a = "SELECT version,json,origin FROM specs WHERE 1=1", []
        if status:
            q += " AND status=?"; a.append(status)
        if origin:
            q += " AND origin=?"; a.append(origin)
        return [(v, json.loads(j), o) for v, j, o in self.db.execute(q + " ORDER BY rowid", a)]

    def set_spec_status(self, version: str, status: str) -> None:
        self.db.execute("UPDATE specs SET status=? WHERE version=?", (status, version))

    # ---------------------------------------------------------------- job queue
    def enqueue(self, kind: str, params: dict | None = None, priority: int = 5) -> int | None:
        """Returns the job id, or None when an identical job is already queued/running (no duplicate work)."""
        params = params or {}
        ph = hashlib.sha256((kind + _j(params)).encode()).hexdigest()[:16]
        self.db.execute("BEGIN IMMEDIATE")
        try:
            dup = self.db.execute("SELECT id FROM jobs WHERE phash=? AND status IN ('queued','running')", (ph,)).fetchone()
            if dup:
                self.db.execute("COMMIT")
                return None
            cur = self.db.execute("INSERT INTO jobs(kind,params,phash,priority,status,created) VALUES(?,?,?,?,?,?)",
                                  (kind, _j(params), ph, priority, "queued", _now()))
            jid = cur.lastrowid
            self.db.execute("COMMIT")
            return jid
        except BaseException:
            self.db.execute("ROLLBACK"); raise

    def claim_next(self, kinds: list[str] | None = None) -> dict | None:
        """Atomic across processes: two workers can never claim the same job."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            q = "SELECT id FROM jobs WHERE status='queued'"
            a: list = []
            if kinds:
                q += f" AND kind IN ({','.join('?' * len(kinds))})"; a += kinds
            r = self.db.execute(q + " ORDER BY priority, id LIMIT 1", a).fetchone()
            if not r:
                self.db.execute("COMMIT")
                return None
            self.db.execute("UPDATE jobs SET status='running', started=COALESCE(started,?) WHERE id=?", (_now(), r[0]))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK"); raise
        return self.job(r[0])

    def job(self, jid: int) -> dict | None:
        r = self.db.execute("SELECT id,kind,params,priority,status,checkpoint,result,error,created,started,finished FROM jobs WHERE id=?", (jid,)).fetchone()
        if not r:
            return None
        return {"id": r[0], "kind": r[1], "params": json.loads(r[2]), "priority": r[3], "status": r[4],
                "checkpoint": json.loads(r[5]) if r[5] else {}, "result": json.loads(r[6]) if r[6] else None,
                "error": r[7], "created": r[8], "started": r[9], "finished": r[10]}

    def checkpoint(self, jid: int, cp: dict) -> None:
        self.db.execute("UPDATE jobs SET checkpoint=? WHERE id=? AND status='running'", (_j(cp), jid))

    def requeue(self, jid: int, cp: dict) -> None:
        self.db.execute("UPDATE jobs SET status='queued', checkpoint=? WHERE id=? AND status='running'", (_j(cp), jid))

    def finish(self, jid: int, result: dict) -> None:
        self.db.execute("UPDATE jobs SET status='done', result=?, finished=? WHERE id=? AND status='running'", (_j(result), _now(), jid))

    def fail(self, jid: int, err: str) -> None:
        self.db.execute("UPDATE jobs SET status='failed', error=?, finished=? WHERE id=?", (err[:500], _now(), jid))

    def cancel(self, jid: int) -> bool:
        cur = self.db.execute("UPDATE jobs SET status='cancelled', finished=? WHERE id=? AND status IN ('queued','running')", (_now(), jid))
        return cur.rowcount > 0

    def is_cancelled(self, jid: int) -> bool:
        r = self.db.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
        return bool(r and r[0] == "cancelled")

    def recover_running(self) -> int:
        """After a crash a job may be stuck 'running': requeue it (its checkpoint makes it resumable)."""
        return self.db.execute("UPDATE jobs SET status='queued' WHERE status='running'").rowcount

    def busy(self) -> list[dict]:
        """Jobs still to finish (running first): the UI and the console show these as 'do not shut down'."""
        rows = self.db.execute("SELECT id,kind,status,started,created FROM jobs WHERE status IN ('running','queued')"
                               " ORDER BY status='running' DESC, priority, id").fetchall()
        return [{"id": r[0], "kind": r[1], "status": r[2], "since": r[3] or r[4]} for r in rows]

    def jobs(self, limit: int = 50) -> list[dict]:
        ids = [r[0] for r in self.db.execute("SELECT id FROM jobs ORDER BY id DESC LIMIT ?", (limit,))]
        return [self.job(i) for i in ids]

    # ---------------------------------------------------------------- evidence / reports / runs
    def add_evidence(self, version: str, ev: dict) -> None:
        self.db.execute("INSERT INTO evidence VALUES(?,?,?)", (version, _now(), _j(ev)))

    def latest_evidence(self) -> dict[str, dict]:
        out = {}
        for v, ts, j in self.db.execute("SELECT version,ts,json FROM evidence ORDER BY rowid"):
            out[v] = {**json.loads(j), "ts": ts}
        return out

    def add_report(self, kind: str, version: str, rep: dict) -> None:
        self.db.execute("INSERT INTO reports(kind,version,ts,json) VALUES(?,?,?,?)", (kind, version, _now(), _j(rep)))

    def reports(self, kind: str | None = None) -> list[dict]:
        q = "SELECT kind,version,ts,json FROM reports" + (" WHERE kind=?" if kind else "") + " ORDER BY id DESC"
        return [{"kind": k, "version": v, "ts": t, **json.loads(j)} for k, v, t, j in self.db.execute(q, (kind,) if kind else ())]

    def add_run(self, rec: dict) -> None:
        self.db.execute("INSERT INTO runs(ts,json) VALUES(?,?)", (_now(), _j(rec)))

    def runs(self) -> list[dict]:
        return [{"ts": t, **json.loads(j)} for t, j in self.db.execute("SELECT ts,json FROM runs ORDER BY id DESC")]

    # ---------------------------------------------------------------- strategy modes (must survive restarts)
    def save_registry(self, mode: dict, probation: dict, forced: set) -> None:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("DELETE FROM registry")
            for v, m in mode.items():
                self.db.execute("INSERT INTO registry VALUES(?,?,?,?)", (v, m, _j(probation.get(v, {})), int(v in forced)))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK"); raise

    def load_registry(self) -> tuple[dict, dict, set]:
        mode, prob, forced = {}, {}, set()
        for v, m, p, f in self.db.execute("SELECT version,mode,probation,forced FROM registry"):
            mode[v] = m
            pr = json.loads(p)
            if pr:
                prob[v] = pr
            if f:
                forced.add(v)
        return mode, prob, forced
