"""Read-only Dhan smoke test (O8 part 1). Verifies the recalled endpoint paths, field names and packet layout against
the REAL API and reports PASS / FAIL / UNVERIFIED per item with a fix hint pointing at the file to change.

SAFETY
- Read-only by construction: `ReadOnlyTransport` only allows an explicit allow-list of (method, path). Order placement,
  modification, cancellation, Super Orders, kill-switch activation and token generation are all refused in code.
- Account endpoints (profile, funds, order/trade book, positions) are reported as KEY SHAPE and COUNTS only, never values.
- The token is never printed. The feed URL (which carries it) is never logged.
"""
from __future__ import annotations

import asyncio
import json
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from .client import BASE, DhanClient, DhanError
from .feed import HDR, TickAssembler, parse_packet, subscribe_messages
from .master import DEFAULT_COLS, parse_master

ALLOW: set[tuple[str, str]] = {
    ("GET", "/profile"), ("GET", "/fundlimit"), ("GET", "/orders"), ("GET", "/trades"), ("GET", "/positions"),
    ("GET", "/killswitch"), ("POST", "/optionchain"), ("POST", "/optionchain/expirylist"), ("POST", "/charts/intraday"),
    ("POST", "/charts/rollingoption"),                    # expired-options history: a data read, no account effect
}


class ReadOnlyViolation(Exception):
    pass


class ReadOnlyTransport:
    """Wraps any transport; refuses everything that could change state at the broker."""

    def __init__(self, inner):
        self.inner = inner
        self.calls: list[tuple[str, str, int, float]] = []

    def request(self, method, url, headers, json=None, params=None):
        path = url.removeprefix(BASE).split("?")[0]
        if (method.upper(), path) not in ALLOW:
            raise ReadOnlyViolation(f"smoke test refuses {method} {path}")
        t0 = time.perf_counter()
        status, body = self.inner.request(method, url, headers, json, params)
        self.calls.append((method, path, status, (time.perf_counter() - t0) * 1000))
        return status, body


def skeleton(o: Any, depth: int = 0) -> Any:
    """Key names and types only: used for account endpoints so no private values are reported."""
    if depth > 4:
        return "…"
    if isinstance(o, dict):
        return {k: skeleton(v, depth + 1) for k, v in o.items()}
    if isinstance(o, list):
        return [skeleton(o[0], depth + 1), f"len={len(o)}"] if o else ["empty"]
    return type(o).__name__


@dataclass
class Item:
    name: str
    ref: str                          # design reference (V#, O#)
    status: str = "UNVERIFIED"        # PASS | FAIL | UNVERIFIED | SKIPPED
    detail: str = ""
    fix: str = ""
    data: Any = None


@dataclass
class Report:
    items: list[Item] = field(default_factory=list)
    started: str = ""

    def add(self, **kw) -> Item:
        it = Item(**kw)
        self.items.append(it)
        return it

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for i in self.items:
            out[i.status] = out.get(i.status, 0) + 1
        return out

    def to_json(self) -> str:
        return json.dumps({"started": self.started, "summary": self.summary(),
                           "items": [i.__dict__ for i in self.items]}, indent=1, default=str)

    def render(self) -> str:
        w = max(len(i.name) for i in self.items) if self.items else 10
        lines = [f"{i.status:<10} {i.ref:<5} {i.name:<{w}}  {i.detail}" + (f"\n{'':<17}-> {i.fix}" if i.fix and i.status != "PASS" else "")
                 for i in self.items]
        return "\n".join(lines) + f"\n\nSummary: {self.summary()}"


def _need(d: dict, keys: list[str]) -> list[str]:
    return [k for k in keys if k not in d]


def _first(d: Any, *names: str):
    for n in names:
        if isinstance(d, dict) and n in d:
            return d[n]
    return None


