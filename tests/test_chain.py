import asyncio

from oba.api import views
from oba.brokers.dhan.chain import parse_chain, pcr
from test_live import FakeWS, make

CHAIN = {"data": {"last_price": 24012.5, "oc": {
    "24000.000000": {"ce": {"greeks": {"delta": 0.52, "theta": -9, "gamma": 0.001, "vega": 11}, "implied_volatility": 13.2,
                            "last_price": 150.1, "oi": 1000, "previous_oi": 900, "volume": 50, "top_bid_price": 150.0,
                            "top_ask_price": 150.2, "security_id": 1},
                     "pe": {"greeks": {"delta": -0.48}, "implied_volatility": 13.5, "last_price": 140.0, "oi": 2000, "volume": 60,
                            "top_bid_price": 139.9, "top_ask_price": 140.1, "security_id": 2}},
    "17350.000000": {"ce": {"last_price": 5358.2, "oi": 0, "volume": 0, "implied_volatility": 0}, "pe": {"last_price": 0.05}}}}}


def test_chain_snapshot_parsed_stored_and_served(tmp_path):
    snap = parse_chain(CHAIN)
    assert snap["spot"] == 24012.5 and [r["strike"] for r in snap["rows"]] == [17350.0, 24000.0] and pcr(snap) == 2.0
    assert parse_chain({"oops": 1}) is None
    sess, p, tr = make(tmp_path, FakeWS([]), books={"optionchain": CHAIN})
    asyncio.run(sess.maybe_chain())
    assert sess.chain_ok == 1 and p.chain_snapshot is not None
    assert p.store.db.execute("SELECT COUNT(*) FROM chain_snap").fetchone()[0] == 2     # the dead 17350 legs are not stored
    v = views.chain(p)
    row = next(r for r in v["rows"] if r["strike"] == 24000)
    assert row["CE"]["iv"] == 13.2 and row["PE"]["oi"] == 2000 and v["pcr"] == 2.0 and v["atm"] == 24000
    assert all(r["strike"] != 17350 for r in v["rows"])
