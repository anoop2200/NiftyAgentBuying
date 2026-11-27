"""Order-update websocket (V7, 9.2). wss://api-order-update.dhan.co delivers EVERY order event of the account, ours and the
owner's other systems', which makes it the real-time foreign-activity signal.

VERIFIED 2026-11-24: the connection accepts this login and stays open. UNVERIFIED: the message shape (no order event occurred
during testing), so `parse_update` is deliberately tolerant and unknown shapes are returned as None and counted, not guessed.
Login: {"LoginReq": {"MsgCode": 42, "ClientId": ..., "Token": ...}, "UserType": "SELF"}. The token is never logged.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Callable

URL = "wss://api-order-update.dhan.co"
OUR_PREFIX = "OBA-"


@dataclass
class OrderUpdate:
    order_id: str
    tag: str
    status: str
    side: str
    security_id: str
    qty: float
    traded_qty: float
    traded_price: float
    raw_keys: tuple

    @property
    def ours(self) -> bool:
        return self.tag.startswith(OUR_PREFIX)


def _pick(d: dict, *names, default=""):
    low = {k.lower(): v for k, v in d.items()}
    for n in names:
        if n.lower() in low and low[n.lower()] not in (None, ""):
            return low[n.lower()]
    return default


def parse_update(msg) -> OrderUpdate | None:
    try:
        o = json.loads(msg) if isinstance(msg, (str, bytes, bytearray)) else msg
    except (ValueError, TypeError):
        return None
    if not isinstance(o, dict):
        return None
    d = o.get("Data") or o.get("data") or o
    if not isinstance(d, dict) or not _pick(d, "OrderNo", "orderId", "order_no"):
        return None
    f = lambda *n: float(_pick(d, *n, default=0) or 0)
    return OrderUpdate(str(_pick(d, "OrderNo", "orderId", "order_no")), str(_pick(d, "CorrelationId", "correlationId", "tag")),
                       str(_pick(d, "Status", "orderStatus")), str(_pick(d, "TxnType", "transactionType", "side")),
                       str(_pick(d, "SecurityId", "securityId")), f("Quantity", "quantity", "qty"),
                       f("TradedQty", "tradedQty", "filledQty"), f("TradedPrice", "tradedPrice", "avgPrice"), tuple(sorted(d)))


def login_message(client_id: str, token: str) -> str:
    return json.dumps({"LoginReq": {"MsgCode": 42, "ClientId": client_id, "Token": token}, "UserType": "SELF"})


class OrderFeed:
    def __init__(self, connect: Callable, client_id: str, token: str, on_update: Callable[[OrderUpdate], None],
                 max_reconnects: int = 5, backoff_s: float = 1.0, sleep=asyncio.sleep):
        self.connect, self.client_id, self.token, self.on_update = connect, client_id, token, on_update
        self.max_reconnects, self.backoff, self.sleep = max_reconnects, backoff_s, sleep
        self.received = self.unparsed = self.reconnects = 0
        self.connected = False

    async def run(self) -> None:
        """Connect, log in, dispatch parsed updates; reconnect with exponential backoff; give up after max_reconnects."""
        while True:
            try:
                async with self.connect() as ws:
                    await ws.send(login_message(self.client_id, self.token))
                    self.connected = True
                    async for m in ws:
                        self.received += 1
                        u = parse_update(m)
                        if u is None:
                            self.unparsed += 1
                        else:
                            self.on_update(u)
                self.connected = False
                return                                      # clean end of stream
            except Exception:
                self.connected = False
                self.reconnects += 1
                if self.reconnects > self.max_reconnects:
                    return
                await self.sleep(self.backoff * 2 ** (self.reconnects - 1))
