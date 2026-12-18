"""Alpaca bars for non-index symbols on the FMP free plan."""

from datetime import datetime, timezone
from unittest.mock import patch

import alpaca_fallback
import pytest
from alpaca_fallback import (
    AlpacaMarketTopClient,
    bars_to_history,
    bars_to_quote,
    fmp_plan,
    make_client,
    window,
)
from fmp_client import FMPClient

FAKE_KEY = "not-a-real-key"  # pragma: allowlist secret - test placeholder


def _bars(n, start_price=100.0):
    return [
        {
            "t": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}T05:00:00Z",
            "o": start_price + i,
            "h": start_price + i + 2,
            "l": start_price + i - 1,
            "c": start_price + i + 1,
            "v": 1000 + i,
        }
        for i in range(n)
    ]


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, bars_by_symbol, sip_forbidden=False):
        self.bars = bars_by_symbol
        self.sip_forbidden = sip_forbidden
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(dict(params))
        if self.sip_forbidden and params["feed"] == "sip":
            return FakeResponse(403, {})
        wanted = params["symbols"].split(",")
        return FakeResponse(200, {"bars": {s: self.bars[s] for s in wanted if s in self.bars}})


def _client(session):
    return AlpacaMarketTopClient(
        api_key=FAKE_KEY, alpaca_key="k", alpaca_secret="s", session=session
    )


def test_fmp_plan_defaults_to_paid():
    assert fmp_plan({}) == "paid"
    assert fmp_plan({"FMP_PLAN": " Free "}) == "free"


def test_make_client_free_plan_with_keys_uses_alpaca():
    env = {"FMP_PLAN": "free", "ALPACA_API_KEY": "k", "ALPACA_SECRET_KEY": "s"}
    assert isinstance(make_client(api_key=FAKE_KEY, env=env), AlpacaMarketTopClient)


@pytest.mark.parametrize(
    "env",
    [
        {"ALPACA_API_KEY": "k", "ALPACA_SECRET_KEY": "s"},
        {"FMP_PLAN": "free", "ALPACA_API_KEY": "k"},
    ],
)
def test_make_client_otherwise_keeps_fmp(env):
    client = make_client(api_key=FAKE_KEY, env=env)
    assert type(client) is FMPClient


def test_history_is_newest_first_in_fmp_shape():
    hist = bars_to_history("XLU", _bars(5), days=3)["historical"]
    assert [r["date"] for r in hist] == ["2026-01-05", "2026-01-04", "2026-01-03"]
    assert hist[0]["close"] == hist[0]["adjClose"] == 105.0
    assert set(hist[0]) == {"date", "open", "high", "low", "close", "adjClose", "volume"}


def test_quote_uses_last_year_of_bars():
    quote = bars_to_quote("SMH", _bars(300))
    assert quote["price"] == 400.0
    assert quote["yearHigh"] == 401.0
    assert quote["yearLow"] == 147.0  # bar 48 is the first of the last 252
    assert quote["source"] == "alpaca"


def test_empty_bars_give_none():
    assert bars_to_history("X", []) is None
    assert bars_to_quote("X", []) is None


def test_window_ends_twenty_minutes_ago():
    now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    start, end = window(10, now)
    assert end == "2026-12-18T14:40:00Z"
    assert start < end


def test_batch_calls_fetch_all_symbols_in_one_request():
    session = FakeSession({"SMH": _bars(300), "XLU": _bars(300, 50)})
    client = _client(session)
    quotes = client.get_batch_quotes(["SMH", "XLU", "MISSING"])
    hist = client.get_batch_historical(["SMH", "XLU"], days=50)
    assert set(quotes) == {"SMH", "XLU"}
    assert len(hist["XLU"]) == 50
    assert len(session.calls) == 1
    assert session.calls[0]["symbols"] == "SMH,XLU,MISSING"
    assert client.get_api_stats()["alpaca_requests"] == 1


def test_index_symbols_stay_on_fmp():
    session = FakeSession({})
    client = _client(session)
    with (
        patch.object(FMPClient, "get_quote", return_value=[{"price": 20.0}]) as quote,
        patch.object(FMPClient, "get_historical_prices", return_value={"historical": []}) as hist,
    ):
        assert client.get_quote("^VIX") == [{"price": 20.0}]
        client.get_historical_prices("^GSPC", days=260)
    quote.assert_called_once_with("^VIX")
    hist.assert_called_once_with("^GSPC", days=260)
    assert session.calls == []


def test_missing_symbol_returns_none():
    client = _client(FakeSession({}))
    assert client.get_quote("NOPE") is None
    assert client.get_historical_prices("NOPE", days=50) is None


def test_sip_forbidden_falls_back_to_iex():
    session = FakeSession({"XLU": _bars(300)}, sip_forbidden=True)
    client = _client(session)
    assert client.get_quote("XLU")[0]["price"] == 400.0
    assert [c["feed"] for c in session.calls] == ["sip", "iex"]
    assert client.get_api_stats()["alpaca_feed"] == "iex"


def test_share_class_symbols_use_alpaca_dot_form():
    session = FakeSession({"BRK.B": _bars(300)})
    client = _client(session)
    assert client.get_quote("BRK-B")[0]["symbol"] == "BRK-B"
    assert session.calls[0]["symbols"] == "BRK.B"


def test_longer_history_triggers_one_refetch():
    session = FakeSession({"SMH": _bars(400)})
    client = _client(session)
    client.get_historical_prices("SMH", days=50)
    client.get_historical_prices("SMH", days=50)
    assert len(session.calls) == 1
    client.get_historical_prices("SMH", days=380)
    assert len(session.calls) == 2


def test_detector_builds_client_through_make_client():
    import market_top_detector

    assert market_top_detector.make_client is alpaca_fallback.make_client


def test_paid_plan_uses_the_callers_factory():
    built = []

    def factory(**kwargs):
        built.append(kwargs)
        return "paid-client"

    assert make_client(api_key=FAKE_KEY, env={}, fmp_factory=factory) == "paid-client"
    assert built == [{"api_key": FAKE_KEY}]
