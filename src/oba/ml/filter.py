"""Take/skip filter for PAPER trading: when the meta model may skip paper signals.

Owner policy (2026-11): a filter-only model may act in PAPER once its live shadow test is positive, with notice.
It can only SKIP a signal (never add one, never size up), it never touches the gated plane that mirrors live, and it
fails open: no model, a broken model or a scoring error means the signal goes to the normal risk decision.

Modes (setting ml.filter_mode): "auto" (default, rule below), "on" (owner forces it on), "off" (never).
Auto rule, evaluated after every close on live-scored signals joined to their labelled outcomes:
  ON  when >= MIN_SESSIONS sessions with outcomes, >= MIN_EACH taken and skipped signals, signals the model took beat
      the ones it skipped AND beat all signals, and the offline walk-forward verdict is USEFUL;
  OFF (when on) when, over the last MIN_SESSIONS sessions, taken signals no longer beat skipped ones.
Skipped signals keep getting labelled outcomes from the history, so the evidence keeps growing while the filter is on.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

MIN_SESSIONS, MIN_EACH = 10, 20


def _gain(ev: dict) -> bool:
    t, s, a = ev.get("taken_avg_r"), ev.get("skipped_avg_r"), ev.get("all_avg_r")
    return t is not None and s is not None and a is not None and t > s and t > a


def decide(prev: dict | None, mode: str, ev_all: dict, ev_recent: dict, offline_verdict: str | None,
           has_model: bool, today: str) -> dict:
    """Pure: the new filter state from the previous one and the evidence."""
    was = bool((prev or {}).get("active"))
    if not has_model:
        on, why = False, "no take/skip model on disk"
    elif mode == "off":
        on, why = False, "turned off by the owner (ml.filter_mode = off)"
    elif mode == "on":
        on, why = True, "turned on by the owner (ml.filter_mode = on)"
    elif not was:
        n, tk, sk = ev_all.get("sessions") or 0, ev_all.get("taken") or 0, ev_all.get("skipped") or 0
        if n < MIN_SESSIONS or tk < MIN_EACH or sk < MIN_EACH:
            on, why = False, f"shadow test running: {n}/{MIN_SESSIONS} sessions, {tk} taken / {sk} skipped with outcomes (need {MIN_EACH} each)"
        elif not _gain(ev_all):
            on, why = False, (f"shadow test not positive: taken {ev_all.get('taken_avg_r')}R vs skipped "
                              f"{ev_all.get('skipped_avg_r')}R vs all {ev_all.get('all_avg_r')}R")
        elif offline_verdict != "USEFUL":
            on, why = False, f"live evidence positive but the walk-forward verdict is {offline_verdict}"
        else:
            on, why = True, (f"shadow test passed over {n} sessions: taken {ev_all['taken_avg_r']}R vs skipped "
                             f"{ev_all['skipped_avg_r']}R vs all {ev_all['all_avg_r']}R")
    else:
        t, s = ev_recent.get("taken_avg_r"), ev_recent.get("skipped_avg_r")
        if (ev_recent.get("sessions") or 0) >= MIN_SESSIONS and t is not None and s is not None and t <= s:
            on, why = False, f"switched off: over the last {MIN_SESSIONS} sessions taken {t}R did not beat skipped {s}R"
        else:
            on, why = True, (prev or {}).get("reason") or "active"
    changed = on != was
    return {"active": on, "mode": mode, "reason": why, "since": today if changed and on else (prev or {}).get("since") if on else None,
            "changed": changed, "changed_at": datetime.now().isoformat(timespec="seconds") if changed else (prev or {}).get("changed_at"),
            "evidence": ev_all, "recent": ev_recent, "offline_verdict": offline_verdict}


def update(ml_dir, mode: str, scores: list[dict], labelled: list[dict], offline_verdict: str | None, today: str) -> dict:
    """Evaluate and write filter.json (read by the live scorer within a minute)."""
    from .live_score import live_evidence
    ml = Path(ml_dir)
    f = ml / "filter.json"
    try:
        prev = json.loads(f.read_text())
    except Exception:
        prev = None
    dates = sorted({s.get("date") for s in scores if s.get("date")})
    recent = set(dates[-MIN_SESSIONS:])
    st = decide(prev, mode if mode in ("auto", "on", "off") else "auto", live_evidence(scores, labelled),
                live_evidence([s for s in scores if s.get("date") in recent], labelled), offline_verdict,
                (ml / "meta_model.json").exists(), today)
    ml.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(st, indent=1, default=str))
    return st


def read(ml_dir) -> dict | None:
    try:
        return json.loads((Path(ml_dir) / "filter.json").read_text())
    except Exception:
        return None
