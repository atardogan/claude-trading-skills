"""VCP-only failure accounting without changing the generated FMP client."""

from __future__ import annotations

import math
import os
import sys
from datetime import date

import requests
from alpaca_data import (
    bars_to_history,
    bars_to_quote,
    fetch_bars,
    fetch_constituents,
    to_alpaca_symbol,
    window,
)
from fmp_client import FMPClient

# The longest RS return needs 252 sessions plus its initial close; the
# 200-session moving-average comparison also needs 22 earlier sessions.
MIN_SCREEN_HISTORY = 253

# FMP Basic (free) keys refuse multi-symbol quote requests (HTTP 402) but
# serve one symbol per request; the daily allowance is 250 calls. One screen
# costs about one quote per symbol plus one history per pre-filter pass.
FREE_PLAN_SYMBOL_BUDGET = 100


def fmp_plan(env=None) -> str:
    """Return "free" when FMP_PLAN=free, else "paid" (the unchanged default)."""
    env = os.environ if env is None else env
    return "free" if str(env.get("FMP_PLAN", "")).strip().lower() == "free" else "paid"


class CoverageFMPClient(FMPClient):
    """Retain only reason codes, never provider bodies, keys or request URLs."""

    def __init__(self, *args, plan=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.plan = plan or fmp_plan()
        self.coverage_failures = {}
        self._coverage_attempts = []

    def get_batch_quotes(self, symbols):
        """Paid plans keep the generated batching; the free plan asks one symbol at a time."""
        if self.plan != "free":
            return super().get_batch_quotes(symbols)
        results = {}
        for symbol in symbols:
            for quote in self.get_quote(symbol) or []:
                if isinstance(quote, dict) and quote.get("symbol"):
                    results[quote["symbol"]] = quote
        return results

    def _warn_fallback(self, base_url, is_last, reason):
        if reason:
            if "HTTP 402" in reason or (
                "HTTP 403" in reason and "legacy endpoint" in reason.lower()
            ):
                code = "plan_gated"
            elif any(text in reason for text in ("HTTP ", "request exception", "rate limit")):
                code = "provider_error"
            elif "no rows" in reason:
                code = "missing_data"
            else:
                code = "invalid_data"
            self._coverage_attempts.append(code)
        super()._warn_fallback(base_url, is_last, reason)

    def _request_with_fallback(self, endpoint_key, symbols_str, extra_params=None):
        self._coverage_attempts = []
        data = super()._request_with_fallback(endpoint_key, symbols_str, extra_params)
        codes = self._coverage_attempts
        default = "provider_error" if self._disabled_endpoints else "missing_data"
        reason = next(
            (c for c in ("plan_gated", "provider_error", "invalid_data") if c in codes), default
        )
        for symbol in symbols_str.split(","):
            key = (endpoint_key, symbol)
            if data:
                self.coverage_failures.pop(key, None)
            else:
                self.coverage_failures[key] = reason
        return data


def failure_reason(client, endpoint, symbol, default="missing_data"):
    return getattr(client, "coverage_failures", {}).get((endpoint, symbol), default)


def _valid_number(value, *, positive=True):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and (value > 0 if positive else value >= 0)
    )


def quote_problem(quote):
    """Distinguish incomplete quote evidence from a valid pre-filter rejection."""
    if not isinstance(quote, dict):
        return "missing_data"
    values = [quote.get(k) for k in ("price", "yearHigh", "yearLow")]
    volume = quote.get("avgVolume") or quote.get("volume")
    if any(value is None for value in values) or volume is None:
        return "missing_data"
    if not all(_valid_number(value) for value in values) or not _valid_number(
        volume, positive=False
    ):
        return "invalid_data"
    return None


def _session_date(value):
    """Parse a strict ISO YYYY-MM-DD session date; None when not canonical."""
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def history_problem(rows, *, benchmark=False, check_values=True, min_rows=MIN_SCREEN_HISTORY):
    """Require ``min_rows`` (default 253) distinct, newest-first dated sessions with finite observations.

    Failures return fixed codes only: missing_data, invalid_data, insufficient_history,
    duplicate_sessions, unordered_history. Row contents are never echoed.
    Screening defers values to each calculator's consumed window with check_values=False.
    Candidate histories pass a lower ``min_rows`` so recent listings can be evaluated by
    the young-stock rule; the benchmark keeps the full requirement.
    """
    if not rows:
        return "missing_data"
    if not isinstance(rows, list):
        return "invalid_data"
    if len(rows) < min_rows:
        return "insufficient_history"
    previous = None
    for row in rows:
        if not isinstance(row, dict):
            return "invalid_data"
        session = row.get("date")
        if session is None:
            return "missing_data"
        session = _session_date(session)
        if session is None:
            return "invalid_data"
        # Calculators index bar[0] as the newest bar, so require strictly newest-first
        # dates: an equal date is not a new session, a later one is out of order.
        if previous is not None:
            if session == previous:
                return "duplicate_sessions"
            if session > previous:
                return "unordered_history"
        previous = session
        if not check_values:
            continue
        prices = [row.get("close", row.get("adjClose"))]
        if not benchmark:
            prices += [row.get("high"), row.get("low")]
        if any(value is None for value in prices) or (not benchmark and row.get("volume") is None):
            return "missing_data"
        if not all(_valid_number(value) for value in prices):
            return "invalid_data"
        if not benchmark and not _valid_number(row["volume"], positive=False):
            return "invalid_data"
    return None


