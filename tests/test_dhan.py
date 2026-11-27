import struct
from datetime import datetime, timezone

import pytest

from oba.brokers.dhan.client import DhanClient, DhanError
from oba.brokers.dhan.feed import HDR, TickAssembler, parse_packet, subscribe_messages
from oba.brokers.dhan.live_broker import LiveBroker
from oba.brokers.dhan.master import parse_master
from oba.brokers.dhan.ratelimit import RateLimiter
from oba.brokers.dhan.token import validate_token

NOW = datetime(2026, 11, 24, 9, 0)


class Mock:
    def __init__(self, replies=None):
        self.calls, self.replies = [], replies or {}

    def request(self, method, url, headers, json=None, params=None):
        self.calls.append((method, url, json))
        for k, v in self.replies.items():
            if url.endswith(k):
                return v
        return 200, {"orderId": "100"}


def test_ratelimiter_spaces_option_chain_calls():
    t = [0.0]; slept = []
    rl = RateLimiter(clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
    rl.acquire("optionchain"); rl.acquire("optionchain")
    assert slept and sum(slept) >= 3.0


def test_client_tag_limit_and_headers():
    m = Mock(); c = DhanClient(m, "CID", "TOK", RateLimiter(sleep=lambda s: None))
    with pytest.raises(AssertionError):
        c.place_order(security_id="1", side="BUY", qty=65, order_type="LIMIT", price=100, tag="x" * 31)
    c.place_order(security_id="1", side="BUY", qty=65, order_type="LIMIT", price=100, tag="OBA-Pa-1-E")
    assert m.calls[0][2]["correlationId"] == "OBA-Pa-1-E" and m.calls[0][2]["productType"] == "INTRADAY"
    with pytest.raises(ValueError):
        c.intraday("1", "NSE_FNO", "OPTIDX", 3, "a", "b")      # 3-minute not offered (V3)


def test_error_raises():
    c = DhanClient(Mock({"/profile": (401, {"errorCode": "DH-901"})}), "C", "T", RateLimiter(sleep=lambda s: None))
    with pytest.raises(DhanError):
        c.profile()
    assert validate_token(c, NOW)["ok"] is False


def test_token_validation_flags_data_plan():
    p = {"tokenValidity": "25/11/2026 09:00", "dataPlan": "Inactive", "activeSegment": "Equity, Derivative"}
    c = DhanClient(Mock({"/profile": (200, p)}), "C", "T", RateLimiter(sleep=lambda s: None))
    r = validate_token(c, NOW)
    assert r["ok"] and not r["data_plan_active"] and any("Data API" in w for w in r["warnings"])


def test_token_expiring_before_close_warns():
    p = {"tokenValidity": "24/11/2026 12:00", "dataPlan": "Active", "activeSegment": "Derivative"}
    c = DhanClient(Mock({"/profile": (200, p)}), "C", "T", RateLimiter(sleep=lambda s: None))
    assert "token expires before 15:30" in validate_token(c, NOW)["warnings"]


def _full(sid=1333, seg=2, ltp=101.5, vol=12345, oi=777):
    hdr = HDR.pack(8, 162, seg, sid)
    # layout VERIFIED against live bytes 2026-11-25: OI fields come before open/close/high/low
    q = struct.pack("<fhifiiiiiiffff", ltp, 10, 1_800_000_000, 100.0, vol, 5, 6, oi, 900, 100, 1.0, 2.0, 3.0, 4.0)
    o = b""
    d = b"".join(struct.pack("<iihhff", 50 + k, 60 + k, 1, 1, 101.0 - k * 0.05, 101.5 + k * 0.05) for k in range(5))
    return hdr + q + o + d


def test_parse_full_packet_to_tick():
    pkt = parse_packet(_full(), datetime(2026, 11, 24, 9, 16))
    assert pkt["kind"] == "full" and pkt["volume"] == 12345 and pkt["oi"] == 777 and len(pkt["depth"]) == 5
    t = TickAssembler({"1333": "NIFTY-X-CE"}).feed(pkt)
    assert t.inst == "NIFTY-X-CE" and t.bid == 101.0 and t.ask == 101.5 and t.oi == 777
    idx = parse_packet(_full(sid=13, seg=0), datetime.now())
    assert TickAssembler({"13": "NIFTY"}).feed(idx).flags == ("INDEX_VOLUME_AS_REPORTED",)


def test_prev_close_packet_and_real_full_packet_bytes():
    pc = parse_packet(bytes.fromhex("061000000d0000004d0bc64600000000"), datetime.now())
    assert pc["kind"] == "prev" and pc["segment"] == "IDX_I" and pc["sid"] == "13"
    raw = bytes.fromhex("08a20002a6ba00009a691b444100e05c")      # first bytes of a real option packet; rest zero-filled
    assert parse_packet(raw + bytes(162 - len(raw)), datetime.now())["kind"] == "full"


def test_garbled_packets_dont_raise():
    assert parse_packet(b"\x00\x01", datetime.now()) is None
    assert parse_packet(HDR.pack(8, 10, 2, 1) + b"\x00", datetime.now()) is None


def test_disconnect_805_and_subscribe_batching():
    pkt = parse_packet(HDR.pack(50, 10, 2, 0) + struct.pack("<h", 805), datetime.now())
    assert pkt["kind"] == "disconnect" and "connection" in pkt["reason"]
    msgs = subscribe_messages([("NSE_FNO", str(i)) for i in range(250)])
    assert [m["InstrumentCount"] for m in msgs] == [100, 100, 50]


# Real column names and value shapes, copied from the live file on 2026-11-24 (tick size in PAISE for option rows)
CSV = ("EXCH_ID,SEGMENT,SECURITY_ID,INSTRUMENT,UNDERLYING_SECURITY_ID,UNDERLYING_SYMBOL,SYMBOL_NAME,LOT_SIZE,"
       "SM_EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE,TICK_SIZE,EXPIRY_FLAG\n"
       "NSE,D,5001,OPTIDX,26000,NIFTY,NIFTY-Dec2026-24500-CE,65.0,2026-12-01,24500.00000,CE,5.0000,W\n"
       "NSE,D,5002,OPTIDX,26000,NIFTY,NIFTY-Dec2026-24500-PE,65.0,2026-12-01,24500.00000,PE,5.0000,W\n"
       "NSE,D,5003,FUTIDX,26000,NIFTY,NIFTY-Dec2026-FUT,65.0,2026-12-29,0.00000,XX,10.0000,M\n"
       "NSE,D,6001,OPTIDX,26009,BANKNIFTY,BANKNIFTY-Dec2026-50000-CE,30.0,2026-12-01,50000.00000,CE,5.0000,W\n"
       "NSE,I,13,INDEX,13,NIFTY,NIFTY,1.0,0001-01-01,,XX,0.0500,N\n")


def test_master_parse_filters_underlying():
    rows = parse_master(CSV, "NIFTY", freeze_qty=1800)
    assert len(rows) == 2 and rows[0]["lot_size"] == 65 and rows[0]["freeze_qty"] == 1800
    assert rows[0]["tick_size"] == 0.05                       # paise -> rupees
    assert rows[0]["expiry_type"] == "W" and str(rows[0]["expiry"]) == "2026-12-01"
    assert all(r["underlying"] == "NIFTY" and r["right"] in ("CE", "PE") for r in rows)   # futures/index/other underlyings excluded


def test_live_broker_guards():
    m = Mock(); c = DhanClient(m, "C", "T", RateLimiter(sleep=lambda s: None))
    flag = {"on": False}
    b = LiveBroker(c, {"K": "5001"}, lambda: flag["on"], owned_qty=lambda k: 65)
    with pytest.raises(PermissionError):
        b.place("OBA-Pl-1-E", "K", "BUY", 65, 100.0)          # live disabled by default
    flag["on"] = True
    o = b.place("OBA-Pl-1-E", "K", "BUY", 65, 100.0)
    assert o.order_id == "100" and not m.calls[-1][2]["transactionType"] == "SELL"
    with pytest.raises(PermissionError):
        b.place("OBA-Pl-2-X", "K", "SELL", 130, 90.0)         # sell more than owned
    b.mods["100"] = 25
    assert b.modify("100", 99.0) is False                     # 25-mod cap
