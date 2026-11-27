"""Action centre: everything that waits for the owner, in one list, plus the routine fixes the platform made by itself.

Each item says in plain words what is wrong, why it matters, and offers the one-click fix where one is safe to offer.
Levels: "act" (blocks or risks trading: do it now), "review" (an owner decision is waiting), "info" (no action needed).
The bell counts act + review only.

Automation (auto_tick) only ever does what the owner already allowed or what makes the platform SAFER:
  * capital.equity is lowered to the broker's available balance when the broker holds less (raising it is the owner's);
  * exchange holidays seen in the Dhan history are added to calendar.holidays;
  * a failed Lab job is retried once.
Every automatic change is written to the audit log as "auto.*" and listed under "handled automatically".
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path

AUTO_KINDS = ("auto.capital_tightened", "auto.holidays_added", "auto.job_retried", "auto.ml_filter_on", "auto.ml_filter_off")
MODELS = {"meta": ("meta_model.json", "meta_report.json", "Take/skip model"),
          "allocator": ("allocator.json", "allocator_report.json", "Regime allocator")}
_last_tick: dict[int, float] = {}


def _item(id, level, page, title, detail, help="", actions=None):
    return {"id": id, "level": level, "page": page, "title": title, "detail": detail, "help": help, "actions": actions or []}


def _btn(label, method, path, body=None, confirm=None, primary=True):
    return {"label": label, "method": method, "path": path, "body": body, "confirm": confirm, "primary": primary}


def _goto(label, page):
    return {"label": label, "goto": page, "primary": False}


def _read(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def _ml_dir(st) -> Path | None:
    return Path(st.platform.data_dir) / "ml" if st.platform is not None and hasattr(st.platform, "data_dir") else None


def _parse_ts(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _holidays(s: str) -> set[str]:
    out = set()
    for x in (s or "").split(","):
        try:
            out.add(date.fromisoformat(x.strip()).isoformat())
        except ValueError:
            pass
    return out


# ------------------------------------------------------------------------------------------------ automation
def auto_tick(st, now: datetime | None = None, every_s: float = 60.0) -> list[str]:
    """Routine, safe fixes. Throttled; returns what it did (also audited)."""
    t = time.time()
    if t - _last_tick.get(id(st), 0.0) < every_s:
        return []
    _last_tick[id(st)] = t
    now = now or datetime.now()
    done: list[str] = []
    p = st.platform
    # capital: never size against money the broker does not have
    books = p.state.kv_get("shadow:books") if p is not None else None
    if books and books.get("available_balance") and time.time() - books.get("t", 0) < 900:
        bal, eq = float(books["available_balance"]), float(st.settings.get("capital.equity"))
        if 0 < bal < eq:
            st.settings.set("capital.equity", float(int(bal)), "system")
            st.audit.append("auto.capital_tightened", "system", {"old": eq, "new": float(int(bal))})
            done.append(f"capital lowered to broker balance {int(bal)}")
    # holidays seen in the Dhan history (a weekday with no index bars)
    seen = set()
    for r in st.audit.rows("history.saved"):
        seen |= set((r["payload"] or {}).get("holidays") or [])
    have = _holidays(st.settings.get("calendar.holidays"))
    new = sorted(seen - have)
    if new:
        st.settings.set("calendar.holidays", ",".join(sorted(have | set(new))), "system")
        st.audit.append("auto.holidays_added", "system", {"days": new})
        done.append(f"holidays added: {', '.join(new)}")
    # a failed Lab job gets one retry
    if p is not None and hasattr(p, "lab"):
        retried = {r["payload"].get("job") for r in st.audit.rows("auto.job_retried")}
        for j in p.lab.jobs(50):
            fin = _parse_ts(j.get("finished") or "")
            if (j["status"] == "failed" and j["id"] not in retried and not j["params"].get("retry_of")
                    and fin and now - fin < timedelta(hours=24)):
                nid = p.lab.enqueue(j["kind"], {**j["params"], "retry_of": j["id"]}, priority=j.get("priority", 5))
                st.audit.append("auto.job_retried", "system", {"job": j["id"], "kind": j["kind"], "new_job": nid})
                done.append(f"retried {j['kind']} #{j['id']}")
    return done


def handled_today(st, today: str | None = None) -> list[dict]:
    today = today or date.today().isoformat()
    out = []
    for k in AUTO_KINDS:
        for r in st.audit.rows(k):
            if str(r["ts"])[:10] == today:
                out.append({"ts": r["ts"], "kind": k.removeprefix("auto."), "detail": r["payload"]})
    return sorted(out, key=lambda r: r["ts"], reverse=True)


# ------------------------------------------------------------------------------------------------ model decisions
def _decisions(ml: Path) -> dict:
    return _read(ml / "decisions.json") or {}


def decide_model(st, name: str, action: str) -> dict:
    """Owner approves or rejects an ML model candidate. Approval marks it APPROVED (nightly retrains then go to a
    challenger file and never replace it); a rejection is remembered for 14 days so the same nag does not return."""
    ml = _ml_dir(st)
    if ml is None or name not in MODELS or action not in ("approve", "reject"):
        raise ValueError("unknown model or action")
    f = ml / MODELS[name][0]
    m = _read(f)
    if not m:
        raise ValueError("no model file")
    if action == "approve":
        m["status"], m["approved_at"] = "APPROVED", datetime.now().isoformat(timespec="seconds")
        f.write_text(json.dumps(m))
    d = _decisions(ml)
    d[name] = {"decision": action, "at": datetime.now().isoformat(timespec="seconds"), "trained_to": m.get("trained_to")}
    (ml / "decisions.json").write_text(json.dumps(d, indent=1))
    st.audit.append(f"model.{action}d", "owner", {"model": name, "trained_to": m.get("trained_to")})
    return {"ok": True, "status": m.get("status"), "decision": action}


# ------------------------------------------------------------------------------------------------ the list
def collect(st, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    items: list[dict] = []
    p = st.platform

    if st.kill.hard or st.kill.soft:
        items.append(_item("kill", "act", "risk", f"Kill switch is ON ({'hard' if st.kill.hard else 'soft'})",
                           "No new entries are taken until it is reset.",
                           "Reset only after you know why it fired: see the Risk page and the audit trail.",
                           [_btn("Reset kill switch", "POST", "/kill/reset", confirm="Reset the kill switch and allow new entries?")]))

    w = st.settings.broker_deadline_warning()
    if w:
        items.append(_item("deadline", "act", "settings", "Flat-by time is too late", w,
                           "window.flat_by must be earlier than broker.auto_squareoff or the broker squares off first.",
                           [_goto("Open settings", "settings")]))

    # token: needed for the live feed and the nightly history save
    exp = _parse_ts(st.settings.get("dhan.token_expiry") or "")
    has_tok = bool(st.token_holder.get("token") or st.settings.get("dhan.access_token"))
    if not has_tok or (exp and exp <= now):
        items.append(_item("token", "act", "live", "Dhan token missing or expired",
                           "The live feed, broker checks and tonight's history save need a valid token.",
                           "Generate a new access token on web.dhan.co (My Profile > Access DhanHQ APIs) and paste it on the Live desk.",
                           [_goto("Paste token", "live")]))
    elif exp and exp - now < timedelta(hours=12):
        h = max(0, int((exp - now).total_seconds() // 3600))
        items.append(_item("token", "review", "live", f"Dhan token expires in about {h} h",
                           f"Expires {exp:%d %b %H:%M}. Refresh it before the next session so the feed starts by itself.",
                           "Tokens last 24 hours. Paste a fresh one on the Live desk any time.", [_goto("Paste token", "live")]))

    for v, m in sorted(st.registry.mode.items()):
        if m == "PROPOSED":
            items.append(_item(f"promote:{v}", "review", "strategies", f"Promotion proposal: {v}",
                               "This strategy passed its paper evidence gates and is proposed for the next stage.",
                               "Approve = it moves to probation (still capped). Keep in paper = it keeps collecting evidence. "
                               "Nothing goes live without this click.",
                               [_btn("Approve", "POST", f"/approvals/{v}/approve", confirm=f"Approve {v} for probation?"),
                                _btn("Keep in paper", "POST", f"/approvals/{v}/keep_paper", primary=False)]))

    ml = _ml_dir(st)
    if ml is not None:
        dec = _decisions(ml)
        for name, (mf, rf, label) in MODELS.items():
            m, rep = _read(ml / mf), _read(ml / rf) or {}
            if not m or m.get("status") != "CANDIDATE" or rep.get("verdict") != "USEFUL":
                continue
            if name == "allocator" and not (rep.get("stacked") or {}).get("adds_value"):
                continue                                   # it does not add value on top of the take/skip model: nothing to decide
            d = dec.get(name)
            if d and d["decision"] == "reject" and (_parse_ts(d["at"]) or now) > now - timedelta(days=14):
                continue
            gain = rep.get("gain_r", rep.get("gain_per_risk_r"))
            live = rep.get("live") or {}
            items.append(_item(f"model:{name}", "review", "research", f"{label} ready for your review",
                               f"Out-of-sample gain {gain:+.3f}R per signal, placebo p {rep.get('placebo_p')}. "
                               f"Live shadow evidence so far: {live.get('with_outcome', 0)} scored signals with outcomes.",
                               "Approving locks this version as the champion (retrains become challengers). It can only skip or "
                               "down-size signals, never size up, and today it only records its scores.",
                               [_btn("Approve", "POST", f"/models/{name}/approve", confirm=f"Approve the {label.lower()}?"),
                                _btn("Reject", "POST", f"/models/{name}/reject", primary=False), _goto("See evidence", "research")]))
        flt = _read(ml / "filter.json")
        if flt:
            mode = st.settings.get("ml.filter_mode")
            if flt.get("active"):
                items.append(_item("ml_filter", "info", "research", f"Take/skip filter is ON in paper since {flt.get('since') or '?'}",
                                   f"{flt.get('reason')}. Paper signals the model scores below its threshold are skipped and logged as ML_SKIP.",
                                   "Skip-only and paper-only: the gated plane that mirrors live is never filtered, and a missing or broken "
                                   "model means no filtering. It switches itself off if taken signals stop beating skipped ones.",
                                   [_btn("Turn off", "PUT", "/settings/ml.filter_mode", {"value": "off"},
                                         confirm="Stop the take/skip model from skipping paper signals?", primary=False)]))
            else:
                acts = ([_btn("Back to automatic", "PUT", "/settings/ml.filter_mode", {"value": "auto"}, primary=False)]
                        if mode == "off" else [])
                items.append(_item("ml_filter", "info", "research", "Take/skip filter: off in paper", str(flt.get("reason")),
                                   "It turns on by itself after a positive live shadow test (10 sessions), and you are told here "
                                   "when it does.", acts))
        drift = _read(ml / "drift.json") or {}
        for i, f in enumerate(drift.get("flags") or []):
            falling = "FALLING" in f
            items.append(_item(f"drift:{i}", "review" if falling else "info", "research",
                               "Strategy edge falling" if falling else "Market drift watch", f,
                               "Drift compares the last 10 sessions with the reference period. Pausing a strategy is your call; "
                               "the platform never pauses one by itself." if falling else
                               "Informational: the market is behaving differently from the training period. No action needed.",
                               [_goto("See drift", "research")]))

    books = p.state.kv_get("shadow:books") if p is not None else None
    if books and books.get("available_balance"):
        bal, eq = float(books["available_balance"]), float(st.settings.get("capital.equity"))
        if bal > eq * 1.1:
            items.append(_item("capital", "info", "settings", f"Broker holds {bal:,.0f}, platform sizes on {eq:,.0f}",
                               "The platform lowers capital by itself when the broker holds less. Raising it is your decision.",
                               "Sizing uses capital.equity. Raising it raises every trade's risk in rupees.",
                               [_btn(f"Use {bal:,.0f}", "PUT", "/settings/capital.equity", {"value": float(int(bal))},
                                     confirm=f"Size against {bal:,.0f}? Every trade's rupee risk rises.", primary=False)]))
        for e in books.get("errors") or []:
            items.append(_item(f"books:{e}", "review", "live", "Broker book read failed", e,
                               "A read-only broker check failed. Usually a token or permission problem.", [_goto("Open Live desk", "live")]))

    if p is not None:
        journal = p.state.kv_get("shadow:orders", []) or []
        bad = [j for j in journal if j.get("problems")]
        if bad:
            items.append(_item("shadow", "review", "live", f"{len(bad)} shadow order(s) would have been rejected",
                               "; ".join(str(x) for x in bad[-1].get("problems", []))[:200],
                               "The shadow broker checks every paper order as if it were real. Fix these before going live.",
                               [_goto("See journal", "live")]))

    if st.live is not None and not st.settings.get("instrument.freeze_qty_confirmed"):
        q = st.settings.get("instrument.freeze_qty")
        items.append(_item("freeze", "review", "settings", "Confirm the NSE freeze quantity",
                           f"The platform uses {q} (units) as the order freeze limit; it is not in the master file.",
                           "Check the latest NSE F&O circular for NIFTY freeze quantity, then confirm.",
                           [_btn(f"Confirmed: {q}", "PUT", "/settings/instrument.freeze_qty_confirmed", {"value": True},
                                 confirm=f"You checked the NSE circular and the freeze quantity is {q}?")]))

    hol = _holidays(st.settings.get("calendar.holidays"))
    if not any(h >= now.date().isoformat() for h in hol):
        items.append(_item("holidays", "review", "settings", "No upcoming exchange holidays on file",
                           "Past holidays are filled in automatically from the Dhan history; future ones are not published there.",
                           "Add the NSE holiday list (YYYY-MM-DD, comma-separated) under calendar.holidays so the platform does not "
                           "wait for a session that will not open.", [_goto("Open settings", "settings")]))

    pend = st.settings.pending() if hasattr(st.settings, "pending") else []
    if pend:
        items.append(_item("pending", "info", "settings", f"{len(pend)} setting change(s) start next session",
                           ", ".join(f"{k} -> {v}" for k, v in pend)[:200],
                           "Loosening a risk limit never applies mid-session; it waits for the next session start.",
                           [_goto("Open settings", "settings")]))

    if p is not None and hasattr(p, "lab"):
        for j in p.lab.jobs(30):
            fin = _parse_ts(j.get("finished") or "")
            if j["status"] == "failed" and j["params"].get("retry_of") and fin and now - fin < timedelta(hours=36):
                    items.append(_item(f"job:{j['id']}", "review", "research", f"Lab job {j['kind']} failed twice",
                                       (j.get("error") or "")[:200], "It was retried once automatically. Research only: trading is not affected.",
                                       [_goto("Open Research", "research")]))
        busy = p.lab.busy()
        if busy:
            items.append(_item("research", "info", "research", "Research running: please do not shut down",
                               " | ".join(f"{j['kind']} #{j['id']} {j['status']}" for j in busy[:6]),
                               "After-close research (history, dataset, models) usually finishes by 16:00.", []))

    order = {"act": 0, "review": 1, "info": 2}
    items.sort(key=lambda x: order[x["level"]])
    return {"items": items, "count": sum(1 for i in items if i["level"] != "info"),
            "by_page": _by_page(items), "handled": handled_today(st, now.date().isoformat())}


def _by_page(items: list[dict]) -> dict:
    out: dict[str, int] = {}
    for i in items:
        if i["level"] != "info":
            out[i["page"]] = out.get(i["page"], 0) + 1
    return out
