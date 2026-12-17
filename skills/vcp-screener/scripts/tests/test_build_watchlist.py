"""Tests for build_watchlist.py (no network)."""

from __future__ import annotations

import build_watchlist as bw


def _uptrend(n=300, start=50.0, step=0.004, vol=1_000_000):
    closes = [start * (1 + step) ** i for i in range(n)]
    return closes, [vol] * n


def _bars(closes, volumes):
    return [{"t": f"2026-{i:05d}", "c": c, "v": v} for i, (c, v) in enumerate(zip(closes, volumes))]


def test_steady_uptrend_passes():
    closes, vols = _uptrend()
    m = bw.trend_template(closes, vols)
    assert m is not None
    assert m["close"] > m["sma50"] > m["sma150"] > m["sma200"]


def test_short_history_fails():
    closes, vols = _uptrend(n=200)
    assert bw.trend_template(closes, vols) is None


def test_downtrend_fails():
    closes, vols = _uptrend(step=-0.003)
    assert bw.trend_template(closes, vols) is None


def test_far_below_high_fails():
    closes, vols = _uptrend()
    closes = closes[:-1] + [closes[-1] * 0.6]  # crash on the last day
    assert bw.trend_template(closes, vols) is None


def test_illiquid_fails():
    closes, vols = _uptrend(vol=1_000)
    assert bw.trend_template(closes, vols) is None


def test_cheap_stock_fails():
    closes, vols = _uptrend(start=1.0, vol=50_000_000)
    assert bw.trend_template(closes, vols) is None


def test_rs_score_ranks_stronger_first():
    slow = _uptrend(step=0.002)
    fast = _uptrend(step=0.004)
    rows = bw.select_watchlist(
        {"SLOW": _bars(*slow), "FAST": _bars(*fast), "DOWN": _bars(*_uptrend(step=-0.003))},
        top=10,
    )
    assert [r["symbol"] for r in rows] == ["FAST", "SLOW"]
    assert rows[0]["rs_score"] > rows[1]["rs_score"]


def test_top_limits_output():
    data = {f"S{i}": _bars(*_uptrend(step=0.002 + i * 0.0001)) for i in range(5)}
    assert len(bw.select_watchlist(data, top=3)) == 3


class FakeResp:
    def __init__(self, status, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(dict(params or {}))
        return self.responses.pop(0)


def test_fetch_bars_paginates_and_falls_back_to_iex():
    session = FakeSession(
        [
            FakeResp(403, text="sip not allowed"),
            FakeResp(200, {"bars": {"AAA": [{"t": 1}]}, "next_page_token": "p2"}),
            FakeResp(200, {"bars": {"AAA": [{"t": 2}], "BBB": [{"t": 1}]}}),
        ]
    )
    bars, feed, n = bw.fetch_bars(
        session, ["AAA", "BBB"], key="k", secret="s", start="2025-01-01", end="2026-01-01"
    )
    assert feed == "iex"
    assert n == 3
    assert len(bars["AAA"]) == 2 and len(bars["BBB"]) == 1
    assert session.calls[0]["feed"] == "sip"
    assert session.calls[2]["page_token"] == "p2"


def test_fetch_constituents_parses_csv():
    session = FakeSession([FakeResp(200, text="Symbol,Security\nAAPL,Apple\nBRK.B,Berkshire\n")])
    assert [r["symbol"] for r in bw.fetch_constituents(session)] == ["AAPL", "BRK.B"]


def test_cli_requires_alpaca_keys(monkeypatch, capsys):
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    assert bw.main([]) == 1
    assert "ALPACA_API_KEY" in capsys.readouterr().err
