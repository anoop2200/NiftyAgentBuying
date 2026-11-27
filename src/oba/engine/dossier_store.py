"""Durable dossier + hypothetical store (SQLite). Dossiers must survive restarts: they are the audit trail."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .dossier import Dossier, Hypothetical


def _j(o: Any) -> str:
    return json.dumps(o, default=str)


class DossierStore:
    def __init__(self, path: str = ":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS dossiers(id TEXT PRIMARY KEY, row TEXT, full TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta(id TEXT PRIMARY KEY, notes TEXT, tags TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS hyp(k TEXT PRIMARY KEY, row TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS presets(name TEXT PRIMARY KEY, params TEXT)")
        self.db.commit()

    def add(self, d: Dossier) -> None:
        self.db.execute("INSERT OR REPLACE INTO dossiers VALUES(?,?,?)", (d.id, _j(d.row()), _j(d.full())))
        self.db.commit()

    def _meta(self, id_: str) -> dict:
        r = self.db.execute("SELECT notes, tags FROM meta WHERE id=?", (id_,)).fetchone()
        return {"notes": r[0], "user_tags": json.loads(r[1])} if r else {"notes": "", "user_tags": []}

    def rows(self) -> list[dict]:
        out = []
        for id_, row in self.db.execute("SELECT id,row FROM dossiers ORDER BY rowid"):
            r = json.loads(row)
            m = self._meta(id_)
            r["tags"] = sorted(set(r.get("tags", [])) | set(m["user_tags"]))
            out.append(r)
        return out

    def get(self, id_: str) -> dict | None:
        r = self.db.execute("SELECT full FROM dossiers WHERE id=?", (id_,)).fetchone()
        if not r:
            return None
        d = json.loads(r[0])
        m = self._meta(id_)
        d["notes"] = m["notes"]
        d["tags"] = sorted(set(d.get("tags", [])) | set(m["user_tags"]))
        return d

    def set_meta(self, id_: str, notes: str, tags: list[str]) -> bool:
        if not self.db.execute("SELECT 1 FROM dossiers WHERE id=?", (id_,)).fetchone():
            return False
        clean = sorted({t.strip()[:32] for t in tags if t.strip()})[:20]
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?,?)", (id_, notes[:2000], _j(clean)))
        self.db.commit()
        return True

    def save_hypotheticals(self, hs: list[Hypothetical]) -> None:
        for h in hs:
            self.db.execute("INSERT OR REPLACE INTO hyp VALUES(?,?)", (f"{h.signal_id}|{h.reason}", _j(h.row())))
        self.db.commit()

    def hypotheticals(self) -> list[dict]:
        return [json.loads(r[0]) for r in self.db.execute("SELECT row FROM hyp ORDER BY rowid")]

    # saved filter presets
    def save_preset(self, name: str, params: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO presets VALUES(?,?)", (name[:60], _j(params)))
        self.db.commit()

    def presets(self) -> dict[str, dict]:
        return {n: json.loads(p) for n, p in self.db.execute("SELECT name,params FROM presets ORDER BY name")}

    def delete_preset(self, name: str) -> None:
        self.db.execute("DELETE FROM presets WHERE name=?", (name,))
        self.db.commit()
