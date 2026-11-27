"""Trial ledger (10.2, 10.5): counts EVERY candidate ever tried, including discarded ones; thresholds adjust (D40)."""
from __future__ import annotations

import math
import sqlite3


class TrialLedger:
    def __init__(self, path: str = ":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS trials(version TEXT PRIMARY KEY, name TEXT, origin TEXT,"
                        " hypothesis TEXT, status TEXT, run TEXT)")
        self.db.commit()

    def register(self, version: str, name: str, origin: str, hypothesis: str = "", run: str = "") -> bool:
        try:
            self.db.execute("INSERT INTO trials VALUES(?,?,?,?,?,?)", (version, name, origin, hypothesis, "PAPER", run))
            self.db.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def set_status(self, version: str, status: str) -> None:
        self.db.execute("UPDATE trials SET status=? WHERE version=?", (status, version))
        self.db.commit()

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM trials").fetchone()[0]

    def active_paper(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM trials WHERE status='PAPER'").fetchone()[0]

    def adjusted_pct_lo(self, alpha_pct: float = 2.5) -> float:
        """Lower-percentile for the CI after trial adjustment. Candidates are correlated, so the effective number of
        independent tests is taken as sqrt(N) (a documented, conservative-but-not-Bonferroni choice)."""
        n_eff = max(1.0, math.sqrt(self.count()))
        return alpha_pct / n_eff
