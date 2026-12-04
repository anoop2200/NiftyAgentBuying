"""Platform: wires every component into one running system (3.2). Paper plane always on; live is OFF unless the owner
enabled it AND the Run Sheet allows it (the live wiring is intentionally not part of this module until live tests O8).

Flow: ticks -> Collector -> bus(candle) -> strategy instances -> risk -> OMS/SimBroker -> ledger -> reports.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

import numpy as np

from ..alerts.telegram import Notifier
from ..core.audit import AuditLog
from ..core.instruments import InstrumentProfile
from ..core.session import Window
from ..core.secretbox import default_box
from ..core.settings import SettingsService
from ..data.bus import InProcessBus
from ..data.collector import T_CANDLE, Collector
from ..data.schema import Candle, Tick
from ..data.store import RETENTION_TRADING_DAYS, Store, cutoff_date
from ..engine.dossier_store import DossierStore
from ..engine.paper import PaperPlane
from ..engine.state import StateStore
from ..risk.engine import AccountState
from ..risk.gate import GATED_MODES, PortfolioGate, priority_key
from ..exec.broker import Quote
from ..exec.costs import CostConfig
from ..features.catalogue import Bars, FeatureInput
from ..lab.automation import LabContext, LabRunner, plan_after_close
from ..lab.promotion import Registry
from ..lab.store import LabStore
from ..strategy.model import spec_from_dict, spec_to_dict
from ..lab.trials import TrialLedger
from ..ops.killswitch import KillSwitch
from ..ops.runsheet import RunSheet, default_sheet, token_check
from ..ops.watchdog import ThinLimits, Watchdog
from ..regime.engine import RegimeEngine, Snapshot
from ..reports.build import CapitalTracker, daily_report, telegram_summary
from ..reports.gate_replay import portfolio_replay
from ..risk.engine import Limits
from ..strategy.model import StrategySpec


MAX_CONCURRENT_CANDIDATES = 15          # design D42: up to 10-15 generator candidates in paper at once


@dataclass
class Platform:
    profile: InstrumentProfile
    expiry: date
    equity: float
    data_dir: Path
    spot_inst: str = "NIFTY"
    context_provider: Callable[[datetime], dict] | None = None      # vix_hist/chain/breadth/... when available
    notifier: Notifier | None = None
    now: Callable[[], datetime] = datetime.now
    regime_veto: bool = True          # False only for historical screening, where VIX/breadth/chain history is absent
    arrival_fill: bool = False  # True only for bar-built backtests (see SimBroker)
    shadow: bool = False        # gated planes validate + journal the exact Dhan payload (never transmitted)
    order_payload: Callable | None = None       # DhanClient.order_payload (pure body builder)
    sid_map: dict = field(default_factory=dict)  # contract key -> Dhan security id (filled by the live session)
    chain_snapshot: dict | None = None                 # latest parsed /optionchain (live session)
    prior_bars: Callable[[str, int], list] | None = None   # (contract, tf) -> earlier sessions' bars (backtest warm-up)
    funds_provider: Callable[[], dict] | None = None   # read-only GET /fundlimit (live session only)

    def __post_init__(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.audit = AuditLog(str(self.data_dir / "audit.db"))
        self.settings = SettingsService(self.audit, str(self.data_dir / "settings.db"), default_box())  # DPAPI-encrypted secrets
        if self.notifier is None and self.settings.get("telegram.enabled"):
            tok, chat = self.settings.get("telegram.bot_token"), self.settings.get("telegram.chat_id")
            if tok and chat:                                  # opt-in only; never enabled by import alone
                from ..alerts.telegram import Notifier, httpx_post, make_sender
                self.notifier = Notifier(make_sender(tok, chat, httpx_post))
        self.report_sender = None                             # the 15:30 P&L report has its own switch (telegram.daily_report)
        if self.settings.get("telegram.daily_report"):
            tok, chat = self.settings.get("telegram.bot_token"), self.settings.get("telegram.chat_id")
            if tok and chat:
                from ..alerts.telegram import httpx_post, make_sender
                self.report_sender = make_sender(tok, chat, httpx_post)
        self.trials = TrialLedger(str(self.data_dir / "trials.db"))
        self.lab = LabStore(str(self.data_dir / "lab.db"))               # shared with the separate Lab worker process
        self.registry = Registry(self.audit, self.trials, self.lab)       # strategy modes now survive restarts
        self.bus = InProcessBus()
        self.store = Store(str(self.data_dir / "market.duckdb"), self.data_dir / "archive")
        self.dossiers = DossierStore(str(self.data_dir / "dossiers.db"))
        self.lab_ctx = LabContext(self.lab, self.trials, self.registry, self.audit, self.dossiers.rows, self.equity,
                                  self.settings.get("risk.per_trade_pct"), self.profile.lot_size, self._local_router(),
                                  self.history_days, self.history_rows)
        self.lab_ctx.hist_dir = str(self.data_dir / "hist")
        from ..ml.live_score import LiveScorer
        self.ml_scorer = LiveScorer(self.data_dir / "ml")                # shadow only: never read by the decision path
        self.ml_last: list[dict] = []
        self.book = None                                                  # Strategy Book paper engine (enable_book)
        self.lab_ctx.screen = bool(self.settings.get("lab.screen_candidates"))
        self.runner = LabRunner(self.lab_ctx)
        self.collector = Collector(self.bus, self.store)
        self.candle_sub = self.bus.subscribe(T_CANDLE, 100_000)
        self.window = Window.from_settings(self.settings)
        self.limits = Limits.from_settings(self.settings)
        self.costs = CostConfig.from_settings(self.settings)
        self.planes: dict[str, PaperPlane] = {}
        self.runsheet: RunSheet = default_sheet(self._actions())
        self.state = StateStore(str(self.data_dir / "state.db"))          # durable account/position/intent/kill state
        self.gate = PortfolioGate(AccountState(equity=self.equity, peak_equity=self.equity), self.state)
        self.gate.restore(self.now().date())
        self._gate_q: list = []                                           # simultaneous signals awaiting arbitration
        self.kill = KillSwitch(self.audit, flatten=self._flatten_all, cancel_entries=lambda: self._halt_all(),
                               persist=lambda s: self.state.kv_set("kill", s))
        self.kill.load(self.state.kv_get("kill"))                         # a hard stop survives a restart until the owner resets
        self.watchdog = Watchdog(ThinLimits(self.equity), self._wd_flatten, lambda r: self._halt_all())
        self.regime = RegimeEngine(self.spot_inst)
        self.snapshot: Snapshot | None = None
        self.spot = 0.0
        self.spot_bars: list[Candle] = []
        self.capital = CapitalTracker(self.equity)
        self.skipped: list[dict] = []
        self._ts = 0.0
        self._started = False

    # ------------------------------------------------------------------ strategies
    def _make_plane(self, spec: StrategySpec, mode: str = "PAPER") -> str:
        """PAPER planes have their own virtual equity (the always-on paper twin). PROBATION/FULL planes are GATED: they share
        ONE account under the Portfolio Gate. A promoted version therefore has BOTH a paper twin and a gated plane."""
        gated = mode in GATED_MODES
        plane = PaperPlane(spec, self.profile, self.expiry, self.equity, limits=self.limits, window=self.window,
                           costs=self.costs, audit=self.audit, mode=mode, arrival_fill=self.arrival_fill,
                           plane_name="GATED" if gated else "PAPER", state=self.state,
                           tags_path=str(self.data_dir / "tags.db"))
        v = plane.runtime.version
        if gated:
            if self.shadow and self.order_payload is not None:
                self._shadowize(plane)
            self.gate.register(plane)                       # shared account REPLACES the plane's own; restored once by the gate
        self.planes[v + "@gate" if gated else v] = plane
        self.registry.add(v)
        plane.restore(self.now().date())                    # re-adopt account/position after a restart (5.9)
        return v

    def _shadowize(self, plane: PaperPlane) -> None:
        """Route a gated plane's orders through the ShadowBroker: validated + journaled, filled by the simulator, never sent."""
        from ..brokers.dhan.shadow import ShadowBroker, ShadowRules, journal_to_state

        def owned(contract: str) -> int:
            return sum(p.qty for p in plane.ledger.open.values() if p.contract == contract)
        rules = ShadowRules(lot_size=self.profile.lot_size, tick=self.profile.tick_size,
                            freeze_qty=int(self.settings.get("instrument.freeze_qty")))
        sb = ShadowBroker(plane.broker, self.order_payload, journal_to_state(self.state), sid_map=self.sid_map, rules=rules,
                          owned_qty=owned)
        plane.broker = sb
        plane.oms.b = sb
        plane.oms.round_prices, plane.oms.tick = True, self.profile.tick_size

    def ensure_gated_plane(self, version: str) -> bool:
        """A version the owner promoted (PROBATION/FULL) gets a gated plane next to its paper twin. Until the live broker
        path exists this plane runs on the simulator and is labelled GATED, never LIVE."""
        if version + "@gate" in self.planes:
            return False
        d = self.lab.get_spec(version)
        if d is None:
            return False
        self._make_plane(spec_from_dict(d), self.registry.mode.get(version))
        return True

    def add_strategy(self, spec: StrategySpec, mode: str = "PAPER") -> str:
        v = self._make_plane(spec, "PAPER")                 # every strategy ALWAYS has its paper twin (3.3, D39)
        if mode in GATED_MODES:
            self._make_plane(spec, mode)                    # plus a gated plane when it trades under the portfolio gate
            self.registry.mode[v] = mode
        self.trials.register(v, spec.name, "owner", spec.hypothesis)
        self.lab.save_spec(v, spec_to_dict(spec), "owner")                # specs persist so they reload next session
        self.audit.append("strategy.registered", "owner", {"name": spec.name, "version": v})
        return v

    def load_candidates(self) -> list[str]:
        """Lab-created (generator/tuner) PAPER candidates become paper twins at session start, up to the 15 cap (D42)."""
        added = []
        if not self.settings.get("lab.paper_strategies"):
            return added                                       # owner turned the Lab's paper strategies off (Strategy Book only)
        for v, d, origin in self.lab.specs(status="PAPER"):
            if v in self.planes or self.registry.mode.get(v) not in (None, "PAPER"):
                continue
            if origin != "owner" and sum(1 for pv in self.planes if self.registry.mode.get(pv) == "PAPER") >= MAX_CONCURRENT_CANDIDATES:
                break
            self._make_plane(spec_from_dict(d))
            added.append(v)
        return added

    def apply_registry_state(self) -> None:
        """Eliminated/paused strategies stop entering (safety direction). A kill switch also keeps entries halted."""
        self.registry.reload()
        for v in [v for v, m in self.registry.mode.items() if m in GATED_MODES]:
            self.ensure_gated_plane(v)                       # promoted versions trade under the gate, next to the paper twin
        ev = self.lab.latest_evidence()
        for p in self.planes.values():
            v = p.runtime.version
            p.halt(self.kill.soft or self.registry.mode.get(v) in ("ELIMINATED", "PAUSED"))
            if p.gate is not None:                           # a promoted version still halts its gated plane if later demoted
                p.mode = self.registry.mode.get(v, p.mode)
            p.evidence_score = float((ev.get(v) or {}).get("ci_lo", 0.0) or 0.0)    # arbitration key when limits bind

    # ------------------------------------------------------------------ Lab (deferrable research, 12.1)
    def _local_router(self):
        """Local Ollama ONLY. Remote providers are never wired here, so strategy/trade data cannot leave this PC (V14)."""
        if not self.settings.get("lab.llm_enabled"):
            return None                                   # opt-in; also keeps tests and demos from calling a real model
        try:
            from ..lab.llm import LLMRouter
            from ..lab.providers import httpx_json_post, ollama_provider
            return LLMRouter({"ollama": ollama_provider(self.settings.get("ollama.base_url"), self.settings.get("ollama.model"),
                                                        httpx_json_post)}, {"sensitive": "ollama", "nonsensitive": "ollama"})
        except Exception:
            return None

    def history_days(self) -> int:
        try:
            return self.store.one("SELECT COUNT(DISTINCT d) FROM candles WHERE inst=? AND tf=1", [self.spot_inst])[0]
        except Exception:
            return 0

    def history_rows(self) -> int:
        try:
            return self.store.one("SELECT COUNT(*) FROM candles WHERE inst=? AND tf=1", [self.spot_inst])[0]
        except Exception:
            return 0

    def research_budget(self) -> float:
        """Small time slices during market hours (research caps), generous outside them or in research mode."""
        t = self.now().time()
        in_market = self.profile.is_trading_day(self.now().date()) and self.profile.open_time <= t < self.profile.close_time \
            and not self.runsheet.research_mode
        return float(self.settings.get("lab.market_hours_budget_s" if in_market else "lab.offhours_budget_s"))

    def _research_job(self, kind: str, params: dict | None = None) -> str | None:
        jid = self.lab.enqueue(kind, params or {"day": self.now().date().isoformat()}, priority=2)
        res = self.runner.run(self.research_budget(), kinds=[kind])
        bad = [r for r in res if r.get("status") in ("failed", "paused")]
        return f"{kind}: {bad[0]['status']}" if bad else None

    def run_research(self) -> None:
        """Run the deferrable research steps now (the Run Sheet shows each one). Usually done by `lab-worker` instead."""
        self.runsheet.run_phase("RESEARCH")
        self.apply_registry_state()

    # ------------------------------------------------------------------ run sheet (P14: dependency order)
    def _actions(self) -> dict[str, Callable[[], str | None]]:
        def token():
            if not self.settings.get("mode.live_enabled"):
                return None                                  # paper-only run needs no broker token
            return token_check(self.settings.get("dhan.access_token"), self.settings.get("dhan.token_expiry"),
                               self.now().isoformat())
        def funds():
            from ..brokers.dhan.books import available_balance
            try:
                bal = available_balance(self.funds_provider())
            except Exception as e:
                return f"funds unreadable: {type(e).__name__}"
            need = self.equity * float(self.settings.get("risk.premium_deployed_pct")) / 100.0
            if bal is None:
                return "available balance missing from /fundlimit"
            return None if bal >= need else f"available Rs {bal:,.0f} < Rs {need:,.0f} needed (equity x deployed %)"

        return {
            **({"funds_check": funds} if self.funds_provider is not None else {}),
            "token": token,
            "instrument_master": lambda: None if self.profile.lot_size > 0 and self.profile.expiries else "no instrument master",
            "calendar_check": lambda: None if self.profile.is_trading_day(self.now().date()) else "not a trading day",
            "health_checks": lambda: self.settings.broker_deadline_warning(),
            "confirm_flat": lambda: None if all(p.is_flat() for p in self.planes.values()) else "positions still open",
            "reconcile": self._reconcile,
            "close_ledger": lambda: None,
            "archive_ticks": self._archive,
            "retention_move": self._retention,
            "backup": self._backup,
            "reports": self._reports,
            "evaluation_updates": lambda: self._research_job("evaluate"),
            "post_mortems": lambda: self._research_job("postmortem"),
            # generator/tuner are only wired when they should run: unwired steps show "skipped", never a false "done"
            **({"generator": lambda: self._research_job("generate", {"goal": "scheduled exploration", "mode": "sweep",
                                                                      "count": self.settings.get("lab.generate_count"),
                                                                      "seed": self.now().toordinal()})}
               if self.settings.get("lab.auto_generate") else {}),
            **({"tuner": lambda: self._research_job("tune")} if self.profile.is_expiry_day(self.now().date()) else {}),
        }

    def startup(self) -> tuple[bool, str]:
        d = self.now().date()
        if not self.profile.is_trading_day(d):
            self.runsheet.enter_research_mode()              # weekend/holiday: Lab/History/Reports only
        else:
            self.settings.apply_pending()                    # P4: loosened limits take effect now
            self.window, self.limits = Window.from_settings(self.settings), Limits.from_settings(self.settings)
            for p in self.planes.values():
                p.window, p.risk.window, p.risk.limits = self.window, self.window, self.limits
            self.settings.snapshot(d.isoformat())
            self.lab.recover_running()                       # a job stuck 'running' after a crash resumes from its checkpoint
            self.registry.reload()
            self.load_candidates()
            self.apply_registry_state()
            self._rebuild_spot_from_store(d)
            self.runsheet.run_phase("PRE")
        self._started = True
        return self.runsheet.live_trading_allowed()

    def _rebuild_spot_from_store(self, day: date) -> int:
        """After a restart the index candles recorded earlier today are still in the store: rebuild the regime from them so
        it is not UNKNOWN (and vetoing entries) for another 90 minutes. Instances re-warm themselves from the store too."""
        if self.spot_bars:
            return 0
        rows = self.store.candles(self.spot_inst, 3, "trade", day)
        self.spot_bars = [Candle(self.spot_inst, 3, s, o, h, l, c, v, 0, "trade", False, True) for s, o, h, l, c, v in rows]
        if self.spot_bars:
            self.spot = self.spot_bars[-1].c
            self._update_regime(self.spot_bars[-1].start + timedelta(minutes=3))
        return len(self.spot_bars)

    async def backfill(self, provider, prior_days: list[date], now: datetime | None = None):
        """Run after startup() and before the first live tick (Run Sheet: eod_catchup / strategy_warmup)."""
        from .backfill import backfill as _bf
        self.last_backfill = await _bf(self, provider, prior_days, now or self.now())
        return self.last_backfill

    # ------------------------------------------------------------------ data path
    def on_tick(self, t: Tick) -> None:
        if self.kill.hard:
            return
        if t.ts_exch.year < 2000:                           # contract with no trade yet: the feed sends last-trade time 0
            self.no_ts_ticks = getattr(self, "no_ts_ticks", 0) + 1
            return
        self._ts = t.ts_exch.timestamp()
        self._flush_gate(self._ts)                          # decide signals gathered in an EARLIER second, by priority
        self.watchdog.heartbeat(self._ts)
        if t.inst == self.spot_inst:
            self.spot = t.ltp
            for p in self.planes.values():
                p.note_spot(self.spot, self._ts)
                before = set(p.runtime.inst)
                p.runtime.ensure_instances(self.spot)
                for k in set(p.runtime.inst) - before:       # contract roll: rebuild state from stored candles (D06, 7.4)
                    self._warm_from_store(p, k, t.ts_exch)
        self.collector.on_tick(t)
        if t.inst != self.spot_inst and t.bid > 0 and t.ask > 0:
            q = Quote(t.bid, t.ask, t.ltp)
            now_t = t.ts_exch.time()
            for p in self.planes.values():
                closed = p.on_quote(t.inst, q, now_t, self._ts)
                for rt in closed:
                    self._on_trade(p, rt)
        self._drain_candles()
        self._sample_capital(t.ts_exch)
        self._watchdog_check(t.ts_exch)

    def _warm_from_store(self, plane: PaperPlane, key, ts: datetime) -> None:
        """Replay today's closed candles for this contract into a fresh instance. No signals are acted on."""
        spec = plane.spec
        step = timedelta(minutes=spec.timeframe)
        bars = list(self.prior_bars(plane.runtime.contract_key(key), spec.timeframe)) if self.prior_bars else []
        for back in range(6, -1, -1):                  # up to a week of recorded sessions: slow indicators need >1 day
            d = ts.date() - timedelta(days=back)
            rows = self.store.candles(plane.runtime.contract_key(key), spec.timeframe, spec.series, day=d)
            bars += [(o, h, l, c, v, d.isoformat(), start + step) for start, o, h, l, c, v in rows if start + step <= ts]
        if bars:
            plane.runtime.warm_up(key, bars)

    def enable_book(self) -> None:
        """Strategy Book (spec U1, PB, Q1-Q8) paper trading: index signals, option fills, spec exits. Paper only."""
        from ..book.paper import BookPlane, history_for
        from ..book.rules import minute
        d = self.now().date()
        hist = history_for(self.lab_ctx.hist_dir, d)
        try:                                   # sessions missing from the Dhan cache (platform was off): use what the store has
            have = {minute(b.start) // 1440 for b in hist}
            for (day,) in self.store.db.execute("SELECT DISTINCT d FROM candles WHERE inst=? AND tf=1 AND series='trade' AND d<? ORDER BY d",
                                                [self.spot_inst, d]).fetchall():
                if (day - date(1970, 1, 1)).days not in have:
                    hist += self.store.candle_objs(self.spot_inst, 1, day)
        except Exception:
            pass
        self.book = BookPlane(spot_inst=self.spot_inst, expiry=self.expiry, out_dir=self.data_dir / "book",
                              kv_get=self.state.kv_get, kv_set=self.state.kv_set, audit=self.audit,
                              history_bars=hist, today=d)
        self.book.warm_from_store(self.store)

    def _drain_candles(self) -> None:
        batch = []
        for c in self.candle_sub.drain():
            batch.append(c)
            if c.inst == self.spot_inst:
                if c.tf == 3 and c.series == "trade":
                    self.spot_bars.append(c)
                    self._update_regime(c.start + timedelta(minutes=3))
                continue
            for p in self.planes.values():
                spec = p.spec
                if c.tf != spec.timeframe or c.series != spec.series:
                    continue
                key = next((k for k in p.runtime.inst if p.runtime.contract_key(k) == c.inst), None)
                if key is None:
                    continue
                bar = (c.o, c.h, c.l, c.c, c.v, c.start.date().isoformat(), c.start + timedelta(minutes=c.tf))
                kw = self._regime_kw()
                n_hyp = len(p.runtime.missed_hypothetical)
                ps = p.signal_phase(key, bar, self.spot, self._ts, **kw)
                # ML score, recorded for every eligible signal. It may skip a PAPER signal only once ml/filter.py turned the
                # filter on (positive live shadow test, owner notified); otherwise nothing in the decision path reads it
                if ps is not None:
                    rec = self._ml_score(p, ps.cand, bar, "to_decision")
                    if rec is not None and rec.get("filter_active") and not rec["take"]:
                        # PAPER only, skip only, fail open (no record = normal decision). Owner policy: ml/filter.py
                        p.skip_signal(ps, f"ML_SKIP p={rec['p_win']:.2f}<{rec['threshold']:.2f}")
                        self.skipped.append({"strategy": p.spec.name, "plane": p.plane_name, "reason": "ML_SKIP"})
                        continue
                elif len(p.runtime.missed_hypothetical) > n_hyp:
                    self._ml_score(p, p.runtime.missed_hypothetical[-1], bar, "in_position")
                if ps is None:
                    continue
                if p.gate is not None:
                    self._gate_q.append((p, ps))             # decided together with any other signal of this second
                else:
                    self._decide(p, ps)
        if self.book is not None and batch:
            self.book.on_candles(batch, kill_soft=self.kill.soft, kill_hard=self.kill.hard)
        for p in self.planes.values():
            for m in p.runtime.missed[len(getattr(p, "_missed_seen", [])):]:
                self.skipped.append({"strategy": p.spec.name, "plane": "PAPER", "reason": m.reason})
            p._missed_seen = list(p.runtime.missed)

    def _ml_score(self, p: PaperPlane, cand, bar: tuple, path: str) -> dict | None:
        if p.plane_name != "PAPER" or self.ml_scorer is None:
            return None
        rec = self.ml_scorer.score(version=p.runtime.version, spec=p.spec, cand=cand, bar=bar, store=self.store,
                                   spot_inst=self.spot_inst, profile=self.profile, expiry=self.expiry, plane=p.plane_name, path=path)
        if rec is not None:
            self.ml_last.append(rec)
            del self.ml_last[:-50]
        return rec

    def _decide(self, p: PaperPlane, ps) -> None:
        d = p.decide_phase(ps)
        if d is not None and d.decision.value == "REJECT":
            self.skipped.append({"strategy": p.spec.name, "plane": p.plane_name, "reason": d.reasons[0] if d.reasons else "?"})

    def _flush_gate(self, now_ts: float, force: bool = False) -> None:
        """Arbitrate gated signals that arrived in the same second: live strategies above probation, then evidence score,
        then first signal (8.4). Each decision sees the pending orders of the ones decided before it, so limits bind in
        priority order. Signals wait at most about one second, which is the price of being able to rank them."""
        if not self._gate_q:
            return
        if not force and int(now_ts) <= int(self._gate_q[0][1].now_ts):
            return
        q, self._gate_q = sorted(self._gate_q, key=lambda x: priority_key(x[1].intent)), []
        for p, ps in q:
            self._decide(p, ps)

    def diag(self) -> dict:
        """Why-no-signal view: instance warm-up, bars fed, missed/rejected reasons, regime. Cheap; used by the heartbeat."""
        from collections import Counter
        inst = warm = 0
        bars: list[int] = []
        miss: Counter = Counter()
        for p in self.planes.values():
            rt = p.runtime
            for k, blk in rt.inst.items():
                inst += 1
                warm += bool(rt.is_warm(k))
                bars.append(len(getattr(blk, "c", [])))
            miss.update(m.reason for m in rt.missed)
        rej = Counter(s["reason"] for s in self.skipped)
        s = self.snapshot
        return {"planes": len(self.planes), "instances": inst, "warm": warm, "bars_max": max(bars, default=0),
                "bars_min": min(bars, default=0), "missed": dict(miss), "rejected": dict(rej),
                "regime": None if s is None else {"unknown": s.unknown, "confidence": round(s.confidence, 2)},
                "spot_bars_3m": len(self.spot_bars)}

    def _regime_kw(self) -> dict:
        s = self.snapshot
        import json
        if not self.regime_veto:                          # historical screening: record the regime but do not veto on it
            return {"regime_unknown": False, "regime_confidence": 1.0,
                    "expiry_day": self.profile.is_expiry_day(self.now().date()),
                    "ctx": {"regime": json.loads(s.compact()), "dte": self.profile.dte(s.ts.date(), self.expiry)} if s else {}}
        if s is None:
            return {"regime_unknown": True, "regime_confidence": 0.0, "ctx": {}}   # no snapshot yet: unknown (P12)
        return {"regime_unknown": s.unknown, "regime_confidence": s.confidence,
                "expiry_day": self.profile.is_expiry_day(s.ts.date()),
                "ctx": {"regime": json.loads(s.compact()), "dte": self.profile.dte(s.ts.date(), self.expiry)}}

    def _update_regime(self, ts: datetime) -> None:
        if len(self.spot_bars) < 30:
            return
        bs = self.spot_bars[-250:]
        arr = lambda f: np.array([getattr(b, f) for b in bs], float)
        b3 = Bars(arr("o"), arr("h"), arr("l"), arr("c"), arr("v"), [b.start.date().isoformat() for b in bs],
                  [b.start for b in bs])
        ctx = self.context_provider(ts) if self.context_provider else {}
        inp = FeatureInput(ts=ts, bars={3: b3}, dte=self.profile.dte(ts.date(), self.expiry), **ctx)
        self.snapshot = self.regime.snapshot(inp)

    def _on_trade(self, plane: PaperPlane, rt) -> None:
        if plane.dossiers:
            self.dossiers.add(plane.dossiers[-1])             # durable at trade time: the audit trail
        if self.notifier:
            self.notifier.notify("exit", f"{rt.strategy} {rt.reason} net {rt.net:.0f}")

    def _sample_capital(self, ts: datetime) -> None:
        pos = [pos for p in self.planes.values() for pos in p.ledger.open.values()]
        prem = sum(x.entry_px * x.qty for x in pos)
        risk = sum(max(x.entry_px - x.stop, 0) * x.qty for x in pos)
        self.capital.sample(ts, prem, risk, len(pos))

    def _watchdog_check(self, ts: datetime) -> None:
        n = sum(len(p.ledger.open) for p in self.planes.values())
        pnl = sum(p.acct.day_pnl for p in self.planes.values())
        self.watchdog.check(ts.timestamp(), n, pnl)

    # ------------------------------------------------------------------ safety
    def _halt_all(self) -> None:
        for p in self.planes.values():
            p.halt(True)

    def _flatten_all(self) -> None:
        for p in self.planes.values():
            p.flatten(self._ts, "KILL")
        if self.book is not None:
            self.book.flatten("KILL")

    def _wd_flatten(self, reason: str) -> None:
        self.audit.append("watchdog.fired", "watchdog", {"reason": reason})
        self._flatten_all()
        if self.notifier:
            self.notifier.notify("kill", f"watchdog: {reason}")

    # ------------------------------------------------------------------ close-out (mandatory) 12.1
    def close_out(self) -> tuple[bool, list[str]]:
        self.collector.close_session()
        self._drain_candles()
        self._flush_gate(self._ts, force=True)
        # Forced-exit deadline: anything still open must be flattened before the sheet can complete
        for p in self.planes.values():
            if not p.is_flat():
                p.flatten(self._ts, "FORCED_EXIT")
        if self.book is not None:
            self.book.close_day()
        self.runsheet.run_phase("CLOSE")
        for p in self.planes.values():                       # final durable snapshot of every account
            p._persist(self._ts, force=True)
        self.dossiers.save_hypotheticals([h for p in self.planes.values() for h in p.hypotheticals])
        # Research is deferrable: only QUEUE it here. The mandatory close-out never waits for the Lab (12.1).
        plan_after_close(self.lab, self.now().date(), self.profile.is_expiry_day(self.now().date()),
                         bool(self.settings.get("lab.auto_generate")), int(self.settings.get("lab.generate_count")))
        return self.runsheet.safe_to_shut_down()

    def _reconcile(self) -> str | None:
        bad = [p.spec.name for p in self.planes.values() if p.oms.pending or p.oms.exits]
        return f"unsettled orders: {bad}" if bad else None

    def _archive(self) -> str | None:
        self.collector.flush()
        return None

    def _retention(self) -> str | None:
        keep = cutoff_date(self.now().date(), RETENTION_TRADING_DAYS["ticks"], self.profile.is_trading_day)
        self.store.archive_older_than("ticks", keep)
        return None

    def _backup(self) -> str | None:
        try:
            self.store.db.execute("CHECKPOINT")
            return None
        except Exception as e:
            return f"backup failed: {e!r}"

    def _reports(self) -> str | None:
        rep = self.daily()
        self.last_report = rep
        pnl = self.pnl_report()
        rep["pnl"] = pnl
        from ..reports.pnl import save, telegram_text
        try:
            save(pnl, self.data_dir / "reports")
        except Exception as e:
            self.audit.append("report.daily_pnl_unsaved", "system", {"error": type(e).__name__})
        sent = False
        if self.report_sender is not None:
            try:
                sent = bool(self.report_sender(telegram_text(pnl)))
            except Exception:
                sent = False                                  # alert failure never blocks the close-out
        elif self.notifier:
            sent = self.notifier.notify("daily", telegram_summary(rep))
        self.audit.append("report.daily_pnl", "system", {"date": pnl["date"], "net": pnl["combined"]["net"], "telegram": sent})
        return None

    def pnl_report(self) -> dict:
        """Combined daily P&L of every paper book (Strategy Book, parallel set, Lab strategies) plus the gated plane."""
        import json as _json
        from ..reports.pnl import build as build_pnl
        day = self.now().date()
        hist = []
        f = self.data_dir / "book" / "paper_trades.jsonl"
        if f.exists():
            hist = [_json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]
        lab = [rt for p in self.planes.values() if p.plane_name == "PAPER" for rt in p.trips]
        gated = [rt for p in self.planes.values() if p.plane_name == "GATED" for rt in p.trips]
        bt = []
        try:
            bf = self.data_dir / "book" / "backtest.json"
            bt = _json.loads(bf.read_text(encoding="utf-8")).get("trades", []) if bf.exists() else []
        except Exception:
            bt = []
        return build_pnl(day, self.book.view() if self.book is not None else None, hist, lab, gated,
                         {"kill": {"soft": self.kill.soft, "hard": self.kill.hard}, "expiry_day": self.profile.is_expiry_day(day),
                          "equity": round(self.equity, 0),
                          "regime": self.snapshot.regime if self.snapshot else None,
                          "errors": int(self.book.errors) if self.book is not None else 0},
                         backtest_trades=bt, lab_capital=self.capital.summary())

    def daily(self) -> dict:
        day = self.now().date()
        paper = [rt for p in self.planes.values() if p.plane_name == "PAPER" for rt in p.trips]
        gated = [rt for p in self.planes.values() if p.plane_name == "GATED" for rt in p.trips]
        today_rows = [r for r in self.dossiers.rows() if r["plane"] == "PAPER" and r.get("date") == day.isoformat()]
        replay = portfolio_replay(today_rows, self.equity, self.limits) if today_rows else None
        return daily_report(day, [], paper, self.skipped, None, {"portfolio": self.capital},
                            context={"regime": self.snapshot.regime if self.snapshot else None,
                                     "expiry_day": self.profile.is_expiry_day(day),
                                     "kill": {"soft": self.kill.soft, "hard": self.kill.hard},
                                     "gated_plane": {"trades": len(gated), "net": sum(t.net for t in gated),
                                                     "equity": self.gate.acct.equity, "day_pnl": self.gate.acct.day_pnl}},
                            combined_gate=replay)


