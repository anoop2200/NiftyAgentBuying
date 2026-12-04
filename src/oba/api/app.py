"""FastAPI control-room backend (13). Localhost only, behind PIN login. Thin layer: all logic lives in services.

State is injected via `AppState` so tests (and the real launcher) wire the same objects.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

import math

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..core.audit import AuditLog
from ..core.settings import SettingsService
from ..lab.promotion import Registry
from ..ops.killswitch import KillSwitch
from ..ops.runsheet import RunSheet
from ..reports import history
from . import views


@dataclass
class AppState:
    audit: AuditLog
    settings: SettingsService
    runsheet: RunSheet
    registry: Registry
    kill: KillSwitch
    pin_hash: str
    mode: str = "PAPER"
    handover_state: str = "IDLE"
    trades: list[dict] = field(default_factory=list)       # round trips, both planes, tagged with plane
    sessions: dict[str, float] = field(default_factory=dict)
    proposals: dict[str, dict] = field(default_factory=dict)
    clock: Any = time.time
    platform: Any = None
    live: Any = None                     # LiveSession (shadow) when `python -m oba live` runs
    token_check: Any = None              # callable(token) -> validate_token() dict; injected so tests need no network
    token_holder: dict = field(default_factory=dict)   # the token is kept DPAPI-encrypted in settings (owner choice 2026-11-26)


def hash_pin(pin: str, salt: str = "oba") -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 100_000).hex()


class Login(BaseModel):
    pin: str


class SettingIn(BaseModel):
    value: Any


class MetaIn(BaseModel):
    notes: str = ""
    tags: list[str] = []


class GenerateIn(BaseModel):
    goal: str = "explore"
    blocks: list[str] = []
    window_from: str = ""
    window_to: str = ""
    count: int = 5
    model: str = "programmatic"
    mode: str = "sweep"
    seed: int = 1


class BacktestIn(BaseModel):
    versions: list[str] = []
    date_from: str = ""
    date_to: str = ""
    stress: bool = True
    spread_pct: float = 0.25


class KillIn(BaseModel):
    kind: str


class Confirm(BaseModel):
    code: str


def _finite(o):
    """NaN/inf are not valid JSON (an early or empty series yields them, e.g. a CI over 1-2 trades): send null."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _finite(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_finite(v) for v in o]
    return o


class SafeJSON(JSONResponse):
    def render(self, content) -> bytes:
        return super().render(_finite(content))


class TokenIn(BaseModel):
    token: str


