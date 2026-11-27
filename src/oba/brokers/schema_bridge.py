"""Broker-neutral conversion of a merged packet state into the canonical Tick (5.2)."""
from __future__ import annotations

from ..data.schema import Tick


def to_tick(inst: str, st: dict, recv, index: bool = False) -> Tick:
    depth = st.get("depth", ())
    bid, bq, ask, aq = depth[0] if depth else (0.0, 0, 0.0, 0)
    flags = ("INDEX_VOLUME_AS_REPORTED",) if index else ()   # D11: recorded as reported and flagged
    return Tick(inst, st["ts"], recv, float(st["ltp"]), float(bid), float(ask), int(bq), int(aq),
                int(st.get("volume", 0)), int(st.get("oi", 0)), tuple(depth), flags)
