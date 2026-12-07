"""CLI: python -m oba selftest | serve | replay <parquet glob>.  Live trading is NOT launchable from here (owner go-ahead, O8)."""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path

from .app.platform import Platform
from .app.synthetic import synthetic_context, synthetic_day
from .core.instruments import InstrumentProfile

PORT = int(os.environ.get("OBA_PORT", "8780"))      # control-room port (8765 clashed with another local program); run_live.ps1 reads the same value
from .strategy import signals  # noqa: F401
from .strategy.model import ExitPlan, StrategySpec


def build(data_dir: Path, day: date, expiry: date, equity: float = 50_000.0, clock=None) -> Platform:
    prof = InstrumentProfile("NIFTY", 65, 0.05, 50, 1800, [expiry])
    return Platform(prof, expiry, equity, data_dir, context_provider=synthetic_context,
                    now=clock or (lambda: datetime(day.year, day.month, day.day, 15, 40)))


def run_day(p: Platform, ticks) -> tuple[bool, list[str]]:
    p.startup()
    for t in ticks:
        p.on_tick(t)
    return p.close_out()


def selftest() -> int:
    day, expiry = date(2026, 11, 24), date(2026, 12, 1)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        p = build(Path(d), day, expiry)
        p.add_strategy(StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                    exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True)))
        safe, out = run_day(p, synthetic_day(day, expiry))
        rep = p.last_report
        print("safe_to_shutdown:", safe, out)
        print("paper:", rep["paper"]["total"])
        print("skipped:", rep["skipped"])
        print("audit_ok:", p.audit.verify()[0])
        return 0 if safe and p.audit.verify()[0] else 1


def _opt(argv: list[str], name: str, default=None):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default


def _history_commands(cmd: str, argv: list[str]) -> int:
    """hist-fetch <from> <to> [--out dir] [--window N] [--no-options] [--refresh]   (DHAN data only; needs DHAN_ACCESS_TOKEN)
       backtest   <from> <to> [--data-dir data] [--sample] [--versions v1,v2] [--no-stress] [--spread PCT]"""
    import os
    pos = [a for i, a in enumerate(argv[2:], 2) if not a.startswith("--") and not (i > 2 and argv[i - 1] in ("--out", "--window", "--data-dir", "--versions", "--spread"))]
    if len(pos) < 2:
        print(_history_commands.__doc__); return 2
    start, end = date.fromisoformat(pos[0]), date.fromisoformat(pos[1])
    data = Path(_opt(argv, "--data-dir", "data"))
    if cmd == "hist-fetch":
        from .backtest.fetch import fetch_range
        from .brokers.dhan.client import DhanClient, HttpxTransport
        from .brokers.dhan.smoke import ReadOnlyTransport
        from .core.audit import AuditLog
        from .core.secretbox import default_box
        from .core.settings import SettingsService
        tok = os.environ.get("DHAN_ACCESS_TOKEN", "")
        cid = os.environ.get("DHAN_CLIENT_ID") or SettingsService(AuditLog(":memory:"), str(data / "settings.db"), default_box()).get("dhan.client_id")
        if not tok or not cid:
            print("Set DHAN_ACCESS_TOKEN (and import the client id) first."); return 2
        client = DhanClient(ReadOnlyTransport(HttpxTransport()), cid, tok)       # read-only by construction
        res = fetch_range(client, start, end, Path(_opt(argv, "--out", str(data / "hist"))), options="--no-options" not in argv,
                          window=int(_opt(argv, "--window", 5)), refresh="--refresh" in argv)
        print({k: (v if k != "problems" else v[:6]) for k, v in res.items()})
        return 0
    from .lab.automation import LabRunner, open_lab
    from .strategy.model import spec_to_dict
    ctx, runner = open_lab(data)
    versions = [v for v in (_opt(argv, "--versions", "") or "").split(",") if v]
    if "--sample" in argv:
        sample = StrategySpec("sample-ema-vwap", "ema_vwap_cross", {"fast": 5, "slow": 13},
                              exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True), hypothesis="sample EMA/VWAP cross")
        v = sample.version()
        ctx.store.save_spec(v, spec_to_dict(sample), "owner")
        ctx.trials.register(v, sample.name, "owner", sample.hypothesis)
        versions.append(v)
    if not versions:
        print("choose --sample or --versions"); return 2
    jid = ctx.store.enqueue("backtest", {"versions": versions, "date_from": start.isoformat(), "date_to": end.isoformat(),
                                         "stress": "--no-stress" not in argv, "spread_pct": float(_opt(argv, "--spread", 0.25))}, priority=1)
    print("running backtest job", jid, "(resumable; Ctrl+C is safe)")
    for r in runner.run(float(_opt(argv, "--budget", 7200))):
        print(r.get("kind"), r.get("status"), r.get("error") or "")
    for rep in ctx.store.reports("backtest")[:len(versions)]:
        o = rep["overall"]
        print(f"\n{rep['version']}  {rep['verdict']}  - {rep['reason']}")
        print(f"  days={rep['n_days']} trades={o['n']} win={o['win_rate']:.0%} E={o['expectancy_r']:.2f}R CI[{o['ci_lo']:.2f},{o['ci_hi']:.2f}] "
              f"PF={o['profit_factor']:.2f} net={o['net']:.0f} maxDD={o['max_dd']:.0f} costs={o['costs']:.0f} stressE={rep['stress_expectancy_r']}")
        print("  sources:", rep["sources"], "| status:", rep["status"])
    return 0


