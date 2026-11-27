"""Run the READ-ONLY Dhan smoke test.

Credentials come from environment variables YOU set in your own terminal (never pass the token through chat):

    $env:DHAN_CLIENT_ID = "<your client id>"
    $t = Read-Host "Dhan access token" -AsSecureString
    $env:DHAN_ACCESS_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($t))
    .\\.venv\\Scripts\\python scripts\\dhan_smoke.py            # add --no-feed to skip the websocket part

Nothing here can place, change or cancel an order. The shared account's other systems should not be running (the feed
uses 1 of your 5 websocket connections).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from oba.brokers.dhan.client import DhanClient, HttpxTransport  # noqa: E402
from oba.brokers.dhan.master import MASTER_URL  # noqa: E402
from oba.brokers.dhan.smoke import (  # noqa: E402
    ReadOnlyTransport, Report, check_account, check_chain, check_history, check_master, feed_capture, summarize_run)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-feed", action="store_true")
    ap.add_argument("--feed-seconds", type=float, default=90,
                    help="how long to capture ticks (market hours only; 90s is enough for OI cadence)")
    ap.add_argument("--out", default="dhan_smoke_report.json")
    ap.add_argument("--master-file", help="use a local copy of the instrument master instead of downloading it")
    a = ap.parse_args()
    cid, tok = os.environ.get("DHAN_CLIENT_ID", ""), os.environ.get("DHAN_ACCESS_TOKEN", "")
    if not cid:                                   # fall back to the client id imported into the encrypted settings
        try:
            from oba.core.audit import AuditLog
            from oba.core.secretbox import default_box
            from oba.core.settings import SettingsService
            cid = SettingsService(AuditLog(":memory:"), str(Path("data") / "settings.db"), default_box()).get("dhan.client_id")
        except Exception:
            cid = ""
    if not cid or not tok:
        print("Need the client id (env DHAN_CLIENT_ID, or already imported into settings) and DHAN_ACCESS_TOKEN "
              "(see the docstring at the top of this file).")
        return 2

    now = datetime.now()
    rep = Report(started=now.isoformat(timespec="seconds"))
    ro = ReadOnlyTransport(HttpxTransport())
    c = DhanClient(ro, cid, tok)

    check_account(c, rep, now)

    if a.master_file:
        text = Path(a.master_file).read_text(encoding="utf-8", errors="replace")
    else:
        print("Downloading the public instrument master (large CSV)…")
        text = urllib.request.urlopen(MASTER_URL, timeout=60).read().decode("utf-8", errors="replace")
    m = check_master(text, rep)

    from oba.brokers.dhan.smoke import check_history_today, previous_sessions
    check_history_today(c, rep, now)
    spot = None
    for d in previous_sessions(now.date()):       # exchange holidays unknown: use the first prior day that has bars
        r = check_history(c, rep, "13", "IDX_I", "INDEX", f"Nifty 50 index {d}", d)
        if r and r.get("close"):
            spot = r["close"][-1]
            day = d
            break
    atm_ce = atm_pe = None
    if m:
        exp = m["expiries"][0]
        check_chain(c, rep, exp.isoformat())
        rows = [r for r in m["rows"] if r["expiry"] == exp]
        # strike nearest the last index close (fallback: middle listed strike)
        strikes = sorted({r["strike"] for r in rows})
        mid = min(strikes, key=lambda s: abs(s - spot)) if spot else strikes[len(strikes) // 2]
        atm_ce = next((r for r in rows if r["strike"] == mid and r["right"] == "CE"), None)
        atm_pe = next((r for r in rows if r["strike"] == mid and r["right"] == "PE"), None)
        if atm_ce:
            check_history(c, rep, atm_ce["security_id"], "NSE_FNO", "OPTIDX", f"listed option {mid:.0f} CE (V3 open question)", day)

    if not a.no_feed and atm_ce and atm_pe:
        try:
            import websockets
        except ImportError:
            rep.add(name="websocket library", ref="V1", status="SKIPPED", detail="pip install websockets to enable the feed test")
        else:
            url = f"wss://api-feed.dhan.co?version=2&token={tok}&clientId={cid}&authType=2"   # never logged
            insts = [("IDX_I", "13"), ("NSE_FNO", atm_ce["security_id"]), ("NSE_FNO", atm_pe["security_id"])]
            sid_map = {"13": "NIFTY", atm_ce["security_id"]: "CE", atm_pe["security_id"]: "PE"}
            asyncio.run(feed_capture(lambda: websockets.connect(url), "feed", insts, sid_map, a.feed_seconds, 2000, rep))
    elif not a.no_feed:
        rep.add(name="feed test", ref="V1", status="SKIPPED", detail="needs instrument master rows (earlier step failed)")

    Path(a.out).write_text(rep.to_json(), encoding="utf-8")
    print(summarize_run(rep))
    print(f"\nREST calls made: {[(m_, p_, s_) for m_, p_, s_, _ in ro.calls]}")
    print(f"Report written to {a.out} (key shapes and counts only; no account values, no token).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
