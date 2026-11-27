from datetime import date, datetime, time, timedelta

import pytest

from oba.__main__ import build
from oba.core.audit import AuditLog
from oba.core.instruments import InstrumentProfile
from oba.core.tags import TagTable
from oba.engine.paper import PaperPlane, PendingSignal
from oba.engine.state import StateStore
from oba.exec.broker import Quote
from oba.exec.ledger import RoundTrip
from oba.reports.gate_replay import portfolio_replay
from oba.risk.engine import AccountState, Limits
from oba.risk.gate import PortfolioGate, priority_key
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec
from oba.strategy.runtime import Candidate

from test_paper_plane import CONTRACT, _run

EXP = date(2026, 12, 1)
TODAY = date(2026, 11, 24)
SPEC = StrategySpec("t", "ema_vwap_cross", {"fast": 3, "slow": 5}, exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True))


def mkplane(tmp_path, spec=SPEC, mode="PAPER", limits=None, plane_name="PAPER", state=True, equity=50_000.0):
    prof = InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, [EXP])
    st = StateStore(str(tmp_path / "state.db")) if state else None
    p = PaperPlane(spec, prof, EXP, equity, limits=limits, mode=mode, plane_name=plane_name, state=st,
                   tags_path=str(tmp_path / "tags.db") if state else ":memory:", audit=AuditLog(str(tmp_path / "a.db")) if state else None)
    p.runtime.ensure_instances(24_537)
    return p, ("CE", 24_500.0)


# ------------------------------------------------------------------ state store: day and week roll-over
def test_account_rolls_daily_fields_on_a_new_day_and_weekly_on_a_new_week():
    s = StateStore()
    acct = {"equity": 48_000.0, "peak": 52_000.0, "week_pnl": -2_000.0, "day_pnl": -1_300.0, "consecutive_losses": 2,
            "cooldown_until_ts": 99999.0, "strategy_loss_today": {"t": 1300.0}, "drawdown_paused": False}
    s.save_account("k", acct, date(2026, 11, 24))                                  # a Tuesday
    same = s.load_account("k", date(2026, 11, 24))
    assert same["day_pnl"] == -1_300.0 and same["cooldown_until_ts"] == 99999.0 and same["week_pnl"] == -2_000.0
    nxt = s.load_account("k", date(2026, 11, 25))                                  # Wednesday, same week
    assert nxt["day_pnl"] == 0 and nxt["strategy_loss_today"] == {} and nxt["cooldown_until_ts"] == 0
    assert nxt["week_pnl"] == -2_000.0 and nxt["equity"] == 48_000.0 and nxt["peak"] == 52_000.0 and nxt["consecutive_losses"] == 2
    mon = s.load_account("k", date(2026, 11, 30))                                  # next ISO week
    assert mon["week_pnl"] == 0 and mon["equity"] == 48_000.0 and mon["peak"] == 52_000.0
    assert s.load_account("missing", date(2026, 11, 24)) is None


# ------------------------------------------------------------------ restart: account, position, intents, tags
def test_account_and_cooldown_survive_a_restart(tmp_path):
    a, key = mkplane(tmp_path)
    assert _run(a, key, [105, 80, 70, 60, 60, 60, 60, 60])                        # a losing STOP trade
    assert a.trips and a.trips[0].net < 0
    b, _ = mkplane(tmp_path)                                                       # "restart": new objects, same state files
    assert b.acct.equity == 50_000.0                                               # before restore: knows nothing
    DAY0 = date(1970, 1, 1)                                                        # the scenario helper uses tiny epoch timestamps
    out = b.restore(DAY0)
    assert out["account"] and b.acct.equity == pytest.approx(a.acct.equity) and b.acct.equity < 50_000
    assert b.acct.consecutive_losses == 1 and b.acct.cooldown_until_ts == pytest.approx(a.acct.cooldown_until_ts)
    assert b.acct.day_pnl == pytest.approx(a.acct.day_pnl) and b.acct.peak_equity == 50_000.0
    c, _ = mkplane(tmp_path)
    c.restore(DAY0 + timedelta(days=1))                                            # next day: cooldown and day loss reset, equity kept
    assert c.acct.equity == pytest.approx(a.acct.equity) and c.acct.cooldown_until_ts == 0 and c.acct.day_pnl == 0


