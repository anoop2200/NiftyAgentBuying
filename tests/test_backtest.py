import json
from datetime import date, datetime, time, timedelta

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from bt_helpers import fixture_bars, write_fixture_days
from oba.backtest.engine import BacktestConfig, bars_to_ticks, run_backtest
from oba.backtest.fetch import fetch_range, update_cache
from oba.backtest.screen import MIN_SCREEN_TRADES, verdict
from oba.backtest.sources import (ForeignDataError, ParquetSource, merge_day, rebuild_fixed_strikes, write_day)
from oba.brokers.dhan.client import BASE, DhanClient
from oba.brokers.dhan.history import IST
from oba.brokers.dhan.ratelimit import RateLimiter
from oba.brokers.dhan.rolling import approx_weekly_expiry, parse_rolling
from oba.data.schema import Candle
from oba.lab.automation import LabContext, LabRunner
from oba.lab.promotion import Registry
from oba.lab.store import LabStore
from oba.lab.trials import TrialLedger
from oba.core.audit import AuditLog
from oba.strategy import signals  # noqa: F401
from oba.strategy.model import ExitPlan, Signal, StrategySpec, register, spec_to_dict

EXP = date(2026, 12, 1)
DAYS = [date(2026, 11, 17), date(2026, 11, 18)]
SPEC = StrategySpec("t", "ema_vwap_cross", {"fast": 5, "slow": 13}, exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True),
                    hypothesis="trend")


def candle(inst, start, o, h, l, c, v=100, oi=1000):
    return Candle(inst, 1, start, o, h, l, c, v, oi, "trade", False, True)


# ------------------------------------------------------------------ tick synthesis
def test_ticks_are_adverse_first_with_a_spread_model_and_cumulative_volume():
    t0 = datetime(2026, 11, 17, 10, 0)
    cfg = BacktestConfig(spread_pct=1.0, min_half_spread=0.05)
    ts = bars_to_ticks("OPT", [candle("OPT", t0, 100, 130, 85, 110, v=50), candle("OPT", t0 + timedelta(minutes=1), 110, 111, 109, 110, v=30)], cfg)
    assert [t.ltp for t in ts[:4]] == [100, 85, 130, 110]                          # open, LOW, high, close: stops before targets
    assert [t.ts_exch.second for t in ts[:4]] == [5, 20, 35, 50] and all(t.ts_exch.minute == 0 for t in ts[:4])
    assert all(t.bid < t.ltp < t.ask for t in ts) and ts[0].ask - ts[0].ltp == pytest.approx(1.0)       # 1% of 100
    assert ts[3].volume == 50 and ts[7].volume == 80                                # volume lands on the closing tick, cumulative
    wide = bars_to_ticks("OPT", [candle("OPT", t0, 100, 100, 100, 100)], BacktestConfig(spread_pct=1.0, spread_mult=2.0))
    assert wide[0].ask - wide[0].ltp == pytest.approx(2.0)                          # the 2x stress run
    spot = bars_to_ticks("NIFTY", [candle("NIFTY", t0, 25000, 25010, 24990, 25005)], cfg, is_spot=True)
    assert all(t.bid == t.ask == t.ltp for t in spot)
    flat = bars_to_ticks("OPT", [candle("OPT", t0, 0.05, 0.05, 0.05, 0.05)], BacktestConfig(spread_pct=50))
    assert flat[0].bid >= 0.05                                                        # never a zero/negative bid


# ------------------------------------------------------------------ Dhan-only provenance
def test_cache_refuses_foreign_untagged_and_fixture_data_in_production(tmp_path):
    bars = fixture_bars(DAYS[0], EXP, strikes=[25000], minutes=5)
    with pytest.raises(ForeignDataError):
        write_day(tmp_path, DAYS[0], bars, "my-own-recording")                        # unknown source cannot even be written
    write_day(tmp_path, DAYS[0], bars, "test-fixture")
    with pytest.raises(ForeignDataError):
        ParquetSource(tmp_path).spot_bars(DAYS[0])                                   # production reader rejects fixtures
    assert ParquetSource(tmp_path, allow_fixture=True).spot_bars(DAYS[0])
    raw = pa.table({"inst": ["NIFTY"], "start": [datetime(2026, 11, 18, 9, 15)], "o": [1.0], "h": [1.0], "l": [1.0], "c": [1.0], "v": [1], "oi": [0]})
    pq.write_table(raw, tmp_path / "2026-11-18.parquet")                              # untagged file dropped in by hand
    with pytest.raises(ForeignDataError):
        ParquetSource(tmp_path, allow_fixture=True).spot_bars(date(2026, 11, 18))
    dh = tmp_path / "dhan"
    write_day(dh, DAYS[0], bars, "dhan-intraday")
    assert ParquetSource(dh).spot_bars(DAYS[0]) and ParquetSource(dh).coverage()["sources"] == ["dhan-intraday"]


