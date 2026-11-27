from oba.brokers.dhan.books import available_balance
from oba.brokers.dhan.orderfeed import parse_update
from oba.brokers.dhan.shadow import ShadowBroker, ShadowRules
from oba.exec.broker import SimBroker
from oba.ops.reconcile import reconcile


def mk(owned=0, sids=None):
    j = []
    pay = lambda **k: {"correlationId": k["tag"], "securityId": k["security_id"], "quantity": k["qty"]}
    return ShadowBroker(SimBroker(), pay, j.append, sid_map=sids or {"C1": "111"}, owned_qty=lambda c: owned), j


def test_shadow_rejects_bad_orders_and_never_transmits():
    b, j = mk()
    assert b.place("OBA-E1", "C1", "BUY", 65, 100.05).status != "REJECTED"
    o = b.place("OBA-E2", "C1", "BUY", 70, 100.03)
    assert o.status == "REJECTED" and "QTY_NOT_LOT_MULTIPLE" in o.reason and "PRICE_OFF_TICK_GRID" in o.reason
    assert "BUY_ONLY_VIOLATION_SELL_EXCEEDS_OWNED" in b.place("OBA-X1", "C1", "SELL", 65, 100.0).reason
    assert b.place("OBA-E3", "NOPE", "BUY", 65, 100.0).status == "REJECTED"
    assert b.sent == 0 and all(e["transmitted"] is False for e in j)


def test_reconcile_flags_foreign_and_orphans():
    f = reconcile(orders=[{"orderId": "1", "correlationId": "OBA-E1", "securityId": "111"},
                          {"orderId": "2", "correlationId": "", "securityId": "111"}],
                  trades=[], positions=[], option_sids={"111"})
    assert {x.code for x in f} == {"ORPHAN_OUR_TAG", "FOREIGN_ORDER"}          # no status = unknown = treated as live
    done = reconcile(orders=[{"orderId": "3", "securityId": "111", "orderStatus": "TRADED"}],
                     trades=[{"orderId": "3", "securityId": "111"}], positions=[{"securityId": "111", "netQty": 0}], option_sids={"111"})
    assert {x.code for x in done} == {"FOREIGN_ORDER_DONE", "FOREIGN_TRADE"} and all(x.action == "none" for x in done)
    held = reconcile(orders=[], trades=[], positions=[{"securityId": "111", "netQty": 65}], option_sids={"111"})
    assert [(x.code, x.action) for x in held] == [("FOREIGN_POSITION", "pause_entries")]
    assert reconcile(orders=[], trades=[], positions=[], option_sids={"111"}) == []


def test_funds_and_orderfeed_tolerant():
    assert available_balance({"availabelBalance": 5}) == 5
    assert parse_update("garbage") is None
    u = parse_update({"Data": {"OrderNo": "9", "CorrelationId": "OBA-E1", "Status": "TRADED"}})
    assert u.ours and u.order_id == "9"
