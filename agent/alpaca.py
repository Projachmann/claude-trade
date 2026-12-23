"""Alpaca REST client: paper trading + market data, with paging, retries and rate limits.

Endpoints checked against https://docs.alpaca.markets/us/reference on 2026-12-23.

Safety:
- Every request URL passes the paper-only / data-only guard before it is sent.
- Orders are market orders with time_in_force=day only, long side handled by the caller.
- A STOP file blocks new orders here too, as a second line of defense.
- Order submission is idempotent: it looks up the client_order_id first and
  never blindly retries a POST, so a network error cannot create a double order.
"""
from __future__ import annotations

import logging
import re
import time
from collections import deque
from datetime import date, datetime
from typing import Callable, Iterable

import requests

from .config import DATA_URL, PAPER_TRADING_URL, check_data_url, check_trading_url

log = logging.getLogger(__name__)

MAX_SYMBOLS_PER_REQUEST = 100        # keeps URLs short; paging handles the rest
CLIENT_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class AlpacaError(Exception):
    def __init__(self, status: int | None, message: str):
        super().__init__(f"Alpaca HTTP {status}: {message}" if status else f"Alpaca: {message}")
        self.status = status


class OrdersBlocked(Exception):
    """The STOP file is present (or another hard block), so no new order is sent."""


