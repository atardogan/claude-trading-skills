"""FMP_PLAN=free: quotes go one symbol per request; the paid default is unchanged."""

from __future__ import annotations

import coverage_client
import pytest
from coverage_client import CoverageFMPClient, fmp_plan

FAKE_KEY = "not-a-real-key"  # pragma: allowlist secret - test placeholder


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "paid"),
        ({"FMP_PLAN": "free"}, "free"),
        ({"FMP_PLAN": " FREE "}, "free"),
        ({"FMP_PLAN": "starter"}, "paid"),
        ({"FMP_PLAN": ""}, "paid"),
    ],
)
def test_fmp_plan(env, expected):
    assert fmp_plan(env) == expected


def _client(monkeypatch, plan):
    calls = []

    def fake_get_quote(self, symbols):
        calls.append(symbols)
        return [{"symbol": s, "price": 10.0} for s in symbols.split(",")]

    monkeypatch.setattr(CoverageFMPClient, "get_quote", fake_get_quote)
    return CoverageFMPClient(api_key=FAKE_KEY, plan=plan), calls


def test_free_plan_requests_one_symbol_at_a_time(monkeypatch):
    client, calls = _client(monkeypatch, "free")
    quotes = client.get_batch_quotes(["AAPL", "NVDA", "MSFT"])
    assert calls == ["AAPL", "NVDA", "MSFT"]
    assert set(quotes) == {"AAPL", "NVDA", "MSFT"}


def test_paid_plan_keeps_generated_batching(monkeypatch):
    client, calls = _client(monkeypatch, "paid")
    client.get_batch_quotes(["A", "B", "C", "D", "E", "F"])
    assert calls == ["A,B,C,D,E", "F"]


def test_free_plan_skips_failed_symbol(monkeypatch):
    def fake_get_quote(self, symbols):
        return None if symbols == "BAD" else [{"symbol": symbols}]

    monkeypatch.setattr(CoverageFMPClient, "get_quote", fake_get_quote)
    client = CoverageFMPClient(api_key=FAKE_KEY, plan="free")
    assert set(client.get_batch_quotes(["AAPL", "BAD"])) == {"AAPL"}


def test_plan_defaults_from_environment(monkeypatch):
    monkeypatch.setenv("FMP_PLAN", "free")
    assert CoverageFMPClient(api_key=FAKE_KEY).plan == "free"
    monkeypatch.delenv("FMP_PLAN")
    assert CoverageFMPClient(api_key=FAKE_KEY).plan == "paid"


def test_budget_warning(monkeypatch, capsys):
    import screen_vcp

    client, _ = _client(monkeypatch, "free")
    screen_vcp._warn_free_plan_budget(client, ["X"] * (coverage_client.FREE_PLAN_SYMBOL_BUDGET + 1))
    out = capsys.readouterr()
    assert "FMP_PLAN=free" in out.out
    assert "exceed the free-plan budget" in out.err

    paid, _ = _client(monkeypatch, "paid")
    screen_vcp._warn_free_plan_budget(paid, ["X"] * 500)
    assert capsys.readouterr().out == ""
