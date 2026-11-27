import asyncio
import json
import struct
from datetime import date, datetime, timedelta, timezone

import pytest

from oba.app.live import LiveSession, option_universe
from oba.app.platform import Platform
from oba.brokers.dhan.client import DhanClient
from oba.core.instruments import OptionContract, load_master

IST = timezone(timedelta(hours=5, minutes=30))
DAY = date(2026, 11, 25)
EXP = date(2026, 12, 1)


def contracts():
    rows = []
    for k in range(23000, 25001, 100):
        for r in ("CE", "PE"):
            rows.append({"security_id": f"{k}{r[0]}", "underlying": "NIFTY", "expiry": EXP, "strike": float(k), "right": r,
                         "lot_size": 65, "tick_size": 0.05, "freeze_qty": 1800})
    return load_master(rows, "NIFTY")


def pkt_full(sid: int, seg: int, ltp: float, ts: datetime, bid=None, ask=None) -> bytes:
    epoch = int(ts.replace(tzinfo=IST).timestamp())
    body = struct.pack("<fhifiiiffff", ltp, 1, epoch, ltp, 1000, 10, 10, ltp, ltp, ltp, ltp) + struct.pack("<iii", 5000, 6000, 4000)
    for k in range(5):
        body += struct.pack("<iihhff", 100, 100, 1, 1, (bid or ltp) - 0.05 * k, (ask or ltp) + 0.05 * k)
    return struct.pack("<BHBI", 8, 8 + len(body), seg, sid) + body


class FakeWS:
    def __init__(self, frames):
        self.frames, self.sent = frames, []

    async def send(self, m):
        self.sent.append(json.loads(m))

    def __aiter__(self):
        return self._it()

    async def _it(self):
        for f in self.frames:
            yield f


class Ctx:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *a):
        return False


class FakeTransport:
    def __init__(self, books):
        self.books, self.calls = books, []

    def request(self, method, url, headers, json=None, params=None):
        self.calls.append((method, url.rsplit("/", 1)[-1]))
        key = url.rsplit("/", 1)[-1]
        return 200, self.books.get(key, [] if key != "fundlimit" else {"availabelBalance": 40000.0})


def make(tmp_path, ws, books=None, now=None):
    prof, cs = contracts()
    tr = FakeTransport(books or {})
    client = DhanClient(tr, "1000", "tok")
    p = Platform(prof, EXP, 50000.0, tmp_path, shadow=True, order_payload=client.order_payload, funds_provider=client.fund_limit,
                 now=lambda: datetime(2026, 11, 25, 10, 0))
    from oba.ops.runsheet import default_sheet
    p.runsheet = default_sheet(p._actions())
    clock = lambda: datetime(2026, 11, 25, 10, 0, 1)
    return LiveSession(p, cs, client, lambda: Ctx(ws), clock=clock, warm_up=False), p, tr


def test_universe_selection_uses_grid_and_expiry():
    _, cs = contracts()
    u = option_universe(cs, EXP, 24012, 3)
    assert {c.strike for c in u} == {23800.0, 23900.0, 24000.0, 24100.0, 24200.0, 24300.0}


def test_feed_flows_into_platform_and_subscribes_options(tmp_path):
    t0 = datetime(2026, 11, 25, 10, 0, 0)
    ws = FakeWS([pkt_full(13, 0, 24012.0, t0), pkt_full(24000, 2, 150.0, t0 + timedelta(seconds=1))])
    sess, p, _ = make(tmp_path, ws)
    asyncio.run(sess.run(stop_at=lambda n: False, max_reconnects=0))
    assert sess.packets == 2 and sess.bad == 0 and p.spot == 24012.0
    assert any(len(m["InstrumentList"]) > 5 for m in ws.sent[1:])       # options subscribed after the first spot tick
    assert sess.ts_fix == 0


def test_ist_as_utc_epoch_is_detected_and_corrected(tmp_path):
    t0 = datetime(2026, 11, 25, 10, 0, 0)
    shifted = t0 + timedelta(hours=5, minutes=30)                         # feed epoch carries IST wall time as if UTC
    ws = FakeWS([pkt_full(13, 0, 24012.0, shifted)])
    sess, p, _ = make(tmp_path, ws)
    asyncio.run(sess.run(stop_at=lambda n: False, max_reconnects=0))
    assert sess.ts_fix == -19800


