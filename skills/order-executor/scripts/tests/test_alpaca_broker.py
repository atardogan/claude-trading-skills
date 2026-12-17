"""Tests for alpaca_broker.py with a fake HTTP session (no network)."""

from __future__ import annotations

import pytest
from alpaca_broker import LIVE_URL, PAPER_URL, AlpacaBroker, BrokerError


class FakeResp:
    def __init__(self, status, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers=None, timeout=None, **kwargs):
        self.calls.append((method, url, headers, timeout, kwargs))
        key = (method, url.split(".markets", 1)[1])
        if key not in self.routes:
            raise AssertionError(f"unexpected call {key}")
        result = self.routes[key]
        if isinstance(result, Exception):
            raise result
        return result


def _broker(routes, paper=True):
    session = FakeSession(routes)
    return AlpacaBroker("KEYID", "SECRET", paper=paper, session=session), session


def test_paper_and_live_urls():
    assert _broker({})[0].base_url == PAPER_URL
    assert _broker({}, paper=False)[0].base_url == LIVE_URL


def test_headers_and_timeout_are_sent():
    b, s = _broker({("GET", "/v2/account"): FakeResp(200, {"status": "ACTIVE"})})
    assert b.get_account() == {"status": "ACTIVE"}
    _, _, headers, timeout, _ = s.calls[0]
    assert headers["APCA-API-KEY-ID"] == "KEYID"
    assert timeout and timeout > 0


def test_order_lookup_404_means_none():
    b, s = _broker({("GET", "/v2/orders:by_client_order_id"): FakeResp(404, {"message": "nf"})})
    assert b.get_order_by_client_id("sig_x") is None
    assert s.calls[0][4]["params"] == {"client_order_id": "sig_x"}


def test_position_404_false_200_true():
    b, _ = _broker({("GET", "/v2/positions/NVDA"): FakeResp(404, {"message": "nf"})})
    assert b.has_position("NVDA") is False
    b, _ = _broker({("GET", "/v2/positions/NVDA"): FakeResp(200, {"qty": "5"})})
    assert b.has_position("NVDA") is True


def test_open_orders():
    b, _ = _broker({("GET", "/v2/orders"): FakeResp(200, [{"id": "1"}])})
    assert b.has_open_orders("NVDA") is True
    b, _ = _broker({("GET", "/v2/orders"): FakeResp(200, [])})
    assert b.has_open_orders("NVDA") is False


def test_submit_error_message_without_credentials():
    b, _ = _broker({("POST", "/v2/orders"): FakeResp(422, {"message": "qty must be > 0"})})
    with pytest.raises(BrokerError) as exc:
        b.submit_order({"client_order_id": "sig_x"})
    assert "qty must be > 0" in str(exc.value)
    assert "SECRET" not in str(exc.value)


def test_network_error_wrapped():
    b, _ = _broker({("GET", "/v2/clock"): TimeoutError("slow")})
    with pytest.raises(BrokerError, match="TimeoutError"):
        b.get_clock()
