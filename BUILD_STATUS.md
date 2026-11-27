# Build status vs design v0.2

Run tests: `.\.venv\Scripts\python -m pytest -q` (16 passing).

## Done (src/oba)
| Area | Module | Design refs |
|---|---|---|
| Audit hash-chain | core/audit.py | 11.4, D47 |
| Settings (tighten now / loosen next session, secrets, snapshots) | core/settings.py | 12.4, P4, D49 |
| Instrument profile, contract rule, DTE, master loader | core/instruments.py | 4, P6, D21 |
| 30-char tags + tag table + order-ID mapping | core/tags.py | 9.4, D57 |
| Trading window | core/session.py | 9.5, D34 |
| Black-76 price/Greeks/IV | analytics/black76.py | 5.6, D08 |
| Canonical schema, provider port | data/schema.py | 5.2 |
| Candles (1m canonical, derived, partial, trade+mid) | data/candles.py | 5.4, D04-05 |
| Validators + data health | data/health.py | 5.7, P12 |
| Costs | exec/costs.py | 8.3, V11 |
| Sizing + capital adequacy | risk/sizing.py | 8.2-8.3 |
| Risk Engine + Portfolio Gate | risk/engine.py | 8, D26-D31 |
| Sim broker, OMS, ledger | exec/*.py | 9, D32-D38 |
| Run Sheet, handover, foreign detector | ops/*.py | 9.6, 12, D37, D48 |

| Pine-exact indicators (EMA/RMA seeding, population stdev, session VWAP, RSI, DMI, MACD) | indicators/pine.py | 7.7, D25 |
| Strategy spec (content-hash version), signal registry, sample block | strategy/model.py, signals.py | 7.1, D20, P7 |
| Runtime: instance per contract, contract-rule match, warm check, one position, missed signals | strategy/runtime.py | 7.4-7.5, D22-D23 |
| Position manager: stop/target/trail/time/flip, 25-mod cap with reserve | exec/position_manager.py | 7.3, 9.3, D58 |

| Paper plane: runtime -> risk -> OMS/SimBroker -> ledger -> position manager, decision log, equity/cooldown updates | engine/paper.py | 3.3, P11 |

| Event bus (bounded, drop-oldest), DuckDB store + verified Parquet archive + trading-day retention, subscription window, replay provider, collector | data/bus.py, store.py, subscriptions.py, replay.py, collector.py | 5, 5.8, P9 |

| Dhan adapter: rate limiter, REST client (orders, Super Order, chain, intraday, kill-switch status), binary feed parser, master CSV, token validation, LiveBroker (disabled by default) | brokers/dhan/* | V1-V8, D35 |

| Feature engine (causal norm, ~35 catalogue features, versioned registry) + Regime Engine (8 dimensions, Method A rules, confidence, unknown veto view, JSON snapshot, early trigger) + shadow CUSUM/k-means | features/*, regime/* | 6, D13-D19 |

| Lab: evaluation report (bootstrap CI, PF, DD, MAE/MFE, per-regime/hour/expiry, cost stress, outlier test), trial ledger with sqrt(N) adjustment, promotion gate, owner-only approval, probation + auto-demotion, generator (sweeps + validated LLM specs, 15-cap), tuner (bounds, walk-forward, no live edits), post-mortem, LLM router (sensitive stays local), agent permissions | lab/* | 10, 11, D40-D46 |

| Kill switch (two-step, soft/hard, owner-only reset, Dhan lockout gated), independent watchdog (heartbeat + thin hard limits), daily/weekly reports + capital tracker, Telegram notifier + optional remote kill, FastAPI backend (PIN login/lockout, home, settings masked, kill, approvals, trade filters, audit verify) | ops/killswitch.py, watchdog.py, reports/, alerts/, api/ | 8.7, 13, 14 |

Not yet: watchdog as a separate OS process with its own broker connection (logic only), React UI, wiring of live equity/day-pnl into the API, the launcher/scheduler that ties everything into a running service.

| Platform launcher: wires collector -> candles -> strategy instances -> regime -> risk -> paper OMS -> ledger -> watchdog -> kill -> close-out -> reports; research mode on non-trading days; CLI `python -m oba selftest|serve <PIN>`; synthetic-day generator (demo only) | app/*, __main__.py | 3.2, 12 |

Tests: 80 passing (full suite ~20 s). Store now bulk-inserts via Arrow (row inserts were 100x too slow).

| Startup backfill / late-start recovery: 1-min history -> causal 3m bars -> regime ready; per-instance warm-up replay; gap + late-start tick-archive flags; no look-ahead | app/backfill.py, Platform.backfill | 5.9, 6.11 |

Backfill is tested against ReplayProvider only; the Dhan `fetch_history` is not wired (needs the Dhan adapter's intraday call mapped to Candle and the smoke test). Option history for fixed contracts relies on the broker returning listed-contract candles (V3: "to be confirmed"). Tests: 87 passing.

| React UI (Vite+TS): login, mode banner, two-step kill on every page, Home/Run Sheet, Market (regime + candles), Option Chain, Strategies, Paper Desk, Approvals, Trading History (filters, equity curve, exit-reason chart), Reports, Lab, Risk, Settings, System; served by FastAPI from ui/dist; `python -m oba serve <PIN> --demo` uses SYNTHETIC data | ui/*, api/views.py | 13 |

UI gaps vs design 13.3: no column chooser / saved views / presets / pivot group-by / compare mode / trade dossier replay; Option Chain lacks OI/IV/Greeks columns (needs chain snapshots); Position charts page missing; real-time is 3-5 s polling, not push; Lab Generate panel is a disabled placeholder; Approvals lacks the evidence/adequacy panel and handover control. ECharts/Lightweight Charts are used.

Bugs found by driving the UI against the demo and fixed: (1) Run Sheet reported unimplemented steps as "done" -> now "skipped: no action wired", which keeps live disabled until funds_check etc. exist; (2) strategy instances were keyed per ITM depth so one contract could be split in two and one copy never got bars -> now ONE instance per (side, strike) per D22; (3) contract-roll instances started cold -> now rebuilt from stored candles; (4) signal IDs collided across contracts and would trip the OMS duplicate guard -> contract added to the ID.

| Trade dossier + History filters: dossier recorded at trade time and persisted (SQLite); regime/risk/orders/fills/slippage/stop path/underlying; hypothetical outcomes for skipped signals; filter engine (time, what, context, outcome, risk/quality, free-text), summary bar, group-by, compare, saved presets, notes/tags, live-vs-paper pairing; UI: filter panel, column chooser + saved views, 6 charts, skipped tab, pivot, compare, dossier drawer with replay | engine/dossier*.py, reports/history.py, ui/src/history.tsx, dossier.tsx | 13.3, 11.4 |

Bugs found by using the dossier and fixed: (1) ENTRY and EXIT order tags both ended in "E" -> now E/X/S/T; (2) planned risk was inconsistent (ledger used the signal-time stop, risk engine another number) -> one definition = Risk Engine budget incl. slippage allowance and costs, and the ledger records the stop actually enforced. This changes every R-multiple the Lab computes.

Dossier gaps: hypothetical outcomes ignore costs and live only in memory until close-out; dossier `path` is sampled every 10 s, so a fast stop-out has a short path; pairing needs live trades to exist; time-of-day entry buckets are hourly only; no CSV export (design says no files).

| Dhan read-only smoke test (O8 part 1): allow-listed read-only transport (blocks all order/modify/cancel/super/kill-switch/token calls in code), PASS/FAIL/UNVERIFIED report with fix hints, account data as key-shape and counts only, feed capture (parse rate, index volume V2, OI cadence V16, depth, timestamp/timezone offset, code 805) | brokers/dhan/smoke.py, scripts/dhan_smoke.py | V1-V3, V7, V8, V16 |

## Dhan smoke test RESULTS (run 2026-11-24 19:41-19:50 IST, market CLOSED, read-only, token not stored)
VERIFIED against the real API: auth + /profile (tokenValidity "dd/mm/yyyy HH:MM", dataPlan active), /fundlimit, order/trade/position books (0 rows), /killswitch status, instrument master, POST /optionchain ('oc' map), intraday history for the index AND for a listed option contract with open_interest (V3 resolved), websocket connect+subscribe (auth OK, no error).
FIXED because reality differed from my recall: master column names (EXCH_ID, SECURITY_ID, UNDERLYING_SYMBOL, LOT_SIZE, SM_EXPIRY_DATE, STRIKE_PRICE, OPTION_TYPE...), option TICK_SIZE is in paise, explicit 09:15:00 start drops the 09:15 bar (use date-only ranges), option history runs to 15:39 (post-close bars now excluded from candles; ticks still recorded raw).
CONFIRMED facts: lot size 65 (V10), weekly expiries are TUESDAYS (1/8/15/22/29 Dec), Nifty index security id 13 (options' underlying token is 26000), history epoch = UTC epoch of bar START, index history carries non-zero volume (~489M/day).
STILL UNVERIFIED (needs market hours 09:15-15:30 IST): live feed packet layout and parse rate, index volume in the live packet (V2), OI packet cadence (V16), exchange-timestamp offset, whether history serves TODAY's bars (if not, late-start backfill must use our own recorded candles). Also untested, needs separate go-ahead: Super Orders, MARKET-order behaviour, trade-book tags with real orders, token regeneration (O9). Freeze quantity is not in the master file.
**Market-hours re-run runbook (2026-11-25):** run between ~09:30 and 15:00 IST with a fresh daily token and the owner's other Dhan systems OFF (the feed uses 1 of 5 shared websocket connections). The script now captures 90 s of ticks and saves raw sample packets per feed code in dhan_smoke_report.json, so a wrong packet layout can be fixed from that single run. Then fix brokers/dhan/feed.py from the report, re-run tests.
New: brokers/dhan/history.py (DhanHistory = backfill source for the MarketDataProvider port).

(Earlier note, superseded above:) The smoke test has been BUILT and fixture-tested but was NOT RUN at that point (it needs your token, which must not pass through chat). Run it per the docstring in scripts/dhan_smoke.py, ideally during market hours, then share `dhan_smoke_report.json` (shapes/counts only). Still untested and needing a separate go-ahead: Super Order on NSE index options + stop-leg type, MARKET-order protection, trade-book tag propagation, token re-generation (O9).

| Encrypted secrets (Windows DPAPI, refuses plaintext), allow-listed .env import (names only, audited as hashes), Ollama/Gemini provider factories (HTTP injected; sensitive tasks never go to Gemini), Telegram sender + opt-in `telegram.enabled` | core/secretbox.py, env.py, lab/providers.py, alerts/telegram.py | 12.4, D45, D49 |

Imported from D:\Trading\AgenticTradingPlatform\.env into data/settings.db (encrypted): Telegram bot token + chat id, Dhan client id, Gemini key/model, Ollama url/model. NOT imported: Dhan access token (owner shares separately), OPTIONCHAIN_DSN (no consumer yet; admin role), OpenAlgo, EXECUTION_MODE/LIVE_CONFIRM. Telegram alerts and live trading remain OFF until the owner enables them. Note: the secrets were displayed in the chat transcript when the file was shared; consider rotating the Telegram bot token and Gemini key if the transcript is stored or shared.

Possible later use of OPTIONCHAIN_DSN: the owner's 10-second option-chain snapshots with broker Greeks (since Feb) could fix the IV cold start (6.11: IV percentile needs 30+ days) and enable historical screening. Needs a READ-ONLY database role, not app_admin.

| Lab automation: durable cross-process job queue (dedupe, atomic claim, checkpoints, crash recovery), resumable runner with time budgets, jobs evaluate/generate/tune/postmortem, scheduler after close-out, separate low-priority worker (`python -m oba lab-worker [data-dir] [--once]`, really lowers priority), persisted strategy specs + modes, candidates load as paper twins next session (cap 15), fast elimination, evidence progress, manual Generate panel + job queue UI | lab/automation.py, store.py, app/platform.py, ui/src/lab.tsx | 10, 12.1, 12.5, D40-D44 |

Lab rules enforced in code and tests: nothing here promotes (a passing candidate becomes a PROPOSAL the owner approves); the tuner never edits or touches PROBATION/FULL/PROPOSED versions; eliminate() refuses live strategies; research is only QUEUED at close-out (never blocks "safe to shut down"); LLM use is OFF unless `lab.llm_enabled` and goes to local Ollama only; auto-generation is OFF unless `lab.auto_generate`.
Infrastructure fixes it required: strategy modes were memory-only (a promotion would have vanished on restart) -> now persisted; audit hash chain could fork with two writing processes -> now BEGIN IMMEDIATE serialized (tested with concurrent writers); a test accidentally called the real local Ollama for 36 s -> LLM now opt-in and no narrative for zero trades; ctypes priority call truncated the handle -> fixed and verified via GetPriorityClass.

Lab limits (be aware): the tuner uses a MAE/MFE what-if (ignores path order; assumes stop first when both levels were touched; ignores extra slippage), NOT a re-simulation: there is still no historical backtester, so generated candidates earn evidence only through live paper trading (4+ weeks). Programmatic sweeps vary the one sample block (ema_vwap_cross) and exit levels; real Pine ports will widen this. Generator `llm` mode is untested against a real model. Not yet scheduled: starting the lab-worker automatically with the platform (run it manually or add a Windows scheduled task).

| Historical backtester (Dhan data ONLY): replays 1-minute bars as synthetic ticks through the SAME pipeline as paper/live (collector -> runtime -> risk -> OMS/sim -> position manager -> dossier); Parquet cache with source tags (reader refuses anything not Dhan); `hist-fetch` (index + expired weekly options via rolling endpoint, fixed strikes rebuilt O11); resumable Lab `backtest` job; screen verdicts (PASS/MARGINAL/FAIL/INCONCLUSIVE; only FAIL eliminates); optional candidate screening (`lab.screen_candidates`); API + Lab UI panel | backtest/*, brokers/dhan/rolling.py | 10.1, O11, V3, D59 |

**Rolling expired-options endpoint VERIFIED (2026-11-24):** one side per request (`data.ce` or `data.pe`, the other null); arrays timestamp/open/high/low/close/volume/oi/iv(%)/spot/strike; from/to INCLUSIVE and **max 2 calendar days per request** (3+ days -> DH-905; the documented 30 days is not honoured); weekends/holidays return empty (no error); offsets up to ATM+10 (ATM+11 empty); 385 bars/day incl. post-close (dropped); expiryFlag WEEK/MONTH and expiryCode 1/2 work. Weekly Nifty expiry = TUESDAY, moved to the previous trading day on a holiday (seen: Mon 19 Oct and Mon 9 Nov 2026). The intraday history range is also inclusive: a holiday request returns the NEXT day's bars (this once made a holiday look like a trading day).

**Bugs found by checking REAL results (all fixed, all have regression tests):** (1) exits matched against the next synthetic tick could fill at a price that appeared long after the stop (a STOP showed a profit); (2) entries matched against the next tick filled at the bar's LOW (adverse-first order flatters a buyer): avg 4.8 points/entry, larger than the whole reported profit; the first real run said +Rs14,227 and the corrected run says +Rs1,589; (3) candle builder rescanned the whole day per close (quadratic; also slowed live collector); (4) holiday detection + expiry labels; (5) `--refresh` merged into stale files.
Rule now: ALL orders fill against the quote current when placed ("arrival fill"): an entry fills at the NEXT BAR'S OPEN ask.

**First real result (Dhan data, 2-23 Nov 2026, 15 sessions, sample EMA/VWAP 5/13 strategy, stop 12 / target 30):** 55 trades, win 33%, E = +0.03R (CI -0.33..+0.39), PF 1.04, net +Rs1,589, max DD Rs7,705, costs Rs4,271, E at 2x spread -0.04R -> verdict MARGINAL (not a clear loser, but no demonstrable edge after costs). This strategy is only a framework sample, not one of the owner's scripts.
Backtest limits: bars have no bid/ask (spread model 0.25% half-spread default); intrabar order assumed adverse-first; entries always fill at the next open (real limit orders can miss: paper measures fill rate); no regime veto (no VIX/breadth/chain history in the cache); each day is a fresh session (indicator restart, weekly/DD limits approximated); expiry labels approximate; only 15 days cached so far (re-run `hist-fetch` for more: ~4 s/day); a screen is NEVER promotion evidence.

| **Durable state** (engine/state.py): account per plane or per gate (equity, peak, weekly/daily P&L with day/week roll-over at load, loss streak, cooldown, per-strategy loss), the open position with its managed stop/target/high-water/modification count, the in-progress trade dossier (order history continues across the crash), order intents (exactly-once, key includes the DATE), file-backed order tags (unique across restarts), durable dossier numbering, kill-switch state (a hard stop survives a restart; only the owner resets), regime rebuilt from stored index candles at startup | engine/state.py, engine/paper.py, exec/oms.py, ops/killswitch.py | 8.1, 9.2, 5.9 |
| **Portfolio Gate** (risk/gate.py): PROBATION/FULL strategies share one account; same-side, concurrency, aggregate risk, premium-deployed and daily-loss limits are portfolio-wide; pending entries count as exposure; simultaneous signals arbitrated FULL > PROBATION > evidence > first signal (two-phase `signal_phase`/`decide_phase`, ~1 s delay); every strategy keeps its PAPER twin on its own virtual equity next to the GATED plane; `reports/gate_replay.py` = "combined portfolio under the Gate" (cost of the limits) in the daily report and Reports page | risk/gate.py, app/platform.py, reports/gate_replay.py | 8.4, 14.1, D27-D28, D39 |

Bugs/gaps found while doing this: OMS intent store was an in-memory SQLite (a restart could re-send a signal); order tags restarted at 1 after a restart; dossier ids restarted at 0001 and would have OVERWRITTEN old dossiers (INSERT OR REPLACE); a strategy added in a gated mode got no paper twin; per-plane halt would have halted the whole gate (gated planes now halt only themselves).
Limits to know: the gated plane runs on the SIMULATOR and is labelled GATED, never LIVE (no live broker path yet); position snapshots while holding are throttled to 30 s (a crash can lose up to 30 s of stop ratchet / high-water; fills and closes always persist); the gate delays a decision by up to ~1 s so same-second signals can be ranked; a restart abandons entries that were sent but unfilled (entries are optional) and re-evaluates an in-flight exit on the next tick; regime history after a restart is rebuilt from stored candles only if the collector stored them before the crash.
**3-month Dhan backtest (24 Aug-23 Nov 2026, 62 sessions, sample EMA/VWAP 5/13):** 88 trades, win 31%, E +0.06R (CI -0.20..+0.33), PF 1.12, net +Rs5,879, max drawdown Rs10,610 (21% of Rs50k), costs Rs6,397, E at 2x spread -0.06R -> MARGINAL. Not a promotable result, and the sample is not one of the owner's scripts.

Tests: 180 passing.

**DECIDED (owner): multipliers apply only from 2 lots.** At 1 lot they are skipped (logged `multiplier_skipped`); at 2+ lots they shrink size but never below 1. A genuinely UNKNOWN regime (incl. no snapshot yet) still vetoes a single-lot entry (`REGIME_UNKNOWN_NO_REDUCIBLE_SIZE`, D16) - this is my reading, change if you disagree. Cold start: the regime needs ~30 three-minute bars (about 90 min) so early signals are vetoed until history is backfilled from the broker at startup (5.9, not built yet; the synthetic day has no prior history).

Superseded finding (kept for history): at Rs50,000 one lot is the unit, so any size multiplier < 1 (regime confidence < 0.5 -> x0.5, expiry day x0.75, elevated VIX x0.75, 2+ losses x0.75) floors to 0 lots = no trade. Multipliers therefore act as vetoes. The 0.5 confidence line and my confidence formula (typically 0.4-0.6) are first-cut; in the synthetic day every entry was rejected for this reason (LOTS_LT_1:risk). Decide: keep as veto, or make multipliers apply only when lots >= 2.

Not yet: live wiring in the launcher (deliberately absent until O8), watchdog as separate OS process, React UI, Timescale/Redis.

Lab notes: trial adjustment (sqrt(N) effective tests) and gate thresholds (PF>=1.2, maxDD<=8R, >=2 positive regimes with >=15 trades) are my first-cut choices, flagged for owner review. Evaluation is not yet fed automatically from the paper plane or per-regime tags.

Regime gaps: features awaiting formula appendix (O2): ST05, LI01, TM08, LI08, IV08, OP03/OP04 basket; OI walls, max pain, GEX, skew, term structure not yet computed (need chain data). Thresholds are first-cut and must be calibrated on training data then frozen. Not yet wired into PaperPlane (regime_unknown / confidence args exist).

**Dhan adapter is mock-tested only.** Endpoint paths, JSON field names and binary packet layout are from memory/design doc and are unverified against the live API. Needs the owner-approved smoke test (O8): read-only first (profile, fund limit, feed bytes), orders only after explicit go-ahead.

Tests: 44 passing. Note: stores are DuckDB/Parquet (no Docker here); Timescale/Redis adapters remain to be written behind the same interfaces.

## Not built yet (in suggested order)
1. Pine parity harness (needs TradingView trade export) and real script ports (scripts arrive later)
2. Reconciler, paper-plane wiring (bar/tick loop tying runtime, risk, OMS, manager)
3. Stores: Timescale/Redis/Parquet adapters (no Docker on this PC: needs WSL2 Ubuntu or SQLite/DuckDB fallback), tick recorder
4. Dhan adapter (REST + websockets, live tests O8), token entry/validation
5. Feature engine + rule-based regime engine (6, App. B)
6. Lab: evaluation, promotion gate, trial ledger, generator/tuner/post-mortem, LLM routing (10)
7. Reports (14), watchdog + kill switch (8.7), Telegram (13.4)
8. FastAPI + React UI (13)
9. Kotak adapter (phase 6)

## Live plane (shadow) - 2026-11-24/25
Built: ShadowBroker (exact payload + validation + durable journal, never transmits), reconcile (orphan OBA tag -> soft kill,
foreign orders/trades/positions -> gated entries paused), read-only book polling, funds check (availabelBalance), token endpoint
(memory only), handover endpoints (live refused), LiveSession runner (`python -m oba live`), order-update websocket client (unattached),
Live (shadow) UI page, settings (capital.equity, calendar.holidays, instrument.freeze_qty*, live.*). Found and fixed a real defect:
OMS limit prices were off the tick grid (would be rejected by the exchange); shadow/live planes now round BUY up / SELL down to tick.
Tests: 189 passing. See MARKET_DAY.md.