def test_open_position_is_readopted_and_its_dossier_and_ids_continue(tmp_path):
    a, key = mkplane(tmp_path)
    assert _run(a, key, [105])                                                     # entered and still holding
    assert a.ledger.open and a._open is not None
    entry, stop = a.ledger.open[("PAPER", "t")].entry_px, a.managed.stop
    first_id = a._open.id
    b, _ = mkplane(tmp_path)                                                       # crash and restart
    out = b.restore(TODAY)
    pos = b.ledger.open[("PAPER", "t")]
    assert out["position"] and pos.entry_px == entry and b.managed.stop == pytest.approx(stop) and pos.qty == 65
    assert [o.owner for o in b.acct.open_positions] == [b.runtime.version]
    assert b._open.id == first_id and [e["kind"] for e in b._open.orders][:2] == ["entry_sent", "entry_filled"]   # history kept
    # the restored position is managed again: a collapse through the stop closes it and completes the SAME dossier
    t0 = datetime(2026, 11, 24, 12, 0)
    b.on_quote(CONTRACT, Quote(60, 60.5, 60), t0.time(), t0.timestamp())
    for i in range(1, 8):
        b.on_quote(CONTRACT, Quote(60, 60.5, 60), (t0 + timedelta(seconds=10 * i)).time(), t0.timestamp() + 10 * i)
    assert b.trips and b.trips[0].reason == "STOP" and not b.ledger.open
    d = b.dossiers[0]
    kinds = [e["kind"] for e in d.orders]
    assert d.id == first_id and kinds[0] == "entry_sent" and "entry_filled" in kinds and "exit_started" in kinds and kinds[-1] == "exit_filled"
    assert b.state.load_position(b.key) is None and b.state.load_open_dossier(b.key) is None   # cleared once closed
    assert b._next_seq() == 2                                                      # numbering continues: no overwrite of dossier 0001


def test_an_entry_sent_before_a_crash_is_abandoned_and_can_never_be_sent_twice(tmp_path):
    a, key = mkplane(tmp_path)
    assert _run(a, key, [])                                                        # signal approved, order pending, no fill yet
    (ikey, st), = a.oms.pending.items()
    b, _ = mkplane(tmp_path)
    out = b.restore(TODAY)
    assert out["abandoned_entries"] == 1 and not b.oms.pending and not b.ledger.open
    assert b.state.intents("", "ABANDONED_RESTART")[0][0] == ikey
    again = b.oms.submit_entry(strategy="t", version=b.runtime.version, contract=st.contract, side=st.side,
                               signal_id=ikey.split(":", 3)[3], lots=1, lot_size=65, signal_ask=st.signal_ask,
                               stop=st.stop, target=st.target, planned_risk=1000, now_ts=st.started_ts)
    assert again is None                                                           # exactly-once across restarts (P10)


def test_intent_key_includes_the_date_so_tomorrows_signal_is_not_blocked(tmp_path):
    a, key = mkplane(tmp_path)
    kw = dict(strategy="t", version=a.runtime.version, contract=CONTRACT, side="CE", signal_id="same-id", lots=1, lot_size=65,
              signal_ask=100.0, stop=88.0, target=130.0, planned_risk=1000.0)
    t1 = datetime(2026, 11, 24, 10, 0).timestamp()
    assert a.oms.submit_entry(**kw, now_ts=t1) and a.oms.submit_entry(**kw, now_ts=t1 + 5) is None
    assert a.oms.submit_entry(**kw, now_ts=t1 + 86_400)                            # same id on the next day: allowed


def test_order_tags_stay_unique_across_a_restart(tmp_path):
    t1 = TagTable(str(tmp_path / "tags.db"))
    first = {t1.new("PAPER", "s", "v", "c", f"sig{i}", "ENTRY", "a") for i in range(5)}
    t2 = TagTable(str(tmp_path / "tags.db"))                                       # restarted process
    second = {t2.new("PAPER", "s", "v", "c", f"sig{i}", "ENTRY", "a") for i in range(5)}
    assert len(first | second) == 10 and all(len(t) <= 30 for t in first | second)


# ------------------------------------------------------------------ Portfolio Gate
def cand(side, contract):
    return Candidate(side, 1, 24_500.0, contract, f"sig-{contract}", "x", 1.0, "r")


def ps_for(plane, side, ask=100.0, ts=1000.0):
    contract = f"NIFTY-20261201-24500-{side}"
    from oba.risk.engine import OrderIntent
    it = OrderIntent(plane.spec.name, plane.runtime.version, plane.plane_name, contract, side, ask, ask - 0.5, ask - 12, ask + 30,
                     f"sig-{contract}-{plane.spec.name}", 65, 1800, None, 1.0, "", mode=plane.mode, evidence_score=plane.evidence_score, ts=ts)
    return PendingSignal(cand(side, contract), it, Quote(ask - 0.5, ask, ask), ts, time(10, 30), True, False, 1.0, False, {})


