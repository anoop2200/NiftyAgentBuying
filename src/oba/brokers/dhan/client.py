"""Dhan REST client (V1-V8). ALL endpoint paths and field names live here so a live smoke test (O8) can fix them in
one place. Transport is injected: tests use a mock; production uses `HttpxTransport`.

NOTE: paths/fields below follow Dhan API v2 as recalled + the design doc's verification table. They have NOT been
exercised against the live API. Run `scripts/dhan_smoke.py` read-only first (profile, fund limit), with the owner's go-ahead.
"""
from __future__ import annotations

from typing import Any, Protocol

from .ratelimit import RateLimiter

BASE = "https://api.dhan.co/v2"


class Transport(Protocol):
    def request(self, method: str, url: str, headers: dict, json: Any = None, params: dict | None = None) -> tuple[int, Any]: ...


class HttpxTransport:
    def __init__(self, timeout: float = 5.0):
        import httpx
        self._c = httpx.Client(timeout=timeout)

    def request(self, method, url, headers, json=None, params=None):
        r = self._c.request(method, url, headers=headers, json=json, params=params)
        try:
            body = r.json()
        except Exception:
            body = {"raw": r.text}
        return r.status_code, body


class DhanError(Exception):
    def __init__(self, status: int, body: Any):
        super().__init__(f"{status}: {body}")
        self.status, self.body = status, body


class DhanClient:
    def __init__(self, transport: Transport, client_id: str, token: str, limiter: RateLimiter | None = None):
        self.t, self.client_id, self.token = transport, client_id, token
        self.rl = limiter or RateLimiter()

    def _h(self) -> dict:
        return {"access-token": self.token, "client-id": self.client_id, "Content-Type": "application/json",
                "Accept": "application/json"}

    def _call(self, cat: str, method: str, path: str, json=None, params=None) -> Any:
        self.rl.acquire(cat)
        status, body = self.t.request(method, BASE + path, self._h(), json, params)
        if status >= 400:
            raise DhanError(status, body)
        return body

    # ---- account / token (V8)
    def profile(self) -> dict:
        return self._call("nontrading", "GET", "/profile")

    def fund_limit(self) -> dict:
        return self._call("nontrading", "GET", "/fundlimit")

    # ---- orders (V6, V7). correlationId carries our <=30 char tag.
    def order_payload(self, *, security_id: str, side: str, qty: int, order_type: str, price: float | None,
                      tag: str, validity: str = "DAY", product: str = "INTRADAY", segment: str = "NSE_FNO") -> dict:
        """The EXACT body that would be POSTed to /orders. Pure: the shadow plane builds and journals it without sending."""
        assert len(tag) <= 30, "correlationId limit"
        return {"dhanClientId": self.client_id, "correlationId": tag, "transactionType": side,
                "exchangeSegment": segment, "productType": product, "orderType": order_type,
                "validity": validity, "securityId": security_id, "quantity": qty,
                "price": price if price is not None else 0}

    def place_order(self, *, security_id: str, side: str, qty: int, order_type: str, price: float | None,
                    tag: str, validity: str = "DAY", product: str = "INTRADAY", segment: str = "NSE_FNO") -> dict:
        body = self.order_payload(security_id=security_id, side=side, qty=qty, order_type=order_type, price=price,
                                  tag=tag, validity=validity, product=product, segment=segment)
        return self._call("order", "POST", "/orders", json=body)

    def modify_order(self, order_id: str, *, price: float | None = None, qty: int | None = None,
                     order_type: str = "LIMIT", validity: str = "DAY") -> dict:
        body = {"dhanClientId": self.client_id, "orderId": order_id, "orderType": order_type, "validity": validity}
        if price is not None:
            body["price"] = price
        if qty is not None:
            body["quantity"] = qty
        return self._call("order", "PUT", f"/orders/{order_id}", json=body)

    def cancel_order(self, order_id: str) -> dict:
        return self._call("order", "DELETE", f"/orders/{order_id}")

    def order_book(self) -> list[dict]:
        return self._call("nontrading", "GET", "/orders")

    def trade_book(self) -> list[dict]:
        return self._call("nontrading", "GET", "/trades")

    def positions(self) -> list[dict]:
        return self._call("nontrading", "GET", "/positions")

    # ---- Super Order (V4): entry+target+stop legs. Needs live test before use (O8).
    def place_super_order(self, *, security_id: str, side: str, qty: int, price: float, target: float,
                          stop: float, tag: str, trailing_jump: float | None = None,
                          segment: str = "NSE_FNO") -> dict:
        assert len(tag) <= 30
        body = {"dhanClientId": self.client_id, "correlationId": tag, "transactionType": side,
                "exchangeSegment": segment, "productType": "INTRADAY", "orderType": "LIMIT",
                "securityId": security_id, "quantity": qty, "price": price, "targetPrice": target,
                "stopLossPrice": stop}
        if trailing_jump:
            body["trailingJump"] = trailing_jump
        return self._call("order", "POST", "/super/orders", json=body)

    # ---- kill switch (V5): lockout only after flat; requires owner approval, never auto-called
    def kill_switch_status(self) -> dict:
        return self._call("nontrading", "GET", "/killswitch")

    # ---- market data (V1, V3)
    def option_chain(self, underlying_id: int, underlying_seg: str, expiry: str) -> dict:
        return self._call("optionchain", "POST", "/optionchain",
                          json={"UnderlyingScrip": underlying_id, "UnderlyingSeg": underlying_seg, "Expiry": expiry})

    def rolling_option(self, underlying_id: int, strike: str, option_type: str, start: str, end: str, *,
                       expiry_flag: str = "WEEK", expiry_code: int = 1, interval: int = 1, segment: str = "NSE_FNO",
                       instrument: str = "OPTIDX",
                       fields: tuple = ("open", "high", "low", "close", "volume", "oi", "iv", "spot", "strike")) -> dict:
        """Expired/rolling options (V3, O11): strikes are RELATIVE to spot ("ATM", "ATM+3", "ATM-2"). VERIFIED live 2026-11-24:
        one side per request, from/to inclusive, MAX 2 calendar days per request (see brokers/dhan/rolling.py)."""
        return self._call("data", "POST", "/charts/rollingoption", json={
            "exchangeSegment": segment, "interval": str(interval), "securityId": underlying_id, "instrument": instrument,
            "expiryFlag": expiry_flag, "expiryCode": expiry_code, "strike": strike, "drvOptionType": option_type,
            "requiredData": list(fields), "fromDate": start, "toDate": end})

    def intraday(self, security_id: str, segment: str, instrument: str, interval: int, start: str, end: str,
                 oi: bool = True) -> dict:
        """Intervals 1,5,15,25,60 only (V3) -> 3/30-min are derived from 1-min by the collector."""
        if interval not in (1, 5, 15, 25, 60):
            raise ValueError("Dhan intraday supports 1,5,15,25,60 only")
        return self._call("data", "POST", "/charts/intraday",
                          json={"securityId": security_id, "exchangeSegment": segment, "instrument": instrument,
                                "interval": str(interval), "oi": oi, "fromDate": start, "toDate": end})
