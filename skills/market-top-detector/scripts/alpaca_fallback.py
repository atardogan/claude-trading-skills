"""Alpaca daily bars for ETFs and stocks on the FMP free plan.

The FMP free plan rejects most ETF quotes and histories, and the yfinance
fallback sometimes returns an empty latest bar, which the price validators
correctly reject. With ``FMP_PLAN=free`` and Alpaca keys in the environment,
``make_client`` returns a client that serves every non-index symbol from
Alpaca's free daily bars in the FMP shape. Index symbols (``^GSPC``, ``^VIX``)
and everything else stay on the generated FMP client.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import requests
from fmp_client import FMPClient

ALPACA_DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
TIMEOUT = 30
YEAR_SESSIONS = 252
AVG_VOLUME_SESSIONS = 50
DEFAULT_SESSIONS = 300


def fmp_plan(env=None) -> str:
    """Return "free" when FMP_PLAN=free, else "paid" (the unchanged default)."""
    env = os.environ if env is None else env
    return "free" if str(env.get("FMP_PLAN", "")).strip().lower() == "free" else "paid"


def to_alpaca_symbol(symbol: str) -> str:
    """Alpaca writes share classes with a dot (BRK.B) where FMP uses a dash."""
    return symbol.replace("-", ".")


def window(sessions: int, now: datetime | None = None) -> tuple[str, str]:
    """Calendar range covering ``sessions`` trading days, ending 20 minutes ago."""
    now = now or datetime.now(timezone.utc)
    end = now - timedelta(minutes=20)
    start = end - timedelta(days=int(sessions * 1.5) + 10)
    return start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_bars(session, symbols, *, key, secret, start, end, feed="sip", chunk=100):
    """Daily bars for many symbols, oldest first. Falls back to IEX on a SIP 403."""
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    wanted = {to_alpaca_symbol(s): s for s in symbols}
    out: dict[str, list[dict]] = {}
    requests_made = 0
    names = list(wanted)
    for i in range(0, len(names), chunk):
        part = names[i : i + chunk]
        token = None
        while True:
            params = {
                "symbols": ",".join(part),
                "timeframe": "1Day",
                "start": start,
                "end": end,
                "adjustment": "all",
                "feed": feed,
                "limit": 10000,
            }
            if token:
                params["page_token"] = token
            resp = session.get(ALPACA_DATA_URL, headers=headers, params=params, timeout=TIMEOUT)
            requests_made += 1
            if resp.status_code == 403 and feed == "sip":
                bars, used, extra = fetch_bars(
                    session, symbols, key=key, secret=secret, start=start, end=end, feed="iex"
                )
                return bars, used, requests_made + extra
            resp.raise_for_status()
            body = resp.json()
            for alpaca_symbol, rows in (body.get("bars") or {}).items():
                out.setdefault(wanted.get(alpaca_symbol, alpaca_symbol), []).extend(rows)
            token = body.get("next_page_token")
            if not token:
                break
    for rows in out.values():
        rows.sort(key=lambda b: b["t"])
    return out, feed, requests_made


def bars_to_history(symbol: str, bars: list[dict], days: int | None = None) -> dict | None:
    """FMP ``historical`` shape, newest first."""
    if not bars:
        return None
    rows = [
        {
            "date": str(b["t"])[:10],
            "open": float(b["o"]),
            "high": float(b["h"]),
            "low": float(b["l"]),
            "close": float(b["c"]),
            "adjClose": float(b["c"]),
            "volume": int(b["v"]),
        }
        for b in reversed(bars)
    ]
    return {"symbol": symbol, "historical": rows[:days] if days else rows}


def bars_to_quote(symbol: str, bars: list[dict]) -> dict | None:
    """The FMP quote fields market-top reads, derived from the last year of bars."""
    if not bars:
        return None
    year = bars[-YEAR_SESSIONS:]
    recent = bars[-AVG_VOLUME_SESSIONS:]
    last = bars[-1]
    return {
        "symbol": symbol,
        "name": symbol,
        "price": float(last["c"]),
        "yearHigh": max(float(b["h"]) for b in year),
        "yearLow": min(float(b["l"]) for b in year),
        "avgVolume": sum(float(b["v"]) for b in recent) / len(recent),
        "volume": float(last["v"]),
        "date": str(last["t"])[:10],
        "source": "alpaca",
    }


def _is_index(symbol: str) -> bool:
    return str(symbol).startswith("^")


class AlpacaMarketTopClient(FMPClient):
    """FMP client whose non-index quotes and histories come from Alpaca bars."""

    def __init__(self, *args, alpaca_key, alpaca_secret, session=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._alpaca_key = alpaca_key
        self._alpaca_secret = alpaca_secret
        self._session = session or requests.Session()
        self._bars: dict[str, list[dict]] = {}
        self._sessions_loaded = 0
        self.alpaca_requests = 0
        self.alpaca_feed = None

    def _load(self, symbols, sessions=DEFAULT_SESSIONS) -> None:
        sessions = max(sessions, DEFAULT_SESSIONS)
        missing = [s for s in symbols if s not in self._bars or sessions > self._sessions_loaded]
        if not missing:
            return
        start, end = window(sessions)
        bars, feed, made = fetch_bars(
            self._session,
            missing,
            key=self._alpaca_key,
            secret=self._alpaca_secret,
            start=start,
            end=end,
        )
        self.alpaca_requests += made
        self.alpaca_feed = feed
        for symbol in missing:
            self._bars[symbol] = bars.get(symbol, [])
        self._sessions_loaded = max(self._sessions_loaded, sessions)

    def get_quote(self, symbols):
        if _is_index(symbols):
            return super().get_quote(symbols)
        self._load([symbols])
        quote = bars_to_quote(symbols, self._bars.get(symbols, []))
        return [quote] if quote else None

    def get_historical_prices(self, symbol, days=365):
        if _is_index(symbol):
            return super().get_historical_prices(symbol, days=days)
        self._load([symbol], days + 10)
        return bars_to_history(symbol, self._bars.get(symbol, []), days)

    def get_batch_quotes(self, symbols):
        self._load([s for s in symbols if not _is_index(s)])
        results = {}
        for symbol in symbols:
            quote = self.get_quote(symbol)
            if quote:
                results[symbol] = quote[0]
        return results

    def get_batch_historical(self, symbols, days=50):
        self._load([s for s in symbols if not _is_index(s)], days + 10)
        results = {}
        for symbol in symbols:
            data = self.get_historical_prices(symbol, days=days)
            if data and data.get("historical"):
                results[symbol] = data["historical"]
        return results

    def get_api_stats(self):
        stats = dict(super().get_api_stats())
        stats["alpaca_requests"] = self.alpaca_requests
        stats["alpaca_feed"] = self.alpaca_feed
        return stats


def make_client(api_key=None, env=None, fmp_factory=None):
    """Alpaca-backed client on FMP_PLAN=free with Alpaca keys, else the FMP client.

    ``fmp_factory`` builds the paid-plan client; callers pass their own
    ``FMPClient`` name so tests that replace it keep working unchanged.
    """
    env = os.environ if env is None else env
    key, secret = env.get("ALPACA_API_KEY"), env.get("ALPACA_SECRET_KEY")
    if fmp_plan(env) == "free" and key and secret:
        return AlpacaMarketTopClient(api_key=api_key, alpaca_key=key, alpaca_secret=secret)
    return (fmp_factory or FMPClient)(api_key=api_key)
