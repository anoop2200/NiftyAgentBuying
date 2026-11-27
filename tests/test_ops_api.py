from datetime import date, datetime

from fastapi.testclient import TestClient

from oba.alerts.telegram import Notifier, RemoteKill
from oba.api.app import AppState, create_app, hash_pin
from oba.core.audit import AuditLog
from oba.core.instruments import InstrumentProfile
from oba.core.settings import SettingsService
from oba.exec.ledger import RoundTrip
from oba.lab.promotion import Registry
from oba.lab.trials import TrialLedger
from oba.ops.killswitch import KillSwitch
from oba.ops.runsheet import default_sheet
from oba.ops.watchdog import ThinLimits, Watchdog
from oba.reports.build import CapitalTracker, daily_report, is_weekly_report_day, telegram_summary, weekly_report


def rt(strat, net, plane="LIVE", r=1.0, costs=60):
    return RoundTrip(strat, "v", plane, "C", "CE", 65, 100, 110, net + costs, costs, "TARGET", 900, -2, 5)


def test_kill_two_step_and_reset_owner_only():
    a, log = AuditLog(), []
    k = KillSwitch(a, flatten=lambda: log.append("flat"))
    code = k.arm("hard", "owner", 0)
    assert not k.confirm("bad", "owner", 1) and not k.hard
    assert not k.confirm(code, "owner", 100)                  # expired
    code = k.arm("hard", "owner", 200)
    assert k.confirm(code, "owner", 205) and k.hard and log == ["flat"]
    assert not k.reset("agent") and k.reset("owner") and not k.soft
    assert a.verify()[0]


def test_dhan_lockout_requires_owner_and_flat():
    k = KillSwitch(AuditLog(), flatten=lambda: None)
    assert k.dhan_lockout(False, True, None).startswith("denied")
    assert "flatten first" in k.dhan_lockout(True, False, None)


def test_watchdog_heartbeat_and_backstops():
    acts = []
    w = Watchdog(ThinLimits(50_000), flatten=lambda r: acts.append(("F", r)), stop_entries=lambda r: acts.append(("S", r)))
    assert Watchdog(ThinLimits(50_000), lambda r: None, lambda r: None).check(5, 1, 0) == ["HEARTBEAT_LOST_FLATTEN"]  # never seen
    w.heartbeat(0)
    assert w.check(10, 1, 0) == [] and w.check(30, 0, 0) == []        # no position -> no flatten
    assert w.check(30, 1, 0) == ["HEARTBEAT_LOST_FLATTEN"]
    assert w.check(31, 1, -3300) == ["HEARTBEAT_LOST_FLATTEN", "DAILY_LOSS_BACKSTOP_FLATTEN"]
    assert acts.count(("F", "HEARTBEAT_LOST_FLATTEN")) == 1          # fires once


def test_daily_report_sections_and_capital():
    cap = CapitalTracker(50_000)
    cap.sample(datetime(2026, 11, 24, 10), 16_000, 1500, 1); cap.sample(datetime(2026, 11, 24, 11), 0, 0, 0)
    skipped = [{"strategy": "s", "plane": "LIVE", "reason": "SAME_SIDE_BLOCK"}, {"strategy": "s", "plane": "LIVE", "reason": "X"}]
    rep = daily_report(date(2026, 11, 24), [rt("s", 500)], [rt("s", 800, "PAPER"), rt("p", -300, "PAPER")], skipped, cap)
    assert rep["live"]["total"]["net"] == 500 and rep["paper"]["total"]["trades"] == 2
    assert rep["live_vs_paper"]["s"]["pnl_gap"] == 300 and rep["live_vs_paper"]["s"]["gate_skipped_live"] == 1
    assert rep["capital"]["live"]["peak_premium_pct"] == 32 and rep["capital"]["live"]["time_in_market_pct"] == 50
    assert "LIVE net" in telegram_summary(rep)


