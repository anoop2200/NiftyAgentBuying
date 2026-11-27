"""Action centre: owner to-dos with one-click fixes; automation only makes things safer and is audited."""
import json
import time
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from oba.__main__ import build
from oba.api import actions
from oba.api.app import AppState, create_app, hash_pin

D, E = date(2026, 11, 20), date(2026, 11, 24)


@pytest.fixture
def api(tmp_path):
    p = build(tmp_path, D, E)
    st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin("1234"), platform=p)
    c = TestClient(create_app(st))
    h = {"Authorization": "Bearer " + c.post("/login", json={"pin": "1234"}).json()["token"]}
    actions._last_tick.clear()
    return p, st, c, h


def ids(res):
    return {i["id"]: i for i in res["items"]}


def test_missing_token_and_holidays_are_flagged_with_a_way_to_fix(api):
    p, st, c, h = api
    res = c.get("/actions", headers=h).json()
    it = ids(res)
    assert it["token"]["level"] == "act" and it["token"]["actions"][0]["goto"] == "live"
    assert "holidays" in it and res["count"] >= 2 and res["by_page"]["live"] >= 1
    assert [i["level"] for i in res["items"]] == sorted((i["level"] for i in res["items"]), key=["act", "review", "info"].index)


def test_capital_is_only_ever_lowered_automatically(api):
    p, st, c, h = api
    p.state.kv_set("shadow:books", {"available_balance": 25000.4, "t": time.time(), "errors": []})
    res = c.get("/actions", headers=h).json()
    assert st.settings.get("capital.equity") == 25000.0
    assert any(x["kind"] == "capital_tightened" for x in res["handled"])
    actions._last_tick.clear()
    p.state.kv_set("shadow:books", {"available_balance": 90000.0, "t": time.time(), "errors": []})
    it = ids(c.get("/actions", headers=h).json())
    assert st.settings.get("capital.equity") == 25000.0                       # raising needs the owner
    assert it["capital"]["actions"][0]["path"] == "/settings/capital.equity"


def test_holidays_from_history_are_filled_and_a_failed_job_is_retried_once(api):
    p, st, c, h = api
    p.audit.append("history.saved", "system", {"holidays": ["2026-11-05"], "option_days": []})
    jid = p.lab.enqueue("drift", {"day": "x"})
    p.lab.claim_next()
    p.lab.fail(jid, "boom")
    c.get("/actions", headers=h)
    assert "2026-11-05" in st.settings.get("calendar.holidays")
    retry = [j for j in p.lab.jobs() if j["params"].get("retry_of") == jid]
    assert len(retry) == 1
    p.lab.claim_next()
    p.lab.fail(retry[0]["id"], "boom again")
    actions._last_tick.clear()
    res = c.get("/actions", headers=h).json()
    assert len([j for j in p.lab.jobs() if j["params"].get("retry_of")]) == 1  # never a second retry
    assert f"job:{retry[0]['id']}" in ids(res)


def test_model_candidate_needs_owner_and_rejection_is_remembered(api):
    p, st, c, h = api
    ml = p.data_dir / "ml"
    ml.mkdir(exist_ok=True)
    (ml / "meta_model.json").write_text(json.dumps({"status": "CANDIDATE", "trained_to": "2026-11-23"}))
    (ml / "meta_report.json").write_text(json.dumps({"verdict": "USEFUL", "gain_r": 0.2, "placebo_p": 0.001}))
    it = ids(c.get("/actions", headers=h).json())
    assert it["model:meta"]["level"] == "review"
    assert c.post("/models/meta/reject", headers=h).json()["ok"]
    assert "model:meta" not in ids(c.get("/actions", headers=h).json())
    assert c.post("/models/meta/approve", headers=h).json()["status"] == "APPROVED"
    assert json.loads((ml / "meta_model.json").read_text())["status"] == "APPROVED"
    assert c.post("/models/nope/approve", headers=h).status_code == 400


def test_kill_switch_and_pending_loosening_show_up(api):
    p, st, c, h = api
    st.settings.set("risk.per_trade_pct", 4.0, "owner")                       # loosening: queued for next session
    p.kill.trigger("soft", "owner", "test")
    it = ids(c.get("/actions", headers=h).json())
    assert it["kill"]["level"] == "act" and it["kill"]["actions"][0]["path"] == "/kill/reset"
    assert it["pending"]["level"] == "info" and "risk.per_trade_pct" in it["pending"]["detail"]


def test_desk_has_everything_for_one_screen(tmp_path):
    from datetime import datetime as dt
    from oba.__main__ import run_day
    from oba.api.views import _chain_levels
    from oba.app.synthetic import synthetic_day
    from oba.strategy import signals  # noqa: F401
    from oba.strategy.model import ExitPlan, StrategySpec
    p = build(tmp_path, D, E)
    p.add_strategy(StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True)))
    run_day(p, synthetic_day(D, E, trend=1.2, minutes=375))
    st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin("1234"), platform=p)
    c = TestClient(create_app(st))
    h = {"Authorization": "Bearer " + c.post("/login", json={"pin": "1234"}).json()["token"]}
    d = c.get("/desk?plane=paper", headers=h).json()
    assert d["strip"]["spot"] and d["strip"]["bars"] and d["strategies"] and d["strategies"][0]["name"] == "demo"
    assert d["totals"]["trades"] == len(d["strategies"][0]["trips"]) and "usage" in d["risk"]
    assert c.get("/desk?plane=x", headers=h).status_code == 400
    leg = lambda oi: {"oi": oi, "iv": 12.0}
    snap = {"rows": [{"strike": 23900.0, "CE": leg(10), "PE": leg(900)}, {"strike": 24000.0, "CE": leg(300), "PE": leg(400)},
                     {"strike": 24100.0, "CE": leg(800), "PE": leg(20)}]}
    lv = _chain_levels(snap, 24010)
    assert lv["call_wall"] == 24100 and lv["put_wall"] == 23900 and lv["max_pain"] == 24000 and lv["atm_iv"] == 12.0


def test_filter_state_is_announced_with_a_way_to_turn_it_off(api):
    p, st, c, h = api
    ml = p.data_dir / "ml"
    ml.mkdir(exist_ok=True)
    (ml / "filter.json").write_text(json.dumps({"active": True, "since": "2026-12-10", "reason": "shadow test passed"}))
    it = ids(c.get("/actions", headers=h).json())["ml_filter"]
    assert it["level"] == "info" and "ON" in it["title"] and it["actions"][0]["body"] == {"value": "off"}
    assert c.put("/settings/ml.filter_mode", headers=h, json={"value": "off"}).json()["result"] == "applied"