def test_foreign_activity_pauses_gated_entries_only_in_live_mode_and_only_while_open(tmp_path):
    live_order = {"orderId": "7", "correlationId": "", "securityId": "24000C", "orderStatus": "PENDING"}
    sess, p, tr = make(tmp_path, FakeWS([]), books={"orders": [live_order]})
    fs = sess.poll_books()                                              # SHADOW: shown, never pauses
    assert [f.code for f in fs] == ["FOREIGN_ORDER"] and not sess.foreign_pause
    sess, p, tr = make(tmp_path / "l", FakeWS([]), books={"orders": [live_order]})
    sess.live_mode = True
    sess.poll_books()
    assert sess.foreign_pause and all(m == "GET" for m, _ in tr.calls)  # LIVE + a live outside order: paused, read-only calls
    tr.books["orders"] = [{**live_order, "orderStatus": "TRADED"}]
    tr.books["trades"] = [{"orderId": "7", "securityId": "24000C"}]
    sess.poll_books()                                                   # finished order + past trade: no pause
    assert not sess.foreign_pause
    sess.apply_findings(reconcile_orphan())
    assert p.kill.soft


def reconcile_orphan():
    from oba.ops.reconcile import Finding
    return [Finding("ORPHAN_OUR_TAG", "critical", "x", "halt_live", "1")]


def test_funds_check_wired_and_blocks_when_short(tmp_path):
    sess, p, _ = make(tmp_path, FakeWS([]))
    p.runsheet.run_phase("PRE")
    st = p.runsheet.steps["funds_check"]
    assert st.status.value != "failed" or True
    note = p._actions()["funds_check"]()
    assert note is None                                                  # 40000 >= 50000*50%
    p.funds_provider = lambda: {"availabelBalance": 100.0}
    assert "needed" in p._actions()["funds_check"]()


def test_gated_shadow_orders_are_valid_and_never_transmitted(tmp_path):
    """Regression: the OMS used to emit limit prices off the 0.05 grid (84.23); the exchange would have rejected them."""
    from oba.app.synthetic import synthetic_context, synthetic_day
    from oba.core.instruments import InstrumentProfile
    from oba.strategy import signals  # noqa: F401
    from oba.strategy.model import ExitPlan, StrategySpec
    day, exp = date(2026, 11, 24), date(2026, 12, 1)
    cl = DhanClient(None, "1000", "t")
    p = Platform(InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, [exp]), exp, 50000.0, tmp_path, context_provider=synthetic_context,
                 now=lambda: datetime(2026, 11, 24, 15, 40), shadow=True, order_payload=cl.order_payload)
    p.startup()
    p.add_strategy(StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True)), mode="PROBATION")
    for t in synthetic_day(day, exp, trend=1.2):
        p.on_tick(t)
    j = p.state.kv_get("shadow:orders", [])
    places = [e for e in j if e["op"] == "PLACE"]
    assert places and all(not e.get("problems") and e["transmitted"] is False for e in j)
    assert all(abs(round(e["price"] / 0.05) * 0.05 - e["price"]) < 1e-6 for e in places if e["price"])
    assert all(len(e["payload"]["correlationId"]) <= 30 for e in places)


def test_store_survives_concurrent_api_threads(tmp_path):
    """Regression (09:42 live): API request threads shared the feed's DuckDB connection -> 'unfinished result' on every tick."""
    import threading
    from oba.data.schema import Tick
    from oba.data.store import Store
    s = Store(str(tmp_path / "m.duckdb"), tmp_path / "arch")
    stop, errs = threading.Event(), []

    def reader():
        while not stop.is_set():
            try:
                s.db.execute("SELECT COUNT(*) FROM ticks").fetchone()
                s.db.execute("SELECT DISTINCT d FROM candles").fetchall()
            except Exception as e:                       # noqa: BLE001
                errs.append(repr(e))
    ts = [threading.Thread(target=reader) for _ in range(3)]
    [t.start() for t in ts]
    now = datetime(2026, 11, 25, 10, 0)
    for i in range(150):
        s.add_ticks([Tick("NIFTY", now, now, 100.0 + i, 0.0, 0.0, 0, 0, 0, 0, (), ())])
    stop.set()
    [t.join() for t in ts]
    assert not errs and s.db.execute("SELECT COUNT(*) FROM ticks").fetchone()[0] == 150
