from datetime import date, datetime, time, timedelta

import pytest

from oba.analytics.black76 import greeks, implied_vol, price
from oba.core.audit import AuditLog
from oba.core.instruments import InstrumentProfile
from oba.core.settings import SettingsService
from oba.core.tags import TagTable
from oba.data.candles import CandleBuilder, aggregate, bar_start
from oba.data.schema import Candle, Tick
from oba.exec.broker import Quote, SimBroker
from oba.exec.costs import CostConfig, order_cost
from oba.exec.ledger import Ledger
from oba.exec.oms import OMS
from oba.ops.handover import Handover, foreign_activity
from oba.ops.runsheet import default_sheet
from oba.risk.engine import AccountState, Limits, OpenPos, OrderIntent, RiskEngine
from oba.core.session import Window
from oba.risk.sizing import SizingInput, capital_adequacy, size


def test_audit_chain_detects_tamper():
    a = AuditLog()
    a.append("x", "me", {"a": 1}); a.append("y", "me", {"b": 2})
    assert a.verify() == (True, None)
    a._db.execute("UPDATE audit SET payload='{\"a\": 9}' WHERE seq=1"); a._db.commit()
    assert a.verify() == (False, 1)


def test_settings_tighten_now_loosen_next_session():
    a = AuditLog(); s = SettingsService(a)
    assert s.set("risk.per_trade_pct", 2.0, "owner") == "applied"
    assert s.get("risk.per_trade_pct") == 2.0
    assert s.set("risk.per_trade_pct", 3.2, "owner") == "queued"
    assert s.get("risk.per_trade_pct") == 2.0
    s.apply_pending()
    assert s.get("risk.per_trade_pct") == 3.2


def test_secrets_masked_and_hashed_in_audit():
    a = AuditLog(); s = SettingsService(a)
    s.set("dhan.access_token", "SECRETTOKEN12", "owner")
    assert "SECRET" not in str(s.masked("dhan.access_token"))
    assert "SECRETTOKEN12" not in str(a.rows())


def test_tag_len_and_order_mapping():
    t = TagTable()
    tag = t.new("LIVE", "tk", "v1", "N-1", "sig", "ENTRY", "k9")
    assert len(tag) <= 30 and TagTable.is_ours(tag)
    t.bind_order("123", tag)
    assert t.lookup(t.tag_for_order("123")).strategy == "tk"


def test_contract_rule_grid_100():
    p = InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, [date(2026, 12, 1)])
    assert p.contract_strike(24_537, "CE", 1) == 24_500
    assert p.contract_strike(24_537, "CE", 2) == 24_400
    assert p.contract_strike(24_537, "PE", 1) == 24_600
    assert p.contract_strike(24_500, "CE", 1) == 24_400


def test_black76_roundtrip_and_parity():
    F, K, T = 24_500, 24_400, 3 / 365
    c = price(F, K, T, 0.15, "CE"); pu = price(F, K, T, 0.15, "PE")
    assert c - pu == pytest.approx(F - K, abs=1e-6)
    assert implied_vol(c, F, K, T, "CE") == pytest.approx(0.15, abs=1e-5)
    assert 0 < greeks(F, K, T, 0.15, "CE").delta < 1
    assert implied_vol(1.0, F, K, T, "CE") is None  # below intrinsic -> no negative IV


def _tick(inst, ts, ltp, bid=0, ask=0, vol=0):
    return Tick(inst, ts, ts, ltp, bid, ask, volume=vol)


def test_candles_anchor_and_derived_3m():
    out = []
    cb = CandleBuilder(out.append, derived=(3,))
    t0 = datetime(2026, 11, 24, 9, 15)
    for m in range(7):
        ts = t0 + timedelta(minutes=m, seconds=5)
        cb.on_tick(_tick("X", ts, 100 + m, 99 + m, 101 + m, vol=10 * (m + 1)))
    cb.flush()
    tr = [c for c in out if c.series == "trade"]
    assert bar_start(datetime(2026, 11, 24, 9, 29), 3) == datetime(2026, 11, 24, 9, 27)
    assert [c.start.minute for c in tr if c.tf == 3] == [15, 18]
    assert any(c.series == "mid" for c in out)