def gated(tmp_path, names, limits=None, modes=None, equity=50_000.0):
    gate = PortfolioGate(AccountState(equity=equity, peak_equity=equity))
    planes = []
    for i, n in enumerate(names):
        spec = StrategySpec(n, "ema_vwap_cross", {"fast": 3 + i, "slow": 8 + i}, exit=ExitPlan(stop_distance=12, target_distance=30), hypothesis=n)
        p, _ = mkplane(tmp_path / n, spec, (modes or ["FULL"] * len(names))[i], limits, "GATED", state=False)
        gate.register(p)
        planes.append(p)
    return gate, planes


def test_gated_planes_share_one_account_and_see_each_others_pending_entries(tmp_path):
    gate, (p1, p2) = gated(tmp_path, ["a", "b"])
    assert p1.acct is p2.acct is gate.acct
    d1 = p1.decide_phase(ps_for(p1, "CE"))
    assert d1.decision == "APPROVE" and p1.oms.pending                              # sent, NOT yet filled
    d2 = p2.decide_phase(ps_for(p2, "CE"))
    assert d2.decision == "REJECT" and "SAME_SIDE_BLOCK" in d2.reasons               # blocked by the other strategy's PENDING entry
    d3 = p2.decide_phase(ps_for(p2, "PE"))
    assert d3.decision == "APPROVE"                                                  # opposite side is allowed within the cap


def test_each_gate_limit_binds_across_strategies(tmp_path):
    cases = [("MAX_CONCURRENT", Limits(max_concurrent=1)), ("AGGREGATE_OPEN_RISK", Limits(aggregate_open_risk_pct=2.5)),
             ("LOTS_LT_1:deployment", Limits(premium_deployed_pct=15.0))]
    for reason, lim in cases:
        gate, (p1, p2) = gated(tmp_path / reason.replace(":", "_"), ["a", "b"], lim)
        assert p1.decide_phase(ps_for(p1, "CE")).decision == "APPROVE"
        d = p2.decide_phase(ps_for(p2, "PE"))
        assert d.decision == "REJECT" and reason in d.reasons, (reason, d.reasons)


def test_a_loss_in_one_gated_strategy_stops_the_others_but_not_an_ungated_paper_plane(tmp_path):
    gate, (p1, p2) = gated(tmp_path, ["a", "b"])
    twin, _ = mkplane(tmp_path / "twin", SPEC, "PAPER", state=False)                # paper twin: its OWN virtual equity
    p1._on_closed(RoundTrip("a", "v", "GATED", "C", "CE", 65, 100, 50, -3250, 60, "STOP", 1100, -50, 0), 1000.0)
    assert gate.acct.day_pnl == pytest.approx(-3250 - 60 + 0) or gate.acct.day_pnl < -3200
    d = p2.decide_phase(ps_for(p2, "PE", ts=2000.0))
    assert d.decision == "REJECT" and "DAILY_LOSS_LIMIT" in d.reasons                # shared daily loss limit
    assert twin.acct.day_pnl == 0 and twin.decide_phase(ps_for(twin, "CE", ts=2000.0)).decision == "APPROVE"


def test_halting_one_gated_plane_does_not_halt_the_others(tmp_path):
    gate, (p1, p2) = gated(tmp_path, ["a", "b"])
    p1.halt(True)
    assert p1.decide_phase(ps_for(p1, "CE")).reasons == ["KILL_SOFT_STOP"]
    assert not gate.acct.soft_stop and p2.decide_phase(ps_for(p2, "CE")).decision == "APPROVE"


def test_priority_key_orders_full_then_probation_then_evidence_then_first_signal():
    from oba.risk.engine import OrderIntent
    mk = lambda mode, ev, ts: OrderIntent("s", "v", "G", "c", "CE", 100, 99.5, 88, None, "id", 65, mode=mode, evidence_score=ev, ts=ts)
    order = sorted([mk("PROBATION", 9.0, 1), mk("FULL", 0.1, 5), mk("FULL", 0.5, 9), mk("FULL", 0.5, 2)], key=priority_key)
    assert [(i.mode, i.evidence_score, i.ts) for i in order] == [("FULL", 0.5, 2), ("FULL", 0.5, 9), ("FULL", 0.1, 5), ("PROBATION", 9.0, 1)]


