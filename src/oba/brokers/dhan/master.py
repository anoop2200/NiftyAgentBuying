"""Instrument master loader (5.3, D02): parses Dhan's detailed scrip-master CSV into rows for `core.instruments.load_master`.

Column names VERIFIED against the live file on 2026-11-24 (smoke test). Facts learned from it:
- lot size 65 for NIFTY (V10 confirmed); weekly expiries are Tuesdays; index Nifty 50 is NSE segment 'I' security id 13.
- option rows carry UNDERLYING_SECURITY_ID 26000 (exchange token); the *index* id used for chain/history requests is 13.
- TICK_SIZE for option rows is in PAISE ('5.0000' = Rs 0.05); the index row says 0.05.
- freeze quantity is NOT in this file: pass it from the exchange circular.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime

DEFAULT_COLS = {
    "exch": "EXCH_ID", "segment": "SEGMENT", "sid": "SECURITY_ID", "instrument": "INSTRUMENT",
    "underlying": "UNDERLYING_SYMBOL", "symbol": "SYMBOL_NAME", "lot": "LOT_SIZE", "expiry": "SM_EXPIRY_DATE",
    "strike": "STRIKE_PRICE", "otype": "OPTION_TYPE", "tick": "TICK_SIZE", "expiry_flag": "EXPIRY_FLAG",
}
MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"
VIX_INDEX_ID = "21"              # India VIX on IDX_I (Dhan scrip master; VERIFIED live 2026-12-07)
NIFTY_INDEX_ID = "13"           # index security id for chain / history requests (not the 26000 underlying token)


def _tick_rupees(raw: str) -> float:
    t = float(raw or 0.05)
    return t / 100.0 if t >= 1.0 else (t or 0.05)       # option rows are in paise


def parse_master(text: str, underlying: str = "NIFTY", cols: dict | None = None,
                 freeze_qty: int | None = None) -> list[dict]:
    """Index-option rows for `underlying`."""
    c = cols or DEFAULT_COLS
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        if r.get(c["exch"]) != "NSE" or r.get(c["instrument"]) != "OPTIDX" or r.get(c["underlying"]) != underlying:
            continue
        ot = r[c["otype"]].strip().upper()
        if ot not in ("CE", "PE"):
            continue
        rows.append({"security_id": r[c["sid"]], "underlying": underlying,
                     "expiry": datetime.strptime(r[c["expiry"]].strip()[:10], "%Y-%m-%d").date(),
                     "strike": float(r[c["strike"]]), "right": ot, "lot_size": int(float(r[c["lot"]])),
                     "tick_size": _tick_rupees(r[c["tick"]]), "freeze_qty": int(freeze_qty or 0),
                     "expiry_type": r.get(c["expiry_flag"], "")})        # W weekly / M monthly
    return rows
