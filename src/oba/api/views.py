"""Read-model builders for the UI pages (13.2). Pure functions over Platform state; no mutation."""
from __future__ import annotations

import re
from datetime import timedelta


def market(p) -> dict:
    s = p.snapshot
    if s is None:
        return {"spot": p.spot, "regime": None, "dims": {}, "note": "no regime snapshot yet (needs history)"}
    return {"spot": p.spot, "ts": s.ts.isoformat(), "regime": s.regime, "confidence": s.confidence,
            "stability": s.stability, "unknown": s.unknown, "data_quality": s.data_quality, "why": s.reasons,
            "dims": {k: {"direction": d.direction, "strength": d.strength, "state": d.state, "quality": d.quality,
                         "delta": d.delta} for k, d in s.dims.items()},
            "bars": [{"t": b.start.isoformat(), "o": b.o, "h": b.h, "l": b.l, "c": b.c} for b in p.spot_bars[-120:]]}


_KEY = re.compile(r"^(?P<u>[A-Z]+)-(?P<e>\d{8})-(?P<k>\d+)-(?P<r>CE|PE)$")


def chain(p) -> dict:
    rows: dict[int, dict] = {}
    held = {pos.contract for pl in p.planes.values() for pos in pl.ledger.open.values()}
    for pl in p.planes.values():
        for c, q in pl.quotes.items():
            m = _KEY.match(c)
            if not m:
                continue
            k = int(m["k"])
            rows.setdefault(k, {"strike": k})[m["r"]] = {"bid": q.bid, "ask": q.ask, "ltp": q.ltp, "held": c in held}
    snap = getattr(p, "chain_snapshot", None)
    if snap:                                          # REST snapshot adds IV/OI/Greeks and strikes that have not ticked yet
        for r in snap["rows"]:
            if not any((r[s_] or {}).get("live") for s_ in ("CE", "PE")):
                continue
            row = rows.setdefault(int(r["strike"]), {"strike": int(r["strike"])})
            for side in ("CE", "PE"):
                lg = r[side]
                if lg and lg["live"]:
                    cur = row.get(side) or {"bid": lg["bid"], "ask": lg["ask"], "ltp": lg["ltp"], "held": False}
                    row[side] = {**cur, **{x: lg[x] for x in ("iv", "oi", "prev_oi", "volume", "delta", "theta", "gamma", "vega")}}
    spot = p.spot or (snap or {}).get("spot", 0.0)
    atm = min(rows, key=lambda k: abs(k - spot)) if rows and spot else None     # nearest LISTED strike
    out = sorted(rows.values(), key=lambda r: r["strike"])
    for r in out:
        r["atm"] = r["strike"] == atm
        r["grid"] = r["strike"] % p.profile.strike_grid == 0
    ce, pe = rows.get(int(atm), {}).get("CE") if atm else None, rows.get(int(atm), {}).get("PE") if atm else None
    straddle = (ce["ltp"] + pe["ltp"]) if ce and pe else None
    from ..brokers.dhan.chain import pcr
    return {"spot": spot, "atm": atm, "straddle": straddle, "rows": out, "pcr": pcr(snap) if snap else None,
            "snapshot_ts": snap["ts"].isoformat(timespec="seconds") if snap else None,
            "note": "IV/Greeks/OI come from the REST chain snapshot (every ~10 s)" if snap else
                    "No chain snapshot yet: IV/Greeks/OI need the live session (python -m oba live)"}


def paper(p) -> list[dict]:
    out = []
    for key, pl in p.planes.items():
        v = pl.runtime.version
        pos = next(iter(pl.ledger.open.values()), None)
        out.append({
            "version": v, "plane": pl.plane_name, "name": pl.spec.name + (" [gated]" if pl.gate is not None else ""),
            "mode": p.registry.mode.get(v, "PAPER"),
            "equity": pl.acct.equity, "day_pnl": pl.acct.day_pnl, "consecutive_losses": pl.acct.consecutive_losses,
            "state": "in_position" if pos else ("armed" if any(pl.runtime.is_warm(k) for k in pl.runtime.inst) else "not_warm"),
            "instances": {pl.runtime.contract_key(k): pl.runtime.is_warm(k) for k in pl.runtime.inst},
            "position": None if not pos else {"contract": pos.contract, "qty": pos.qty, "entry": pos.entry_px,
                                              "stop": pl.managed.stop if pl.managed else pos.stop, "target": pos.target,
                                              "mark": pl.quotes.get(pos.contract).bid if pl.quotes.get(pos.contract) else None},
            "trades": [{"contract": t.contract, "net": t.net, "r": t.r, "reason": t.reason, "costs": t.costs} for t in pl.trips],
            "decisions": [{"signal": d.signal_id, "outcome": d.outcome, "reasons": d.reasons} for d in pl.log[-50:]],
            "missed": [{"signal": m.signal_id, "reason": m.reason} for m in pl.runtime.missed[-50:]]})
    return out


