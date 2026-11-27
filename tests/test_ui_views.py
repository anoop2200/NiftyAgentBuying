from datetime import date

from fastapi.testclient import TestClient

from oba.__main__ import build, run_day
from oba.api.app import AppState, create_app, hash_pin
from oba.app.synthetic import synthetic_day
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec

D, E = date(2026, 11, 24), date(2026, 12, 1)


def _login(c):
    return {"Authorization": "Bearer " + c.post("/login", json={"pin": "1234"}).json()["token"]}


def test_ui_read_models_from_platform(tmp_path):
    p = build(tmp_path, D, E)
    p.add_strategy(StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                exit=ExitPlan(stop_distance=12, target_distance=30)))
    run_day(p, synthetic_day(D, E))
    st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin("1234"), platform=p)
    c = TestClient(create_app(st)); h = _login(c)
    m = c.get("/market", headers=h).json()
    assert m["regime"] and "T" in m["dims"] and m["bars"]
    ch = c.get("/chain", headers=h).json()
    assert ch["rows"] and any(r["atm"] for r in ch["rows"])
    assert c.get("/paper", headers=h).json()[0]["name"] == "demo"
    r = c.get("/risk", headers=h).json()
    assert r["limits"]["per_trade_pct"] == 3.2 and "usage" in r
    assert c.get("/lab", headers=h).json()["trials"] == 1
    s = c.get("/system", headers=h).json()
    assert s["audit_ok"] and s["runsheet"]
    assert "paper" in c.get("/reports/daily", headers=h).json()


def test_platform_endpoints_503_without_platform():
    from oba.core.audit import AuditLog
    from oba.core.settings import SettingsService
    from oba.lab.promotion import Registry
    from oba.lab.trials import TrialLedger
    from oba.ops.killswitch import KillSwitch
    from oba.ops.runsheet import default_sheet
    a = AuditLog()
    st = AppState(a, SettingsService(a), default_sheet(), Registry(a, TrialLedger()), KillSwitch(a, flatten=lambda: None),
                  hash_pin("1234"))
    c = TestClient(create_app(st))
    assert c.get("/market", headers=_login(c)).status_code == 503