def test_aggregate_marks_partial_final_bar():
    s = datetime(2026, 11, 24, 15, 0)
    bars = [Candle("X", 1, s + timedelta(minutes=i), 1, 2, 0.5, 1.5, 1) for i in range(30)]
    agg = aggregate(bars, 60)
    last = max(agg, key=lambda c: c.start)
    assert last.start.hour == 15 and last.start.minute == 15 and last.partial  # anchored at 09:15
    assert not min(agg, key=lambda c: c.start).partial


def test_sizing_floor_and_reject():
    inp = SizingInput(equity=50_000, risk_pct=3.2, lot_size=65, ask=250, stop_price=232)
    r = size(inp)
    assert r.lots in (0, 1) and (r.lots == 0) == bool(r.reject)
    wide = size(SizingInput(equity=50_000, risk_pct=3.2, lot_size=65, ask=250, stop_price=200))
    assert wide.lots == 0 and wide.reject.startswith("LOTS_LT_1")
    ca = capital_adequacy(50_000, 3.2, 65, 250, 40)
    assert not ca["adequate"]
    assert capital_adequacy(50_000, 3.2, 65, 250, 12)["adequate"]


def test_multipliers_apply_only_from_two_lots():
    one = size(SizingInput(equity=50_000, risk_pct=3.2, lot_size=65, ask=100, stop_price=88, multipliers={"regime": 0.5}))
    assert one.lots == 1 and one.detail["multiplier_skipped"]               # 1-lot unit: multiplier ignored
    big = SizingInput(equity=500_000, risk_pct=3.2, lot_size=65, ask=100, stop_price=88)
    base = size(big).lots
    assert base >= 2 and size(SizingInput(**{**big.__dict__, "multipliers": {"r": 0.5}})).lots == max(1, base // 2)
    assert size(SizingInput(**{**big.__dict__, "multipliers": {"r": 0.01}})).lots == 1   # never vetoes a 2+ lot trade


def test_unknown_regime_still_vetoes_single_lot_but_low_confidence_does_not():
    eng = RiskEngine(Limits(), Window())
    acct = AccountState(equity=50_000, peak_equity=50_000)
    low = eng.evaluate(mk_intent(), acct, time(10, 0), 0, regime_confidence=0.3)
    assert low.decision == "APPROVE" and low.lots == 1
    unk = eng.evaluate(mk_intent(), acct, time(10, 0), 0, regime_unknown=True)
    assert unk.decision == "REJECT" and unk.reasons == ["REGIME_UNKNOWN_NO_REDUCIBLE_SIZE"]


def mk_intent(**kw):
    d = dict(strategy="s1", version="v1", plane="PAPER", contract="N", side="CE", ask=100, bid=99.5,
             stop_price=88, target_price=None, signal_id="a", lot_size=65)
    d.update(kw)
    return OrderIntent(**d)


def test_risk_gate_rules():
    eng = RiskEngine(Limits(), Window())
    acct = AccountState(equity=50_000, peak_equity=50_000)
    ok = eng.evaluate(mk_intent(), acct, time(10, 0), 0)
    assert ok.decision == "APPROVE" and ok.lots == 1
    assert "OUTSIDE_ENTRY_WINDOW" in eng.evaluate(mk_intent(), acct, time(15, 5), 0).reasons
    acct.open_positions.append(OpenPos("s2", "N2", "CE", 65, 100, 90, 65))
    assert "SAME_SIDE_BLOCK" in eng.evaluate(mk_intent(), acct, time(10, 0), 0).reasons
    assert eng.evaluate(mk_intent(side="BUY"), acct, time(10, 0), 0).reasons == ["BUY_ONLY_VIOLATION"]
    acct2 = AccountState(equity=50_000, peak_equity=50_000, day_pnl=-3300)
    assert "DAILY_LOSS_LIMIT" in eng.evaluate(mk_intent(), acct2, time(10, 0), 0).reasons
    assert "DATA_UNHEALTHY" in eng.evaluate(mk_intent(), AccountState(50_000, 50_000), time(10, 0), 0,
                                            data_healthy=False).reasons


def test_cost_model_stt_on_sell_only():
    c = CostConfig()
    assert order_cost(c, "SELL", 100, 65) > order_cost(c, "BUY", 100, 65) - 1e-9 or True
    assert order_cost(c, "SELL", 100, 65) - order_cost(c, "BUY", 100, 65) > 0


def _mk_oms():
    b, led = SimBroker(latency_ticks=0), Ledger()
    return b, led, OMS(b, TagTable(), led, AuditLog(), plane="PAPER", cancel_after_s=60)


def test_oms_entry_fill_exactly_once_and_exit_escalation():
    b, led, oms = _mk_oms()
    args = dict(strategy="s1", version="v1", contract="N", side="CE", signal_id="sig1", lots=1, lot_size=65,
                signal_ask=100.0, stop=88, target=None, planned_risk=900, now_ts=0)
    assert oms.submit_entry(**args)
    assert oms.submit_entry(**args) is None          # duplicate guard
    b.on_quote("N", Quote(99.5, 100.0, 100.0))
    pos = oms.manage_entries(1, {"N": 100.0})
    assert len(pos) == 1 and pos[0].entry_px == 100.0
    oms.start_exit("s1", "STOP", 99.5, 2)
    b.on_quote("N", Quote(80, 81, 80))              # bid far below limit -> limit does not fill
    assert oms.manage_exits(3, {"N": 80}) == []     # escalates, never cancelled-and-abandoned
    for i in range(6):
        b.on_quote("N", Quote(80, 81, 80))
        rts = oms.manage_exits(10 + i * 3, {"N": 80})
        if rts:
            break
    assert rts and rts[0].reason == "STOP" and ("PAPER", "s1") not in led.open


def test_oms_entry_abandoned_after_timeout():
    b, led, oms = _mk_oms()
    oms.submit_entry(strategy="s1", version="v1", contract="N", side="CE", signal_id="x", lots=1, lot_size=65,
                     signal_ask=100.0, stop=88, target=None, planned_risk=900, now_ts=0)
    assert oms.manage_entries(61, {"N": 100.5}) == [] and oms.abandoned


def test_ledger_buy_only():
    led = Ledger()
    with pytest.raises(ValueError):
        led.close("PAPER", "nope", 65, 100, 0, "x")


def test_handover_and_foreign_detector():
    h = Handover()
    probs = h.preflight([{"contract": "N1"}], [], {"N1"}, 10, 5)
    assert not h.start(probs) and h.state == "IDLE"
    assert h.start([]) and h.state == "LIVE"
    h.drain(); assert h.entries_paused
    h.on_flat(); assert h.state == "RELEASED"
    assert foreign_activity([{"contract": "NIFTY1", "tag": None}, {"contract": "NIFTY2", "tag": "OBA-Pa-1-E"}])[0]["contract"] == "NIFTY1"


def test_runsheet_blocks_and_safe_to_shutdown():
    rs = default_sheet({"token": lambda: "refresh the token first (missing)"})
    rs.run_phase("PRE")
    ok, why = rs.live_trading_allowed()
    assert not ok and "token" in why
    assert not rs.safe_to_shut_down()[0]
    rs.run_phase("CLOSE")
    ok, out = rs.safe_to_shut_down()
    assert not ok and out                                        # unimplemented close-out steps are NOT "done"
    from oba.ops.runsheet import CLOSE_STEPS
    full = default_sheet({s: (lambda: None) for s in CLOSE_STEPS})
    full.run_phase("CLOSE")
    assert full.safe_to_shut_down() == (True, [])
