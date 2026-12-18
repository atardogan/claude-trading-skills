"""Minimal Alpaca Trading API v2 client used by order-executor.

Only the calls the executor needs. No retries on order submission: a resend
relies on the deterministic client_order_id, and the executor checks for an
existing order first. Credentials are passed in by the caller and never logged.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

try:
    import requests
except ImportError:  # handled by the CLI with an actionable message (exit 2)
    requests = None

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
DEFAULT_TIMEOUT = 15


class BrokerError(RuntimeError):
    """A broker call failed; the message never contains credentials."""


class AlpacaBroker:
    def __init__(
        self,
        api_key: str,
        secret_key: str,
        *,
        paper: bool,
        session: Any = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        if requests is None and session is None:
            raise BrokerError("the 'requests' package is required for paper/live mode")
        self.base_url = PAPER_URL if paper else LIVE_URL
        self.paper = paper
        self.timeout = timeout
        self._session = session or requests.Session()
        self._headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": secret_key,
            "Accept": "application/json",
        }

    # -- low level -----------------------------------------------------------

    def _request(self, method: str, path: str, **kwargs) -> Any:
        url = f"{self.base_url}{path}"
        try:
            resp = self._session.request(
                method, url, headers=self._headers, timeout=self.timeout, **kwargs
            )
        except Exception as exc:  # network errors, timeouts
            raise BrokerError(f"{method} {path} failed: {type(exc).__name__}: {exc}") from exc
        return resp

    @staticmethod
    def _error_text(resp) -> str:
        try:
            body = resp.json()
            msg = body.get("message") if isinstance(body, dict) else None
        except ValueError:
            msg = None
        return msg or (resp.text or "")[:300]

    def _json_or_raise(self, resp, what: str) -> Any:
        if 200 <= resp.status_code < 300:
            return resp.json()
        raise BrokerError(f"{what}: HTTP {resp.status_code}: {self._error_text(resp)}")

    # -- calls ---------------------------------------------------------------

    def get_account(self) -> dict:
        return self._json_or_raise(self._request("GET", "/v2/account"), "get account")

    def get_clock(self) -> dict:
        return self._json_or_raise(self._request("GET", "/v2/clock"), "get clock")

    def get_order_by_client_id(self, client_order_id: str) -> dict | None:
        resp = self._request(
            "GET",
            "/v2/orders:by_client_order_id",
            params={"client_order_id": client_order_id},
        )
        if resp.status_code == 404:
            return None
        return self._json_or_raise(resp, "lookup order by client_order_id")

    def get_order(self, order_id: str) -> dict | None:
        """One order with its bracket legs (``nested=true``); None if unknown."""
        resp = self._request(
            "GET", f"/v2/orders/{quote(order_id, safe='')}", params={"nested": "true"}
        )
        if resp.status_code == 404:
            return None
        return self._json_or_raise(resp, f"get order {order_id}")

    def list_positions(self) -> list[dict]:
        return self._json_or_raise(self._request("GET", "/v2/positions"), "list positions")

    def has_position(self, symbol: str) -> bool:
        resp = self._request("GET", f"/v2/positions/{quote(symbol, safe='')}")
        if resp.status_code == 404:
            return False
        self._json_or_raise(resp, f"get position {symbol}")
        return True

    def has_open_orders(self, symbol: str) -> bool:
        resp = self._request(
            "GET",
            "/v2/orders",
            params={"status": "open", "symbols": symbol, "limit": 50},
        )
        orders = self._json_or_raise(resp, f"list open orders {symbol}")
        return bool(orders)

    def submit_order(self, payload: dict) -> dict:
        resp = self._request("POST", "/v2/orders", json=payload)
        return self._json_or_raise(resp, f"submit order {payload.get('client_order_id')}")
