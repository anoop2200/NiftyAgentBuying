"""Live session runner (shadow): real Dhan market data -> Platform (paper twins + GATED planes on the simulator).

SAFETY: this module has NO order-sending path. REST use is read-only (ReadOnlyTransport allow-list). Orders that gated planes
would place are validated/journaled by ShadowBroker and filled by the simulator. Data is recorded by the Collector either way.
The runner is I/O around pure parts (universe selection, book polling, reconcile handling) so tests drive it with fakes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import traceback
from datetime import date, datetime
from typing import Callable

from ..brokers.dhan.feed import TickAssembler, parse_packet, subscribe_messages
from ..brokers.dhan.master import NIFTY_INDEX_ID, VIX_INDEX_ID
from ..core.instruments import OptionContract
from ..ops.reconcile import reconcile

log = logging.getLogger("oba.live")


def parse_holidays(s: str) -> set[date]:
    out = set()
    for x in (s or "").split(","):
        try:
            out.add(date.fromisoformat(x.strip()))
        except ValueError:
            pass
    return out


def option_universe(contracts: list[OptionContract], expiry: date, spot: float, each_side: int, grid: int = 100):
    """Contracts of `expiry` whose strike lies within each_side grid steps of spot (on the owner's strike grid)."""
    lo, hi = spot - each_side * grid, spot + each_side * grid
    return [c for c in contracts if c.expiry == expiry and lo <= c.strike <= hi and c.strike % grid == 0]


class LiveSession:
    def __init__(self, platform, contracts: list[OptionContract], client, connect: Callable, *, read_only_books: bool = True,
                 clock: Callable[[], datetime] = datetime.now, sleep=asyncio.sleep, warm_up: bool = True, live_mode: bool = False):
        self.p, self.contracts, self.client, self.connect, self.clock, self.sleep = platform, contracts, client, connect, clock, sleep
        self.warm_up = warm_up
        self.live_mode = live_mode                # foreign-activity pausing applies in LIVE mode only (owner rule)
        self.expiry = platform.expiry
        self.sid_map: dict[str, str] = {NIFTY_INDEX_ID: platform.spot_inst}
        self.subscribed: set[str] = {NIFTY_INDEX_ID}
        for c in contracts:                                     # every contract of the expiry is mappable for payloads
            if c.expiry == self.expiry:
                platform.sid_map[c.key] = c.security_id
        self.asm = TickAssembler(self.sid_map)
        self.packets = self.bad = self.reconnects = 0
        self.foreign_pause = False
        self.findings: list = []
        self.last_poll = 0.0
        self.last_packet_at: float | None = None
        self.ws = None
        self.closed_out = False
        self.errors: list[str] = []
        self.ts_fix = 0
        self.skew = 0
        self.last_chain = 0.0
        self.connected_at = None
        self.text_frames = self.handle_errors = 0
        self.chain_ok = self.chain_fail = 0
        platform.chain_snapshot = None
        self._chain_table()

    # ---- option-chain snapshots (IV / OI / Greeks): REST poll, stored in DuckDB (P8: raw data kept)
    def _chain_table(self) -> None:
        try:
            self.p.store.db.execute("CREATE TABLE IF NOT EXISTS chain_snap(ts TIMESTAMP, expiry DATE, strike DOUBLE, right_ VARCHAR, "
                                    "ltp DOUBLE, bid DOUBLE, ask DOUBLE, iv DOUBLE, oi BIGINT, volume BIGINT, delta DOUBLE, "
                                    "theta DOUBLE, gamma DOUBLE, vega DOUBLE)")
        except Exception as e:
            self.errors.append("chain_table:" + type(e).__name__)

    def store_chain(self, snap: dict) -> int:
        rows = []
        for r in snap["rows"]:
            for side in ("CE", "PE"):
                lg = r[side]
                if lg and lg["live"]:
                    rows.append((snap["ts"], self.expiry, r["strike"], side, lg["ltp"], lg["bid"], lg["ask"], lg["iv"], lg["oi"],
                                 lg["volume"], lg["delta"], lg["theta"], lg["gamma"], lg["vega"]))
        if rows:
            self.p.store.db.executemany("INSERT INTO chain_snap VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    async def maybe_chain(self) -> None:
        if self.client is None or time.monotonic() - self.last_chain < float(self.p.settings.get("live.chain_poll_s")):
            return
        self.last_chain = time.monotonic()
        from ..brokers.dhan.chain import parse_chain
        try:
            resp = await asyncio.get_running_loop().run_in_executor(
                None, lambda: self.client.option_chain(int(NIFTY_INDEX_ID), "IDX_I", self.expiry.isoformat()))
            snap = parse_chain(resp, self.clock())
            if snap is None:
                raise ValueError("unrecognised chain shape")
            self.p.chain_snapshot = snap                      # replaced whole: the page never sees a half-written snapshot
            self.store_chain(snap)
            self.chain_ok += 1
        except Exception as e:
            self.chain_fail += 1
            self.errors.append("chain:" + type(e).__name__)
            if self.chain_fail <= 3:
                log.warning("chain poll failed: %s %s", type(e).__name__, str(e)[:200])

    # ---- universe
    def pending_subscription(self) -> list[tuple[str, str]]:
        if not self.p.spot:
            return []
        each = int(self.p.settings.get("live.strikes_each_side"))
        new = []
        universe = option_universe(self.contracts, self.expiry, self.p.spot, each)
        if getattr(self.p, "book", None) is not None:       # Strategy Book scans 50-point strikes up to ATM +- 500
            universe += option_universe(self.contracts, self.expiry, self.p.spot, 11, grid=50)
        for c in universe:
            if c.security_id not in self.subscribed:
                self.sid_map[c.security_id] = c.key
                self.subscribed.add(c.security_id)
                new.append(("NSE_FNO", c.security_id))
        return new

    # ---- read-only broker books + reconcile (shadow: any OBA- order at the broker is an anomaly)
    def poll_books(self) -> list:
        from ..brokers.dhan.books import fetch_books
        b = fetch_books(self.client)
        self.p.state.kv_set("shadow:books", {**b.summary(), "t": time.time()})
        sids = {c.security_id for c in self.contracts}
        fs = reconcile(orders=b.orders, trades=b.trades, positions=b.positions, option_sids=sids, live_mode=False)
        self.findings = fs
        self.apply_findings(fs)
        return fs

    def apply_findings(self, fs) -> None:
        if any(f.action == "halt_live" for f in fs):
            self.p.kill.trigger("soft", "reconciler", "; ".join(f.detail for f in fs if f.action == "halt_live")[:200])
        pause = self.live_mode and any(f.action == "pause_entries" for f in fs)
        if pause != self.foreign_pause:
            self.foreign_pause = pause
            for pl in self.p.planes.values():
                if pl.gate is not None:                        # only GATED planes share the real account
                    pl.halt(pause or self.p.kill.soft)
            self.p.audit.append("shadow.foreign_activity", "reconciler", {"paused": pause, "n": len(fs)})
            if self.p.notifier:
                try:
                    self.p.notifier.notify("foreign_activity", "Foreign activity on the account: gated entries paused" if pause
                                           else "Foreign activity cleared")
                except Exception:
                    pass

    # ---- feed
    async def run(self, stop_at: Callable[[datetime], bool] | None = None, max_reconnects: int = 20) -> None:
        stop_at = stop_at or (lambda now: now.time() >= self.p.profile.close_time)
        try:
            ok, why = self.p.startup()
        except Exception:
            log.error("startup failed: %s", traceback.format_exc())
            raise
        log.info("startup done; live allowed=%s %s", ok, why)
        await self.warm_up_from_history()
        monitor = asyncio.create_task(self.monitor())
        backoff = 1.0
        while not stop_at(self.clock()):
            try:
                async with self.connect() as ws:
                    self.ws = ws
                    backoff = 1.0
                    self.subscribed = {NIFTY_INDEX_ID} | {s for s in self.subscribed if s in self.sid_map}
                    first = [("IDX_I", NIFTY_INDEX_ID)] + [("NSE_FNO", s) for s in self.subscribed if s != NIFTY_INDEX_ID]
                    for m in subscribe_messages(first, "full"):
                        await ws.send(json.dumps(m))
                    # The index may only answer ticker/quote modes (UNVERIFIED which): ask for all; the assembler merges them
                    for mode in ("ticker", "quote"):
                        for m in subscribe_messages([("IDX_I", NIFTY_INDEX_ID), ("IDX_I", VIX_INDEX_ID)], mode):
                            await ws.send(json.dumps(m))
                    self.connected_at = time.monotonic()
                    log.info("feed connected; subscribed %d instruments", len(first))
                    async for raw in ws:
                        try:
                            r = await self.handle(raw, ws)
                        except Exception:
                            self.handle_errors += 1
                            if self.handle_errors <= 10 or self.handle_errors % 500 == 0:
                                log.error("packet handling failed (#%d): %s", self.handle_errors, traceback.format_exc())
                            continue                              # one bad packet must not drop the connection
                        if r == "stop" or stop_at(self.clock()):
                            break
                    if stop_at(self.clock()):
                        break
            except Exception as e:
                self.errors.append(type(e).__name__)
                log.error("feed connection error: %s", traceback.format_exc())
            self.reconnects += 1
            if self.reconnects > max_reconnects:
                self.errors.append("gave up reconnecting")
                break
            await self.sleep(backoff)
            backoff = min(backoff * 2, 30.0)
        monitor.cancel()
        self.close()

    async def warm_up_from_history(self) -> None:
        """Index history (prior 3 sessions + today so far) -> regime ready; option history -> strategy instances warm (D06).
        Failure is reported, never fatal: the regime then stays UNKNOWN until enough live bars exist."""
        if self.client is None or not self.warm_up:
            return
        from datetime import timedelta
        from ..brokers.dhan.history import DhanHistory
        days, d = [], self.clock().date()
        while len(days) < 3:
            d -= timedelta(days=1)
            if self.p.profile.is_trading_day(d):
                days.append(d)
        try:
            hist = DhanHistory(self.client, self.p.sid_map)
            rep = await self.p.backfill(hist, days, self.clock())
            if self.clock().date().isoformat() not in rep.days_loaded and self.clock().time() > self.p.profile.open_time.replace(minute=20):
                log.warning("backfill missed today's bars (%s); retrying once", hist.last_error)
                await self.sleep(3)
                rep = await self.p.backfill(hist, days, self.clock())
            if hist.last_error:
                log.warning("history errors during backfill: %s", hist.last_error)
            log.info("backfill: days=%s spot_bars_3m=%s not_warm=%d gaps=%s notes=%s", rep.days_loaded, rep.spot_bars_3m,
                     len(rep.not_warm), rep.gaps, rep.notes)
            print(f"backfill: {len(rep.days_loaded)} days, {rep.spot_bars_3m} index 3m bars, {len(rep.not_warm)} instances not warm", flush=True)
        except Exception:
            log.error("backfill failed: %s", traceback.format_exc())

    async def monitor(self) -> None:
        """Console + log heartbeat every 10 s so a silent feed is visible immediately."""
        while True:
            await asyncio.sleep(10)
            st = self.status()
            msg = (f"{self.clock():%H:%M:%S} spot={self.p.spot:.1f} packets={st['packets']} unparsed={st['unparsed']} text={self.text_frames} "
                   f"handle_err={self.handle_errors} reconnects={st['reconnects']} chain={st['chain_ok']}/{st['chain_fail']} "
                   f"errors={st['errors']}")
            log.info(msg)
            print(msg, flush=True)
            self._diag_n = getattr(self, "_diag_n", 0) + 1
            if self._diag_n % 6 == 1:                                 # once a minute: why is there (no) signal
                try:
                    dm = f"DIAG {self.p.diag()}"
                    log.info(dm)
                    print(dm, flush=True)
                except Exception:
                    log.exception("diag failed")

    async def handle(self, raw, ws) -> str | None:
        if not isinstance(raw, (bytes, bytearray)):
            self.text_frames += 1
            if self.text_frames <= 5:
                log.warning("text frame from feed (not market data): %s", str(raw)[:300])   # Dhan reports errors this way
            return None
        self.packets += 1
        if self.packets <= 3:
            log.info("raw packet #%d: %s", self.packets, bytes(raw).hex())                  # market data only: layout debugging
        pkt = parse_packet(bytes(raw), self.clock())
        if pkt is None:
            self.bad += 1
            if self.bad <= 5:
                log.warning("unparsed packet: %s", bytes(raw)[:80].hex())
            return None
        self.last_packet_at = time.monotonic()
        if pkt.get("ts") is not None and pkt["segment"] == "IDX_I":    # index ticks continuously; illiquid options show old last-trade times. timestamp offset is UNVERIFIED (V16): detect an IST-as-UTC epoch
            from datetime import timedelta
            d = (pkt["ts"] - pkt["recv"]).total_seconds()
            fix = -19800 if 19000 < d < 20600 else 19800 if -20600 < d < -19000 else 0
            if fix:
                pkt["ts"] = pkt["ts"] + timedelta(seconds=fix)
                self.ts_fix = fix
            if not fix and abs(d) > 300:
                self.skew = round(d)                          # reported in /live/status: clock or feed offset problem
        if pkt["kind"] == "disconnect":
            self.errors.append(f"feed disconnect {pkt.get('code')}")
            return "stop"
        if pkt["sid"] == VIX_INDEX_ID and pkt["segment"] == "IDX_I":      # display context only: never a tradable instrument
            v = pkt.get("ltp")
            if v and 0 < v < 200:
                self.p.vix = round(float(v), 2)
            return None
        t = self.asm.feed(pkt)
        if t is not None:
            self.p.on_tick(t)
            new = self.pending_subscription()
            if new:
                for m in subscribe_messages(new, "full"):
                    await ws.send(json.dumps(m))
        await self.maybe_poll()
        await self.maybe_chain()
        return None

    async def maybe_poll(self) -> None:
        iv = float(self.p.settings.get("live.shadow_poll_s"))
        if self.client is not None and time.monotonic() - self.last_poll >= iv:
            self.last_poll = time.monotonic()
            try:
                await asyncio.get_running_loop().run_in_executor(None, self.poll_books)
            except Exception as e:
                self.errors.append("books:" + type(e).__name__)

    def close(self) -> None:
        if not self.closed_out:
            self.closed_out = True
            try:
                self.p.close_out()
            except Exception as e:
                self.errors.append("close_out:" + type(e).__name__)

    def status(self) -> dict:
        age = None if self.last_packet_at is None else round(time.monotonic() - self.last_packet_at, 1)
        return {"packets": self.packets, "unparsed": self.bad, "reconnects": self.reconnects, "subscribed": len(self.subscribed),
                "last_packet_age_s": age, "text_frames": self.text_frames, "handle_errors": self.handle_errors, "chain_ok": self.chain_ok, "chain_fail": self.chain_fail, "ts_fix_s": self.ts_fix, "ts_skew_s": self.skew, "foreign_pause": self.foreign_pause, "live_mode": self.live_mode, "findings": [f.__dict__ for f in self.findings][:10],
                "errors": self.errors[-5:], "diag": self.p.diag()}