def test_merge_day_unions_sources_and_keeps_provenance(tmp_path):
    spot = [b for b in fixture_bars(DAYS[0], EXP, strikes=[25000], minutes=5) if b.inst == "NIFTY"]
    opt = [b for b in fixture_bars(DAYS[0], EXP, strikes=[25000], minutes=5) if b.inst != "NIFTY"]
    merge_day(tmp_path, DAYS[0], spot, "dhan-intraday")
    merge_day(tmp_path, DAYS[0], opt, "dhan-rolling")
    s = ParquetSource(tmp_path)
    assert s.sources(DAYS[0]) == {"dhan-intraday", "dhan-rolling"} and s.spot_bars(DAYS[0]) and s.option_bars(DAYS[0])
    assert s.expiry_for(DAYS[0]) == EXP


# ------------------------------------------------------------------ O11: fixed strikes rebuilt from relative strikes
def test_rebuild_fixed_strikes_reindexes_by_reported_strike_and_leaves_gaps():
    e = lambda h, m: int(datetime(2026, 11, 17, h, m, tzinfo=IST).timestamp())
    atm = {"right": "CE", "timestamp": [e(9, 15), e(9, 16), e(9, 17)], "strike": [24500, 24550, 24500],
           "open": [100, 90, 104], "high": [101, 91, 105], "low": [99, 89, 103], "close": [100.5, 90.5, 104.5],
           "volume": [10, 20, 30], "oi": [1000, 2000, 3000]}
    up1 = {"right": "CE", "timestamp": [e(9, 15), e(9, 16), e(9, 17)], "strike": [24550, 24600, 24550],
           "open": [80, 70, 82], "high": [81, 71, 83], "low": [79, 69, 81], "close": [80.5, 70.5, 82.5], "volume": [1, 2, 3]}
    atm["timestamp"].append(e(15, 35)); atm["strike"].append(24500)                      # a post-close bar (Dhan runs to 15:39)
    for k_ in ("open", "high", "low", "close", "volume", "oi"):
        atm[k_].append(1)
    out = rebuild_fixed_strikes([atm, up1], approx_weekly_expiry)
    k = "NIFTY-20261117-24500-CE"                                                       # 17 Nov 2026 is a Tuesday: its own expiry
    assert [c.start.minute for c in out[k]] == [15, 17]                                 # minute 16 had no 24500 bar: a GAP, not interpolated
    assert [c.c for c in out["NIFTY-20261117-24550-CE"]] == [80.5, 90.5, 82.5] or len(out["NIFTY-20261117-24550-CE"]) == 3
    assert out[k][0].start == datetime(2026, 11, 17, 9, 15) and out[k][0].oi == 1000    # epoch -> IST naive bar start


def test_expiry_rule_tuesday_with_holiday_shift_as_seen_in_the_real_data():
    assert approx_weekly_expiry(date(2026, 11, 24)) == date(2026, 11, 24)               # Tuesday itself: that day's contract expires
    assert approx_weekly_expiry(date(2026, 11, 25)) == date(2026, 12, 1)
    assert approx_weekly_expiry(date(2025, 8, 20)) == date(2025, 8, 21)                 # Thursday era
    hol = frozenset({date(2026, 10, 20)})                                               # real: Tue 20 Oct had no data; Mon 19 Oct expired
    assert approx_weekly_expiry(date(2026, 10, 19), hol) == date(2026, 10, 19)
    assert approx_weekly_expiry(date(2026, 10, 15), hol) == date(2026, 10, 19)
    assert approx_weekly_expiry(date(2026, 10, 15)) == date(2026, 10, 20)               # without the holiday it would be Tuesday