class RateLimiter:
    """At most `max_calls` per `period` seconds (sliding window)."""

    def __init__(self, max_calls: int = 180, period: float = 60.0,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.max_calls, self.period = max_calls, period
        self.clock, self.sleep = clock, sleep
        self.calls: deque[float] = deque()

    def wait(self) -> None:
        now = self.clock()
        while self.calls and now - self.calls[0] >= self.period:
            self.calls.popleft()
        if len(self.calls) >= self.max_calls:
            pause = self.period - (now - self.calls[0])
            if pause > 0:
                self.sleep(pause)
            self.calls.popleft()
        self.calls.append(self.clock())


def make_client_order_id(trade_date: date | str, portfolio: str, symbol: str, side: str) -> str:
    """Unique per date, portfolio, symbol and side, so a rerun cannot double an order."""
    cid = f"{trade_date}-{portfolio}-{symbol}-{side}".replace("/", ".")
    if not CLIENT_ORDER_ID_RE.match(cid):
        raise ValueError(f"invalid client_order_id {cid!r}")
    return cid


def _chunks(items: list[str], size: int) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _date_param(value: date | datetime | str | None) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("naive datetime")
        return value.isoformat()
    return value.isoformat()


class AlpacaClient:
    def __init__(self, key_id: str, secret_key: str, *,
                 session: requests.Session | None = None,
                 stop_check: Callable[[], bool] = lambda: False,
                 rate_limiter: RateLimiter | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 max_retries: int = 5, timeout: float = 30.0):
        if not key_id or not secret_key:
            raise ValueError("Alpaca keys missing")
        self.session = session or requests.Session()
        self._headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key}
        self.stop_check = stop_check
        self.rate = rate_limiter or RateLimiter(sleep=sleep)
        self.sleep = sleep
        self.max_retries = max_retries
        self.timeout = timeout

    # --- low level ----------------------------------------------------------

    def _request(self, method: str, base: str, path: str, *, params: dict | None = None,
                 json: dict | None = None, retry: bool = True, allow_404: bool = False):
        url = base + path
        if base == PAPER_TRADING_URL:
            check_trading_url(url)
        elif base == DATA_URL:
            check_data_url(url)
        else:
            raise AlpacaError(None, f"unknown base URL {base!r}")
        params = {k: v for k, v in (params or {}).items() if v is not None}

        attempt = 0
        while True:
            attempt += 1
            self.rate.wait()
            try:
                resp = self.session.request(method, url, params=params, json=json,
                                            headers=self._headers, timeout=self.timeout)
            except requests.RequestException as e:
                # Never echo the exception's request object: only its type.
                if retry and attempt <= self.max_retries:
                    wait = min(2 ** attempt, 60)
                    log.warning("%s %s network error (%s), retry in %ss", method, path, type(e).__name__, wait)
                    self.sleep(wait)
                    continue
                raise AlpacaError(None, f"{method} {path} failed: {type(e).__name__}") from None

            if resp.status_code == 404 and allow_404:
                return None
            if resp.status_code == 429 or resp.status_code >= 500:
                if retry and attempt <= self.max_retries:
                    wait = self._backoff(resp, attempt)
                    log.warning("%s %s HTTP %s, retry in %.0fs", method, path, resp.status_code, wait)
                    self.sleep(wait)
                    continue
            if resp.status_code >= 400:
                raise AlpacaError(resp.status_code, f"{method} {path}: {self._error_text(resp)}")
            return resp.json() if resp.content else None

    @staticmethod
    def _backoff(resp, attempt: int) -> float:
        reset = resp.headers.get("X-RateLimit-Reset")
        if resp.status_code == 429 and reset:
            try:
                return float(min(max(float(reset) - time.time(), 1.0) + 1.0, 60.0))
            except ValueError:
                pass
        return float(min(2 ** attempt, 60))

    @staticmethod
    def _error_text(resp) -> str:
        try:
            body = resp.json()
            return str(body.get("message", body))[:300]
        except ValueError:
            return resp.text[:300]

    def _trading(self, method, path, **kw):
        return self._request(method, PAPER_TRADING_URL, path, **kw)

    def _data(self, path, params):
        return self._request("GET", DATA_URL, path, params=params)

    # --- account, clock, calendar --------------------------------------------

    def get_account(self) -> dict:
        return self._trading("GET", "/v2/account")

    def get_clock(self) -> dict:
        return self._trading("GET", "/v2/clock")

    def get_calendar(self, start: date | str, end: date | str) -> list[dict]:
        """NYSE sessions between start and end. Times carry their UTC offset; early closes
        show up as an earlier core_end."""
        body = self._trading("GET", "/v3/calendar/NYSE",
                             params={"start": _date_param(start), "end": _date_param(end)})
        return body.get("calendar", [])

    # --- assets --------------------------------------------------------------

    def list_assets(self, status: str = "active", asset_class: str = "us_equity") -> list[dict]:
        return self._trading("GET", "/v2/assets", params={"status": status, "asset_class": asset_class})

    def get_asset(self, symbol: str) -> dict:
        return self._trading("GET", f"/v2/assets/{symbol}")

    # --- market data ---------------------------------------------------------

    def get_bars(self, symbols: list[str], start, end, *, timeframe: str = "1Day",
                 adjustment: str = "all", feed: str = "sip") -> dict[str, list[dict]]:
        """Bars per symbol, all pages. On the free plan `end` must be at least 15 minutes ago for sip."""
        out: dict[str, list[dict]] = {}
        for batch in self.iter_bars(symbols, start, end, timeframe=timeframe, adjustment=adjustment, feed=feed):
            out.update(batch)
        return out

    def iter_bars(self, symbols: list[str], start, end, *, timeframe: str = "1Day",
                  adjustment: str = "all", feed: str = "sip"):
        """Like get_bars, but yields one batch of symbols at a time to keep memory small."""
        for batch in _chunks(sorted(set(symbols)), MAX_SYMBOLS_PER_REQUEST):
            out: dict[str, list[dict]] = {}
            token = None
            while True:
                body = self._data("/v2/stocks/bars", {
                    "symbols": ",".join(batch), "timeframe": timeframe,
                    "start": _date_param(start), "end": _date_param(end),
                    "adjustment": adjustment, "feed": feed, "limit": 10000,
                    "sort": "asc", "page_token": token,
                })
                for sym, bars in (body.get("bars") or {}).items():
                    out.setdefault(sym, []).extend(bars)
                token = body.get("next_page_token")
                if not token:
                    break
            yield out

    def get_latest_trades(self, symbols: list[str], feed: str = "iex") -> dict[str, dict]:
        out: dict[str, dict] = {}
        for batch in _chunks(sorted(set(symbols)), MAX_SYMBOLS_PER_REQUEST):
            body = self._data("/v2/stocks/trades/latest", {"symbols": ",".join(batch), "feed": feed})
            out.update(body.get("trades") or {})
        return out

    def get_snapshots(self, symbols: list[str], feed: str = "iex") -> dict[str, dict]:
        out: dict[str, dict] = {}
        for batch in _chunks(sorted(set(symbols)), MAX_SYMBOLS_PER_REQUEST):
            out.update(self._data("/v2/stocks/snapshots", {"symbols": ",".join(batch), "feed": feed}) or {})
        return out

    def get_news(self, symbols: list[str], start, end, max_items: int = 200) -> list[dict]:
        items: list[dict] = []
        token = None
        while len(items) < max_items:
            body = self._data("/v1beta1/news", {
                "symbols": ",".join(symbols), "start": _date_param(start), "end": _date_param(end),
                "limit": 50, "sort": "desc", "page_token": token,
            })
            items.extend(body.get("news") or [])
            token = body.get("next_page_token")
            if not token:
                break
        return items[:max_items]

    def get_corporate_actions(self, symbols: list[str], start, end, types: str | None = None) -> dict[str, list]:
        """Grouped by type key (forward_splits, cash_mergers, name_changes, ...), all pages."""
        out: dict[str, list] = {}
        for batch in _chunks(sorted(set(symbols)), MAX_SYMBOLS_PER_REQUEST):
            token = None
            while True:
                body = self._data("/v1/corporate-actions", {
                    "symbols": ",".join(batch), "start": _date_param(start), "end": _date_param(end),
                    "types": types, "limit": 1000, "page_token": token,
                })
                for kind, rows in (body.get("corporate_actions") or {}).items():
                    out.setdefault(kind, []).extend(rows)
                token = body.get("next_page_token")
                if not token:
                    break
        return out

    # --- positions and orders --------------------------------------------------

    def list_positions(self) -> list[dict]:
        return self._trading("GET", "/v2/positions")

    def get_order(self, order_id: str) -> dict:
        return self._trading("GET", f"/v2/orders/{order_id}")

    def get_order_by_client_id(self, client_order_id: str) -> dict | None:
        return self._trading("GET", "/v2/orders:by_client_order_id",
                             params={"client_order_id": client_order_id}, allow_404=True)

    def list_orders(self, status: str = "all", after: str | None = None, limit: int = 500) -> list[dict]:
        return self._trading("GET", "/v2/orders",
                             params={"status": status, "after": after, "limit": limit, "direction": "asc"})

    def submit_order(self, *, symbol: str, side: str, client_order_id: str,
                     notional: float | None = None, qty: float | None = None) -> dict:
        """Market order, time_in_force=day. Exactly one of notional (USD) or qty.

        Idempotent: if an order with this client_order_id exists, it is returned instead.
        """
        if self.stop_check():
            raise OrdersBlocked("STOP file present: no new orders")
        if side not in ("buy", "sell"):
            raise ValueError(f"bad side {side!r}")
        if (notional is None) == (qty is None):
            raise ValueError("give exactly one of notional or qty")
        amount = notional if notional is not None else qty
        if not (isinstance(amount, (int, float)) and amount > 0):
            raise ValueError(f"amount must be positive, got {amount!r}")
        if not CLIENT_ORDER_ID_RE.match(client_order_id):
            raise ValueError(f"invalid client_order_id {client_order_id!r}")

        existing = self.get_order_by_client_id(client_order_id)
        if existing is not None:
            log.info("order %s already exists (status %s), not resending", client_order_id, existing.get("status"))
            return existing

        body = {"symbol": symbol, "side": side, "type": "market", "time_in_force": "day",
                "client_order_id": client_order_id}
        if notional is not None:
            body["notional"] = f"{notional:.2f}"
        else:
            body["qty"] = f"{qty:.9f}".rstrip("0").rstrip(".")
        try:
            # retry=False: a POST is never repeated blindly. We check by client_order_id instead.
            return self._trading("POST", "/v2/orders", json=body, retry=False)
        except AlpacaError as e:
            if e.status is not None and e.status < 500 and e.status != 429:
                raise  # a clear rejection: nothing was created
            found = self.get_order_by_client_id(client_order_id)
            if found is not None:
                log.warning("order POST failed (%s) but order %s exists; using it", e, client_order_id)
                return found
            raise