def create_app(st: AppState) -> FastAPI:
    app = FastAPI(title="Options Platform", docs_url=None, redoc_url=None, default_response_class=SafeJSON)
    fails: dict[str, int] = {"n": 0}

    def auth(authorization: str = Header(default="")) -> str:
        tok = authorization.removeprefix("Bearer ")
        exp = st.sessions.get(tok)
        if not exp or exp < st.clock():
            raise HTTPException(401, "login required")
        return "owner"

    @app.post("/login")
    def login(b: Login):
        if fails["n"] >= 5:
            raise HTTPException(429, "locked: too many attempts")
        if not hmac.compare_digest(hash_pin(b.pin), st.pin_hash):
            fails["n"] += 1
            st.audit.append("auth.fail", "anon", {})
            raise HTTPException(401, "bad pin")
        fails["n"] = 0
        tok = secrets.token_urlsafe(24)
        st.sessions[tok] = st.clock() + 8 * 3600
        return {"token": tok}

    @app.get("/home")
    def home(_: str = Depends(auth)):
        ok, why = st.runsheet.live_trading_allowed()
        safe, outstanding = st.runsheet.safe_to_shut_down()
        return {"mode": st.mode, "banner": "LIVE" if st.mode == "LIVE" else "PAPER", "handover": st.handover_state,
                "live_allowed": ok, "live_blocked_because": why, "safe_to_shut_down": safe, "outstanding": outstanding,
                "kill": {"soft": st.kill.soft, "hard": st.kill.hard}, "runsheet": st.runsheet.view(),
                "research": st.platform.lab.busy() if st.platform is not None else [],
                "warning": st.settings.broker_deadline_warning() or (
                    "Freeze quantity (1800) not confirmed: check the NSE circular, then set instrument.freeze_qty_confirmed"
                    if st.live is not None and not st.settings.get("instrument.freeze_qty_confirmed") else None)}

    @app.get("/actions")
    def r_actions(_: str = Depends(auth)):
        """Everything waiting for the owner (with one-click fixes) and what the platform fixed by itself today."""
        from . import actions
        try:
            actions.auto_tick(st)
        except Exception as e:                       # automation is a convenience: never breaks the page
            import logging
            logging.getLogger("oba.api").exception("auto_tick failed")
            st.audit.append("auto.error", "system", {"error": type(e).__name__, "detail": str(e)[:160]})
        return actions.collect(st)

    @app.post("/models/{name}/{action}")
    def r_model_decide(name: str, action: str, _: str = Depends(auth)):
        from . import actions
        try:
            return actions.decide_model(st, name, action)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/settings")
    def get_settings(_: str = Depends(auth)):
        return st.settings.all_masked()                       # secrets masked

    @app.put("/settings/{key}")
    def put_setting(key: str, b: SettingIn, _: str = Depends(auth)):
        try:
            return {"result": st.settings.set(key, b.value, "owner")}
        except KeyError:
            raise HTTPException(404, "unknown setting")

    @app.post("/kill/arm")
    def kill_arm(b: KillIn, _: str = Depends(auth)):
        return {"code": st.kill.arm(b.kind, "owner", st.clock())}

    @app.post("/kill/confirm")
    def kill_confirm(b: Confirm, _: str = Depends(auth)):
        if not st.kill.confirm(b.code, "owner", st.clock()):
            raise HTTPException(400, "confirmation failed")
        return {"soft": st.kill.soft, "hard": st.kill.hard}

    @app.post("/kill/reset")
    def kill_reset(_: str = Depends(auth)):
        return {"ok": st.kill.reset("owner")}

    @app.get("/strategies")
    def strategies(_: str = Depends(auth)):
        return {"modes": st.registry.mode, "probation": st.registry.probation, "trials": st.registry.trials.count()}

    @app.get("/approvals")
    def approvals(_: str = Depends(auth)):
        return {v: m for v, m in st.registry.mode.items() if m == "PROPOSED"}

    @app.post("/approvals/{version}/{action}")
    def decide(version: str, action: str, _: str = Depends(auth)):
        if action == "approve":
            return {"ok": st.registry.approve(version, "owner")}
        if action == "reject" or action == "keep_paper":
            st.registry.reject(version, "owner")
            return {"ok": True}
        raise HTTPException(400, "bad action")

    def all_rows() -> list[dict]:
        """Dossier rows from the durable store when a platform is attached, else the injected list."""
        return st.platform.dossiers.rows() if st.platform is not None else st.trades

    def params(request: Request) -> dict:
        p = {k: v for k, v in request.query_params.items()}
        if p.get("plane", "both").lower() == "both":
            p.pop("plane", None)
        return p

    @app.get("/trades")
    def trades(request: Request, _: str = Depends(auth)):
        rows = history.filter_rows(all_rows(), params(request))
        return {"rows": rows, "summary": history.summary(rows)}

    @app.get("/trades/groupby")
    def trades_groupby(request: Request, by: str = "strategy", _: str = Depends(auth)):
        p = params(request); p.pop("by", None)
        try:
            return history.group_by(history.filter_rows(all_rows(), p), by)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/trades/compare")
    def trades_compare(a: str = "{}", b: str = "{}", _: str = Depends(auth)):
        import json
        try:
            return history.compare(all_rows(), json.loads(a), json.loads(b))
        except json.JSONDecodeError:
            raise HTTPException(400, "a and b must be JSON filter objects")

    @app.get("/trades/presets")
    def presets_get(_: str = Depends(auth)):
        return need_platform().dossiers.presets()

    @app.put("/trades/presets/{name}")
    def presets_put(name: str, b: dict, _: str = Depends(auth)):
        need_platform().dossiers.save_preset(name, b)
        return {"ok": True}

    @app.delete("/trades/presets/{name}")
    def presets_del(name: str, _: str = Depends(auth)):
        need_platform().dossiers.delete_preset(name)
        return {"ok": True}

    @app.get("/skipped")
    def skipped(plane: str = "both", reason: str = "", _: str = Depends(auth)):
        p = need_platform()
        live = [h.row() for pl in p.planes.values() for h in pl.hypotheticals]
        rows = live or p.dossiers.hypotheticals()
        if reason:
            rows = [r for r in rows if reason in r["reason"]]
        res = [r for r in rows if r["resolved"]]
        return {"rows": history.skipped_rows(rows),
                "summary": {"count": len(rows), "resolved": len(res),
                            "hypothetical_net": sum(r["hypothetical_pnl"] for r in res)}}

    @app.get("/trades/{trade_id}")
    def trade_dossier(trade_id: str, _: str = Depends(auth)):
        p = need_platform()
        d = p.dossiers.get(trade_id)
        if d is None:
            raise HTTPException(404, "no such trade")
        d["paired"] = history.pair_live_paper(p.dossiers.rows(), d)
        return d

    @app.put("/trades/{trade_id}/meta")
    def trade_meta(trade_id: str, b: MetaIn, _: str = Depends(auth)):
        if not need_platform().dossiers.set_meta(trade_id, b.notes, b.tags):
            raise HTTPException(404, "no such trade")
        st.audit.append("trade.annotated", "owner", {"id": trade_id, "tags": b.tags})
        return {"ok": True}

    def need_platform():
        if st.platform is None:
            raise HTTPException(503, "platform not attached")
        return st.platform

    @app.get("/market")
    def r_market(_: str = Depends(auth)):
        return views.market(need_platform())

    @app.get("/chain")
    def r_chain(_: str = Depends(auth)):
        return views.chain(need_platform())

    @app.get("/desk")
    def r_desk(plane: str = "PAPER", _: str = Depends(auth)):
        if plane.upper() not in ("PAPER", "GATED"):
            raise HTTPException(400, "plane must be PAPER or GATED")
        return views.desk(need_platform(), plane.upper())

    @app.get("/paper")
    def r_paper(_: str = Depends(auth)):
        return views.paper(need_platform())

    @app.get("/risk")
    def r_risk(_: str = Depends(auth)):
        return views.risk(need_platform())

    @app.get("/lab")
    def r_lab(_: str = Depends(auth)):
        return views.lab(need_platform())

    @app.post("/lab/generate")
    def lab_generate(b: GenerateIn, _: str = Depends(auth)):
        """Manual generator trigger (also off-hours). Declarative specs from approved blocks only; owner promotes later."""
        from ..strategy.model import SIGNAL_REGISTRY
        p = need_platform()
        bad = [x for x in b.blocks if x not in SIGNAL_REGISTRY]
        if bad:
            raise HTTPException(400, f"unknown signal blocks: {bad}")
        if not 1 <= b.count <= 20:
            raise HTTPException(400, "count must be 1..20")
        if b.mode not in ("sweep", "llm"):
            raise HTTPException(400, "mode must be sweep or llm")
        jid = p.lab.enqueue("generate", {"goal": b.goal[:200], "blocks": b.blocks, "window": [b.window_from, b.window_to],
                                         "count": b.count, "model": b.model[:40], "mode": b.mode, "seed": b.seed}, priority=2)
        st.audit.append("lab.generate_requested", "owner", {"job": jid, "count": b.count, "blocks": b.blocks})
        return {"job": jid, "queued": jid is not None, "note": None if jid else "an identical job is already queued or running"}

    @app.post("/lab/backtest")
    def lab_backtest(b: BacktestIn, _: str = Depends(auth)):
        """Queue a historical SCREEN on cached DHAN history. A screen can only eliminate clear losers; it is not evidence."""
        p = need_platform()
        known = {v for v, _, _ in p.lab.specs()}
        bad = [v for v in b.versions if v not in known]
        if not b.versions or bad:
            raise HTTPException(400, f"choose known strategy versions (unknown: {bad})")
        if not 0.05 <= b.spread_pct <= 3.0:
            raise HTTPException(400, "spread_pct must be between 0.05 and 3.0")
        jid = p.lab.enqueue("backtest", {"versions": b.versions, "date_from": b.date_from, "date_to": b.date_to,
                                         "stress": b.stress, "spread_pct": b.spread_pct}, priority=2)
        st.audit.append("lab.backtest_requested", "owner", {"job": jid, "versions": b.versions})
        return {"job": jid, "queued": jid is not None}

    @app.post("/lab/run")
    def lab_run(_: str = Depends(auth)):
        """Run queued Lab jobs now for a short slice (the separate lab-worker normally does this)."""
        p = need_platform()
        return {"results": p.runner.run(min(p.research_budget(), 30.0))}

    @app.post("/lab/jobs/{job_id}/cancel")
    def lab_cancel(job_id: int, _: str = Depends(auth)):
        return {"cancelled": need_platform().lab.cancel(job_id)}

    @app.get("/system")
    def r_system(_: str = Depends(auth)):
        return views.system(need_platform())

    @app.get("/reports/daily")
    def r_daily(_: str = Depends(auth)):
        return need_platform().daily()

    @app.get("/audit/verify")
    def audit_verify(_: str = Depends(auth)):
        ok, bad = st.audit.verify()
        return {"ok": ok, "first_bad": bad}

    # ---- Live (shadow): nothing here can place an order
    @app.get("/live/status")
    def live_status(_: str = Depends(auth)):
        p = st.platform
        journal = p.state.kv_get("shadow:orders", []) if p is not None else []
        probs = [j for j in journal if j.get("problems")]
        return {"mode": "SHADOW" if st.live is not None else "OFF", "transmits_orders": False, "handover": st.handover_state,
                "feed": st.live.status() if st.live is not None else None,
                "books": p.state.kv_get("shadow:books") if p is not None else None,
                "token": {k: v for k, v in st.token_holder.items() if k != "token"},
                "journal_count": len(journal), "journal_problems": len(probs), "journal_tail": journal[-20:],
                "freeze_qty_confirmed": bool(st.settings.get("instrument.freeze_qty_confirmed"))}

    @app.post("/token")
    def post_token(b: TokenIn, _: str = Depends(auth)):
        if st.token_check is None:
            raise HTTPException(503, "token validation not wired")
        tok = b.token.strip()
        res = st.token_check(tok)
        if res.get("ok"):
            st.token_holder.clear()
            st.token_holder.update({"token": tok, "ok": True, "expiry": res.get("expiry"), "warnings": res.get("warnings", [])})
            st.settings.set("dhan.token_expiry", res.get("expiry") or "", "owner")
            st.settings.set("dhan.access_token", tok, "owner")          # DPAPI-encrypted; next start reuses it
            st.audit.append("token.entered", "owner", {"expiry": res.get("expiry")})        # the token itself is never logged
        return {k: v for k, v in res.items() if k != "token"}

    @app.post("/handover/{action}")
    def handover(action: str, _: str = Depends(auth)):
        if action == "live":
            raise HTTPException(403, "real order placement is not enabled in this build (shadow only)")
        if action not in ("shadow", "idle"):
            raise HTTPException(404, "unknown handover action")
        st.handover_state = action.upper()
        st.audit.append("handover." + action, "owner", {})
        return {"handover": st.handover_state}

    # Serve the built UI from the same origin (no CORS, localhost only)
    from pathlib import Path
    from fastapi.staticfiles import StaticFiles
    dist = Path(__file__).resolve().parents[3] / "ui" / "dist"
    if dist.exists():
        app.mount("/", StaticFiles(directory=dist, html=True), name="ui")
    return app