def test_platform_arbitrates_simultaneous_signals_by_priority_and_waits_for_the_second_to_pass(tmp_path):
    p = build(tmp_path, TODAY, EXP, clock=lambda: datetime(2026, 11, 24, 10, 30))
    lim = Limits(max_concurrent=1)
    v_prob = p.add_strategy(StrategySpec("prob", "ema_vwap_cross", {"fast": 3, "slow": 6}, exit=ExitPlan(stop_distance=12, target_distance=30), hypothesis="p"), mode="PROBATION")
    v_full = p.add_strategy(StrategySpec("full", "ema_vwap_cross", {"fast": 4, "slow": 7}, exit=ExitPlan(stop_distance=12, target_distance=30), hypothesis="f"), mode="FULL")
    prob, full = p.planes[v_prob + "@gate"], p.planes[v_full + "@gate"]
    assert prob.gate is p.gate and full.gate is p.gate and v_prob in p.planes and v_full in p.planes   # paper twins exist too
    assert p.planes[v_full].gate is None and p.planes[v_full].acct is not p.gate.acct               # twin: own virtual equity
    prob.risk.limits = full.risk.limits = lim
    ts = datetime(2026, 11, 24, 10, 30, 5).timestamp()
    p._gate_q.append((prob, ps_for(prob, "CE", ts=ts)))                              # the weaker one ARRIVED first
    p._gate_q.append((full, ps_for(full, "PE", ts=ts + 0.2)))
    p._flush_gate(ts + 0.5)
    assert len(p._gate_q) == 2 and not prob.oms.pending and not full.oms.pending     # same second: still waiting
    p._flush_gate(ts + 1.5)
    assert full.oms.pending and not prob.oms.pending and not p._gate_q               # FULL wins although it arrived later
    assert any(s["reason"] == "MAX_CONCURRENT" and s["plane"] == "GATED" for s in p.skipped)


def test_promoted_version_gets_a_gated_plane_next_to_its_paper_twin_and_state_persists(tmp_path):
    p = build(tmp_path, TODAY, EXP, clock=lambda: datetime(2026, 11, 24, 10, 30))
    v = p.add_strategy(SPEC)
    p.registry.mode[v] = "PROBATION"                                                 # the owner approved the promotion
    p.apply_registry_state()
    assert v + "@gate" in p.planes and v in p.planes and p.planes[v + "@gate"].plane_name == "GATED"
    g = p.planes[v + "@gate"]
    g._on_closed(RoundTrip("t", v, "GATED", "C", "CE", 65, 100, 90, -650, 60, "STOP", 1100, -10, 0), datetime(2026, 11, 24, 11, 0).timestamp())
    eq = p.gate.acct.equity
    assert eq == pytest.approx(50_000 - 710) and p.planes[v].acct.equity == 50_000   # twin untouched
    p.store.db.close()
    q = build(tmp_path, TODAY, EXP, clock=lambda: datetime(2026, 11, 24, 12, 0))      # restart on the same data directory
    assert q.gate.acct.equity == pytest.approx(eq) and q.gate.acct.consecutive_losses == 1


def test_a_hard_kill_survives_a_restart_until_the_owner_resets_it(tmp_path):
    p = build(tmp_path, TODAY, EXP)
    v = p.add_strategy(SPEC)
    p.startup()
    p.kill.trigger("hard", "owner", "test")
    p.store.db.close()
    q = build(tmp_path, TODAY, EXP)
    assert q.kill.hard and q.kill.soft
    q.add_strategy(SPEC); q.startup()
    assert q.planes[v].acct.soft_stop                                                # halted again at startup
    assert q.kill.reset("agent") is False and q.kill.hard
    assert q.kill.reset("owner") and not q.kill.hard
    q.store.db.close()
    assert not build(tmp_path, TODAY, EXP).kill.hard                                 # the reset persisted too


