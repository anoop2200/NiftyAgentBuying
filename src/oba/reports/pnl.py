"""Daily P&L report (15:30): every paper book of the day, combined and by strategy, saved under the app's name and sent
over Telegram. Figures are net of costs. Paper only: nothing in this report was sent to the broker."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from pathlib import Path

APP_NAME = "Options Control Room"
FILE_STEM = "OptionsControlRoom"

REASONS = {"SL": "stop loss", "TRAIL_SL": "trailing stop", "ST_FLIP": "Supertrend flip", "SQUARE_OFF": "15:15 square-off",
           "END": "last bar of the day", "KILL": "kill switch", "FORCED_EXIT": "forced exit", "TARGET": "target",
           "STOP": "stop", "TIME": "time exit"}


def _rs(x: float, sign: bool = True) -> str:
    v = round(float(x or 0))
    s = f"₹{abs(v):,}"
    return (("+" if v > 0 else "−" if v < 0 else "") + s) if sign else ("−" + s if v < 0 else s)


def _row_from_book(t: dict) -> dict:
    return {"book": "PARALLEL" if t["sid"].startswith("N") else "BOOK", "id": t["sid"], "name": t["name"], "net": float(t["pnl"]),
            "cost": float(t.get("cost") or 0), "side": t["side"], "strike": t["strike"], "entry": t["entry"], "exit": t["exit"],
            "entry_time": t["entry_time"], "exit_time": t["exit_time"], "reason": t["reason"]}


def _row_from_trip(rt, book: str) -> dict:
    parts = str(rt.contract).split("-")
    return {"book": book, "id": "", "name": rt.strategy, "net": float(rt.net), "cost": float(rt.costs), "side": parts[-1] if parts else "",
            "strike": parts[-2] if len(parts) > 2 else rt.contract, "entry": rt.entry_px, "exit": rt.exit_px,
            "entry_time": "", "exit_time": "", "reason": rt.reason}


BOOKS = [("BOOK", "Strategy Book (U1, PB, Q1-Q8)"), ("PARALLEL", "Parallel set (N1-N8)"),
         ("LAB", "Lab paper strategies"), ("GATED", "Shadow live (gated plane)")]


def _agg(rows: list[dict]) -> dict:
    pn = [r["net"] for r in rows]
    win, loss = [x for x in pn if x > 0], [x for x in pn if x <= 0]
    return {"trades": len(pn), "won": len(win), "lost": len(loss), "net": round(sum(pn), 2),
            "win_rate": round(len(win) / len(pn), 3) if pn else None, "costs": round(sum(r["cost"] for r in rows), 2),
            "pf": round(sum(win) / -sum(loss), 2) if loss and sum(loss) < 0 else None}


QTY = 65


def _m(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def peak_capital(rows: list[dict]) -> dict:
    """Most premium held at the same time (entry price x 65 of every position open at that minute). Option buying needs
    no margin, so this premium is the cash a live account would have needed at that moment."""
    iv = [(_m(r["entry_time"]), _m(r["exit_time"]), float(r["entry"]) * QTY, r.get("id") or r.get("sid") or r.get("name"))
          for r in rows if r.get("entry_time") and r.get("exit_time")]
    best = {"peak": 0.0, "time": None, "positions": 0, "open": []}
    for t0, _, _, _ in iv:
        live = [x for x in iv if x[0] <= t0 < x[1] or x[0] == t0]
        amt = sum(x[2] for x in live)
        if amt > best["peak"]:
            best = {"peak": round(amt, 0), "time": f"{t0 // 60:02d}:{t0 % 60:02d}", "positions": len(live), "open": [x[3] for x in live]}
    best["max_positions"] = max((sum(1 for x in iv if x[0] <= t0 < x[1] or x[0] == t0) for t0, *_ in iv), default=0)
    best["sum_all"] = round(sum(x[2] for x in iv), 0)              # if every trade of the day had been open at once
    return best


def history_capital(trades: list[dict]) -> dict | None:
    """Peak simultaneous premium per day over a set of trades (backtest or paper history)."""
    by = defaultdict(list)
    for t in trades:
        by[t["day"]].append(t)
    if not by:
        return None
    days = {d: peak_capital(ts) for d, ts in by.items()}
    worst = max(days.items(), key=lambda kv: kv[1]["peak"])
    peaks = sorted(v["peak"] for v in days.values())
    return {"days": len(days), "worst_day": worst[0], "worst_peak": worst[1]["peak"], "worst_positions": worst[1]["positions"],
            "worst_open": worst[1]["open"], "median_peak": peaks[len(peaks) // 2],
            "max_positions": max(v["max_positions"] for v in days.values())}


def build(day: date, book_view: dict | None, book_history: list[dict], lab_trips: list, gated_trips: list,
          context: dict | None = None, backtest_trades: list[dict] | None = None, lab_capital: dict | None = None) -> dict:
    rows = [_row_from_book(t) for t in (book_view or {}).get("trades", [])]
    rows += [_row_from_trip(rt, "LAB") for rt in lab_trips] + [_row_from_trip(rt, "GATED") for rt in gated_trips]
    paper = [r for r in rows if r["book"] != "GATED"]                        # the gated plane mirrors live: not added in
    by_strategy = defaultdict(list)
    for r in rows:
        by_strategy[(r["book"], r["id"] or r["name"])].append(r)
    strategies = []
    for (book, key), rs in by_strategy.items():
        strategies.append({"book": book, "id": rs[0]["id"], "name": rs[0]["name"], **_agg(rs), "trades_detail": rs})
    strategies.sort(key=lambda s: -s["net"])
    idle, missed = [], []
    for s in (book_view or {}).get("strategies", []):
        if s.get("trade") or s.get("position"):
            continue
        sig = [g for g in s.get("signals", []) if "bought" not in g.get("result", "")]
        (missed if sig else idle).append({"id": s["sid"], "name": s["name"],
                                          "why": "; ".join(f"{g['time']} {g['result']}" for g in sig)})
    month = day.strftime("%Y-%m")
    mtd = [t for t in book_history if str(t.get("day", "")).startswith(month)]
    book_rows = [r for r in rows if r["book"] in ("BOOK", "PARALLEL")]
    today = peak_capital(book_rows)
    lab_peak = float((lab_capital or {}).get("peak_premium") or 0)
    capital = {"today": today, "today_book": peak_capital([r for r in book_rows if r["book"] == "BOOK"])["peak"],
               "today_parallel": peak_capital([r for r in book_rows if r["book"] == "PARALLEL"])["peak"],
               "lab_peak": round(lab_peak, 0), "all_upper_bound": round(today["peak"] + lab_peak, 0),
               "backtest": history_capital(backtest_trades or []),
               "paper_history": history_capital([t for t in book_history])}
    best = max(paper, key=lambda r: r["net"], default=None)
    worst = min(paper, key=lambda r: r["net"], default=None)
    return {"app": APP_NAME, "title": f"{APP_NAME} — Daily P&L {day.isoformat()}", "date": day.isoformat(),
            "combined": _agg(paper), "books": {b: _agg([r for r in rows if r["book"] == b]) for b, _ in BOOKS},
            "strategies": strategies, "not_traded": missed, "no_signal": idle,
            "best": best, "worst": worst, "capital": capital,
            "month_to_date": {"month": month, "book": _agg([_row_from_book(t) for t in mtd if not t["sid"].startswith("N")]),
                              "parallel": _agg([_row_from_book(t) for t in mtd if t["sid"].startswith("N")])},
            "context": context or {}}


def telegram_text(rep: dict) -> str:
    """Phone-friendly plain text, under Telegram's limit."""
    d = date.fromisoformat(rep["date"])
    c = rep["combined"]
    L = [f"📊 {rep['app']} — Daily P&L", f"{d:%a %d %b %Y} · paper trading, nothing sent to the broker", ""]
    if c["trades"]:
        L.append(f"{'🟢' if c['net'] > 0 else '🔴' if c['net'] < 0 else '⚪'} Combined {_rs(c['net'])} net · {c['trades']} trades · "
                 f"{c['won']} won ({round(100 * (c['win_rate'] or 0))}%)")
        L.append(f"Costs {_rs(c['costs'], False)}" + (f" · PF {c['pf']}" if c["pf"] else ""))
        if rep["best"] and rep["worst"] and c["trades"] > 1:
            b, w = rep["best"], rep["worst"]
            L.append(f"Best {_rs(b['net'])} {b['id'] or b['name']} · worst {_rs(w['net'])} {w['id'] or w['name']}")
    else:
        L.append("⚪ No paper trades today.")
    cap = rep.get("capital") or {}
    if cap:
        t = cap["today"]
        L += ["", "💰 Capital (premium held at once; option buying needs no margin)"]
        if t["peak"]:
            L.append(f"Peak today {_rs(t['peak'], False)} at {t['time']} · {t['positions']} open: {', '.join(t['open'])}")
            L.append(f"   Book {_rs(cap['today_book'], False)} · Parallel {_rs(cap['today_parallel'], False)} at their own peaks")
        else:
            L.append("Peak today ₹0 (no book position)")
        if cap.get("lab_peak"):
            L.append(f"Lab strategies peak {_rs(cap['lab_peak'], False)} → all together at most {_rs(cap['all_upper_bound'], False)}")
        bt = cap.get("backtest")
        if bt:
            L.append(f"Backtest, all 18 strategies ({bt['days']} days with trades): worst day {_rs(bt['worst_peak'], False)} "
                     f"({date.fromisoformat(bt['worst_day']):%d %b}, {bt['worst_positions']} open), typical day {_rs(bt['median_peak'], False)}, "
                     f"max {bt['max_positions']} open at once")
        eq = (rep.get("context") or {}).get("equity")
        worst = max([t["peak"], cap.get("all_upper_bound") or 0] + ([bt["worst_peak"]] if bt else []))
        if eq and worst > eq:
            L.append(f"⚠️ That is above your capital of {_rs(eq, False)}: live, the risk limits would skip some of these trades")
        elif eq:
            L.append(f"Within your capital of {_rs(eq, False)}")
        ph = cap.get("paper_history")
        if ph and ph["days"] > 1:
            L.append(f"Paper so far ({ph['days']} days): worst {_rs(ph['worst_peak'], False)} on {date.fromisoformat(ph['worst_day']):%d %b}")
    L += ["", "Books"]
    for key, label in BOOKS:
        a = rep["books"][key]
        if a["trades"] or key in ("BOOK", "PARALLEL"):
            L.append(f"• {label}: {_rs(a['net']) if a['trades'] else '—'} ({a['trades']} trade{'s' if a['trades'] != 1 else ''})")
    if rep["strategies"]:
        L += ["", "By strategy"]
        for s in rep["strategies"]:
            ico = "🟢" if s["net"] > 0 else "🔴" if s["net"] < 0 else "⚪"
            tag = f"{s['id']} " if s["id"] else ""
            L.append(f"{ico} {tag}{s['name']}  {_rs(s['net'])}" + (" (shadow)" if s["book"] == "GATED" else ""))
            for t in s["trades_detail"][:3]:
                when = f" · {t['entry_time']}–{t['exit_time']}" if t["entry_time"] else ""
                L.append(f"   {t['strike']} {t['side']} {t['entry']:.2f}→{t['exit']:.2f}{when} · {REASONS.get(t['reason'], t['reason'])}")
    if rep["not_traded"]:
        L += ["", "Signalled, not traded"]
        L += [f"• {m['id']} {m['name']}: {m['why']}" for m in rep["not_traded"]]
    if rep["no_signal"]:
        L += ["", "No signal: " + ", ".join(m["id"] for m in rep["no_signal"])]
    m = rep["month_to_date"]
    if m["book"]["trades"] or m["parallel"]["trades"]:
        L += ["", f"Month to date ({date.fromisoformat(m['month'] + '-01'):%b}): Book {_rs(m['book']['net'])} / {m['book']['trades']}t · "
                  f"Parallel {_rs(m['parallel']['net'])} / {m['parallel']['trades']}t"]
    cx = rep.get("context") or {}
    notes = []
    if cx.get("kill", {}).get("hard") or cx.get("kill", {}).get("soft"):
        notes.append("kill switch was on")
    if cx.get("expiry_day"):
        notes.append("expiry day")
    if cx.get("regime"):
        notes.append(f"regime {cx['regime']}")
    if cx.get("errors"):
        notes.append(f"{cx['errors']} engine warning(s), see the app")
    if notes:
        L += ["", "Notes: " + " · ".join(notes)]
    text = "\n".join(L)
    return text if len(text) <= 3500 else text[:3450] + "\n… (full report in the app)"


def save(rep: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{FILE_STEM}_Daily_PnL_{rep['date']}"
    (out_dir / f"{stem}.json").write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    (out_dir / f"{stem}.txt").write_text(telegram_text(rep), encoding="utf-8")
    return out_dir / f"{stem}.txt"
