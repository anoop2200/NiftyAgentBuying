# Gap analysis: design v0.2 vs what is built (2026-11-24)

Legend: **DONE** built and tested · **PART** partly built, gap stated · **TODO** not built · **BLOCKED** needs the owner or market hours.
Test suite: 164 passing. Nothing has traded with real money; no order has ever been sent to Dhan.

## Where we stand in one paragraph
The deterministic core, the paper plane, the Lab, the UI and the Dhan-only backtester are built and exercised. The **live path is not**: there is no running Dhan market-data feed, no live plane (OMS + `LiveBroker` + order-update websocket + reconciler), no cross-strategy Portfolio Gate, no durable account/order state, and no supervised service. Those are the critical path to a first live probation trade.

## 1. Critical path to first live trade (nothing below is optional for live)
| # | Gap | Design ref | Status |
|---|---|---|---|
| L1 | Live Dhan market-data provider: websocket connect, subscribe in 100s, reconnect with backoff, ping, 2-connection budget, dynamic ATM window feeding the collector. The packet parser exists; no running provider | 5.2, 5.5 | TODO; layout BLOCKED on a market-hours run (V2, V16) |
| L2 | **Durable state.** DONE 2026-11-24: account (equity, peak, weekly/daily P&L with day/week roll-over, loss streak, cooldown), open position with managed stop/target, in-progress dossier, order intents (date-keyed duplicate guard), order tags, dossier numbering and the kill-switch state all survive a restart (`engine/state.py`, tested end to end with a crash while holding a position). Remaining: broker-side re-adoption/reconciliation of a LIVE position (needs L3/L6) | 8.1, 9.2, 5.9 | DONE (paper); live re-adoption TODO |
| L3 | **Live plane.** `LiveBroker` exists but nothing instantiates a live OMS/plane; PROBATION/FULL modes exist in the registry but no live trade can flow; live-vs-paper pairing waits on this | 3.3, 9 | TODO |
| L4 | **Portfolio Gate across strategies.** DONE 2026-11-24 (`risk/gate.py`): PROBATION/FULL strategies share ONE account (shared equity, daily/weekly loss, drawdown, streak); same-side block, concurrency, aggregate open risk and premium-deployed caps act across strategies; PENDING entries count as exposure; simultaneous signals are arbitrated FULL > PROBATION > evidence score > first signal (with a ~1 s decision delay); a promoted version keeps its paper twin (own virtual equity) next to a GATED plane; "combined portfolio under the Gate" report replays paper trades through the limits. Remaining: the gated plane runs on the simulator until the live broker path exists (L3) | 8.4, D27-D28 | DONE (simulated); live plane TODO |
| L5 | Order-update websocket (`wss://api-order-update.dhan.co`) + polling fallback wiring; fills from the broker feed | 9.2 | TODO |
| L6 | **Broker reconciler** (ledger vs order/trade book, halt on mismatch) and **foreign-activity detector loop** (the function exists, nothing polls) | 9.4, 9.8 | PART |
| L7 | **Resting broker-side protective stop** (Super Order or stop leg). Client method exists; stop-leg type and index-option support untested | 9.3, V4 | BLOCKED (needs your go-ahead for a small live test) |
| L8 | Watchdog as a **separate OS process** with its own broker connection (logic only today) | 8.7, D31 | PART |
| L9 | Run Sheet steps with no action: `funds_check`, `eod_catchup`, `collector_connect`, `regime_context`, `strategy_warmup`. They show "skipped", which keeps live disabled, correctly, until they exist | 12.1 | TODO |
| L10 | Token step in the UI: enter the daily token, validate through `/profile` immediately, show expiry and the pre-close warning (the validation function exists) | 12.4, D49 | PART |
| L11 | Production launcher: one supervised service running collector + platform + API + watchdog + lab-worker, auto-restart, graceful shutdown when Windows asks, sleep/restart disabled in active hours. Today there is only `selftest` / `serve --demo` | 12.6, 3.4 | TODO |
| L12 | Exchange holiday calendar (today: weekdays only) and the freeze quantity (not in Dhan's master file; a default of 1800 is hard-coded, which breaks P6) | 4, P6 | TODO |
| L13 | Live tests you must approve: Super Order, MARKET-order behaviour, trade-book tag propagation, token regeneration (O8/O9) | 16 | BLOCKED |

## 2. Section by section
### 5 Data Collector
| Item | Status |
|---|---|
| Canonical schema, event bus, validators, health, candles (1m canonical, 3/5/15/30/60 derived, partial bars, trade+mid), raw tick store, Parquet archive with verify-before-delete, subscription window | DONE |
| Live websocket provider, failover to a secondary feed | TODO |
| Option-chain snapshots about every minute (the Dhan call is verified; no collector job, no storage, so no PCR, OI buildup or walls) | TODO |
| Futures near/next with basis and volume; India VIX; breadth (50 constituents, top-10 depth, Bank Nifty); GIFT Nifty and global context; end-of-day files and FII/DII | TODO |
| Own Greeks/IV (Black-76 exists) wired into the pipeline per tick and per snapshot; broker Greeks as a validation signal | PART (module only) |
| Quarantined bad ticks are not stored raw (design says flag, and P9 says keep) | PART |
| Gap detection with automatic backfill on a mid-session disconnect (only startup backfill exists) | PART |
| Stale-feed alert and clock-sync check | PART |
| Retention tiering for chain snapshots (30 d) and candles (1 y) (only ticks) | PART |
| Your option-chain database (10-second snapshots with Greeks since Feb) as an IV-history source: needs a read-only DB role | BLOCKED |

### 6 Analytics
| Item | Status |
|---|---|
| Causal normalization, about 35 features, versioned snapshot contract, rule-based regime, unknown-regime veto, early-snapshot trigger, shadow CUSUM and k-means | DONE |
| Features awaiting the formula appendix (ST05, LI01, TM08, LI08, IV08, OP03/OP04 basket) (O2); OI walls, max pain, gamma exposure; IV surface, skew, term structure; buyer-cost BC01/BC03; futures FU02/FU03; BR02-BR08; MO08-MO10; ST03-ST09 | TODO |
| Features and regime snapshots are not persisted (no Timescale narrow table, no feature registry table) | TODO |
| Regime thresholds are first-cut guesses: need calibration on Dhan history, then freeze (D19) | TODO |
| Shadow methods B/C not wired into live snapshots; whether options and breadth carry a signed bias (O6) | PART / open |

### 7 Strategy
| Item | Status |
|---|---|
| Strategy = signal + filters + contract rule + exit plan, content-hash versions, one instance per contract, one position per strategy, missed-signal log, exit taxonomy, MAE/MFE | DONE |
| Port workflow for your Pine scripts and the **parity harness** against TradingView's trade list (the TradingView connection is available) | BLOCKED on your scripts |
| Underlying-signal strategy type with contract translation (`kind="underlying"` is not honoured yet) | TODO |
| Filters declared but **not enforced**: `min_regime_confidence`, `allowed_regimes`, `cost_gate_min_ratio` | TODO (cheap) |
| Per-contract daily reference series (previous close, daily volatility) | TODO |
| More Pine-exact indicators as scripts need them (the library has ATR, EMA, RMA, RSI, DMI, MACD, VWAP and a few more) | PART |

### 8 Risk
| Item | Status |
|---|---|
| Locked limits, sizing (floor, never round up), capital adequacy, buy-only invariant, cooldown, daily/weekly/drawdown checks, spread and liquidity gate, strategy loss budget, multipliers (from 2 lots, your decision), in-app two-step kill, soft/hard stop | DONE |
| Cross-strategy Portfolio Gate (L4); planned-vs-realized tracked per trade but the slippage buffer does not widen automatically | TODO |
| System controls: high reject rate, clock drift, broker position mismatch | TODO |
| Telegram remote kill is built but nothing polls the bot | PART |
| Dhan P&L-based exit as a broker-side daily-loss backstop (O10) | open decision |

### 9 Execution
| Item | Status |
|---|---|
| Entry limit at ask, +₹2 band, 60 s timeout, exit escalation (limit, IOC lower, MARKET), 30-char tags with order-ID mapping, buy-only ledger, 25-modification cap with reserve, conservative simulator, cost model, handover state machine | DONE |
| Durable intent store (L2), live OMS (L3), order websocket (L5), reconciler (L6), protective stop (L7), UI handover control | TODO |
| Simulator calibration from your real fills | BLOCKED on live fills |
| Cost model rates are placeholders until confirmed on Dhan's rate card (O3) | BLOCKED |

### 10 Lab and 11 Governance
| Item | Status |
|---|---|
| Evaluation, trial ledger (sqrt(N) adjustment), promotion gate, owner-only approval, probation and demotion, generator, tuner, post-mortem, resumable job queue, low-priority worker, **Dhan-only backtester and screen**, agent permission matrix, hash-chained audit, trade dossier, daily config snapshots, encrypted secrets | DONE |
| Tuner is a MAE/MFE what-if, not a re-simulation (the backtester could replace it now) | PART |
| LLM generation mode untested against a real model; local-LLM benchmark (V15); non-sensitive Gemini tasks; market-context agent; ops-assistant explanations | TODO |
| Regime mapping: which strategies run in which regimes (phase 6) | TODO |
| Determinism check: periodic replay of a recorded day must reproduce the same signals (replay exists, nothing schedules or compares) | TODO |
| Lineage: platform code commit is not recorded (the folder is not a git repo) | TODO |
| Change freeze 09:00-16:00 (a process rule, not enforced) | TODO |
| Order/decision log retention period and algo-registration question (V13, O12): ask Dhan | BLOCKED |

### 12 Operations, 13 UI, 14 Reporting
| Item | Status |
|---|---|
| Run Sheet, Safe-to-shut-down, research mode, mandatory close-out vs deferrable research, settings with tighten-now/loosen-next-session, audit | DONE |
| Capacity plan: trading-path priority and caps (only the Lab worker is lowered); nightly backup to a second disk and the cloud (today a DB checkpoint only) | TODO |
| UI pages exist for all 12; **gaps:** position-charts page; Market lacks futures, breadth, VIX; Option Chain lacks OI, IV, Greeks, PCR, walls, max pain; Approvals lacks the evidence/adequacy panel and handover control; Paper Desk lacks the live position chart; Strategies lacks version lineage and promotion history; Risk lacks breach history and planned-vs-realized; System lacks service health, agent cost and config history; real-time is 3-5 s polling, not push | PART |
| Trading History: "this expiry week" preset (uses 7 days), time-of-day buckets finer than hourly | PART |
| Daily report built; **weekly report built but never triggered at close-out** and not shown in the UI; execution-quality section minimal | PART |

### 15-19 Extensibility, verification, risks, phases
| Item | Status |
|---|---|
| Phase 0: Docker/WSL2, TimescaleDB, Redis (decided to defer; DuckDB/SQLite/in-process bus behind the same interfaces) | deferred |
| Kotak Neo adapter and redundant feed (phase 6) | TODO; read the official docs first (V9, O4) |
| Open verification: V2 live index volume, V4, V6, V7 trade book, V8 regeneration, V11 cost rates, V13, V15, V17 TradingView-vs-Dhan parity | BLOCKED/TODO |
| Open design items: O1 retention tiering (your confirmation), O2 formula appendix, O5 UI details, O6 signed bias, O7 delivery plan (never discussed with you), O10 P&L exit | need you |

## 3. Suggested order
1. ~~Make state durable (L2) and wire the Portfolio Gate (L4)~~ **done 2026-11-24.**
2. **Market-hours session with a fresh token** (closes V2/V16, today's-bars question, timestamp offset), then build the **live Dhan feed provider (L1)** from the raw packets it saves.
3. **Live plane (L3, L5, L6, L9, L10, L12)** in paper-shadow mode first: real orders disabled, real order-book reads and reconciliation on.
4. Your go-ahead for the **small live tests (L7, L13)**, then the supervised launcher and watchdog process (L8, L11).
5. In parallel, anything not on the live path: chain-snapshot collector and VIX/futures/breadth (use your Postgres snapshots via a read-only role), enforce the strategy filters, schedule the weekly report, calibrate the regime on the Dhan history, replace the tuner's what-if with the backtester.
6. **Pine ports and the parity harness** as soon as you send the scripts. This is the biggest *value* gap: the platform has only a framework sample strategy, and on real data that sample showed no edge.

## 4. Small hygiene items worth doing soon
- Hard-coded freeze quantity default (1800) and weekday-only calendar (P6).
- `data/` holds your Dhan cache and encrypted settings: back it up, it is excluded from git.
- Nothing runs the `lab-worker` automatically yet.