def _live(argv: list[str]) -> int:
    """python -m oba live <PIN> [--master-file f] [--no-api]   (needs DHAN_ACCESS_TOKEN in the environment; read-only REST)
    Real Dhan market data -> paper twins + GATED planes in SHADOW mode. NO ORDER IS EVER SENT."""
    import asyncio
    import os
    import urllib.request

    import uvicorn
    import websockets

    from .api.app import AppState, create_app, hash_pin
    from .app.live import LiveSession, parse_holidays
    from .brokers.dhan.client import DhanClient, HttpxTransport
    from .brokers.dhan.master import MASTER_URL, parse_master
    from .brokers.dhan.smoke import ReadOnlyTransport
    from .brokers.dhan.token import validate_token
    from .core.audit import AuditLog
    from .core.instruments import load_master
    from .core.secretbox import default_box
    from .core.settings import SettingsService
    from .ops.runsheet import default_sheet

    pos = [a for i, a in enumerate(argv[2:], 2) if not a.startswith("--") and argv[i - 1] != "--master-file"]
    if not pos:
        print(_live.__doc__); return 2
    import logging
    data = Path("data")
    logging.basicConfig(filename=str(data / "live.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = SettingsService(AuditLog(str(data / "audit.db")), str(data / "settings.db"), default_box())
    # Token: the one typed in this shell, else the one saved (DPAPI-encrypted, this Windows user only) by an earlier start.
    env_tok = os.environ.get("DHAN_ACCESS_TOKEN", "")
    tok, cid = env_tok or s.get("dhan.access_token") or "", os.environ.get("DHAN_CLIENT_ID") or s.get("dhan.client_id")
    if not tok:
        print("No saved Dhan token: enter today's token."); return 3
    if not cid:
        print("Dhan client id missing from the imported settings."); return 2
    mk = lambda t: DhanClient(ReadOnlyTransport(HttpxTransport(timeout=15.0)), cid, t)       # read-only by construction
    client = mk(tok)
    res = validate_token(client, datetime.now())
    print("token:", {k: v for k, v in res.items() if k != "token"}, "(saved)" if not env_tok else "")
    if not res["ok"]:
        if not env_tok:
            print("Saved Dhan token is expired or invalid: enter a new one."); return 3
        return 1
    if env_tok:
        s.set("dhan.access_token", tok, "owner")                  # encrypted at rest; reused until it expires
        s.set("dhan.token_expiry", res.get("expiry") or "", "owner")
    mf = _opt(argv, "--master-file")
    cache = data / f"master-{date.today():%Y%m%d}.csv"          # one download per day; a slow CDN must not block startup again
    if mf:
        text = Path(mf).read_text(encoding="utf-8", errors="replace")
    elif cache.exists() and cache.stat().st_size > 1_000_000:
        text = cache.read_text(encoding="utf-8", errors="replace")
    else:
        text = ""
        for attempt in range(1, 5):
            print(f"downloading instrument master (attempt {attempt}) ...", flush=True)
            try:
                text = urllib.request.urlopen(MASTER_URL, timeout=30).read().decode("utf-8", errors="replace")
                cache.write_text(text, encoding="utf-8")
                break
            except Exception as e:
                logging.warning("master download attempt %d failed: %r", attempt, e)
                print(f"  failed: {e!r}", flush=True)
        if not text:
            print("Could not download the instrument master; try again or pass --master-file."); return 1
    rows = parse_master(text, freeze_qty=int(s.get("instrument.freeze_qty")))
    prof, contracts = load_master(rows, "NIFTY", parse_holidays(s.get("calendar.holidays")))
    today = date.today()
    expiry = prof.next_expiry(today)
    if expiry is None or not prof.is_trading_day(today):
        print(f"{today} is not a trading day per the calendar/master (expiry={expiry}); nothing to run."); return 1
    p = Platform(prof, expiry, float(s.get("capital.equity")), data, shadow=True, order_payload=client.order_payload,
                 funds_provider=client.fund_limit)
    p.runsheet = default_sheet(p._actions())
    if s.get("book.enabled"):
        p.enable_book()
        print("Strategy Book: 18 strategies paper trading (U1, PB, Q1-Q8 + parallel N1-N8).")
    if s.get("lab.paper_strategies") and not p.lab.specs(status="PAPER") and not p.registry.mode:
        p.add_strategy(StrategySpec("sample-ema-vwap", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                    exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True),
                                    hypothesis="sample EMA/VWAP cross (pipeline check)"))
    url = f"wss://api-feed.dhan.co?version=2&token={tok}&clientId={cid}&authType=2"         # never logged
    sess = LiveSession(p, contracts, client, lambda: websockets.connect(url))
    st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin(pos[0]), platform=p, live=sess,
                  token_check=lambda t: validate_token(mk(t), datetime.now()), handover_state="SHADOW")
    st.token_holder.update({"ok": True, "expiry": res.get("expiry"), "warnings": res.get("warnings", [])})
    print(f"SHADOW live session: expiry {expiry}, {len(contracts)} contracts, equity {p.equity:,.0f}. No orders will be sent.")

    async def main_async():
        tasks = [asyncio.create_task(sess.run())]
        if "--no-api" not in argv:
            srv = uvicorn.Server(uvicorn.Config(create_app(st), host="127.0.0.1", port=PORT, log_level="warning"))
            tasks.append(asyncio.create_task(srv.serve()))
            print(f"Control room: http://127.0.0.1:{PORT}  (PIN login)")

        async def research_notice():
            """After the close: save today's Dhan history (the ML dataset grows from it), queue the dataset update,
            then say on THIS screen until the Lab worker has finished the research."""
            await tasks[0]
            print(f"[{datetime.now():%H:%M}] Saving today's Dhan history for research (read-only, about a minute) ...", flush=True)
            try:
                from .backtest.fetch import update_cache
                c = mk(s.get("dhan.access_token") or tok)          # the token may have been refreshed in the UI
                r = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: update_cache(c, data / "hist", datetime.now().date(), log=lambda *_: None))
                print(f"  history saved: {', '.join(r['option_days']) or 'nothing new'}"
                      + (f" | not available yet, retried next close: {', '.join(r['retry_later'])}" if r["retry_later"] else "")
                      + (f" | {r['n_problems']} problem(s)" if r.get("n_problems") else ""), flush=True)
                p.audit.append("history.saved", "system", {k: r.get(k) for k in ("option_days", "retry_later", "holidays", "n_problems")})
                if r["option_days"]:
                    p.lab.enqueue("dataset", {"day": datetime.now().date().isoformat(), "after": "history"}, priority=2)
                    p.lab.enqueue("drift", {"day": datetime.now().date().isoformat(), "after": "history"}, priority=2)
                    p.lab.enqueue("meta", {"day": datetime.now().date().isoformat(), "after": "history"}, priority=2)
                    p.lab.enqueue("alloc", {"day": datetime.now().date().isoformat(), "after": "history"}, priority=2)
                    p.lab.enqueue("book", {"day": datetime.now().date().isoformat(), "after": "history"}, priority=2)
            except Exception as e:                                  # research input only: never blocks the shutdown
                print(f"  history save failed ({type(e).__name__}); it is retried at the next close", flush=True)
            while True:
                busy = p.lab.busy()
                now = datetime.now().strftime("%H:%M")
                if not busy:
                    print(f"[{now}] All research finished - safe to shut down.", flush=True)
                    return
                print(f"[{now}] RESEARCH RUNNING - please do not shut down this PC: "
                      + " | ".join(f"{j['kind']} #{j['id']} {j['status']}" for j in busy), flush=True)
                await asyncio.sleep(60)
        tasks.append(asyncio.create_task(research_notice()))
        await asyncio.gather(*tasks)
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        sess.close()
    print("session status:", sess.status())
    return 0