def test_weekly_trigger_follows_calendar():
    p = InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, [date(2026, 12, 1)])      # holiday-shifted expiry
    assert is_weekly_report_day(date(2026, 12, 1), p) and not is_weekly_report_day(date(2026, 12, 3), p)
    w = weekly_report(date(2026, 12, 1), p, {date(2026, 11, 26): [rt("s", 100)], date(2026, 12, 1): [rt("s", -50)]},
                      date(2026, 11, 24))
    assert w["expiry_day"]["net"] == -50 and w["other_days"]["net"] == 100 and w["max_drawdown"] == 50


def test_notifier_and_remote_kill():
    sent = []
    n = Notifier(lambda t: sent.append(t) or True)
    assert n.notify("fill", "x") and not n.notify("secret_event", "y")
    assert not Notifier(lambda t: 1 / 0).notify("fill", "x")                     # failure swallowed
    codes = []
    rk = RemoteKill("42", arm=lambda: "abc123", confirm=lambda c: c == "abc123", enabled=True)
    assert rk.handle("99", "/kill") == ""                                        # wrong chat ignored
    assert "CONFIRM abc123" in rk.handle("42", "/kill") and rk.handle("42", "CONFIRM abc123") == "Kill triggered."
    assert RemoteKill("42", lambda: "x", lambda c: True).handle("42", "/kill") == ""   # disabled by default


def make_state():
    a = AuditLog(); tl = TrialLedger()
    return AppState(a, SettingsService(a), default_sheet(), Registry(a, tl), KillSwitch(a, flatten=lambda: None),
                    hash_pin("1234"), trades=[{"plane": "LIVE", "strategy": "s", "net": 500, "r": 0.5, "reason": "TARGET"},
                                              {"plane": "PAPER", "strategy": "s", "net": -200, "r": -0.2, "reason": "STOP"}])


def login(c, pin="1234"):
    r = c.post("/login", json={"pin": pin})
    return {"Authorization": "Bearer " + r.json()["token"]} if r.status_code == 200 else None


def test_api_auth_and_flows():
    st = make_state(); c = TestClient(create_app(st))
    assert c.get("/home").status_code == 401
    h = login(c)
    home = c.get("/home", headers=h).json()
    assert home["banner"] == "PAPER" and not home["safe_to_shut_down"] and "live_blocked_because" in home
    st.settings.set("dhan.access_token", "SECRETTOKEN99", "owner")
    assert "SECRETTOKEN99" not in c.get("/settings", headers=h).text                # masked
    assert c.put("/settings/risk.per_trade_pct", json={"value": 9.0}, headers=h).json()["result"] == "queued"   # loosening queued
    code = c.post("/kill/arm", json={"kind": "hard"}, headers=h).json()["code"]
    assert c.post("/kill/confirm", json={"code": "zzzzzz"}, headers=h).status_code == 400
    assert c.post("/kill/confirm", json={"code": code}, headers=h).json()["hard"] is True
    t = c.get("/trades?plane=live", headers=h).json()
    assert t["summary"]["count"] == 1 and t["summary"]["net"] == 500
    assert c.get("/trades?outcome=loss", headers=h).json()["summary"]["count"] == 1
    assert c.get("/audit/verify", headers=h).json()["ok"]


def test_api_login_lockout_and_owner_approvals():
    st = make_state(); c = TestClient(create_app(st))
    for _ in range(5):
        assert c.post("/login", json={"pin": "bad"}).status_code == 401
    assert c.post("/login", json={"pin": "1234"}).status_code == 429               # locked
    st2 = make_state(); c2 = TestClient(create_app(st2)); h = login(c2)
    st2.registry.mode["v1"] = "PROPOSED"
    assert c2.get("/approvals", headers=h).json() == {"v1": "PROPOSED"}
    assert c2.post("/approvals/v1/approve", headers=h).json()["ok"] and st2.registry.mode["v1"] == "PROBATION"