# --------------------------------------------------------------------------------------------- REST checks
def check_account(c: DhanClient, rep: Report, now: datetime) -> None:
    try:
        p = c.profile()
        miss = _need(p, ["tokenValidity", "dataPlan", "activeSegment"])
        rep.add(name="GET /profile fields", ref="V8", status="FAIL" if miss else "PASS",
                detail=f"missing {miss}" if miss else f"keys ok; tokenValidity format '{type(p['tokenValidity']).__name__}'",
                fix="adjust brokers/dhan/token.py validate_token()" if miss else "", data=skeleton(p))
        if not miss:
            from .token import validate_token
            v = validate_token(c, now)
            rep.add(name="validate_token() on real profile", ref="V8", status="PASS" if v.get("ok") else "FAIL",
                    detail=f"ok={v.get('ok')} expiry={v.get('expiry')} data_plan_active={v.get('data_plan_active')} warnings={v.get('warnings')}",
                    fix="expiry format may differ from %d/%m/%Y %H:%M: fix token.py" if not v.get("ok") else "")
    except DhanError as e:
        rep.add(name="GET /profile", ref="V8", status="FAIL", detail=f"HTTP {e.status}",
                fix="token invalid/expired or wrong client id: generate a fresh 24h token in the Dhan web console")
        return
    try:
        f = c.fund_limit()
        rep.add(name="GET /fundlimit shape", ref="9.4", status="PASS", detail="shape recorded (values withheld)",
                fix="", data=skeleton(f))
    except DhanError as e:
        rep.add(name="GET /fundlimit", ref="9.4", status="FAIL", detail=f"HTTP {e.status}", fix="check path/permissions")
    for name, fn, ref in (("order book", c.order_book, "V7"), ("trade book", c.trade_book, "V7"), ("positions", c.positions, "9.4")):
        try:
            rows = fn()
            rows = rows if isinstance(rows, list) else rows.get("data", [])
            item = rep.add(name=f"GET {name}", ref=ref, status="PASS", detail=f"{len(rows)} row(s) (contents withheld)",
                           data=skeleton(rows[:1]))
            if name == "order book" and rows:
                has = "correlationId" in rows[0]
                item.detail += f"; correlationId present: {has}"
                item.status = "PASS" if has else "FAIL"
                item.fix = "" if has else "tag field name differs: update OMS/LiveBroker mapping (V7)"
            if name == "trade book" and rows:
                item.detail += f"; correlationId in trade book: {'correlationId' in rows[0]} (design assumes NOT: map via order id)"
        except DhanError as e:
            rep.add(name=f"GET {name}", ref=ref, status="FAIL", detail=f"HTTP {e.status}", fix="check path/permissions")
    try:
        k = c.kill_switch_status()
        rep.add(name="GET /killswitch (status only)", ref="V5", status="PASS", detail="readable; NOT activated", data=skeleton(k))
    except DhanError as e:
        rep.add(name="GET /killswitch", ref="V5", status="FAIL", detail=f"HTTP {e.status}", fix="check path")


def check_master(csv_text: str, rep: Report, underlying: str = "NIFTY") -> dict | None:
    head = csv_text.splitlines()[0].split(",") if csv_text else []
    missing = [v for v in DEFAULT_COLS.values() if v not in head]
    rep.add(name="instrument master columns", ref="5.3", status="FAIL" if missing else "PASS",
            detail=f"missing columns {missing}" if missing else "all expected columns present",
            fix="edit DEFAULT_COLS in brokers/dhan/master.py (columns seen: " + ", ".join(head[:30]) + ")" if missing else "")
    if missing:
        return None
    rows = parse_master(csv_text, underlying)
    if not rows:
        rep.add(name=f"{underlying} option rows", ref="V10", status="FAIL", detail="none parsed",
                fix="symbol prefix / instrument name filter in parse_master() differs")
        return None
    lots = sorted({r["lot_size"] for r in rows})
    exps = sorted({r["expiry"] for r in rows})
    strikes = sorted({r["strike"] for r in rows})
    step = min((b - a for a, b in zip(strikes, strikes[1:])), default=0)
    rep.add(name=f"{underlying} contracts", ref="V10", status="PASS" if len(lots) == 1 else "FAIL",
            detail=f"{len(rows)} contracts, lot sizes {lots} (design expects 65: verify vs NSE), {len(exps)} expiries "
                   f"(next {exps[0]}), strike step {step}, freeze qty NOT in this file",
            fix="" if len(lots) == 1 else "inconsistent lot sizes: investigate", data={"lots": lots, "expiries": [str(e) for e in exps[:6]]})
    return {"rows": rows, "expiries": exps}


def check_history_today(c: DhanClient, rep: Report, today) -> None:
    """Does the broker serve TODAY's bars? Late-start backfill (5.9) depends on it. Empty after hours is inconclusive."""
    d0 = today.date() if hasattr(today, "date") else today
    try:
        r = c.intraday("13", "IDX_I", "INDEX", 1, d0.isoformat(), (d0 + timedelta(days=1)).isoformat(), False)
    except DhanError as e:
        rep.add(name="intraday history for TODAY's session", ref="5.9", status="FAIL", detail=f"HTTP {e.status}", fix="check request")
        return
    n = len(r.get("close", [])) if isinstance(r, dict) else 0
    if n:
        rep.add(name="intraday history for TODAY's session", ref="5.9", status="PASS",
                detail=f"{n} bars for the current day: late-start backfill from the broker is possible")
    else:
        rep.add(name="intraday history for TODAY's session", ref="5.9", status="UNVERIFIED",
                detail="0 bars for today (market closed or the API excludes the current day)",
                fix="re-run 09:30-15:15 IST. If still empty, a late start/crash restart CANNOT be rebuilt from Dhan: "
                    "recover from our own recorded ticks/candles and mark the gap")


