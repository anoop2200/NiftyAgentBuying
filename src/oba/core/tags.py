"""Compact order tags (<=30 chars) mapped to full detail in our own tag table (9.4, D57, V7)."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

_ALLOWED = re.compile(r"^[A-Za-z0-9 _-]{1,30}$")
_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _b36(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n, 36)
        s = _B36[r] + s
    return s or "0"


@dataclass(frozen=True)
class TagInfo:
    tag: str
    plane: str
    strategy: str
    version: str
    contract: str
    signal_id: str
    role: str  # ENTRY | EXIT | STOP | TARGET


class TagTable:
    PREFIX = "OBA"  # identifies our orders to the foreign-activity detector

    def __init__(self, path: str = ":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS tags(tag TEXT PRIMARY KEY, plane TEXT, strategy TEXT, version TEXT,"
            " contract TEXT, signal_id TEXT, role TEXT)"
        )
        self._db.execute("CREATE TABLE IF NOT EXISTS order_map(order_id TEXT PRIMARY KEY, tag TEXT)")
        self._db.commit()

    def _next_seq(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM tags").fetchone()[0] + 1

    def new(self, plane: str, strategy: str, version: str, contract: str, signal_id: str, role: str,
            session: str) -> str:
        """Tag layout: OBA-<P><session base36>-<seq base36>-<role char>  (always <=30 chars)."""
        seq = _b36(self._next_seq())
        # distinct role codes: ENTRY and EXIT both start with "E", which made tags ambiguous
        code = {"ENTRY": "E", "EXIT": "X", "STOP": "S", "TARGET": "T"}[role]
        tag = f"{self.PREFIX}-{plane[0].upper()}{session}-{seq}-{code}"
        assert _ALLOWED.match(tag), tag
        self._db.execute("INSERT INTO tags VALUES(?,?,?,?,?,?,?)",
                         (tag, plane, strategy, version, contract, signal_id, role))
        self._db.commit()
        return tag

    def lookup(self, tag: str) -> TagInfo | None:
        r = self._db.execute("SELECT * FROM tags WHERE tag=?", (tag,)).fetchone()
        return TagInfo(*r) if r else None

    def bind_order(self, order_id: str, tag: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO order_map VALUES(?,?)", (order_id, tag))
        self._db.commit()

    def tag_for_order(self, order_id: str) -> str | None:
        """Trades map to tags via their order IDs (trade book lacks correlationId)."""
        r = self._db.execute("SELECT tag FROM order_map WHERE order_id=?", (order_id,)).fetchone()
        return r[0] if r else None

    @classmethod
    def is_ours(cls, tag: str | None) -> bool:
        return bool(tag) and tag.startswith(cls.PREFIX + "-")
