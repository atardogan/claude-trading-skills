"""Alpaca-backed data client for FMP_PLAN=free (no network)."""

from __future__ import annotations

from datetime import datetime, timezone

import alpaca_data as ad
import pytest
from coverage_client import (
    AlpacaCoverageClient,
    CoverageFMPClient,
    failure_reason,
    history_problem,
    make_client,
    quote_problem,
)

NOW = datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc)
FAKE = "not-a-real-key"  # pragma: allowlist secret - test placeholder


def _bars(n=300, start=100.0, step=0.1):
    out = []
    for i in range(n):
        c = start + i * step
        day = datetime.fromordinal(datetime(2025, 1, 1).toordinal() + i)
        out.append(
            {
                "t": day.strftime("%Y-%m-%dT05:00:00Z"),
                "o": c - 0.5,
                "h": c + 1,
                "l": c - 1,
                "c": c,
                "v": 1_000_000 + i,
            }
        )
    return out


class FakeResp:
    def __init__(self, status, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise ValueError(self.status_code)


class FakeSession:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if url == ad.CONSTITUENTS_URL:
            return FakeResp(
                200, text="Symbol,Security,GICS Sector\nAAA,Alpha Co,Tech\nBRK.B,Berk,Fin\n"
            )
        symbols = params["symbols"].split(",")
        return FakeResp(200, {"bars": {s: self.data[s] for s in symbols if s in self.data}})


def _client(data):
    session = FakeSession(data)
    client = AlpacaCoverageClient(
        alpaca_key="k", alpaca_secret="s", api_key=FAKE, session=session, now=NOW
    )
    return client, session


def test_quote_shape_passes_screener_quote_check():
    client, _ = _client({"AAA": _bars(), "SPY": _bars()})
    q = client.get_batch_quotes(["AAA"])["AAA"]
    assert quote_problem(q) is None
    assert q["price"] == pytest.approx(100 + 299 * 0.1)
    assert q["yearHigh"] == pytest.approx(q["price"] + 1)
    assert q["yearLow"] == pytest.approx(100 + 48 * 0.1 - 1)
    assert q["date"] == _bars()[-1]["t"][:10]


def test_history_is_newest_first_and_passes_history_check():
    client, session = _client({"AAA": _bars(), "SPY": _bars()})
    client.get_batch_quotes(["AAA"])
    calls_after_quotes = len(session.calls)
    data = client.get_historical_prices("AAA", days=260)
    assert len(session.calls) == calls_after_quotes  # served from the quote fetch
    rows = data["historical"]
    assert len(rows) == 260
    assert rows[0]["date"] > rows[1]["date"]
    assert {"open", "high", "low", "close", "volume", "date"} <= set(rows[0])
    assert history_problem(rows, min_rows=253) is None


def test_spy_prefetched_with_quotes():
    client, session = _client({"AAA": _bars(), "SPY": _bars()})
    client.get_batch_quotes(["AAA"])
    assert "SPY" in session.calls[0][1]["symbols"].split(",")
    client.get_historical_prices("SPY", days=260)
    assert len(session.calls) == 1


def test_longer_history_refetches_once():
    client, session = _client({"AAA": _bars(n=500), "SPY": _bars()})
    client.get_batch_quotes(["AAA"])
    client.get_historical_prices("AAA", days=450)
    client.get_historical_prices("AAA", days=450)
    assert len(session.calls) == 2


def test_missing_symbol_recorded_as_missing_data():
    client, _ = _client({"SPY": _bars()})
    assert client.get_batch_quotes(["ZZZ"]) == {}
    assert failure_reason(client, "quote", "ZZZ") == "missing_data"
    assert client.get_historical_prices("ZZZ", days=260) is None
    assert failure_reason(client, "historical", "ZZZ") == "missing_data"


def test_share_class_symbol_mapped_to_alpaca():
    client, session = _client({"BRK.B": _bars(), "SPY": _bars()})
    quotes = client.get_batch_quotes(["BRK-B"])
    assert "BRK-B" in quotes
    assert "BRK.B" in session.calls[0][1]["symbols"]


def test_constituents_and_names():
    client, _ = _client({"AAA": _bars(), "SPY": _bars()})
    rows = client.get_sp500_constituents()
    assert rows[0] == {"symbol": "AAA", "name": "Alpha Co", "sector": "Tech"}
    assert client.get_batch_quotes(["AAA"])["AAA"]["name"] == "Alpha Co"


def test_api_stats_report_alpaca():
    client, _ = _client({"AAA": _bars(), "SPY": _bars()})
    client.get_batch_quotes(["AAA"])
    stats = client.get_api_stats()
    assert stats["data_source"] == "alpaca"
    assert stats["alpaca_requests"] == 1
    assert stats["api_calls_made"] == 0  # no FMP calls


def test_alpaca_error_degrades_to_missing(capsys):
    class Broken(FakeSession):
        def get(self, url, params=None, headers=None, timeout=None):
            return FakeResp(500, text="down")

    client = AlpacaCoverageClient(
        alpaca_key="k", alpaca_secret="s", api_key=FAKE, session=Broken({}), now=NOW
    )
    assert client.get_batch_quotes(["AAA"]) == {}
    assert "Alpaca daily bars unavailable" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("env", "cls"),
    [
        ({"FMP_PLAN": "free", "ALPACA_API_KEY": "k", "ALPACA_SECRET_KEY": "s"}, "alpaca"),
        ({"FMP_PLAN": "free"}, "fmp-free"),
        ({"ALPACA_API_KEY": "k", "ALPACA_SECRET_KEY": "s"}, "fmp-paid"),
    ],
)
def test_make_client(env, cls):
    client = make_client(api_key=FAKE, env=env)
    if cls == "alpaca":
        assert isinstance(client, AlpacaCoverageClient)
    else:
        assert type(client) is CoverageFMPClient
        assert client.plan == ("free" if cls == "fmp-free" else "paid")