def risk(p) -> dict:
    L = p.limits
    eq = sum(pl.acct.equity for pl in p.planes.values()) / max(len(p.planes), 1) if p.planes else p.equity
    pos = [x for pl in p.planes.values() for x in pl.ledger.open.values()]
    open_risk = sum(max(x.entry_px - x.stop, 0) * x.qty for x in pos)
    prem = sum(x.entry_px * x.qty for x in pos)
    day = sum(pl.acct.day_pnl for pl in p.planes.values())
    return {"equity": eq, "limits": {"per_trade_pct": L.per_trade_pct, "daily_loss_pct": L.daily_loss_pct,
                                     "weekly_loss_pct": L.weekly_loss_pct, "drawdown_pause_pct": L.drawdown_pause_pct,
                                     "aggregate_open_risk_pct": L.aggregate_open_risk_pct,
                                     "premium_deployed_pct": L.premium_deployed_pct, "max_concurrent": L.max_concurrent},
            "usage": {"daily_loss_pct": max(-day, 0) / eq * 100, "open_risk_pct": open_risk / eq * 100,
                      "premium_pct": prem / eq * 100, "concurrent": len(pos)},
            "skipped": p.skipped[-100:]}


def lab(p) -> dict:
    from ..lab.promotion import MIN_DAYS, MIN_TRADES
    from ..strategy.model import SIGNAL_REGISTRY
    p.registry.reload()                         # the Lab worker (another process) may have changed modes
    hd = max(p.history_days(), len({b.start.date() for b in p.spot_bars}))
    specs = {v: {"name": d["name"], "origin": o, "hypothesis": d.get("hypothesis", "")} for v, d, o in p.lab.specs()}
    ev = p.lab.latest_evidence()
    try:                                         # coverage of the Dhan-only history cache (the backtester's data)
        from ..backtest.sources import ParquetSource
        hist = ParquetSource(p.lab_ctx.hist_dir).coverage()
    except Exception as e:                       # foreign/untagged data in the cache is reported, not hidden
        hist = {"error": str(e)[:200]}
    drift = None
    try:                                         # ML step 2 output (learned regimes + drift), written by the Lab worker
        import json
        from pathlib import Path
        f = Path(p.lab_ctx.hist_dir).parent / "ml" / "drift.json"
        drift = json.loads(f.read_text()) if f.exists() else None
        f = f.parent / "meta_report.json"
        meta = json.loads(f.read_text()) if f.exists() else None
        f = f.parent / "allocator_report.json"
        alloc = json.loads(f.read_text()) if f.exists() else None
    except Exception:
        drift = meta = alloc = None
    book = None
    try:                                         # Strategy Book backtest + validation + parity (Lab job "book")
        import json as _j
        from pathlib import Path as _P
        f = _P(p.lab_ctx.hist_dir).parent / "book" / "backtest.json"
        book = _j.loads(f.read_text()) if f.exists() else None
        if book:
            book.pop("signals", None)
    except Exception:
        book = None
    sc = getattr(p, "ml_scorer", None)
    ml_live = None if sc is None else {"scored": sc.scored, "errors": sc.errors, "model": sc.meta_info,
                                       "recent": list(reversed(getattr(p, "ml_last", [])[-12:]))}
    return {"book": book, "drift": drift, "meta": meta, "alloc": alloc, "ml_live": ml_live, "hist": hist, "trials": p.trials.count(), "active_paper": p.trials.active_paper(), "modes": dict(p.registry.mode),
            "probation": dict(p.registry.probation), "history_days": hd,
            "history_note": "findings from short histories are low-confidence" if hd < 30 else "",
            "specs": specs, "evidence": ev, "need": {"trades": MIN_TRADES, "days": MIN_DAYS},
            "jobs": p.lab.jobs(30), "runs": p.lab.runs()[:20], "reports": p.lab.reports()[:20],
            "blocks": sorted(SIGNAL_REGISTRY), "auto_generate": bool(p.settings.get("lab.auto_generate"))}