def check_chain(c: DhanClient, rep: Report, expiry: str, underlying_id: int = 13) -> None:
    try:
        r = c.option_chain(underlying_id, "IDX_I", expiry)
        data = r.get("data", r)
        sample = json.dumps(r)[:600]
        has_oc = isinstance(data, dict) and "oc" in data
        rep.add(name="POST /optionchain", ref="V1", status="PASS" if has_oc else "UNVERIFIED",
                detail="'oc' chain map present" if has_oc else "response parsed but expected 'oc' not found: review sample",
                fix="" if has_oc else "map the chain response in a new parser (not built yet)", data={"sample": sample})
    except DhanError as e:
        rep.add(name="POST /optionchain", ref="V1", status="FAIL", detail=f"HTTP {e.status}: {str(e.body)[:120]}",
                fix="underlying id/segment/expiry format; Data API plan must be active (DH-902/806)")


def previous_sessions(today, n: int = 4) -> list:
    """Candidate previous trading days (weekdays; exchange holidays are unknown here, so callers try several)."""
    out, d = [], today
    while len(out) < n:
        d = d - timedelta(days=1)
        if d.weekday() < 5:
            out.append(d)
    return out


def check_history(c: DhanClient, rep: Report, sec_id: str, seg: str, instr: str, label: str, day: datetime, ref="V3",
                  oi: bool = False) -> dict | None:
    """Date-only from/to returns the whole session. An explicit '09:15:00' start DROPS the 09:15 bar (smoke finding)."""
    d0 = day.date() if hasattr(day, "date") else day
    start, end = d0.isoformat(), (d0 + timedelta(days=1)).isoformat()
    try:
        r = c.intraday(sec_id, seg, instr, 1, start, end, oi)
    except DhanError as e:
        rep.add(name=f"intraday 1-min {label}", ref=ref, status="FAIL", detail=f"HTTP {e.status}: {str(e.body)[:120]}",
                fix="date format / segment / instrument strings; for F&O contracts V3 'listed-contract history' may be unsupported")
        return None
    keys = ["open", "high", "low", "close", "volume", "timestamp"]
    miss = _need(r, keys)
    n = len(r.get("close", [])) if isinstance(r, dict) else 0
    rep.add(name=f"intraday 1-min {label}", ref=ref, status="FAIL" if miss or n == 0 else "PASS",
            detail=f"missing {miss}" if miss else f"{n} bars; has open_interest: {'open_interest' in r}; "
                   f"first ts {r['timestamp'][0] if n else '-'}",
            fix=(("V3 open question: Dhan may not serve history for listed F&O contracts. If so, option warm-up after a late "
                  "start must come from our own recorded candles, not the broker (backfill then relies on the store)")
                 if seg == "NSE_FNO" else "adapt the Candle mapping for backfill (app/backfill.py provider)")
            if miss or n == 0 else "")
    return r