# ------------------------------------------------------------------ end to end: crash in the middle of a session
def test_crash_with_an_open_position_then_restart_resumes_and_finishes_the_day(tmp_path):
    from oba.app.synthetic import synthetic_day
    ticks = synthetic_day(TODAY, EXP, trend=1.2, minutes=375)
    clock = lambda: datetime(2026, 11, 24, 15, 40)
    a = build(tmp_path, TODAY, EXP, clock=clock)
    v = a.add_strategy(StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                    exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True)))
    a.startup()
    n = 0
    for t in ticks:                                                    # run until a position is open, then "crash" right there
        a.on_tick(t); n += 1
        if a.planes[v].ledger.open:
            break
    plane_a = a.planes[v]
    assert plane_a.ledger.open, "the synthetic session must produce an entry before the end"
    held = dict(plane_a.ledger.open)[("PAPER", "demo")]
    first_id, eq_before = plane_a._open.id, plane_a.acct.equity
    stop_before = plane_a.managed.stop
    ids_a = {r["id"] for r in a.dossiers.rows()}
    a.collector.flush(); a.store.db.close()                            # the process dies: nothing else is saved

    b = build(tmp_path, TODAY, EXP, clock=clock)                       # same data directory
    b.add_strategy(StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True)))
    b.startup()
    plane_b = b.planes[v]
    assert plane_b.acct.equity == pytest.approx(eq_before)             # equity not reset to the configured value
    adopted = plane_b.ledger.open[("PAPER", "demo")]
    assert adopted.contract == held.contract and adopted.qty == held.qty and adopted.entry_px == held.entry_px
    assert plane_b.managed.stop == pytest.approx(stop_before) and plane_b._open.id == first_id
    assert b.spot_bars, "regime history must be rebuilt from the candles stored before the crash"
    for t in ticks[n:]:                                                # the rest of the session
        b.on_tick(t)
    safe, outstanding = b.close_out()
    assert safe, outstanding
    assert not plane_b.ledger.open                                     # the adopted position was managed to its exit
    rows = b.dossiers.rows()
    assert len({r["id"] for r in rows}) == len(rows)                   # no dossier overwritten by the restart
    done = [r for r in rows if r["id"] == first_id]
    assert done and done[0]["exit_ts"] and done[0]["entry_ts"] and done[0]["reason"]
    kinds = [o["kind"] for o in b.dossiers.get(first_id)["orders"]]
    assert kinds[0] == "entry_sent" and kinds[-1] == "exit_filled"     # one continuous order history across the crash
    assert b.audit.verify()[0] and b.audit.rows("state.position_readopted")


# ------------------------------------------------------------------ combined portfolio under the Gate (report)
def row(i, entry, exit_, leg, net, risk=1100.0, dep=6600.0, strat="s"):
    return {"id": f"r{i}", "strategy": strat, "leg": leg, "entry_ts": f"2026-11-24T{entry}:00", "exit_ts": f"2026-11-24T{exit_}:00",
            "net": net, "planned_risk": risk, "deployed": dep}


def test_gate_replay_admits_in_time_order_and_measures_the_cost_of_the_limits():
    rows = [row(1, "10:00", "10:30", "CE", 500), row(2, "10:05", "10:20", "CE", 900),      # same side while #1 is open -> skipped
            row(3, "10:10", "10:25", "PE", -300), row(4, "10:12", "10:40", "PE", 200),     # PE while #3 open -> skipped
            row(5, "11:00", "11:20", "CE", 100)]
    r = portfolio_replay(rows, 50_000)
    assert r["trades"] == 5 and r["admitted"] == 3 and r["skipped"] == 2 and r["skipped_by_reason"]["SAME_SIDE_BLOCK"] == 2
    assert r["net_all_paper"] == 1400 and r["net_under_gate"] == 300 and r["cost_of_limits"] == 1100
    assert r["peak_deployed"] == 13_200 and r["peak_deployed_pct"] == pytest.approx(26.4)
    tight = portfolio_replay([row(1, "10:00", "10:30", "CE", 1), row(2, "10:05", "10:30", "PE", 1)], 50_000, Limits(max_concurrent=1))
    assert tight["skipped_by_reason"] == {"MAX_CONCURRENT": 1}
    risky = portfolio_replay([row(1, "10:00", "10:30", "CE", 1, risk=2000), row(2, "10:05", "10:30", "PE", 1, risk=2000)], 50_000)
    assert risky["skipped_by_reason"] == {"AGGREGATE_OPEN_RISK": 1}                           # 4000 > 6.4% of 50k = 3200
    loss = portfolio_replay([row(1, "10:00", "10:10", "CE", -3500), row(2, "10:30", "10:40", "PE", 100)], 50_000)
    assert loss["skipped_by_reason"] == {"DAILY_LOSS_LIMIT": 1}                               # shared daily loss limit after the first
    assert portfolio_replay([], 50_000)["admitted"] == 0