class AlpacaCoverageClient(CoverageFMPClient):
    """FMP_PLAN=free with Alpaca keys: quotes and histories come from Alpaca daily bars.

    No FMP call is made for quotes or histories. Missing symbols are recorded in
    ``coverage_failures`` with the same reason codes the FMP path uses.
    """

    data_source = "alpaca"
    QUOTE_SESSIONS = 300  # one request window covers the quote and a 260-session history

    def __init__(self, *, alpaca_key, alpaca_secret, api_key=None, session=None, now=None):
        super().__init__(api_key=api_key or os.getenv("FMP_API_KEY") or "none", plan="free")
        self._alpaca_key = alpaca_key
        self._alpaca_secret = alpaca_secret
        self._alpaca_session = session or requests.Session()
        self._now = now
        self._bars = {}
        self._window = {}
        self._names = {}
        self.alpaca_requests = 0
        self.alpaca_feed = None

    def _fetch(self, symbols, sessions):
        start, end = window(sessions, self._now)
        try:
            bars, feed, count = fetch_bars(
                self._alpaca_session,
                [to_alpaca_symbol(s) for s in symbols],
                key=self._alpaca_key,
                secret=self._alpaca_secret,
                start=start,
                end=end,
            )
        except (RuntimeError, requests.exceptions.RequestException) as exc:
            print(f"WARN: Alpaca daily bars unavailable: {exc}", file=sys.stderr)
            return
        self.alpaca_requests += count
        self.alpaca_feed = feed
        for symbol in symbols:
            self._window[symbol] = sessions
            self._bars[symbol] = bars.get(to_alpaca_symbol(symbol), [])

    def get_sp500_constituents(self):
        try:
            rows = fetch_constituents(self._alpaca_session)
        except (requests.exceptions.RequestException, ValueError) as exc:
            print(f"WARN: S&P 500 constituents unavailable: {exc}", file=sys.stderr)
            return None
        self._names = {r["symbol"]: r["name"] for r in rows}
        return rows

    def get_batch_quotes(self, symbols):
        wanted = [s for s in dict.fromkeys([*symbols, "SPY"]) if s not in self._window]
        if wanted:
            self._fetch(wanted, self.QUOTE_SESSIONS)
        results = {}
        for symbol in symbols:
            quote = bars_to_quote(symbol, self._bars.get(symbol, []), self._names.get(symbol))
            if quote:
                results[symbol] = quote
                self.coverage_failures.pop(("quote", symbol), None)
            else:
                self.coverage_failures[("quote", symbol)] = "missing_data"
        return results

    def get_quote(self, symbols):
        quotes = self.get_batch_quotes([s for s in symbols.split(",") if s])
        return list(quotes.values()) or None

    def get_historical_prices(self, symbol, days=365):
        if self._window.get(symbol, 0) < days:
            self._fetch([symbol], max(days, self.QUOTE_SESSIONS))
        data = bars_to_history(symbol, self._bars.get(symbol, []), days)
        if data:
            self.coverage_failures.pop(("historical", symbol), None)
        else:
            self.coverage_failures[("historical", symbol)] = "missing_data"
        return data

    def get_api_stats(self):
        stats = super().get_api_stats()
        stats.update(
            data_source="alpaca",
            alpaca_requests=self.alpaca_requests,
            alpaca_feed=self.alpaca_feed,
        )
        return stats


def make_client(api_key=None, env=None):
    """Pick the data client: Alpaca bars on FMP_PLAN=free with Alpaca keys, else FMP."""
    env = os.environ if env is None else env
    plan = fmp_plan(env)
    key, secret = env.get("ALPACA_API_KEY"), env.get("ALPACA_SECRET_KEY")
    if plan == "free" and key and secret:
        return AlpacaCoverageClient(alpaca_key=key, alpaca_secret=secret, api_key=api_key)
    return CoverageFMPClient(api_key=api_key, plan=plan)
