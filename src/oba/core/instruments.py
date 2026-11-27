"""Instrument Profile and exchange-driven configuration (section 4, P6, D02).

Nothing exchange-specific is hard-coded: the profile is built from the instrument master.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time


@dataclass(frozen=True)
class OptionContract:
    security_id: str          # broker's id
    underlying: str
    expiry: date
    strike: float
    right: str                # "CE" | "PE"
    lot_size: int
    tick_size: float
    freeze_qty: int

    @property
    def key(self) -> str:
        return f"{self.underlying}-{self.expiry:%Y%m%d}-{int(self.strike)}-{self.right}"


@dataclass
class InstrumentProfile:
    name: str
    lot_size: int
    tick_size: float
    strike_interval: float
    freeze_qty: int
    expiries: list[date]
    holidays: set[date] = field(default_factory=set)
    open_time: time = time(9, 15)
    close_time: time = time(15, 30)
    # config-driven (calibrated per instrument)
    max_spread_rs: float = 2.0
    min_oi: int = 10_000
    min_volume: int = 1_000
    strike_grid: int = 100     # owner's preference; separate from strike_interval

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def next_expiry(self, d: date) -> date | None:
        return next((e for e in sorted(self.expiries) if e >= d), None)

    def dte(self, d: date, expiry: date | None = None) -> int:
        """Trading days to expiry (0 = expiry day). Conditioning variable (6.9)."""
        expiry = expiry or self.next_expiry(d)
        if expiry is None:
            raise ValueError("no expiry")
        n, cur = 0, d
        while cur < expiry:
            cur = date.fromordinal(cur.toordinal() + 1)
            if self.is_trading_day(cur):
                n += 1
        return n

    def is_expiry_day(self, d: date) -> bool:
        return d in self.expiries

    def atm(self, spot: float) -> float:
        return round(spot / self.strike_interval) * self.strike_interval

    def contract_strike(self, spot: float, right: str, itm_depth: int) -> float:
        """Strike per the contract rule on the strike_grid (ITM1 = nearest ITM multiple of grid).

        itm_depth 0 = ATM-on-grid (nearest grid strike). CE ITM is below spot, PE ITM above.
        """
        g = self.strike_grid
        if itm_depth == 0:
            return round(spot / g) * g
        if right == "CE":
            base = (spot // g) * g          # highest grid <= spot
            if base == spot:                # exactly on grid: that strike is ATM, ITM1 is one below
                base -= g
            return base - (itm_depth - 1) * g
        base = -((-spot) // g) * g          # lowest grid >= spot
        if base == spot:
            base += g
        return base + (itm_depth - 1) * g


def load_master(rows: list[dict], underlying: str, holidays: set[date] | None = None) -> tuple[InstrumentProfile, list[OptionContract]]:
    """Build a profile + contracts from instrument-master rows (broker adapter normalizes to this shape).

    Row keys: security_id, underlying, expiry(date), strike, right, lot_size, tick_size, freeze_qty.
    """
    rs = [r for r in rows if r["underlying"] == underlying]
    if not rs:
        raise ValueError(f"no contracts for {underlying}")
    contracts = [OptionContract(r["security_id"], underlying, r["expiry"], float(r["strike"]), r["right"],
                                int(r["lot_size"]), float(r["tick_size"]), int(r["freeze_qty"])) for r in rs]
    strikes = sorted({c.strike for c in contracts})
    diffs = sorted({round(b - a, 4) for a, b in zip(strikes, strikes[1:])})
    interval = diffs[0] if diffs else 50.0
    lots = {c.lot_size for c in contracts}
    if len(lots) != 1:
        raise ValueError(f"inconsistent lot sizes in master: {lots}")
    prof = InstrumentProfile(
        name=underlying, lot_size=lots.pop(), tick_size=contracts[0].tick_size, strike_interval=interval,
        freeze_qty=min(c.freeze_qty for c in contracts), expiries=sorted({c.expiry for c in contracts}),
        holidays=holidays or set(),
    )
    return prof, contracts