def _console_state(busy: list[dict]) -> None:
    """Worker window title says whether research is running (do not shut down), and keeps Windows awake meanwhile."""
    try:
        import ctypes
        if busy:
            title = "OBA Lab - RUNNING " + ", ".join(j["kind"] for j in busy[:3]) + " - please do not shut down"
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)   # CONTINUOUS | SYSTEM_REQUIRED
        else:
            title = "OBA Lab - idle - safe to shut down"
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:
        pass


def _review_state(pin: str):
    """Control room on the REAL data folder with no market feed: off-hours / non-trading days. Review trades, research and
    settings, act on the Needs-you list, paste a fresh Dhan token (validated read-only). Nothing trades in this mode."""
    from .api.app import AppState, hash_pin
    from .app.live import parse_holidays
    from .brokers.dhan.rolling import approx_weekly_expiry
    from .brokers.dhan.client import DhanClient, HttpxTransport
    from .brokers.dhan.smoke import ReadOnlyTransport
    from .brokers.dhan.token import validate_token
    today = date.today()
    p = build(Path("data"), today, today)
    hol = parse_holidays(p.settings.get("calendar.holidays"))
    try:
        exp = approx_weekly_expiry(today, frozenset(hol))
        p.expiry, p.profile.expiries = exp, [exp]
    except Exception:
        pass
    p.equity = float(p.settings.get("capital.equity"))
    cid = p.settings.get("dhan.client_id")
    check = None
    if cid:
        check = lambda t: validate_token(DhanClient(ReadOnlyTransport(HttpxTransport(timeout=15.0)), cid, t), datetime.now())
    st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin(pin), platform=p, token_check=check,
                  handover_state="IDLE")
    exp_s = p.settings.get("dhan.token_expiry") or ""
    if p.settings.get("dhan.access_token") and exp_s:
        try:
            ok = datetime.fromisoformat(exp_s.replace("Z", "")) > datetime.now()
        except ValueError:
            ok = False
        st.token_holder.update({"ok": ok, "expiry": exp_s, "warnings": [] if ok else ["saved token expired"]})
    print("REVIEW MODE: control room on your data, no market feed, nothing trades.")
    return p, st


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "selftest"
    if cmd == "selftest":
        return selftest()
    if cmd in ("serve", "review"):
        import uvicorn
        from .api.app import AppState, create_app, hash_pin
        args = [a for a in argv[2:] if not a.startswith("--")]
        if not args:
            print("usage: python -m oba serve <PIN> [--demo]"); return 2
        demo = "--demo" in argv
        if demo:
            day, expiry = date(2026, 11, 24), date(2026, 12, 1)
            p = build(Path(tempfile.mkdtemp(prefix="oba_demo_")), day, expiry)
            st = AppState(p.audit, p.settings, p.runsheet, p.registry, p.kill, hash_pin(args[0]), platform=p)
        else:
            p, st = _review_state(args[0])
        if demo:                                   # SYNTHETIC data, clearly not market data
            p.add_strategy(StrategySpec("demo", "ema_vwap_cross", {"fast": 5, "slow": 13},
                                        exit=ExitPlan(stop_distance=12, target_distance=30, bar_close_exit=True)))
            run_day(p, synthetic_day(day, expiry, trend=1.2))
            st.trades = [{"plane": "PAPER", "strategy": rt.strategy, "net": rt.net, "r": rt.r, "reason": rt.reason,
                          "contract": rt.contract} for pl in p.planes.values() for rt in pl.trips]
            print("DEMO MODE: synthetic data only")
        import os
        uvicorn.run(create_app(st), host="127.0.0.1", port=PORT)   # localhost only
        return 0
    if cmd in ("hist-fetch", "backtest"):
        return _history_commands(cmd, argv)
    if cmd == "live":
        return _live(argv)
    if cmd == "ml-dataset":
        # python -m oba ml-dataset [from] [to] [--data-dir data] [--update]  : labelled signal dataset -> data/ml/signals.parquet
        import time as _t
        from .backtest.sources import ParquetSource
        from .lab.store import LabStore
        from .ml.dataset import LabelConfig, build as build_dataset, update, write
        from .strategy.model import spec_from_dict
        dd = Path(argv[argv.index("--data-dir") + 1]) if "--data-dir" in argv else Path("data")
        pos = [a for i, a in enumerate(argv[2:], 2) if not a.startswith("--") and argv[i - 1] != "--data-dir"]
        src = ParquetSource(dd / "hist")
        days = [d for d in src.days() if (len(pos) < 1 or d.isoformat() >= pos[0]) and (len(pos) < 2 or d.isoformat() <= pos[1])]
        specs = {v: spec_from_dict(d) for v, d, _ in LabStore(str(dd / "lab.db")).specs(status="PAPER")}
        print(f"{len(specs)} PAPER strategies, {len(days)} days ({days[0] if days else '-'} .. {days[-1] if days else '-'})")
        t0, cfg = _t.time(), LabelConfig()
        prog = lambda d, n: print(f"  {d}  rows so far {n}", flush=True)
        if "--update" in argv:                            # what the nightly Lab job does: only sessions not yet labelled
            man = update(src, specs, dd / "ml", cfg, progress=prog)
        else:
            man = write(build_dataset(src, specs, days, cfg, progress=prog), dd / "ml", specs, cfg)
        print(f"{man['rows']} rows in {_t.time() - t0:.0f}s -> {dd / 'ml' / 'signals.parquet'}")
        for v, s_ in man["summary"].items():
            print(f"  {s_['name'][:28]:28s} {v}  signals {s_['signals']:5d}  win {s_['win_rate']}  avgR {s_['avg_r']}"
                  f"  | eligible {s_['eligible']:4d}  win {s_['elig_win_rate']}  avgR {s_['elig_avg_r']}")
        return 0
    if cmd == "ml-drift":
        # python -m oba ml-drift [--data-dir data]  : learned regimes (walk-forward HMM) + drift report -> data/ml/drift.json
        import json
        from .backtest.sources import ParquetSource
        from .ml.jobs import regime_and_drift
        dd = Path(argv[argv.index("--data-dir") + 1]) if "--data-dir" in argv else Path("data")
        rep = regime_and_drift(ParquetSource(dd / "hist"), dd / "ml")
        print(json.dumps(rep, indent=1, default=str)[:6000])
        return 0
    if cmd == "ml-meta":
        # python -m oba ml-meta [--data-dir data]  : take/skip model, purged walk-forward -> data/ml/meta_report.json
        import json
        from .ml.jobs import meta_label
        dd = Path(argv[argv.index("--data-dir") + 1]) if "--data-dir" in argv else Path("data")
        rep = meta_label(dd / "ml")
        print(json.dumps({k: v for k, v in rep.items() if k != "per_strategy"}, indent=1, default=str))
        return 0
    if cmd == "ml-alloc":
        # python -m oba ml-alloc [--data-dir data]  : regime allocator, walk-forward -> data/ml/allocator_report.json
        import json
        from .ml.jobs import allocate
        dd = Path(argv[argv.index("--data-dir") + 1]) if "--data-dir" in argv else Path("data")
        rep = allocate(dd / "ml")
        print(json.dumps({k: v for k, v in rep.items() if k != "table"}, indent=1, default=str))
        return 0
    if cmd == "lab-status":
        # python -m oba lab-status [data-dir]  : exit 1 while research jobs are queued/running (run_live.ps1 waits on it)
        from .lab.store import LabStore
        args = [a for a in argv[2:] if not a.startswith("--")]
        busy = LabStore(str(Path(args[0] if args else "data") / "lab.db")).busy()
        print(" | ".join(f"{j['kind']} #{j['id']} {j['status']}" for j in busy) or "idle")
        return 1 if busy else 0
    if cmd == "book-backtest":
        # python -m oba book-backtest [warm-days]   Strategy Book on the cached Dhan history + spec validation trades
        from .book.jobs import book_report
        rep = book_report(Path("data"), int(argv[2]) if len(argv) > 2 else 10)
        if not rep.get("ok"):
            print(rep.get("note")); return 1
        print(f"Strategy Book backtest {rep['from']} .. {rep['to']} ({rep['sessions']} sessions)")
        for sid, s in rep["stats"].items():
            print(f"  {sid:4} {s['name']:30} trades {s['trades']:3}  win {s['win_rate'] or 0:.0%}  PF {s['pf'] or '-'}  net {s['net']:>9,.0f}  maxDD {s['max_dd']:>8,.0f}")
        print("Spec validation trades:")
        for v in rep["validation"]:
            print(f"  {v['sid']:3} {v['day']}  {v['status']}")
        return 0
    if cmd == "lab-worker":
        # python -m oba lab-worker [data-dir] [--once]  : separate LOW-PRIORITY process for deferrable research (12.5)
        import time as _t
        from .lab.automation import lower_process_priority, open_lab
        args = [a for a in argv[2:] if not a.startswith("--")]
        ctx, runner = open_lab(Path(args[0]) if args else Path("data"))
        print("lowered priority:", lower_process_priority(), "| recovered jobs:", ctx.store.recover_running())
        while True:
            now = datetime.now()
            in_mkt = now.weekday() < 5 and (9, 15) <= (now.hour, now.minute) < (15, 30)
            budget = float(ctx.settings.get("lab.market_hours_budget_s" if in_mkt else "lab.offhours_budget_s"))
            ctx.registry.reload()
            busy = ctx.store.busy()
            _console_state(busy)
            res = runner.run(budget)
            for r in res:
                print(datetime.now().strftime("%H:%M:%S"), r.get("kind"), r.get("status"), r.get("result") or r.get("error") or "")
            if "--once" in argv:
                return 0
            _t.sleep(5 if res else 30)
    if cmd == "import-env":
        # python -m oba import-env <path-to-.env> [data-dir]   -> prints key NAMES only, never values
        if len(argv) < 3:
            print("usage: python -m oba import-env <path-to-.env> [data-dir]"); return 2
        from .core.audit import AuditLog
        from .core.env import import_env
        from .core.secretbox import default_box
        from .core.settings import SettingsService
        d = Path(argv[3] if len(argv) > 3 else "data"); d.mkdir(parents=True, exist_ok=True)
        s = SettingsService(AuditLog(str(d / "audit.db")), str(d / "settings.db"), default_box())
        r = import_env(argv[2], s)
        print("applied (encrypted where secret):", ", ".join(r["applied"]) or "none")
        print("empty in source:", ", ".join(r["empty"]) or "none")
        for k, why in r["skipped"].items():
            print(f"skipped {k}: {why}")
        print("not recognised (ignored):", ", ".join(r["unknown"]) or "none")
        return 0
    print("unknown command; live trading cannot be started from the CLI")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))


