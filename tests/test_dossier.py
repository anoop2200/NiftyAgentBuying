from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from oba.__main__ import build, run_day
from oba.api.app import AppState, create_app, hash_pin
from oba.app.synthetic import synthetic_day
from oba.engine.dossier import Dossier, Hypothetical
from oba.engine.paper import PaperPlane
from oba.exec.broker import Quote
from oba.reports import history
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec

from test_paper_plane import CONTRACT, _plane, _run

D, E = date(2026, 11, 24), date(2026, 12, 1)


def _trade_plane(post):
    p, key = _plane()
    assert _run(p, key, post)
    return p


def test_dossier_is_captured_at_trade_time():
    p = _trade_plane([105, 120, 150, 160, 160, 160, 160, 160])
    d = p.dossiers[0]
    assert d.reason == "TARGET" and d.entry_ts < d.exit_ts and d.hold_min > 0
    assert d.contract == CONTRACT and d.strike == 24500 and d.depth == 1
    assert d.risk["decision"] == "APPROVE" and d.risk["lots"] == 1 and d.risk["planned_risk"] > 0
    kinds = [o["kind"] for o in d.orders]
    assert kinds[0] == "entry_sent" and "entry_filled" in kinds and "exit_started" in kinds and kinds[-1] == "exit_filled"
    assert all(o["tag"].startswith("OBA-") and len(o["tag"]) <= 30 for o in d.orders)
    assert d.order_tags and d.order_ids
    assert d.entry_slip == pytest.approx(d.entry_px - d.entry_ref_ask)
    assert d.net == pytest.approx(p.trips[0].net) and d.r == pytest.approx(p.trips[0].r)
    assert d.stop_initial < d.entry_px < (d.target or 1e9)
    assert len(d.path) >= 1 and d.row()["moneyness"] == "ITM1"


def test_tags_distinguish_entry_from_exit_and_planned_risk_is_one_number():
    p = _trade_plane([105, 120, 150, 160, 160, 160, 160, 160])
    d = p.dossiers[0]
    tags = {o["kind"]: o["tag"] for o in d.orders if "tag" in o}
    assert tags["entry_sent"].endswith("-E") and tags["exit_started"].endswith("-X")
    assert tags["entry_sent"] != tags["exit_started"]
    # one definition of planned risk everywhere: the Risk Engine's budget (incl. slippage allowance and costs)
    assert d.planned_risk == pytest.approx(d.risk["planned_risk"]) == pytest.approx(p.trips[0].planned_risk)
    assert d.stop_initial == pytest.approx(d.entry_px - 12)          # the enforced stop, not the signal-time stop


def test_stop_trade_has_realized_vs_planned_risk_and_anomaly_logic():
    p = _trade_plane([105, 80, 70, 60, 60, 60, 60, 60])
    d = p.dossiers[0]
    assert d.reason == "STOP" and d.net < 0 and d.realized_risk == pytest.approx(-d.net)
    # synthetic gap through the stop: realized >> planned must be flagged
    d.planned_risk = d.realized_risk / 3
    assert "REALIZED_RISK_EXCEEDED_PLAN" in d.anomalies()


def test_hypothetical_outcome_for_skipped_signals():
    h = Hypothetical("s", "v", "sig", "C", "SAME_SIDE_BLOCK", "PAPER", datetime(2026, 11, 24, 10), 100.0, 88.0, 130.0, 65)
    h.update(110, datetime(2026, 11, 24, 10, 5), __import__("datetime").time(15, 15))
    assert not h.resolved
    h.update(131, datetime(2026, 11, 24, 10, 9), __import__("datetime").time(15, 15))
    assert h.resolved and h.outcome == "TARGET" and h.row()["hypothetical_pnl"] == pytest.approx(31 * 65)
    h2 = Hypothetical("s", "v", "s2", "C", "X", "PAPER", datetime(2026, 11, 24, 10), 100.0, 88.0, None, 65)
    h2.update(80, datetime(2026, 11, 24, 10, 1), __import__("datetime").time(15, 15))
    assert h2.outcome == "STOP" and h2.row()["hypothetical_pnl"] == pytest.approx(-20 * 65)


def _row(**kw):
    base = dict(id="x", plane="PAPER", strategy="a", version="v1", contract="C1", leg="CE", strike=24500, depth=1,
                moneyness="ITM1", dte=2, expiry_day=False, signal_id="s", sub_type="x", entry_ts="2026-11-24T10:05:00",
                hour=10, weekday="Tue", date="2026-11-24", net=100.0, gross=160.0, costs=60.0, r=0.5, hold_min=5.0,
                stop_distance=12.0, stop_distance_pct=8.0, entry_slip=0.5, exit_slip=0.5, mae=-3, mfe=10, deployed=16000,
                reason="TARGET", regime="RANGE", regime_conf=0.6, regime_unknown=False, trend_strength=30, vol_state="normal",
                planned_risk=900, realized_risk=0, timeouts=0, anomalies=[], tags=[], order_tags=["OBA-Pa-1-E"], order_ids=["S1"])
    base.update(kw)
    return base


ROWS = [_row(id="1"), _row(id="2", strategy="b", leg="PE", net=-200.0, r=-1.0, reason="STOP", hour=11, regime="TREND",
                           expiry_day=True, dte=0, order_tags=["OBA-Pa-9-E"], moneyness="ITM2", entry_slip=2.5),
        _row(id="3", net=0.0, r=0.0, reason="TIME_STOP", hour=14, anomalies=["X"], plane="LIVE", date="2026-11-25")]