def system(p) -> dict:
    ok, bad = p.audit.verify()
    h = p.collector.health.status(p.now())
    return {"audit_ok": ok, "audit_first_bad": bad, "feed": h, "ticks": p.collector.n_ticks, "bad_ticks": p.collector.n_bad,
            "audit_recent": p.audit.rows()[-40:], "runsheet": p.runsheet.view(),
            "backfill": getattr(getattr(p, "last_backfill", None), "__dict__", None)}


# ------------------------------------------------------------------------------------------------ trading desk
def _chain_levels(snap: dict | None, spot: float) -> dict:
    """Max pain and the OI walls from the REST chain snapshot (near-the-money strikes only)."""
    if not snap or not spot:
        return {}
    rows = [r for r in snap["rows"] if abs(r["strike"] - spot) <= 1500]
    oi = lambda r, s: (r[s] or {}).get("oi", 0) or 0
    if not rows or not any(oi(r, "CE") or oi(r, "PE") for r in rows):
        return {}
    ks = [r["strike"] for r in rows]
    pain = {k: sum(oi(r, "CE") * max(k - r["strike"], 0) + oi(r, "PE") * max(r["strike"] - k, 0) for r in rows) for k in ks}
    above = [r for r in rows if r["strike"] >= spot] or rows
    below = [r for r in rows if r["strike"] <= spot] or rows
    ce, pe = max(above, key=lambda r: oi(r, "CE")), max(below, key=lambda r: oi(r, "PE"))
    atm = min(rows, key=lambda r: abs(r["strike"] - spot))
    ivs = [x for x in ((atm["CE"] or {}).get("iv"), (atm["PE"] or {}).get("iv")) if x]
    return {"max_pain": int(min(pain, key=pain.get)), "call_wall": int(ce["strike"]), "call_wall_oi": oi(ce, "CE"),
            "put_wall": int(pe["strike"]), "put_wall_oi": oi(pe, "PE"), "atm_iv": round(sum(ivs) / len(ivs), 2) if ivs else None}


