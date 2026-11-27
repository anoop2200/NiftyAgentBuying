"""Option-chain snapshot parser. Response shape VERIFIED live 2026-11-24 (POST /optionchain, UnderlyingScrip 13, IDX_I):
{"data": {"last_price": spot, "oc": {"<strike>.000000": {"ce": {...}, "pe": {...}}}}} where each leg has implied_volatility,
last_price, oi, previous_oi, previous_volume, volume, top_bid_price/quantity, top_ask_price/quantity, average_price,
security_id and greeks{delta, theta, gamma, vega}. Zeros mean "no data" (e.g. far strikes, pre-open), kept as given and
flagged `live` only when the leg has a price or volume. Pure functions: no I/O."""
from __future__ import annotations

from datetime import datetime


def _f(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def _leg(d: dict | None) -> dict | None:
    if not isinstance(d, dict):
        return None
    g = d.get("greeks") or {}
    out = {"ltp": _f(d.get("last_price")), "bid": _f(d.get("top_bid_price")), "ask": _f(d.get("top_ask_price")),
           "bid_qty": int(_f(d.get("top_bid_quantity"))), "ask_qty": int(_f(d.get("top_ask_quantity"))),
           "iv": _f(d.get("implied_volatility")), "oi": int(_f(d.get("oi"))), "prev_oi": int(_f(d.get("previous_oi"))),
           "volume": int(_f(d.get("volume"))), "delta": _f(g.get("delta")), "theta": _f(g.get("theta")),
           "gamma": _f(g.get("gamma")), "vega": _f(g.get("vega")), "sid": str(d.get("security_id", ""))}
    out["live"] = bool(out["volume"] or out["oi"] or out["bid"] or out["ask"])
    return out


def parse_chain(resp: dict, ts: datetime | None = None) -> dict | None:
    """-> {"ts", "spot", "rows": [{"strike", "CE": leg|None, "PE": leg|None}]} or None when the shape is not recognised."""
    data = resp.get("data", resp) if isinstance(resp, dict) else None
    oc = data.get("oc") if isinstance(data, dict) else None
    if not isinstance(oc, dict):
        return None
    rows = []
    for k, v in oc.items():
        try:
            strike = float(k)
        except ValueError:
            continue
        if isinstance(v, dict):
            rows.append({"strike": strike, "CE": _leg(v.get("ce")), "PE": _leg(v.get("pe"))})
    rows.sort(key=lambda r: r["strike"])
    return {"ts": ts or datetime.now(), "spot": _f(data.get("last_price")), "rows": rows}


def pcr(snap: dict) -> float | None:
    """Put/call open-interest ratio over the snapshot (None when there is no call OI)."""
    ce = sum((r["CE"] or {}).get("oi", 0) for r in snap["rows"])
    pe = sum((r["PE"] or {}).get("oi", 0) for r in snap["rows"])
    return round(pe / ce, 3) if ce else None
