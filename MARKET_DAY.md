# Market-day runbook (shadow live session)

Shadow = real Dhan market data, real strategy/risk/gate logic, orders built and validated exactly as Dhan would receive them,
journaled, filled by the simulator. **Nothing is ever sent to the broker.** All REST calls are GET-only (allow-list enforced).

## Before 09:15 (about 09:00)
1. Fresh/valid Dhan token in this shell only (never saved):
   `$env:DHAN_ACCESS_TOKEN = "<token>"`
2. Start (PIN is yours to choose):
   `.venv\Scripts\python -m oba live <PIN>`
   It validates the token (profile), downloads the public instrument master, picks the next weekly expiry, subscribes the index plus
   +-10 strikes (100-grid) of CE/PE, and serves the control room at http://127.0.0.1:8765 (page **Live (shadow)**).
3. Optional, separate window: `.venv\Scripts\python -m oba lab-worker` (low-priority research; leave off on day one if you prefer).

## What to watch on the Live (shadow) page
- Packets vs **unparsed** (should be ~0). Unparsed > 1% means the binary layout differs: the raw packet is not stored by `live`,
  so run `scripts/dhan_smoke.py --feed-seconds 60` once at 09:20 as well (it saves raw samples).
- **Timestamp fix / skew**: 0/0 expected. -19800 means the feed epoch was IST-as-UTC and was corrected automatically.
- **Foreign activity**: other systems trading NIFTY options on this account pause the gated entries; clears when they stop.
- **Journal problems**: any row listing a rejection reason is a defect the live path would have hit. Report them.
- Run Sheet: `live allowed` stays blocked in shadow (collector/eod steps unwired); this does not stop paper/shadow trading.

## After 15:30
The session closes out by itself (reports, archive, backup per the Run Sheet) and the API stays up until Ctrl+C.

## Still NOT verified / not built (needs your go-ahead for any live order test)
- Real order placement (guarded off; `/handover/live` returns 403). Super Order / stop leg, MARKET behaviour, trade-book tag propagation.
- Order-update websocket is built (`brokers/dhan/orderfeed.py`) but not yet attached; books are polled every 15 s instead.
- Index volume in the live packet, OI cadence, today's-bars-in-history: observed by today's run, verify from the data it records.
- Freeze quantity (setting `instrument.freeze_qty`=1800) is unconfirmed; set `instrument.freeze_qty_confirmed` after checking the NSE circular.
- Holidays: only the four seen in Dhan history are set (`calendar.holidays`); add future exchange holidays.
- VIX / chain / breadth are not collected live yet; the regime runs on index bars alone (confidence ~0.8, some dimensions unknown).
