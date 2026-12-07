# Market-day runbook (shadow live session)

Shadow = real Dhan market data, real strategy/risk/gate logic, orders built and validated exactly as Dhan would receive them,
journaled, filled by the simulator. **Nothing is ever sent to the broker.** All REST calls are GET-only (allow-list enforced).

## Start: double-click `run_live.bat` (about 09:00 on a trading day, or any time to review)
It does everything in order:
1. Rebuilds the control-room UI if its source changed (needs Node.js; skipped otherwise).
2. Starts the Lab worker (minimised window); restarts it when idle if the code changed since it started.
3. Asks for a control-room PIN (your choice, this session only).
4. Starts the SHADOW live session with the Dhan token saved (encrypted) at an earlier start; if none is saved or it expired,
   asks once for today's token (hidden input) and saves it encrypted for this Windows user.
5. Opens http://127.0.0.1:8780 in the browser as soon as it answers. Sign in with the PIN.
6. Weekend, holiday, no token or Dhan unreachable: opens the control room in **REVIEW mode** instead (your data, no market
   feed, nothing trades): trades, research, settings, the Needs-you list, and token entry all work.
7. After the close: saves today's Dhan history, runs the research (dataset, drift, take/skip model, allocator, filter rule) and
   shows "RESEARCH RUNNING - please do not shut down" until it is done (normally by 16:00).

In the control room: the bell at the top counts what needs you; the **Paper desk / Live desk** switch is next to it.
Manual equivalents: `.venv\Scripts\python -m oba live <PIN>`, `... -m oba review <PIN>`, `... -m oba lab-worker`.

## What to watch on the Live desk
- Packets vs **unparsed** (should be ~0). Unparsed > 1% means the binary layout differs: the raw packet is not stored by `live`,
  so run `scripts/dhan_smoke.py --feed-seconds 60` once at 09:20 as well (it saves raw samples).
- **Timestamp fix / skew**: 0/0 expected. -19800 means the feed epoch was IST-as-UTC and was corrected automatically.
- **Foreign activity**: other systems trading NIFTY options on this account pause the gated entries; clears when they stop.
- **Journal problems**: any row listing a rejection reason is a defect the live path would have hit. Report them.
- Run Sheet: `live allowed` stays blocked in shadow (collector/eod steps unwired); this does not stop paper/shadow trading.

## Strategy book (paper)
The ten Strategy Book strategies (Pivot Breakout Call U1, Opening-Range Breakdown Put PB, Momentum Burst Call Q1, Afternoon
Trend Call Q2, Afternoon VWAP Call Q3, VWAP Breakout Call Q4, Morning Breakdown Put Q5, Afternoon Breakdown Put Q6, Trend
Breakdown Put Q7, Afternoon Scalp Call Q8) paper-trade every session: one lot, one trade per strategy per day, never sent to
the broker. Watch them on the Paper desk ("Strategy book" card). After the close the Lab re-runs their backtest, checks the
specification's reference trades and compares paper with backtest (Lab, "Strategy book: backtest"). Turn off with the
setting `book.enabled`. Manual run: `python -m oba book-backtest`.

The parallel set N1-N8 (SAR Volatility Call/Put, Camarilla Breakout Call, SAR Trend Put, Smooth Trend Put, Late
Opening-Range Call, Late SAR Call, Early SAR Call) paper-trades alongside, marked "Parallel". Its own spec says paper
forward-test only.

## Daily P&L report (15:30)
At close-out the app writes `data/reports/OptionsControlRoom_Daily_PnL_<date>.txt` (and `.json`) and sends the same text to
Telegram: combined P&L, each book, every strategy that traded (strike, prices, times, exit reason), signals not traded,
month to date. Its switch is `telegram.daily_report` (on); the other alerts stay under `telegram.enabled`.

## After 15:30
The session closes out by itself (reports, archive, backup per the Run Sheet) and the API stays up until Ctrl+C.

## Still NOT verified / not built (needs your go-ahead for any live order test)
- Real order placement (guarded off; `/handover/live` returns 403). Super Order / stop leg, MARKET behaviour, trade-book tag propagation.
- Order-update websocket is built (`brokers/dhan/orderfeed.py`) but not yet attached; books are polled every 15 s instead.
- Index volume in the live packet, OI cadence, today's-bars-in-history: observed by today's run, verify from the data it records.
- Freeze quantity (setting `instrument.freeze_qty`=1800) is unconfirmed; set `instrument.freeze_qty_confirmed` after checking the NSE circular.
- Holidays: only the four seen in Dhan history are set (`calendar.holidays`); add future exchange holidays.
- India VIX is shown live on the Desk (display only, not yet used by the regime or risk); chain / breadth are not collected live yet; the regime runs on index bars alone (confidence ~0.8, some dimensions unknown).
