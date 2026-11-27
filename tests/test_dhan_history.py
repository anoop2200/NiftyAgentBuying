import asyncio
from datetime import date, datetime, timedelta, timezone

from oba.brokers.dhan.client import BASE, DhanClient
from oba.brokers.dhan.history import DhanHistory, candles_from_intraday
from oba.brokers.dhan.ratelimit import RateLimiter
from oba.data.candles import CandleBuilder
from oba.data.schema import Tick

IST = timezone(timedelta(hours=5, minutes=30))
# epoch of 2026-11-23 09:15 IST: the first timestamp seen in the REAL Dhan response during the smoke test
T0 = 1795405500


def resp(n_bars=385, with_oi=True):
    r = {"open": [100.0 + i for i in range(n_bars)], "high": [101.0 + i for i in range(n_bars)],
         "low": [99.0 + i for i in range(n_bars)], "close": [100.5 + i for i in range(n_bars)],
         "volume": [10.0] * n_bars, "timestamp": [float(T0 + 60 * i) for i in range(n_bars)]}
    if with_oi:
        r["open_interest"] = [1000.0 + i for i in range(n_bars)]
    return r


def test_real_epoch_is_0915_ist_and_post_close_bars_are_dropped():
    assert datetime.fromtimestamp(T0, IST).strftime("%Y-%m-%d %H:%M") == "2026-11-23 09:15"
    cs = candles_from_intraday("X", resp(385))            # option series ran to 15:39 in the real response
    assert len(cs) == 375 and cs[0].start == datetime(2026, 11, 23, 9, 15) and cs[-1].start == datetime(2026, 11, 23, 15, 29)
    assert all(c.tf == 1 and c.closed and c.series == "trade" for c in cs) and cs[0].oi == 1000
    assert candles_from_intraday("X", resp(375, with_oi=False))[0].oi == 0     # index: no open_interest array
    assert candles_from_intraday("X", {"open": [], "timestamp": []}) == []     # empty (today, after hours) -> no bars


class Fake:
    def __init__(self):
        self.calls = []

    def request(self, method, url, headers, json=None, params=None):
        self.calls.append(json)
        d = json["fromDate"]
        return 200, (resp(375, False) if d == "2026-11-23" else {"open": [], "high": [], "low": [], "close": [], "volume": [], "timestamp": []})


def test_dhan_history_provider_uses_date_only_ranges_and_marks_missing_days():
    f = Fake()
    h = DhanHistory(DhanClient(f, "C", "T", RateLimiter(sleep=lambda s: None)), {"NIFTY-20261201-25350-CE": "47804"})
    bars = asyncio.run(h.fetch_history("NIFTY", 1, datetime(2026, 11, 23, 9, 15), datetime(2026, 11, 24, 12, 0)))
    assert len(bars) == 375 and {c.start.date() for c in bars} == {date(2026, 11, 23)}      # today (11-24) empty = a gap
    assert [c["fromDate"] for c in f.calls] == ["2026-11-23", "2026-11-24"] and "09:15" not in str(f.calls)
    assert f.calls[0]["securityId"] == "13" and f.calls[0]["exchangeSegment"] == "IDX_I" and f.calls[0]["oi"] is False
    opt = asyncio.run(h.fetch_history("NIFTY-20261201-25350-CE", 1, datetime(2026, 11, 23, 9, 15), datetime(2026, 11, 24, 0, 0)))
    assert opt and f.calls[-1]["securityId"] == "47804" and f.calls[-1]["instrument"] == "OPTIDX" and f.calls[-1]["oi"] is True
    assert asyncio.run(h.fetch_history("NIFTY-UNKNOWN-1-CE", 1, datetime(2026, 11, 23), datetime(2026, 11, 24))) == []


def test_only_1_minute_history_is_requested():
    h = DhanHistory(DhanClient(Fake(), "C", "T", RateLimiter(sleep=lambda s: None)), {})
    try:
        h.fetch_sync("NIFTY", 3, datetime(2026, 11, 23), datetime(2026, 11, 24))
        assert False
    except ValueError:
        pass


def test_candle_builder_ignores_post_close_ticks_but_keeps_session_ones():
    out = []
    cb = CandleBuilder(out.append, derived=())
    day = datetime(2026, 11, 23)
    for hh, mm in ((9, 14), (9, 15), (15, 29), (15, 30), (15, 35), (15, 39)):
        ts = day.replace(hour=hh, minute=mm, second=5)
        cb.on_tick(Tick("X", ts, ts, 100.0, 99.5, 100.5))
    cb.flush()
    starts = sorted({c.start.strftime("%H:%M") for c in out})
    assert starts == ["09:15", "15:29"]                     # 09:14 pre-open and 15:30+ post-close form no candles
