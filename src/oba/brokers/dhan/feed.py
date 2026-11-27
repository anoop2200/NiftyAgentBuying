"""Dhan market-feed binary parser and subscribe messages (V1, V16). Pure functions -> unit-testable.

Layout recalled from Dhan v2 docs (little-endian). UNVERIFIED against live bytes: confirm with the owner-approved
smoke test (O8): index volume field (V2), OI update rate (V16), LTT epoch/timezone.
Header (8B): feed_code u8, msg_len u16, exch_seg u8, security_id u32.
 2 Ticker : ltp f32, ltt i32
 4 Quote  : ltp f32, ltq i16, ltt i32, atp f32, vol i32, sell_qty i32, buy_qty i32, open,close,high,low f32
 5 OI     : oi i32
 8 Full   : ltp,ltq,ltt,atp,vol,sell,buy, oi,hi_oi,lo_oi (i32), open,close,high,low (f32), then 5 x depth(20B: bq i32, aq i32, bo i16, ao i16, bp f32, ap f32)
 6 PrevClose: prev_close f32, prev_oi i32.  The INDEX answers only Ticker/Quote subscriptions (Full gives nothing); index volume is 0.
50 Disconnect : code i16
"""
from __future__ import annotations

import struct
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
HDR = struct.Struct("<BHBI")
SEG = {0: "IDX_I", 1: "NSE_EQ", 2: "NSE_FNO", 3: "NSE_CURRENCY", 4: "BSE_EQ", 5: "MCX_COMM", 7: "BSE_CURRENCY", 8: "BSE_FNO"}
REQ = {"ticker": 15, "quote": 17, "full": 21}
DISCONNECT_CODES = {805: "connection limit exceeded (a sixth connection kicks the first)"}


def subscribe_messages(instruments: list[tuple[str, str]], mode: str = "full") -> list[dict]:
    """instruments: [(segment, security_id)]. 100 per message (V1)."""
    out = []
    for i in range(0, len(instruments), 100):
        chunk = instruments[i:i + 100]
        out.append({"RequestCode": REQ[mode], "InstrumentCount": len(chunk),
                    "InstrumentList": [{"ExchangeSegment": s, "SecurityId": str(x)} for s, x in chunk]})
    return out


def _ts(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone(IST).replace(tzinfo=None)


def parse_packet(b: bytes, recv: datetime) -> dict | None:
    """Returns a dict {kind, segment, sid, ...} or None. Never raises on short/garbled input (counts as bad upstream)."""
    if len(b) < HDR.size:
        return None
    code, _len, seg, sid = HDR.unpack_from(b, 0)
    p, base = HDR.size, {"segment": SEG.get(seg, str(seg)), "sid": str(sid), "recv": recv}
    try:
        if code == 2:
            ltp, ltt = struct.unpack_from("<fi", b, p)
            return {**base, "kind": "ticker", "ltp": ltp, "ts": _ts(ltt)}
        if code == 4:
            ltp, ltq, ltt, atp, vol, sq, bq, o, c, h, l = struct.unpack_from("<fhifiiiffff", b, p)
            return {**base, "kind": "quote", "ltp": ltp, "ltq": ltq, "ts": _ts(ltt), "atp": atp, "volume": vol,
                    "sell_qty": sq, "buy_qty": bq, "open": o, "close": c, "high": h, "low": l}
        if code == 8:
            # VERIFIED live 2026-11-25: in the FULL packet OI, highest OI, lowest OI come BEFORE day open/close/high/low
            ltp, ltq, ltt, atp, vol, sq, bq, oi, hi, lo, o, c, h, l = struct.unpack_from("<fhifiiiiiiffff", b, p)
            p2 = p + struct.calcsize("<fhifiiiiiiffff")
            depth = []
            for k in range(5):
                bqn, aqn, bo, ao, bp, ap = struct.unpack_from("<iihhff", b, p2 + k * 20)
                depth.append((bp, bqn, ap, aqn))
            return {**base, "kind": "full", "ltp": ltp, "ltq": ltq, "ts": _ts(ltt), "atp": atp, "volume": vol, "sell_qty": sq,
                    "buy_qty": bq, "open": o, "close": c, "high": h, "low": l, "oi": oi, "oi_high": hi, "oi_low": lo,
                    "depth": tuple(depth)}
        if code == 6:                       # previous close packet (VERIFIED: sent for the index after subscribing)
            pc, poi = struct.unpack_from("<fi", b, p)
            return {**base, "kind": "prev", "prev_close": pc, "prev_oi": poi}
        if code == 5:
            (oi,) = struct.unpack_from("<i", b, p)
            return {**base, "kind": "oi", "oi": oi}
        if code == 50:
            (c,) = struct.unpack_from("<h", b, p)
            return {**base, "kind": "disconnect", "code": c, "reason": DISCONNECT_CODES.get(c, "")}
    except struct.error:
        return None
    return None


class TickAssembler:
    """Merges ticker/quote/oi/full packets into canonical Ticks keyed by platform instrument id."""

    def __init__(self, sid_to_inst: dict[str, str]):
        self.map = sid_to_inst
        self.last: dict[str, dict] = {}

    def feed(self, pkt: dict):
        from ..schema_bridge import to_tick
        inst = self.map.get(pkt["sid"])
        if inst is None or pkt["kind"] == "disconnect":
            return None
        st = self.last.setdefault(inst, {})
        st.update({k: v for k, v in pkt.items() if k not in ("kind",)})
        if "ltp" not in st or "ts" not in st:
            return None
        return to_tick(inst, st, pkt["recv"], index=pkt["segment"] == "IDX_I")
