"""Black-76 pricing, Greeks and IV solver on the futures price (5.6, D08). Pure numpy, vectorized-friendly."""
from __future__ import annotations

import math
from dataclasses import dataclass

SQRT2PI = math.sqrt(2 * math.pi)


def _cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2))


def _pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / SQRT2PI


def price(F: float, K: float, T: float, sigma: float, right: str, r: float = 0.0) -> float:
    df = math.exp(-r * T)
    if T <= 0 or sigma <= 0:
        intrinsic = max(F - K, 0.0) if right == "CE" else max(K - F, 0.0)
        return df * intrinsic
    sq = sigma * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / sq
    d2 = d1 - sq
    if right == "CE":
        return df * (F * _cdf(d1) - K * _cdf(d2))
    return df * (K * _cdf(-d2) - F * _cdf(-d1))


@dataclass(frozen=True)
class Greeks:
    delta: float
    gamma: float
    theta: float   # per calendar day, premium units
    vega: float    # per 1.00 vol (divide by 100 for per vol-point)


def greeks(F: float, K: float, T: float, sigma: float, right: str, r: float = 0.0) -> Greeks:
    if T <= 0 or sigma <= 0:
        itm = (F > K) if right == "CE" else (F < K)
        return Greeks((1.0 if right == "CE" else -1.0) if itm else 0.0, 0.0, 0.0, 0.0)
    df = math.exp(-r * T)
    sq = sigma * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / sq
    d2 = d1 - sq
    delta = df * (_cdf(d1) if right == "CE" else _cdf(d1) - 1.0)
    gamma = df * _pdf(d1) / (F * sq)
    vega = df * F * _pdf(d1) * math.sqrt(T)
    theta_y = -df * F * _pdf(d1) * sigma / (2 * math.sqrt(T)) + r * price(F, K, T, sigma, right, r)
    return Greeks(delta, gamma, theta_y / 365.0, vega)


def implied_vol(mkt: float, F: float, K: float, T: float, right: str, r: float = 0.0,
                lo: float = 1e-4, hi: float = 5.0, tol: float = 1e-7) -> float | None:
    """Newton with bisection fallback. Returns None when price is outside no-arbitrage bounds (negative IV guard 5.7)."""
    if T <= 0 or mkt <= 0 or F <= 0 or K <= 0:
        return None
    df = math.exp(-r * T)
    intrinsic = df * (max(F - K, 0.0) if right == "CE" else max(K - F, 0.0))
    upper = df * (F if right == "CE" else K)
    if mkt < intrinsic - 1e-9 or mkt >= upper:
        return None
    if mkt <= intrinsic + 1e-9:
        return None  # zero time value -> IV undefined
    a, b = lo, hi
    if price(F, K, T, a, right, r) > mkt or price(F, K, T, b, right, r) < mkt:
        return None
    s = 0.3
    for _ in range(50):
        p = price(F, K, T, s, right, r)
        diff = p - mkt
        if abs(diff) < tol:
            return s
        v = greeks(F, K, T, s, right, r).vega
        if diff > 0:
            b = s
        else:
            a = s
        ns = s - diff / v if v > 1e-12 else 0.5 * (a + b)
        s = ns if a < ns < b else 0.5 * (a + b)
    return s if abs(price(F, K, T, s, right, r) - mkt) < 1e-4 else None


def year_fraction(minutes_to_expiry: float) -> float:
    """Calendar time to expiry in years (expiry at 15:30 IST)."""
    return max(minutes_to_expiry, 0.0) / (365.0 * 24 * 60)