# --------------------------------------------------------------------------------------------- feed capture
async def feed_capture(connect: Callable, url_safe_label: str, instruments: list[tuple[str, str]], sid_map: dict[str, str],
                       seconds: float, max_packets: int, rep: Report, mode: str = "full",
                       clock: Callable[[], datetime] = datetime.now) -> None:
    """`connect()` -> async context manager yielding a websocket (send(str), async iteration of bytes)."""
    kinds: dict[str, int] = {}
    bad = 0
    oi_t: dict[str, list[float]] = {}
    index_vol: list[int] = []
    offsets: list[float] = []
    depth_seen = False
    asm = TickAssembler(sid_map)
    n = 0
    samples: dict[str, list[str]] = {}          # raw packet hex per feed code, so a wrong layout can be fixed from ONE run
    try:
        async with connect() as ws:
            for m in subscribe_messages(instruments, mode):
                await ws.send(json.dumps(m))
            t_end = time.monotonic() + seconds

            async def reader():
                nonlocal n, bad, depth_seen
                async for raw in ws:
                    if not isinstance(raw, (bytes, bytearray)):
                        continue
                    n += 1
                    now = clock()
                    p = parse_packet(bytes(raw), now)
                    key = f"code{raw[0]}" if p is not None or len(raw) else "empty"
                    key = key if p is not None else "unparsed-" + key
                    if len(samples.setdefault(key, [])) < 3:
                        samples[key].append(bytes(raw).hex())           # market data only: no account information
                    if p is None:
                        bad += 1
                    else:
                        kinds[p["kind"]] = kinds.get(p["kind"], 0) + 1
                        if p["kind"] == "disconnect":
                            rep.add(name="feed disconnect packet", ref="V1", status="FAIL",
                                    detail=f"code {p['code']} {p.get('reason', '')}",
                                    fix="805 = connection limit: close other systems' feeds (5 per user, shared)")
                        if p["kind"] == "oi":
                            oi_t.setdefault(p["sid"], []).append(time.monotonic())
                        if p.get("segment") == "IDX_I" and "volume" in p:
                            index_vol.append(p["volume"])
                        if "ts" in p and p["ts"]:
                            offsets.append((p["ts"] - now).total_seconds())
                        if p["kind"] == "full" and any(d[1] or d[3] for d in p.get("depth", ())):
                            depth_seen = True
                    if n >= max_packets or time.monotonic() > t_end:
                        return

            try:
                await asyncio.wait_for(reader(), timeout=seconds + 5)
            except asyncio.TimeoutError:
                pass
    except Exception as e:  # connection/auth failure must be reported, not crash the whole smoke test
        rep.add(name="websocket connect", ref="V1", status="FAIL", detail=type(e).__name__ + ": " + str(e)[:100],
                fix="token/client id/Data API plan; URL format version=2&authType=2; market must be open for ticks")
        return
    rep.add(name="websocket connect + subscribe", ref="V1", status="PASS" if n else "UNVERIFIED",
            detail=f"{n} binary packets in window" if n else "connected but no packets (market closed or instruments not ticking)",
            fix="" if n else "re-run during market hours 09:15-15:30 IST")
    if not n:
        return
    rep.add(name="raw packet samples (for layout fixes)", ref="V16", status="PASS",
            detail="first 3 packets per feed code saved in the report: " + ", ".join(f"{k}x{len(v)}" for k, v in samples.items()),
            data=samples)
    rep.add(name="packet parse rate", ref="V16", status="PASS" if bad / n < 0.01 else "FAIL",
            detail=f"{n - bad}/{n} parsed; kinds {kinds}",
            fix="" if bad / n < 0.01 else "binary layout differs: adjust brokers/dhan/feed.py struct formats using a raw dump",
            data=kinds)
    rep.add(name="5-level depth in full packets", ref="V16", status="PASS" if depth_seen else "UNVERIFIED",
            detail="non-zero depth seen" if depth_seen else "no non-zero depth observed (illiquid strike or layout mismatch)")
    if index_vol:
        rep.add(name="index volume field (Nifty 50)", ref="V2/D11", status="PASS" if any(index_vol) else "PASS",
                detail=f"index packets carry volume; max seen {max(index_vol)} ({'non-zero' if any(index_vol) else 'always 0 -> treat as not real volume'})")
    else:
        rep.add(name="index volume field (Nifty 50)", ref="V2/D11", status="UNVERIFIED",
                detail="no index quote/full packet carried a volume field (ticker only?): futures volume remains the volume source")
    gaps = [b - a for ts in oi_t.values() for a, b in zip(ts, ts[1:])]
    rep.add(name="OI update cadence", ref="V16", status="PASS" if gaps else "UNVERIFIED",
            detail=f"median {statistics.median(gaps):.1f}s between OI packets (n={len(gaps)})" if gaps
            else "no separate OI packets seen in window: OI only inside full packets or too infrequent")
    if offsets:
        med = statistics.median(offsets)
        half_hours = round(med / 1800) / 2
        ok = abs(med) < 30
        rep.add(name="exchange timestamp vs local clock", ref="5.7", status="PASS" if ok else "FAIL",
                detail=f"median offset {med:+.1f}s" + ("" if ok else f" (~{half_hours:+.1f}h: LTT epoch is shifted)"),
                fix="" if ok else "fix _ts() in brokers/dhan/feed.py: epoch is probably already IST (do not add +5:30), or PC timezone is not IST")


def summarize_run(rep: Report) -> str:
    unver = [i for i in rep.items if i.status in ("FAIL", "UNVERIFIED")]
    tail = ["", "NOT TESTED HERE (need your separate go-ahead, O8): Super Order on NSE index options and its stop-leg type, "
            "MARKET-order protection, trade-book tag propagation with real orders, token re-generation behaviour (O9)."]
    return rep.render() + ("\n\nNeeds attention: " + ", ".join(i.name for i in unver) if unver else "") + "\n".join(tail)