def desk(p, plane: str = "PAPER") -> dict:
    """One call for the trading desk: market strip, positions, today's signals (with the model's take/skip), strategies
    and risk. plane: PAPER (paper trading) or GATED (the shadow plane that mirrors what live would do)."""
    import json
    from pathlib import Path
    ch = chain(p)
    snap = getattr(p, "chain_snapshot", None)
    spot = ch["spot"] or p.spot
    s = p.snapshot
    day0 = p.spot_bars[0].o if p.spot_bars else None
    prev = None
    try:
        d = p.spot_bars[-1].start.date() if p.spot_bars else None
        prev = p.store.last_close_before(p.spot_inst, d) if d else None
    except Exception:
        pass
    learned, conf = None, None
    sc = getattr(p, "ml_scorer", None)
    if sc is not None and p.spot_bars:
        try:
            sc._load()
            d0 = p.spot_bars[-1].start.date()             # the model reads 1-minute candles (15-min bars need >= 12 of them); spot_bars are 3-minute
            today = p.store.candle_objs(p.spot_inst, 1, d0)
            if today:
                learned, conf = sc.regime_at(today, today[-1].start + timedelta(minutes=1))
        except Exception:
            pass
    dte = None
    try:
        dte = p.profile.dte(p.now().date(), p.expiry)
    except Exception:
        pass
    straddle = ch.get("straddle")
    strip = {"spot": spot, "prev_close": prev, "chg": (spot - prev) if prev and spot else None,
             "chg_pct": (spot / prev - 1) * 100 if prev and spot else None, "day_open": day0,
             "rule_regime": s.regime if s else None, "rule_confidence": s.confidence if s else None,
             "rule_why": s.reasons if s else [], "learned_regime": learned, "learned_conf": conf,
             "atm": ch.get("atm"), "straddle": straddle, "implied_move_pct": straddle / spot * 100 if straddle and spot else None,
             "pcr": ch.get("pcr"), **_chain_levels(snap, spot), "vix": getattr(p, "vix", None),
             "expiry": p.expiry.isoformat() if getattr(p, "expiry", None) else None, "dte": dte,
             "snapshot_ts": ch.get("snapshot_ts"), "bars": [{"t": b.start.isoformat(), "o": b.o, "h": b.h, "l": b.l, "c": b.c}
                                                           for b in p.spot_bars[-375:]]}
    ml = Path(p.data_dir) / "ml"
    edge = {}
    try:
        edge = (json.loads((ml / "drift.json").read_text()).get("strategies") or {})
    except Exception:
        pass
    scores = {r["signal_id"]: r for r in getattr(p, "ml_last", []) if r.get("signal_id")}
    planes = [pl for pl in p.planes.values() if pl.plane_name == plane]
    positions, signals, strategies = [], [], []
    for pl in planes:
        v = pl.runtime.version
        for pos in pl.ledger.open.values():
            q = pl.quotes.get(pos.contract)
            mark = q.bid if q else None
            stop = pl.managed.stop if pl.managed else pos.stop
            positions.append({"version": v, "strategy": pl.spec.name, "contract": pos.contract, "qty": pos.qty,
                              "entry": pos.entry_px, "stop": stop, "target": pos.target, "mark": mark,
                              "upnl": (mark - pos.entry_px) * pos.qty if mark else None,
                              "risk_left": max(pos.entry_px - stop, 0) * pos.qty if stop else None})
        for dl in pl.log[-40:]:
            sc_ = scores.get(dl.signal_id) or {}
            signals.append({"ts": dl.ts, "version": v, "strategy": pl.spec.name, "signal_id": dl.signal_id,
                            "outcome": dl.outcome, "reasons": dl.reasons, "p_win": sc_.get("p_win"),
                            "model_take": sc_.get("take"), "alloc_weight": sc_.get("alloc_weight"), "hmm_state": sc_.get("hmm_state")})
        e = edge.get(v) or {}
        w = None
        if sc is not None and getattr(sc, "alloc", None) is not None and learned:
            try:
                w = sc.alloc.weight(v, learned)[0]
            except Exception:
                pass
        strategies.append({"version": v, "name": pl.spec.name, "mode": p.registry.mode.get(v, "PAPER"),
                           "state": "in_position" if pl.ledger.open else ("armed" if any(pl.runtime.is_warm(k) for k in pl.runtime.inst) else "warming"),
                           "day_pnl": pl.acct.day_pnl, "trades": len(pl.trips), "wins": sum(1 for t in pl.trips if t.net > 0),
                           "r_today": round(sum(t.r for t in pl.trips), 2), "consecutive_losses": pl.acct.consecutive_losses,
                           "edge": e.get("edge"), "regime_weight": w,
                           "trips": [{"contract": t.contract, "net": t.net, "r": round(t.r, 2), "reason": t.reason} for t in pl.trips]})
    signals.sort(key=lambda x: x["ts"], reverse=True)
    rk = risk(p)
    rk.pop("skipped", None)
    trips = [t for pl in planes for t in pl.trips]
    flt = None
    try:
        flt = json.loads((ml / "filter.json").read_text())
    except Exception:
        pass
    filt = {"active": bool(flt and flt.get("active")) and plane == "PAPER", "reason": (flt or {}).get("reason"),
            "since": (flt or {}).get("since")}
    book = getattr(p, "book", None)
    return {"plane": plane, "strip": strip, "ml_filter": filt, "book": book.view() if book is not None and plane == "PAPER" else None, "positions": positions, "signals": signals[:80], "strategies": strategies,
            "risk": rk, "totals": {"day_pnl": sum(pl.acct.day_pnl for pl in planes), "trades": len(trips),
                                   "wins": sum(1 for t in trips if t.net > 0), "r": round(sum(t.r for t in trips), 2),
                                   "open": len(positions), "signals": len(signals),
                                   "model_skips": sum(1 for x in signals if x["model_take"] is False),
                                   "ml_skipped": sum(1 for x in signals if any(str(r).startswith("ML_SKIP") for r in x["reasons"]))}}
