"""One sqlite connection shared by the trading loop and API threads: serialise every statement and hand back fully
fetched rows, so no cursor outlives the lock (concurrent use otherwise raises InterfaceError / 'API misuse')."""
from __future__ import annotations

import sqlite3
import threading


class Snapshot(list):
    """Cursor stand-in: rows already fetched, plus the cursor's lastrowid / rowcount."""
    lastrowid = None
    rowcount = -1

    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return list(self)

    def fetchmany(self, n=1):
        return list(self[:n])


class LockedConn:
    def __init__(self, conn: sqlite3.Connection):
        self._c, self._lk = conn, threading.RLock()

    def execute(self, sql, params=()):
        with self._lk:
            cur = self._c.execute(sql, params)
            snap = Snapshot(cur.fetchall() if cur.description else [])
            snap.lastrowid, snap.rowcount = cur.lastrowid, cur.rowcount
        return snap

    def executemany(self, sql, seq):
        with self._lk:
            return self._c.executemany(sql, seq)

    def commit(self):
        with self._lk:
            self._c.commit()

    def __getattr__(self, name):                      # close(), row_factory, ... as the plain connection
        return getattr(self._c, name)


def locked(path: str, **kw) -> LockedConn:
    return LockedConn(sqlite3.connect(path, check_same_thread=False, **kw))
