from datetime import date, datetime, time, timedelta

from oba.core.instruments import InstrumentProfile
from oba.engine.paper import PaperPlane
from oba.exec.broker import Quote
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, StrategySpec

EXP = date(2026, 12, 1)
CONTRACT = "NIFTY-20261201-24500-CE"


def _plane(stop=12, target=30):
    prof = InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, [EXP])
    spec = StrategySpec("t", "ema_vwap_cross", {"fast": 3, "slow": 5},
                        exit=ExitPlan(stop_distance=stop, target_distance=target, bar_close_exit=True))
    p = PaperPlane(spec, prof, EXP, 50_000)
    p.runtime.ensure_instances(24_537)
    key = ("CE", 24_500.0)
    return p, key


def _closes():
    return [100.0] * 8 + [99, 98, 97, 100, 105, 110, 115]


def _run(p, key, quotes_after):
    t0 = datetime(2026, 11, 24, 10, 0)
    ts, entered = 0.0, False
    for i, c in enumerate(_closes()):
        t = t0 + timedelta(minutes=3 * i)
        p.on_quote(CONTRACT, Quote(c - 0.5, c, c), t.time(), ts)
        bar = (c, c + 1, c - 1, c, 100, "d", t)
        d = p.on_bar(key, bar, 24_537, ts)
        entered = entered or (d is not None)
        ts += 180
        if p.oms.pending or p.ledger.open:
            break
    for q in quotes_after:
        t = t + timedelta(seconds=10); ts += 10
        p.on_quote(CONTRACT, Quote(q - 0.5, q, q), t.time(), ts)
    return entered


def test_entry_then_target_exit_updates_equity_and_ledger():
    p, key = _plane()
    # entry price ~ ask at signal bar; after fill, bid rallies past target
    assert _run(p, key, [105, 120, 150, 160, 160, 160, 160, 160])
    assert p.trips, p.log
    rt = p.trips[0]
    assert rt.reason == "TARGET" and rt.gross > 0
    assert not p.ledger.open and p.acct.equity == 50_000 + rt.net and not p.acct.open_positions


def test_stop_exit_sets_cooldown_and_blocks_next_entry():
    p, key = _plane()
    assert _run(p, key, [105, 80, 70, 60, 60, 60, 60, 60])
    rt = p.trips[0]
    assert rt.reason == "STOP" and rt.net < 0
    assert p.acct.cooldown_until_ts > 0 and p.acct.consecutive_losses == 1


def test_wide_stop_is_rejected_by_sizing():
    p, key = _plane(stop=60)
    assert _run(p, key, [])
    assert p.log and p.log[-1].outcome == "REJECTED" and not p.ledger.open


def test_audit_chain_intact_after_session():
    p, key = _plane()
    _run(p, key, [105, 120, 150, 160, 160, 160, 160, 160])
    assert p.audit.verify()[0]


