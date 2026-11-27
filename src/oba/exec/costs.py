"""Full cost model (8.3, 9.7, V11). All rates are configuration; defaults are placeholders pending O3."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CostConfig:
    brokerage_per_order: float = 20.0
    stt_sell_pct: float = 0.15       # on sell premium, from 2026-04-01 (secondary source)
    exch_txn_pct: float = 0.0356     # conflicting sources (0.031-0.053); confirm on rate card
    gst_pct: float = 18.0            # on brokerage + exchange charges
    stamp_buy_pct: float = 0.003     # on buy premium
    sebi_per_crore: float = 10.0

    @classmethod
    def from_settings(cls, s) -> "CostConfig":
        return cls(s.get("cost.brokerage_per_order"), s.get("cost.stt_sell_pct"), s.get("cost.exch_txn_pct"),
                   s.get("cost.gst_pct"), s.get("cost.stamp_buy_pct"), s.get("cost.sebi_per_crore"))


def order_cost(cfg: CostConfig, side: str, price: float, qty: int) -> float:
    turnover = price * qty
    exch = turnover * cfg.exch_txn_pct / 100
    sebi = turnover * cfg.sebi_per_crore / 1e7
    gst = (cfg.brokerage_per_order + exch + sebi) * cfg.gst_pct / 100
    stt = turnover * cfg.stt_sell_pct / 100 if side == "SELL" else 0.0
    stamp = turnover * cfg.stamp_buy_pct / 100 if side == "BUY" else 0.0
    return cfg.brokerage_per_order + exch + sebi + gst + stt + stamp


def round_trip_cost(cfg: CostConfig, buy_px: float, sell_px: float, qty: int) -> float:
    return order_cost(cfg, "BUY", buy_px, qty) + order_cost(cfg, "SELL", sell_px, qty)
