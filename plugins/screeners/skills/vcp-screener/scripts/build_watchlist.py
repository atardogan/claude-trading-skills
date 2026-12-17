#!/usr/bin/env python3
"""Build a rule-based VCP watchlist without spending FMP calls.

Universe: S&P 500 constituents from the public datasets CSV. Data: Alpaca
daily bars (free market-data plan; SIP history, falling back to IEX). Each
symbol passes Minervini's trend template (price above rising long averages,
near the 52-week high, well off the low, liquid) and survivors are ranked by
a weighted 3/6/9/12-month return. The top N go to a plain-text list for
``screen_vcp.py --universe`` (one symbol per line) plus a JSON with metrics.

No symbol is chosen by hand: the list is the mechanical output of these rules.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import requests
except ImportError:
    print(
        "ERROR: requests library not found. Install this skill's dependencies: "
        f"pip install -r {Path(__file__).resolve().parents[1] / 'requirements.txt'}",
        file=sys.stderr,
    )
    sys.exit(2)

from alpaca_data import fetch_bars, fetch_constituents, window  # noqa: E402

MIN_BARS = 253
RULES = {
    "min_price": 10.0,
    "min_avg_dollar_volume": 20_000_000.0,
    "min_above_low": 1.30,
    "min_of_high": 0.75,
    "sma200_rising_sessions": 21,
}


# --- rules (pure functions) -------------------------------------------------


def _sma(values: list[float], n: int, end: int | None = None) -> float:
    end = len(values) if end is None else end
    return sum(values[end - n : end]) / n


def trend_template(closes: list[float], volumes: list[float], rules=RULES) -> dict | None:
    """Return metrics when every trend-template rule holds, else None.

    ``closes``/``volumes`` are oldest-first daily values.
    """
    if len(closes) < MIN_BARS or len(volumes) < 50:
        return None
    close = closes[-1]
    sma50, sma150, sma200 = _sma(closes, 50), _sma(closes, 150), _sma(closes, 200)
    lag = rules["sma200_rising_sessions"]
    sma200_prev = _sma(closes, 200, len(closes) - lag)
    year = closes[-252:]
    high, low = max(year), min(year)
    avg_dollar_volume = sum(c * v for c, v in zip(closes[-50:], volumes[-50:])) / 50
    checks = (
        close >= rules["min_price"],
        avg_dollar_volume >= rules["min_avg_dollar_volume"],
        close > sma150 and close > sma200,
        sma150 > sma200,
        sma200 > sma200_prev,
        sma50 > sma150 and close > sma50,
        close >= rules["min_above_low"] * low,
        close >= rules["min_of_high"] * high,
    )
    if not all(checks):
        return None
    return {
        "close": round(close, 2),
        "sma50": round(sma50, 2),
        "sma150": round(sma150, 2),
        "sma200": round(sma200, 2),
        "pct_of_52w_high": round(close / high * 100, 1),
        "pct_above_52w_low": round((close / low - 1) * 100, 1),
        "avg_dollar_volume_50d": round(avg_dollar_volume),
    }


def rs_score(closes: list[float]) -> float:
    """Weighted return: 40% of the 3-month plus 20% each of 6, 9 and 12 months."""

    def ret(n: int) -> float:
        return closes[-1] / closes[-1 - n] - 1

    return 0.4 * ret(63) + 0.2 * ret(126) + 0.2 * ret(189) + 0.2 * ret(252)


def select_watchlist(bars_by_symbol: dict[str, list[dict]], top: int) -> list[dict]:
    """Apply the template and rank survivors by RS score (highest first)."""
    rows = []
    for symbol, bars in bars_by_symbol.items():
        bars = sorted(bars, key=lambda b: b["t"])
        closes = [float(b["c"]) for b in bars]
        volumes = [float(b["v"]) for b in bars]
        metrics = trend_template(closes, volumes)
        if metrics is None:
            continue
        rows.append({"symbol": symbol, "rs_score": round(rs_score(closes) * 100, 1), **metrics})
    rows.sort(key=lambda r: (-r["rs_score"], r["symbol"]))
    return rows[:top]


# --- CLI --------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rule-based VCP watchlist from Alpaca daily bars")
    parser.add_argument("--top", type=int, default=80, help="symbols to keep (default 80)")
    parser.add_argument("--output", default="state/watchlist.txt", help="plain-text list path")
    parser.add_argument("--output-dir", default="reports/", help="folder for the metrics JSON")
    parser.add_argument("--symbols", nargs="*", help="screen these instead of the S&P 500")
    args = parser.parse_args(argv)

    key = os.environ.get("ALPACA_API_KEY")
    secret = os.environ.get("ALPACA_SECRET_KEY")
    if not key or not secret:
        print("ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY must be set", file=sys.stderr)
        return 1
    if args.top <= 0:
        print("ERROR: --top must be positive", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    start, end = window(300, now)
    session = requests.Session()
    try:
        symbols = (
            sorted({s.upper() for s in args.symbols})
            if args.symbols
            else [r["symbol"] for r in fetch_constituents(session)]
        )
        print(f"Universe: {len(symbols)} symbols. Fetching daily bars...", flush=True)
        bars, feed, _ = fetch_bars(session, symbols, key=key, secret=secret, start=start, end=end)
    except (requests.exceptions.RequestException, RuntimeError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    rows = select_watchlist(bars, args.top)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    # FMP spells share classes with a dash (BRK-B); Alpaca and the CSV use a dot.
    out.write_text("".join(f"{r['symbol'].replace('.', '-')}\n" for r in rows), encoding="utf-8")
    report_dir = Path(args.output_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    report = report_dir / f"watchlist_{now.strftime('%Y-%m-%d_%H%M%S')}.json"
    report.write_text(
        json.dumps(
            {
                "generated_at": now.isoformat(timespec="seconds"),
                "universe_size": len(symbols),
                "with_data": len(bars),
                "feed": feed,
                "rules": RULES,
                "rs_formula": "0.4*r63 + 0.2*r126 + 0.2*r189 + 0.2*r252 (sessions)",
                "watchlist": rows,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"Data for {len(bars)}/{len(symbols)} symbols (feed={feed}).")
    print(f"Passed trend template and kept: {len(rows)} (top {args.top} by RS)")
    print(f"Watchlist: {out}")
    print(f"Metrics:   {report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
