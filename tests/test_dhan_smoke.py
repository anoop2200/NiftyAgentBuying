import asyncio
import struct
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest

from oba.brokers.dhan.client import BASE, DhanClient
from oba.brokers.dhan.feed import HDR
from oba.brokers.dhan.live_broker import LiveBroker
from oba.brokers.dhan.ratelimit import RateLimiter
from oba.brokers.dhan.smoke import (ReadOnlyTransport, ReadOnlyViolation, Report, check_account, check_chain,
                                    check_history, check_master, feed_capture, skeleton, summarize_run)

NOW = datetime(2026, 11, 24, 10, 0)


class Fake:
    def __init__(self, replies):
        self.replies, self.log = replies, []

    def request(self, method, url, headers, json=None, params=None):
        path = url.removeprefix(BASE)
        self.log.append((method, path))
        return self.replies.get((method, path), (200, {}))


def client(replies):
    inner = Fake(replies)
    ro = ReadOnlyTransport(inner)
    return DhanClient(ro, "C1", "SECRET-TOKEN", RateLimiter(sleep=lambda s: None)), inner, ro


def test_read_only_guard_blocks_every_state_changing_call():
    c, inner, ro = client({})
    for fn in (lambda: c.place_order(security_id="1", side="BUY", qty=65, order_type="LIMIT", price=1, tag="OBA-x"),
               lambda: c.cancel_order("1"), lambda: c.modify_order("1", price=2),
               lambda: c.place_super_order(security_id="1", side="BUY", qty=65, price=1, target=2, stop=0.5, tag="OBA-y"),
               lambda: c._call("nontrading", "POST", "/killswitch?killSwitchStatus=ACTIVATE")):
        with pytest.raises(ReadOnlyViolation):
            fn()
    assert inner.log == []                       # nothing even reached the inner transport


def test_live_broker_cannot_be_built_on_a_read_only_transport_and_trade():
    c, inner, _ = client({})
    lb = LiveBroker(c, {"K": "1"}, lambda: True, owned_qty=lambda k: 0)
    with pytest.raises(ReadOnlyViolation):
        lb.place("OBA-t", "K", "BUY", 65, 100.0)


def test_skeleton_withholds_values():
    s = skeleton({"clientId": "123456", "balance": 50000.5, "rows": [{"a": 1}, {"a": 2}]})
    assert s == {"clientId": "str", "balance": "float", "rows": [{"a": "int"}, "len=2"]}
    assert "123456" not in str(s)


def test_account_checks_pass_and_never_leak_values():
    profile = {"dhanClientId": "SECRETID", "tokenValidity": "25/11/2026 09:00", "dataPlan": "Active", "activeSegment": "Derivative"}
    c, _, _ = client({("GET", "/profile"): (200, profile), ("GET", "/fundlimit"): (200, {"availabelBalance": 98765.43}),
                      ("GET", "/orders"): (200, [{"orderId": "9", "correlationId": "OBA-Pa-1-E", "tradingSymbol": "SECRETSYM"}]),
                      ("GET", "/trades"): (200, []), ("GET", "/positions"): (200, []), ("GET", "/killswitch"): (200, {"killSwitchStatus": "DEACTIVATE"})})
    rep = Report()
    check_account(c, rep, NOW)
    st = {i.name: i.status for i in rep.items}
    assert st["GET /profile fields"] == "PASS" and st["validate_token() on real profile"] == "PASS"
    assert st["GET order book"] == "PASS" and "correlationId present: True" in next(i.detail for i in rep.items if i.name == "GET order book")
    blob = rep.to_json()
    for secret in ("SECRETID", "98765.43", "SECRETSYM", "SECRET-TOKEN"):
        assert secret not in blob and secret not in summarize_run(rep)


def test_account_failures_are_reported_with_fix_hints():
    c, _, _ = client({("GET", "/profile"): (401, {"errorCode": "DH-901"})})
    rep = Report(); check_account(c, rep, NOW)
    assert rep.items[0].status == "FAIL" and "fresh 24h token" in rep.items[0].fix
    c2, _, _ = client({("GET", "/profile"): (200, {"tokenValidity": "x"})})
    rep2 = Report(); check_account(c2, rep2, NOW)
    assert rep2.items[0].status == "FAIL" and "dataPlan" in rep2.items[0].detail


CSV = ("EXCH_ID,SEGMENT,SECURITY_ID,INSTRUMENT,UNDERLYING_SECURITY_ID,UNDERLYING_SYMBOL,SYMBOL_NAME,LOT_SIZE,"
       "SM_EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE,TICK_SIZE,EXPIRY_FLAG\n"
       + "".join(f"NSE,D,{k}{r},OPTIDX,26000,NIFTY,NIFTY-Dec2026-{k}-{r},65.0,2026-12-01,{k}.00000,{r},5.0000,W\n"
                 for k in (24400, 24450, 24500) for r in ("CE", "PE")))


def test_master_check_reports_lot_expiries_and_column_drift():
    rep = Report()
    out = check_master(CSV, rep)
    assert out and len(out["rows"]) == 6
    item = next(i for i in rep.items if i.name == "NIFTY contracts")
    assert item.status == "PASS" and "65" in item.detail and "strike step 50" in item.detail
    rep2 = Report()
    assert check_master(CSV.replace("LOT_SIZE", "LOT"), rep2) is None
    assert rep2.items[0].status == "FAIL" and "DEFAULT_COLS" in rep2.items[0].fix and "LOT" in rep2.items[0].fix