def test_every_filter_family():
    f = lambda **p: [r["id"] for r in history.filter_rows(ROWS, p)]
    assert f(strategy="b") == ["2"] and f(leg="CE") == ["1", "3"] and f(moneyness="itm2") == ["2"]
    assert f(outcome="win") == ["1"] and f(outcome="loss") == ["2"] and f(outcome="breakeven") == ["3"]
    assert f(net_min="-50", net_max="150") == ["1", "3"] and f(r_max="-0.5") == ["2"]
    assert f(hour_min="11", hour_max="12") == ["2"] and f(reason="STOP,TARGET") == ["1", "2"]
    assert f(expiry_day="1") == ["2"] and f(dte_max="0") == ["2"] and f(regime="trend") == ["2"]
    assert f(entry_slip_min="2") == ["2"] and f(anomaly="1") == ["3"]
    assert f(date_from="2026-11-25") == ["3"] and f(plane="live") == ["3"]
    assert f(q="OBA-Pa-9") == ["2"] and f(q="c1") == ["1", "2", "3"]
    assert f(weekday="Tue", leg="PE") == ["2"]            # combined filters are ANDed
    assert f() == ["1", "2", "3"]


def test_summary_groupby_compare_and_pairing():
    s = history.summary(ROWS)
    assert s["count"] == 3 and s["net"] == -100 and s["win_rate"] == pytest.approx(1 / 3)
    assert s["profit_factor"] == pytest.approx(0.5) and s["max_drawdown"] == 200 and s["costs"] == 180
    assert history.summary([])["count"] == 0
    g = {x["key"]: x for x in history.group_by(ROWS, "strategy")}
    assert g["a"]["count"] == 2 and g["b"]["net"] == -200
    with pytest.raises(ValueError):
        history.group_by(ROWS, "net")
    c = history.compare(ROWS, {"strategy": "a"}, {"strategy": "b"})
    assert c["a"]["count"] == 2 and c["delta"]["net"] == -300
    live = _row(id="L", plane="LIVE", entry_ts="2026-11-24T10:06:00", net=60.0, entry_slip=1.5)
    pr = history.pair_live_paper([ROWS[0], live], ROWS[0])
    assert pr["other"]["id"] == "L" and pr["net_gap"] == 40 and pr["entry_slip_gap"] == -1.0
    assert history.pair_live_paper([ROWS[0]], ROWS[0]) is None


@pytest.fixture
def api(tmp_path):
    p = build(tmp_path, D, E)
    p.add_strategy(StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True)))
    run_day(p, synthetic_day(D, E, trend=1.2, minutes=375))
    st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin("1234"), platform=p)
    c = TestClient(create_app(st))
    h = {"Authorization": "Bearer " + c.post("/login", json={"pin": "1234"}).json()["token"]}
    return p, c, h


def test_api_end_to_end_dossier_filters_presets_and_persistence(api, tmp_path):
    p, c, h = api
    rows = c.get("/trades", headers=h).json()
    assert rows["summary"]["count"] == len(p.dossiers.rows()) == sum(len(pl.dossiers) for pl in p.planes.values())
    assert rows["rows"], "the synthetic day must produce at least one trade or this test proves nothing"
    if rows["rows"]:
        tid = rows["rows"][0]["id"]
        d = c.get(f"/trades/{tid}", headers=h).json()
        for k in ("regime_snapshot", "risk", "orders", "path", "underlying", "target", "paired"):
            assert k in d
        assert c.put(f"/trades/{tid}/meta", json={"notes": "gap day", "tags": ["review", "gap"]}, headers=h).json()["ok"]
        d2 = c.get(f"/trades/{tid}", headers=h).json()
        assert d2["notes"] == "gap day" and {"review", "gap"} <= set(d2["tags"])
        assert c.get("/trades?q=" + tid[:3], headers=h).status_code == 200
        assert p.audit.rows("trade.annotated")
    assert c.get("/trades/nope", headers=h).status_code == 404
    assert c.get("/trades/groupby?by=reason", headers=h).status_code == 200
    assert c.get("/trades/groupby?by=bogus", headers=h).status_code == 400
    assert c.get('/trades/compare?a={"leg":"CE"}&b={"leg":"PE"}', headers=h).status_code == 200
    assert c.put("/trades/presets/expiry", json={"expiry_day": "1"}, headers=h).json()["ok"]
    assert c.get("/trades/presets", headers=h).json()["expiry"] == {"expiry_day": "1"}
    sk = c.get("/skipped", headers=h).json()
    assert "summary" in sk and sk["summary"]["count"] == len(sk["rows"])
    # durable: a fresh store on the same file sees the same dossiers
    from oba.engine.dossier_store import DossierStore
    assert len(DossierStore(str(tmp_path / "dossiers.db")).rows()) == rows["summary"]["count"]


def test_old_flat_trade_rows_still_filter(tmp_path):
    from oba.core.audit import AuditLog
    from oba.core.settings import SettingsService
    from oba.lab.promotion import Registry
    from oba.lab.trials import TrialLedger
    from oba.ops.killswitch import KillSwitch
    from oba.ops.runsheet import default_sheet
    a = AuditLog()
    st = AppState(a, SettingsService(a), default_sheet(), Registry(a, TrialLedger()), KillSwitch(a, flatten=lambda: None),
                  hash_pin("1234"), trades=[{"plane": "LIVE", "strategy": "s", "net": 500, "r": 0.5, "reason": "TARGET"}])
    c = TestClient(create_app(st))
    h = {"Authorization": "Bearer " + c.post("/login", json={"pin": "1234"}).json()["token"]}
    assert c.get("/trades?plane=live", headers=h).json()["summary"]["count"] == 1
