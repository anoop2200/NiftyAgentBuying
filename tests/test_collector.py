import asyncio
from datetime import date, datetime, timedelta

from oba.core.instruments import OptionContract
from oba.data.bus import InProcessBus
from oba.data.collector import Collector, T_CANDLE, T_HEALTH, T_TICK
from oba.data.replay import ReplayProvider
from oba.data.schema import Tick
from oba.data.store import Store, cutoff_date
from oba.data.subscriptions import SubscriptionManager

T0 = datetime(2026, 11, 24, 9, 15)


def mk(inst, sec, ltp, bid=None, ask=None, vol=0):
    ts = T0 + timedelta(seconds=sec)
    return Tick(inst, ts, ts, ltp, bid if bid is not None else ltp - 0.5, ask if ask is not None else ltp + 0.5, volume=vol)


def test_collector_end_to_end_replay(tmp_path):
    bus, store = InProcessBus(), Store(archive_dir=tmp_path)
    ticks_sub, candle_sub, health_sub = bus.subscribe(T_TICK), bus.subscribe(T_CANDLE), bus.subscribe(T_HEALTH)
    col = Collector(bus, store, flush_every=3)
    ticks = [mk("X", s, 100 + s / 10, vol=s) for s in range(0, 400, 20)]
    ticks.append(mk("X", 405, 100, bid=101, ask=100))      # crossed book -> quarantined
    asyncio.run(col.run(ReplayProvider(ticks), ["X"]))
    assert col.n_ticks == 20 and col.n_bad == 1
    assert store.count("ticks") == 20 and store.count("candles") > 0
    assert len(ticks_sub.drain()) == 20 and health_sub.drain()[0]["issues"] == ["CROSSED_BOOK"]
    assert any(c.tf == 3 for c in candle_sub.drain())
    assert store.candles("X", 1, "trade")[0][1] == 100.0


def test_slow_subscriber_never_blocks_feed():
    bus = InProcessBus(); s = bus.subscribe("t", maxsize=3)
    for i in range(10):
        bus.publish("t", i)
    assert s.dropped == 7 and s.drain() == [7, 8, 9]


def test_retention_archive_verifies_before_delete(tmp_path):
    st = Store(archive_dir=tmp_path)
    old = [mk("X", 0, 100)]; old[0] = Tick("X", datetime(2026, 11, 10, 10), datetime(2026, 11, 10, 10), 100, 99, 101)
    st.add_ticks(old + [mk("X", 0, 101)])
    keep = cutoff_date(date(2026, 11, 24), 7, lambda d: d.weekday() < 5)
    assert keep == date(2026, 11, 16)
    r = st.archive_older_than("ticks", keep)
    assert r == {"days": 1, "rows": 1} and st.count("ticks") == 1 and st.read_archive("ticks") == 1


def test_subscription_window_pins_and_limits():
    cs = [OptionContract(f"s{k}-{r}", "NIFTY", date(2026, 12, 1), float(k), r, 65, 0.05, 1800)
          for k in range(23_000, 26_000, 50) for r in ("CE", "PE")]
    sm = SubscriptionManager(50.0, n_each_side=2)
    sm.pin("s23000-CE")
    batches, drop = sm.recentre(24_510, cs)
    assert "s24500-CE" in batches[0] and "s23000-CE" in sm.active and len(batches[0]) <= 100
    b2, d2 = sm.recentre(24_520, cs)            # tiny move: no churn
    assert b2 == [] and d2 == []
    b3, d3 = sm.recentre(24_700, cs)            # re-centre: old window dropped, pinned kept
    assert "s23000-CE" not in d3 and d3 and sm.connections_in_use() == 1