def test_history_and_chain_checks():
    bars = {"open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5], "volume": [10], "timestamp": [1], "open_interest": [5]}
    c, _, _ = client({("POST", "/charts/intraday"): (200, bars), ("POST", "/optionchain"): (200, {"data": {"oc": {"24500.000000": {}}}})})
    rep = Report()
    check_history(c, rep, "13", "IDX_I", "INDEX", "idx", NOW)
    check_chain(c, rep, "2026-12-01")
    assert [i.status for i in rep.items] == ["PASS", "PASS"]
    c2, _, _ = client({("POST", "/charts/intraday"): (200, {"close": []})})
    rep2 = Report(); check_history(c2, rep2, "1", "NSE_FNO", "OPTIDX", "opt", NOW)
    assert rep2.items[0].status == "FAIL" and "V3" in rep2.items[0].fix


def packet(code, sid, seg, body):
    return HDR.pack(code, len(body) + 8, seg, sid) + body


def quote_body(ltp=24500.0, vol=0, ts=1_800_000_000):
    return struct.pack("<fhifiiiffff", ltp, 1, ts, ltp, vol, 1, 1, 1, 2, 3, 4)


class FakeWS:
    def __init__(self, msgs):
        self.msgs, self.sent = msgs, []

    async def send(self, s):
        self.sent.append(s)

    def __aiter__(self):
        async def gen():
            for m in self.msgs:
                yield m
        return gen()


def fake_connect(msgs):
    ws = FakeWS(msgs)

    @asynccontextmanager
    async def cm():
        yield ws
    return (lambda: cm()), ws


def run_feed(msgs, clock):
    conn, ws = fake_connect(msgs)
    rep = Report()
    asyncio.run(feed_capture(conn, "t", [("IDX_I", "13"), ("NSE_FNO", "5001")], {"13": "NIFTY", "5001": "CE"}, 2, 100, rep, clock=clock))
    return rep, ws


def test_feed_capture_reports_index_volume_parse_rate_and_clock():
    ts = 1_800_000_000
    local = datetime.fromtimestamp(ts, tz=__import__("datetime").timezone.utc).astimezone(
        __import__("datetime").timezone(timedelta(hours=5, minutes=30))).replace(tzinfo=None)
    msgs = [packet(4, 13, 0, quote_body(vol=999, ts=ts)), packet(4, 5001, 2, quote_body(ltp=100, ts=ts)),
            packet(5, 5001, 2, struct.pack("<i", 1000)), packet(5, 5001, 2, struct.pack("<i", 1100))]
    rep, ws = run_feed(msgs, lambda: local)
    by = {i.name: i for i in rep.items}
    assert by["websocket connect + subscribe"].status == "PASS" and by["packet parse rate"].status == "PASS"
    assert by["index volume field (Nifty 50)"].status == "PASS" and "999" in by["index volume field (Nifty 50)"].detail
    assert by["exchange timestamp vs local clock"].status == "PASS"
    assert "token" not in " ".join(ws.sent).lower()                       # subscribe messages carry no credentials
    assert by["OI update cadence"].status in ("PASS", "UNVERIFIED")


def test_feed_saves_raw_samples_per_code_including_unparsed():
    ts = 1_800_000_000
    good = [packet(4, 13, 0, quote_body(ts=ts)) for _ in range(5)]
    rep, _ = run_feed(good + [b"\x07\x00\x01"] * 5, lambda: datetime(2026, 11, 24, 10))
    s = next(i for i in rep.items if i.name.startswith("raw packet samples")).data
    assert len(s["code4"]) == 3 and len(s["unparsed-code7"]) == 3        # capped, grouped by feed code
    assert s["code4"][0] == good[0].hex()                                # exact bytes, usable to fix struct formats
    assert "token" not in str(s).lower()


def test_feed_flags_timezone_shift_garbage_and_805():
    ts = 1_800_000_000
    wrong = datetime(2026, 11, 24, 10, 0)                                # local clock far from packet time
    rep, _ = run_feed([packet(4, 13, 0, quote_body(ts=ts))], lambda: wrong)
    assert next(i for i in rep.items if i.name.startswith("exchange timestamp")).status == "FAIL"
    rep2, _ = run_feed([b"\x00\x01\x02"] * 5 + [packet(4, 13, 0, quote_body())], lambda: wrong)
    assert next(i for i in rep2.items if i.name == "packet parse rate").status == "FAIL"
    rep3, _ = run_feed([packet(50, 0, 2, struct.pack("<h", 805))], lambda: wrong)
    assert any("805" in i.detail and i.status == "FAIL" for i in rep3.items)


def test_feed_connection_failure_is_a_finding_not_a_crash():
    @asynccontextmanager
    async def boom():
        raise ConnectionRefusedError("nope")
        yield
    rep = Report()
    asyncio.run(feed_capture(lambda: boom(), "t", [("IDX_I", "13")], {"13": "NIFTY"}, 1, 10, rep))
    assert rep.items[0].status == "FAIL" and "Data API plan" in rep.items[0].fix


def test_no_packets_is_unverified_with_market_hours_hint():
    rep, _ = run_feed([], lambda: NOW)
    assert rep.items[0].status == "UNVERIFIED" and "market hours" in rep.items[0].fix


def test_summary_lists_what_is_not_tested():
    rep = Report(); rep.add(name="x", ref="V1", status="PASS")
    out = summarize_run(rep)
    assert "Super Order" in out and "NOT TESTED HERE" in out and "O9" in out
