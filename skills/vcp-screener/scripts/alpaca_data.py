"""Alpaca daily bars as a stand-in for FMP quotes and histories (FMP_PLAN=free).

FMP Basic keys serve quotes and histories only for a short list of popular
symbols, so a real watchlist cannot be screened on them. Alpaca's free
market-data plan serves split-adjusted daily bars for every US stock (SIP
history older than 15 minutes, IEX as fallback). This module fetches those
bars and reshapes them into the FMP dicts the screener already consumes.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone

CONSTITUENTS_URL = (
    "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
)
ALPACA_DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
TIMEOUT = 30
YEAR_SESSIONS = 252
AVG_VOLUME_SESSIONS = 50


def to_alpaca_symbol(symbol: str) -> str:
    """FMP writes share classes with a dash (BRK-B); Alpaca uses a dot (BRK.B)."""
    return symbol.strip().upper().replace("-", ".")


def fetch_constituents(session) -> list[dict]:
    """S&P 500 rows ``{"symbol", "name", "sector"}`` from the public datasets CSV."""
    resp = session.get(CONSTITUENTS_URL, timeout=TIMEOUT)
    resp.raise_for_status()
    rows = {}
    for row in csv.DictReader(io.StringIO(resp.text)):
        symbol = (row.get("Symbol") or "").strip().upper()
        if symbol:
            rows[symbol] = {
                "symbol": symbol,
                "name": (row.get("Security") or symbol).strip(),
                "sector": (row.get("GICS Sector") or "Unknown").strip(),
            }
    return [rows[s] for s in sorted(rows)]


def fetch_bars(session, symbols, *, key, secret, start, end, feed="sip", chunk=100):
    """Return (bars per symbol oldest first, feed used, request count); SIP 403 falls back to IEX."""
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    out: dict[str, list[dict]] = {}
    used_feed = feed
    requests_made = 0
    for i in range(0, len(symbols), chunk):
        batch = symbols[i : i + chunk]
        token = None
        while True:
            params = {
                "symbols": ",".join(batch),
                "timeframe": "1Day",
                "start": start,
                "end": end,
                "limit": 10000,
                "adjustment": "split",
                "feed": used_feed,
            }
            if token:
                params["page_token"] = token
            resp = session.get(ALPACA_DATA_URL, params=params, headers=headers, timeout=TIMEOUT)
            requests_made += 1
            if resp.status_code == 403 and used_feed == "sip":
                used_feed = "iex"
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"Alpaca bars HTTP {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            for sym, bars in (data.get("bars") or {}).items():
                out.setdefault(sym, []).extend(bars)
            token = data.get("next_page_token")
            if not token:
                break
    for bars in out.values():
        bars.sort(key=lambda b: b["t"])
    return out, used_feed, requests_made


def bars_to_history(symbol: str, bars: list[dict], days: int | None = None) -> dict | None:
    """FMP v3 shape: ``{"symbol", "historical": [newest-first rows]}``."""
    rows = [
        {
            "date": str(b["t"])[:10],
            "open": float(b["o"]),
            "high": float(b["h"]),
            "low": float(b["l"]),
            "close": float(b["c"]),
            "adjClose": float(b["c"]),
            "volume": float(b["v"]),
        }
        for b in reversed(bars)
    ]
    if days is not None and days > 0:
        rows = rows[:days]
    return {"symbol": symbol, "historical": rows} if rows else None


def bars_to_quote(symbol: str, bars: list[dict], name: str | None = None) -> dict | None:
    """FMP quote fields the screener reads, derived from the last year of bars."""
    if not bars:
        return None
    year = bars[-YEAR_SESSIONS:]
    recent = bars[-AVG_VOLUME_SESSIONS:]
    last = bars[-1]
    return {
        "symbol": symbol,
        "name": name or symbol,
        "price": float(last["c"]),
        "yearHigh": max(float(b["h"]) for b in year),
        "yearLow": min(float(b["l"]) for b in year),
        "avgVolume": sum(float(b["v"]) for b in recent) / len(recent),
        "volume": float(last["v"]),
        "date": str(last["t"])[:10],
        "marketCap": 0,
        "source": "alpaca",
    }


def window(days_of_history: int, now: datetime | None = None) -> tuple[str, str]:
    """Start/end for a request covering *days_of_history* sessions, ending 20 minutes ago."""
    now = now or datetime.now(timezone.utc)
    end = (now - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    start = (now - timedelta(days=int(days_of_history * 1.5) + 14)).strftime("%Y-%m-%d")
    return start, end
