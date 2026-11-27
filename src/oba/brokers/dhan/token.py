"""Token entry + validation via profile (12.4, V8, D49). Stores nothing itself; Settings holds the encrypted token."""
from __future__ import annotations

from datetime import datetime

from .client import DhanClient, DhanError


def validate_token(client: DhanClient, now: datetime) -> dict:
    """Returns {'ok', 'expiry', 'data_plan_active', 'segments', 'warnings'}; ok False blocks the Run Sheet."""
    try:
        p = client.profile()
    except DhanError as e:
        return {"ok": False, "error": f"token rejected: {e.status}", "warnings": []}
    expiry = p.get("tokenValidity", "")
    warns = []
    try:
        exp_dt = datetime.strptime(expiry, "%d/%m/%Y %H:%M") if expiry else None
    except ValueError:
        exp_dt = None
    if exp_dt and exp_dt <= now:
        return {"ok": False, "error": "expired", "expiry": expiry, "warnings": []}
    if exp_dt and exp_dt < now.replace(hour=15, minute=30, second=0, microsecond=0):
        warns.append("token expires before 15:30")
    active = str(p.get("dataPlan", "")).lower() in ("active", "true")
    if not active:
        warns.append("Data API plan not active: feed and chain will fail (DH-902/806)")
    return {"ok": True, "expiry": expiry, "data_plan_active": active,
            "segments": p.get("activeSegment", ""), "warnings": warns}