def test_rolling_parser_reads_the_verified_one_side_shape_and_chunks_respect_the_2_day_limit():
    from oba.brokers.dhan.rolling import chunk_days
    a = {"timestamp": [1], "strike": [24500.0], "open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]}
    assert set(parse_rolling({"data": {"ce": a, "pe": None}})) == {"CE"} and set(parse_rolling({"data": {"ce": None, "pe": a}})) == {"PE"}
    assert parse_rolling({"data": {"ce": {"timestamp": [], "strike": []}, "pe": None}}) == {}      # ATM+11: empty arrays, no error
    assert parse_rolling({"data": {}}) == {} and parse_rolling({"errorCode": "DH-905"}) == {}
    d = lambda n: date(2026, 11, n)
    assert chunk_days([d(16), d(17), d(18), d(20), d(23), d(24)]) == [(d(16), d(17)), (d(18), d(18)), (d(20), d(20)), (d(23), d(24))]
    assert all((b - a_).days <= 1 for a_, b in chunk_days([d(2), d(3), d(4), d(5), d(6)]))


# ------------------------------------------------------------------ fetch from Dhan (fake transport)
def _epoch(d, h, m):
    return float(int(datetime(d.year, d.month, d.day, h, m, tzinfo=IST).timestamp()))


class FakeDhan:
    """Mimics the VERIFIED Dhan behaviour: holidays return empty arrays; rolling = one side per request, from/to inclusive,
    max 2 calendar days (else DH-905), option series include post-close bars, ATM+11 is empty."""

    def __init__(self, rolling_ok=True, holidays=(date(2026, 11, 17),)):
        self.calls, self.rolling_ok, self.holidays = [], rolling_ok, set(holidays)

    def request(self, method, url, headers, json=None, params=None):
        path = url.removeprefix(BASE)
        self.calls.append((path, json))
        trading = lambda d: d.weekday() < 5 and d not in self.holidays
        if path == "/charts/intraday":
            d = date.fromisoformat(json["fromDate"])
            if not trading(d):
                # REAL behaviour (seen for the 10 Nov 2026 holiday): to-date is inclusive, so the NEXT day's bars come back
                nxt = date.fromisoformat(json["toDate"])
                if nxt != d and trading(nxt):
                    ts = [_epoch(nxt, 9, 15) + 60 * i for i in range(10)]
                    return 200, {"open": [26000.0] * 10, "high": [26001.0] * 10, "low": [25999.0] * 10, "close": [26000.5] * 10,
                                 "volume": [1000.0] * 10, "timestamp": ts}
                return 200, {"open": [], "high": [], "low": [], "close": [], "volume": [], "timestamp": []}
            ts = [_epoch(d, 9, 15) + 60 * i for i in range(10)]
            return 200, {"open": [25000.0 + i for i in range(10)], "high": [25001.0 + i for i in range(10)], "low": [24999.0 + i for i in range(10)],
                         "close": [25000.5 + i for i in range(10)], "volume": [1000.0] * 10, "timestamp": ts}
        if path == "/charts/rollingoption":
            if not self.rolling_ok:
                return 400, {"errorCode": "DH-905"}
            a_, b_ = date.fromisoformat(json["fromDate"]), date.fromisoformat(json["toDate"])
            if (b_ - a_).days > 1:
                return 400, {"errorCode": "DH-905"}                                       # the real 2-day limit
            off = 0 if json["strike"] == "ATM" else int(json["strike"][3:])
            side = "ce" if json["drvOptionType"] == "CALL" else "pe"
            ts, strike = [], []
            for d in {a_, b_}:
                if trading(d):
                    ts += [_epoch(d, 9, 15) + 60 * i for i in range(10)] + [_epoch(d, 15, 35)]     # + a post-close bar
            ts.sort()
            n = len(ts)
            if off > 10 or not n:
                a = {"timestamp": [], "strike": [], "open": [], "high": [], "low": [], "close": [], "volume": [], "oi": []}
            else:
                a = {"timestamp": ts, "strike": [25000.0 + 50 * off] * n, "open": [100.0] * n, "high": [101.0] * n, "low": [99.0] * n,
                     "close": [100.0] * n, "volume": [10.0] * n, "oi": [500.0] * n, "iv": [14.0] * n, "spot": [25000.0] * n}
            return 200, {"data": {side: a, ("pe" if side == "ce" else "ce"): None}}
        return 404, {}


def dhan(fake):
    return DhanClient(fake, "C", "T", RateLimiter(sleep=lambda s: None))


def test_fetch_range_writes_dhan_tagged_days_resumes_and_never_invents_data(tmp_path):
    f = FakeDhan()                                                                    # Tue 17 Nov is a holiday in this fake
    r = fetch_range(dhan(f), date(2026, 11, 16), date(2026, 11, 18), tmp_path, window=1, log=lambda *_: None)
    assert r["index_days"] == ["2026-11-16", "2026-11-18"] and r["holidays"] == ["2026-11-17"] and r["option_days"] == ["2026-11-16", "2026-11-18"]
    s = ParquetSource(tmp_path)
    assert s.sources(date(2026, 11, 16)) == {"dhan-intraday", "dhan-rolling"} and s.option_bars(date(2026, 11, 16))
    assert s.expiry_for(date(2026, 11, 16)) == date(2026, 11, 16)                      # Tuesday holiday: Monday's contract is the expiry
    assert s.expiry_for(date(2026, 11, 18)) == date(2026, 11, 24)
    spans = [(date.fromisoformat(j["toDate"]) - date.fromisoformat(j["fromDate"])).days for p, j in f.calls if p == "/charts/rollingoption"]
    assert spans and max(spans) <= 1                                                   # never exceeds the real 2-day limit
    assert all(b.start.time() < time(15, 30) for bars in s.option_bars(date(2026, 11, 16)).values() for b in bars)   # post-close bars dropped
    assert {k for k in s.option_bars(date(2026, 11, 16))} == {f"NIFTY-20261116-{k}-{r_}" for k in (24950, 25000, 25050) for r_ in ("CE", "PE")}
    n = len(f.calls)
    r2 = fetch_range(dhan(f), date(2026, 11, 16), date(2026, 11, 18), tmp_path, log=lambda *_: None)
    assert r2["requested"] == 1 and r2["holidays"] == ["2026-11-17"]                   # only the holiday is retried (it has no file)
    assert len(f.calls) == n + 1                                                       # resumable: cached days are not refetched
    bad = fetch_range(dhan(FakeDhan(rolling_ok=False)), date(2026, 11, 23), date(2026, 11, 23), tmp_path / "b", window=0, log=lambda *_: None)
    assert bad["option_days"] == [] and bad["n_problems"] >= 1 and any("shape" in p or "DH-905" in p for p in bad["problems"])
    assert ParquetSource(tmp_path / "b").option_bars(date(2026, 11, 23)) == {}          # index only: a gap, nothing invented
    wk = fetch_range(dhan(f), date(2026, 11, 21), date(2026, 11, 22), tmp_path / "w", log=lambda *_: None)
    assert wk["requested"] == 0                                                       # weekends are never requested


def test_close_out_update_fetches_missing_sessions_and_retries_half_days(tmp_path):
    f = FakeDhan(holidays=())
    fetch_range(dhan(f), date(2026, 11, 16), date(2026, 11, 16), tmp_path, window=0, log=lambda *_: None)
    r = update_cache(dhan(f), tmp_path, date(2026, 11, 18), log=lambda *_: None)
    assert r["option_days"] == ["2026-11-17", "2026-11-18"] and not r["retry_later"]   # only the missing sessions
    assert update_cache(dhan(f), tmp_path, date(2026, 11, 18))["requested"] == 0       # nothing new: no calls wasted
    r = update_cache(dhan(FakeDhan(rolling_ok=False, holidays=())), tmp_path, date(2026, 11, 19), log=lambda *_: None)
    assert r["retry_later"] == ["2026-11-19"]                                           # options not out yet: no half day kept
    assert date(2026, 11, 19) not in ParquetSource(tmp_path).days()
    r = update_cache(dhan(FakeDhan(holidays=())), tmp_path, date(2026, 11, 19), log=lambda *_: None)
    assert r["option_days"] == ["2026-11-19"]                                           # retried and saved at the next close


# ------------------------------------------------------------------ engine through the real pipeline
@pytest.fixture(scope="module")
def src(tmp_path_factory):
    return write_fixture_days(tmp_path_factory.mktemp("hist"), DAYS, EXP)


@pytest.fixture(scope="module")
def result(src):
    return run_backtest(src, {"v": SPEC}, BacktestConfig())


def test_backtest_runs_the_real_pipeline_and_trades(result):
    rows = result.rows["v"]
    assert result.ticks > 10_000 and len(result.days) == 2 and rows, "the fixture must produce trades"
    for r in rows:
        assert r["costs"] > 0 and r["plane"] == "PAPER" and r["version"] == "v" and r["planned_risk"] > 0
        assert "09:30" <= r["entry_ts"][11:16] < "15:00" and r["exit_ts"][11:16] <= "15:30"      # platform window honoured
        assert r["reason"] in ("STOP", "TARGET", "SIGNAL_FLIP", "TIME_STOP", "FORCED_EXIT")
    assert result.unsettled == 0 and len(result.equity["v"]) == 2
    assert result.equity["v"][-1] == pytest.approx(50_000 + sum(r["net"] for r in rows), abs=0.01)   # equity carried day to day


def test_entries_fill_at_the_next_open_ask_never_at_the_bars_low(result):
    """Regression for a bias found on REAL data: entries used to fill ~4.8 points below the signal ask (at the bar's low)."""
    rows = result.rows["v"]
    assert rows and all(r["entry_slip"] == pytest.approx(0.0, abs=1e-9) for r in rows), [r["entry_slip"] for r in rows][:5]


def test_a_buy_in_a_dipping_bar_fills_at_the_open_not_the_dip(tmp_path):
    t0 = datetime(2026, 11, 17, 9, 15)
    bars = []
    for m in range(120):
        ts = t0 + timedelta(minutes=m)
        bars.append(candle("NIFTY", ts, 25000, 25000, 25000, 25000))
        for k in (24800, 24900, 25100, 25200):
            for r in ("CE", "PE"):
                inst = f"NIFTY-{EXP:%Y%m%d}-{k}-{r}"
                # the signal fires on the 15th 3-minute bar's close (minute 45); the NEXT minute dips hard then recovers
                bars.append(candle(inst, ts, 100, 100, 70, 100) if m == 45 else candle(inst, ts, 100, 100, 100, 100))
    write_day(tmp_path, DAYS[0], bars, "test-fixture")
    spec = StrategySpec("once", "test_once", {}, exit=ExitPlan(stop_distance=12, target_distance=30), hypothesis="forced")
    rows = run_backtest(ParquetSource(tmp_path, allow_fixture=True), {"o": spec}, BacktestConfig(near_distance=2000)).rows["o"]
    assert rows and rows[0]["entry_px"] == pytest.approx(100.25, abs=0.06)      # the open ask (100 + 0.25% half-spread), NOT ~70


def test_backtest_is_deterministic(src, result):
    again = run_backtest(src, {"v": SPEC}, BacktestConfig())
    assert [(r["entry_ts"], r["net"]) for r in again.rows["v"]] == [(r["entry_ts"], r["net"]) for r in result.rows["v"]]


def test_spread_cost_is_exact_on_flat_prices(tmp_path):
    """Strict 'wider spread = lower P&L' does not hold across a whole run (different fills change which trades happen), so test
    it where it MUST hold: flat prices, one forced trade -> the P&L difference is exactly the extra round-trip half-spreads."""
    t0 = datetime(2026, 11, 17, 9, 15)
    bars = []
    for m in range(375):
        ts = t0 + timedelta(minutes=m)
        bars.append(candle("NIFTY", ts, 25000, 25000, 25000, 25000))
        for k in (24800, 24900, 25100, 25200):
            for r in ("CE", "PE"):
                bars.append(candle(f"NIFTY-{EXP:%Y%m%d}-{k}-{r}", ts, 100, 100, 100, 100))
    write_day(tmp_path, DAYS[0], bars, "test-fixture")
    spec = StrategySpec("once", "test_once", {}, exit=ExitPlan(stop_distance=12, target_distance=30), hypothesis="forced")
    nets = {}
    for mult in (1.0, 2.0):
        res = run_backtest(ParquetSource(tmp_path, allow_fixture=True), {"o": spec}, BacktestConfig(spread_pct=0.5, spread_mult=mult, near_distance=2000))
        assert len(res.rows["o"]) == 1 and res.rows["o"][0]["reason"] == "FORCED_EXIT"       # flat market: only the 15:10 deadline exits
        nets[mult] = res.rows["o"][0]
    half1, half2 = 0.5, 1.0                                                                 # 0.5% of 100 per side, then doubled (still under the Rs3 spread limit)
    qty = nets[1.0]["qty"]
    assert nets[1.0]["entry_px"] == pytest.approx(100 + half1) and nets[2.0]["entry_px"] == pytest.approx(100 + half2)
    assert nets[1.0]["exit_px"] == pytest.approx(100 - half1) and nets[2.0]["exit_px"] == pytest.approx(100 - half2)
    assert nets[1.0]["gross"] - nets[2.0]["gross"] == pytest.approx(2 * (half2 - half1) * qty)


def test_no_look_ahead_future_bars_cannot_change_earlier_entries(tmp_path, src, result):
    """Corrupt everything after 12:00 on the last day: every entry made before 11:55 must be byte-identical."""
    d = tmp_path / "h"
    for day in DAYS:
        bars = fixture_bars(day, EXP, seed=DAYS.index(day) + 1)
        warped = [Candle(b.inst, 1, b.start, b.o * 1.4, b.h * 1.4, b.l * 0.6, b.c * 1.4, b.v, b.oi, "trade", False, True)
                  if b.start.time() >= time(12, 0) and day == DAYS[-1] else b for b in bars]   # only the FUTURE of the last
        # day is corrupted: earlier days' afternoons are legitimately the next day's warm-up history (2026-11-26)
        write_day(d, day, warped, "test-fixture")
    other = run_backtest(ParquetSource(d, allow_fixture=True), {"v": SPEC}, BacktestConfig())
    early = lambda rows: [(r["entry_ts"], r["contract"], r["entry_px"], r["signal_id"]) for r in rows if r["entry_ts"][11:16] < "11:55"]
    assert early(result.rows["v"]) == early(other.rows["v"]) and early(result.rows["v"])


@register("test_once")
class OnceBlock:
    """Fires one signal at its 15th bar. Used to force a position so the intrabar rule can be checked end to end."""
    min_bars = 3

    def __init__(self, side, **_):
        self.side, self.n, self.c = side, 0, []

    def on_bar(self, o, h, l, c, v, session, ts):
        self.n += 1
        self.c.append(c)
        return Signal(self.side, self.n, f"{self.side}-{self.n}") if self.n == 15 else None

    def exit_signal(self):
        return False

    @property
    def warm(self):
        return self.n >= self.min_bars


def test_a_bar_touching_both_stop_and_target_exits_at_the_STOP(tmp_path):
    day, t0 = DAYS[0], datetime(2026, 11, 17, 9, 15)
    bars = []
    for m in range(120):
        ts = t0 + timedelta(minutes=m)
        bars.append(candle("NIFTY", ts, 25000, 25000, 25000, 25000))
        for k in (24800, 24900, 25100, 25200):
            for r in ("CE", "PE"):
                bars.append(candle(f"NIFTY-{EXP:%Y%m%d}-{k}-{r}", ts, 100, 100, 100, 100))
    # the crafted bar for EVERY contract at 10:45: opens at 100, trades down to 85 (below any 12-point stop) AND up to 140 (above any 30-point target)
    crafted = t0 + timedelta(minutes=90)
    bars = [candle(b.inst, b.start, 100, 140, 85, 110) if b.inst != "NIFTY" and b.start == crafted else b for b in bars]
    write_day(tmp_path, day, bars, "test-fixture")
    spec = StrategySpec("once", "test_once", {}, exit=ExitPlan(stop_distance=12, target_distance=30), hypothesis="forced")
    res = run_backtest(ParquetSource(tmp_path, allow_fixture=True), {"o": spec}, BacktestConfig(near_distance=2000))
    rows = res.rows["o"]
    assert rows, "the forced signal must have produced a trade"
    assert rows[0]["reason"] == "STOP" and rows[0]["net"] < 0                          # adverse-first: never the target


# ------------------------------------------------------------------ screen verdicts
def vrows(n, edge, seed=1):
    import numpy as np
    rng = np.random.default_rng(seed)
    return [{"net": float(rng.normal(edge, 0.8)) * 900, "gross": 0.0, "costs": 60.0, "r": float(rng.normal(edge, 0.8)), "regime": "R",
             "hour": 10, "expiry_day": False, "mae": -3.0, "mfe": 8.0, "hold_min": 5.0, "entry_slip": 0.0, "exit_slip": 0.0,
             "planned_risk": 900.0, "date": "2026-11-17"} for _ in range(n)]


def test_screen_verdicts():
    tl = TrialLedger()
    assert verdict(vrows(MIN_SCREEN_TRADES - 1, 1.0), tl)["verdict"] == "INCONCLUSIVE"
    assert verdict(vrows(80, -1.0), tl)["verdict"] == "FAIL"
    assert verdict(vrows(80, 0.8), tl, vrows(80, 0.5, 2))["verdict"] == "PASS"
    assert verdict(vrows(80, 0.8), tl, vrows(80, -0.5, 3))["verdict"] == "MARGINAL"        # positive at 1x, negative at 2x spread
    assert verdict(vrows(80, 0.8), tl)["verdict"] == "PASS"


# ------------------------------------------------------------------ Lab job: resumable, screen flow, refusals
def mkctx(tmp_path, days=DAYS):
    tmp_path.mkdir(parents=True, exist_ok=True)
    audit, trials, store = AuditLog(str(tmp_path / "a.db")), TrialLedger(str(tmp_path / "t.db")), LabStore(str(tmp_path / "l.db"))
    ctx = LabContext(store, trials, Registry(audit, trials, store), audit, lambda: [])
    ctx.hist_dir, ctx.allow_fixture = str(tmp_path / "hist"), True
    if days:
        write_fixture_days(tmp_path / "hist", days, EXP)
    return ctx


def put_spec(ctx, spec, status):
    v = spec.version()
    ctx.store.save_spec(v, spec_to_dict(spec), "generator", status)
    ctx.trials.register(v, spec.name, "generator")
    return v


def test_backtest_job_screens_candidates_and_writes_a_labelled_report(tmp_path):
    ctx = mkctx(tmp_path)
    v = put_spec(ctx, SPEC, "SCREEN")
    ctx.store.enqueue("backtest", {"versions": [v], "screen": True, "stress": True})
    res = LabRunner(ctx).run(3600)[-1]
    assert res["status"] == "done" and res["result"]["days"] == 2
    rep = ctx.store.reports("backtest")[0]
    assert rep["version"] == v and rep["status"] == "SCREEN_ONLY_NOT_EVIDENCE" and rep["sources"] == ["test-fixture"]
    assert len(rep["assumptions"]) >= 6 and rep["n_days"] == 2 and len(rep["equity_curve"]) == 2
    assert ctx.store.specs(status="PAPER")[0][0] == v or ctx.store.specs(status="SCREEN_FAILED")[0][0] == v    # decided either way
    assert ctx.audit.rows("lab.screen_passed") or ctx.audit.rows("lab.screen_failed")


def test_backtest_job_resumes_day_by_day_and_gives_the_same_answer(tmp_path):
    full_ctx = mkctx(tmp_path / "full")
    v = put_spec(full_ctx, SPEC, "PAPER")
    full_ctx.store.enqueue("backtest", {"versions": [v], "stress": False})
    LabRunner(full_ctx).run(3600)
    want = full_ctx.store.reports("backtest")[0]

    ctx = mkctx(tmp_path / "res")
    put_spec(ctx, SPEC, "PAPER")
    t = [0.0]
    ctx.store.enqueue("backtest", {"versions": [v], "stress": False})
    runner = LabRunner(ctx, clock=lambda: t[0])
    import oba.backtest.engine as eng
    real = eng.run_day
    def slow(*a, **k):
        t[0] += 10
        return real(*a, **k)
    eng.run_day = slow
    try:
        first = runner.run(5)                                               # exhausted after the first (10 s) day
        assert first[-1]["status"] == "paused"
        done = ctx.store.jobs()[0]["checkpoint"]["p1"]["done"]
        assert 0 < len(done) < 2
        runner.run(10_000)
    finally:
        eng.run_day = real
    got = ctx.store.reports("backtest")[0]
    assert got["overall"]["n"] == want["overall"]["n"] and got["overall"]["net"] == pytest.approx(want["overall"]["net"])


def test_backtest_job_fails_clearly_without_data_unknown_version_or_foreign_data(tmp_path):
    ctx = mkctx(tmp_path / "a", days=[])
    v = put_spec(ctx, SPEC, "PAPER")
    j = ctx.store.enqueue("backtest", {"versions": [v]})
    LabRunner(ctx).run(60)
    assert "hist-fetch" in ctx.store.job(j)["error"]
    ctx2 = mkctx(tmp_path / "b")
    j2 = ctx2.store.enqueue("backtest", {"versions": ["nope"]})
    LabRunner(ctx2).run(60)
    assert "unknown strategy version" in ctx2.store.job(j2)["error"]
    ctx3 = mkctx(tmp_path / "c")
    ctx3.allow_fixture = False                                               # production setting: fixture data is foreign
    v3 = put_spec(ctx3, SPEC, "PAPER")
    j3 = ctx3.store.enqueue("backtest", {"versions": [v3]})
    LabRunner(ctx3).run(60)
    assert "not Dhan data" in ctx3.store.job(j3)["error"]


def test_api_queues_a_backtest_and_reports_cache_coverage_and_foreign_data(tmp_path):
    from fastapi.testclient import TestClient
    from oba.__main__ import build
    from oba.api.app import AppState, create_app, hash_pin
    p = build(tmp_path, DAYS[0], EXP)
    v = p.add_strategy(SPEC)
    st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin("1234"), platform=p)
    c = TestClient(create_app(st))
    assert c.post("/lab/backtest", json={}).status_code == 401
    h = {"Authorization": "Bearer " + c.post("/login", json={"pin": "1234"}).json()["token"]}
    assert c.post("/lab/backtest", json={"versions": []}, headers=h).status_code == 400
    assert c.post("/lab/backtest", json={"versions": ["nope"]}, headers=h).status_code == 400
    assert c.post("/lab/backtest", json={"versions": [v], "spread_pct": 99}, headers=h).status_code == 400
    r = c.post("/lab/backtest", json={"versions": [v], "date_from": "2026-11-02", "date_to": "2026-11-23"}, headers=h).json()
    assert r["queued"] and c.post("/lab/backtest", json={"versions": [v], "date_from": "2026-11-02", "date_to": "2026-11-23"}, headers=h).json()["queued"] is False
    assert c.get("/lab", headers=h).json()["hist"]["days"] == 0                       # nothing cached yet
    write_fixture_days(tmp_path / "hist", DAYS, EXP)                                  # a fixture file is NOT Dhan data...
    assert "not Dhan data" in c.get("/lab", headers=h).json()["hist"]["error"]        # ...and the UI is told so


def test_generated_candidates_wait_in_SCREEN_until_they_pass(tmp_path):
    ctx = mkctx(tmp_path)
    ctx.screen = True
    ctx.store.enqueue("generate", {"blocks": ["ema_vwap_cross"], "count": 2, "seed": 1})
    LabRunner(ctx).run(60, kinds=["generate"])
    specs = ctx.store.specs(origin="generator")
    assert len(specs) == 2 and {s for _, _, s in [(v, d, ctx.store.db.execute("SELECT status FROM specs WHERE version=?", (v,)).fetchone()[0]) for v, d, _ in specs]} == {"SCREEN"}
    assert ctx.trials.active_paper() == 0                                    # not an active paper candidate yet
    queued = [j for j in ctx.store.jobs() if j["kind"] == "backtest"]
    assert len(queued) == 1 and queued[0]["params"]["screen"] is True and len(queued[0]["params"]["versions"]) == 2


