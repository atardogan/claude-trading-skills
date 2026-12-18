#!/usr/bin/env python3
"""Build the two breadth CSVs locally from Alpaca daily bars.

The analyzer normally downloads ``market_breadth_data.csv`` and
``market_breadth_summary.csv`` from tradermonty.github.io. Where that site
cannot be reached, this script rebuilds both files with the same columns from
Alpaca's free daily bars, so the analyzer can run on local paths:

    python3 build_breadth_alpaca.py --output-dir reports/breadth
    python3 market_breadth_analyzer.py \
        --detail-url reports/breadth/market_breadth_data.csv \
        --summary-url reports/breadth/market_breadth_summary.csv

Definitions (a local approximation of the public dataset, not a copy of it):

* ``Breadth_Index_Raw``: share of today's S&P 500 members closing above their
  own 200-day average (members with fewer than 200 sessions are left out).
  Today's member list is used for every past day, so the history carries
  survivorship bias.
* ``Breadth_Index_200MA`` / ``Breadth_Index_8MA``: 200- and 8-day averages of it.
* ``Breadth_200MA_Trend``: 1 when the 200-day average rose that day, else -1.
* ``Bearish_Signal``: trend -1 and the 8-day average below the 200-day one.
* ``Is_Peak``: the 200-day average is the highest within 20 sessions each side.
* ``Is_Trough``: the 8-day average is the lowest within 10 sessions each side;
  ``Is_Trough_8MA_Below_04`` when that low is under 0.4.
* ``S&P500_Price``: SPY close (the ETF, not the index level).

Needs ALPACA_API_KEY / ALPACA_SECRET_KEY in the environment.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONSTITUENTS_URL = (
    "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
)
ALPACA_DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
TIMEOUT = 30
MA_LONG, MA_SHORT = 200, 8
PEAK_WINDOW, TROUGH_WINDOW = 20, 10
DEFAULT_YEARS = 4
DETAIL_NAME = "market_breadth_data.csv"
SUMMARY_NAME = "market_breadth_summary.csv"
DETAIL_FIELDS = [
    "Date",
    "S&P500_Price",
    "Breadth_Index_Raw",
    "Breadth_Index_200MA",
    "Breadth_Index_8MA",
    "Breadth_200MA_Trend",
    "Bearish_Signal",
    "Is_Peak",
    "Is_Trough",
    "Is_Trough_8MA_Below_04",
]


# --- data -------------------------------------------------------------------------


def fetch_constituents(session) -> list[str]:
    resp = session.get(CONSTITUENTS_URL, timeout=TIMEOUT)
    resp.raise_for_status()
    symbols = {
        (row.get("Symbol") or "").strip().upper().replace("-", ".")
        for row in csv.DictReader(io.StringIO(resp.text))
    }
    return sorted(s for s in symbols if s)


def fetch_closes(session, symbols, *, key, secret, start, end, chunk=100) -> dict[str, dict]:
    """``{symbol: {date: close}}`` from split-adjusted daily bars (SIP, IEX fallback)."""
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    out: dict[str, dict] = {}
    feed = "sip"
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
                "feed": feed,
            }
            if token:
                params["page_token"] = token
            resp = session.get(ALPACA_DATA_URL, params=params, headers=headers, timeout=TIMEOUT)
            if resp.status_code == 403 and feed == "sip":
                feed = "iex"
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"Alpaca bars HTTP {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            for sym, bars in (data.get("bars") or {}).items():
                closes = out.setdefault(sym, {})
                for bar in bars:
                    closes[bar["t"][:10]] = float(bar["c"])
            token = data.get("next_page_token")
            if not token:
                break
    return out


# --- calculation ------------------------------------------------------------------


def _avg(values: list[float], end: int, n: int) -> float | None:
    if end + 1 < n:
        return None
    window = values[end + 1 - n : end + 1]
    return sum(window) / n


def raw_breadth(closes: dict[str, dict], dates: list[str]) -> list[float | None]:
    """Share of members above their own 200-day average, per date."""
    above = [0] * len(dates)
    counted = [0] * len(dates)
    index = {d: i for i, d in enumerate(dates)}
    for series in closes.values():
        days = sorted(series)
        values = [series[d] for d in days]
        running = 0.0
        for j, day in enumerate(days):
            running += values[j]
            if j >= MA_LONG:
                running -= values[j - MA_LONG]
            if j + 1 < MA_LONG or day not in index:
                continue
            i = index[day]
            counted[i] += 1
            if values[j] > running / MA_LONG:
                above[i] += 1
    return [above[i] / counted[i] if counted[i] else None for i in range(len(dates))]


def _is_extreme(values: list[float], i: int, half: int, *, high: bool) -> bool:
    lo, hi = i - half, i + half
    if lo < 0 or hi >= len(values):
        return False
    window = values[lo : hi + 1]
    target = max(window) if high else min(window)
    return values[i] == target and window.index(target) == half


def build_rows(spy: dict[str, float], raw: list[float | None], dates: list[str]) -> list[dict]:
    pairs = [(d, r) for d, r in zip(dates, raw) if r is not None and d in spy]
    days = [d for d, _ in pairs]
    series = [r for _, r in pairs]
    ma_long = [_avg(series, i, MA_LONG) for i in range(len(series))]
    ma_short = [_avg(series, i, MA_SHORT) for i in range(len(series))]
    start = next((i for i, v in enumerate(ma_long) if v is not None), len(series))
    long_vals = [v for v in ma_long[start:]]
    short_vals = [v for v in ma_short[start:]]
    rows = []
    for k, i in enumerate(range(start, len(series))):
        trend = 1 if k > 0 and long_vals[k] > long_vals[k - 1] else -1
        trough = _is_extreme(short_vals, k, TROUGH_WINDOW, high=False)
        rows.append(
            {
                "Date": days[i],
                "S&P500_Price": round(spy[days[i]], 4),
                "Breadth_Index_Raw": round(series[i], 6),
                "Breadth_Index_200MA": round(long_vals[k], 6),
                "Breadth_Index_8MA": round(short_vals[k], 6),
                "Breadth_200MA_Trend": trend,
                "Bearish_Signal": trend == -1 and short_vals[k] < long_vals[k],
                "Is_Peak": _is_extreme(long_vals, k, PEAK_WINDOW, high=True),
                "Is_Trough": trough,
                "Is_Trough_8MA_Below_04": trough and short_vals[k] < 0.4,
            }
        )
    return rows


def summary_rows(rows: list[dict]) -> list[tuple[str, str]]:
    peaks = [r["Breadth_Index_200MA"] for r in rows if r["Is_Peak"]]
    troughs = [r["Breadth_Index_8MA"] for r in rows if r["Is_Trough_8MA_Below_04"]]
    out = [
        ("Average Peaks (200MA)", f"{sum(peaks) / len(peaks):.6f}" if peaks else ""),
        ("Average Troughs (8MA < 0.4)", f"{sum(troughs) / len(troughs):.6f}" if troughs else ""),
        ("Peak Count", str(len(peaks))),
        ("Trough Count (8MA < 0.4)", str(len(troughs))),
        ("Source", "local build from Alpaca daily bars (approximation)"),
    ]
    return out


def write_csvs(
    rows: list[dict], summary: list[tuple[str, str]], out_dir: Path
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    detail = out_dir / DETAIL_NAME
    with open(detail, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=DETAIL_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    summ = out_dir / SUMMARY_NAME
    with open(summ, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Metric", "Value"])
        writer.writerows(summary)
    return detail, summ


# --- main -------------------------------------------------------------------------


def main(argv: list[str] | None = None, *, session=None) -> int:
    parser = argparse.ArgumentParser(description="Build breadth CSVs from Alpaca daily bars")
    parser.add_argument("--output-dir", default="reports/breadth")
    parser.add_argument("--years", type=float, default=DEFAULT_YEARS)
    args = parser.parse_args(argv)

    key, secret = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY")
    if not key or not secret:
        print("ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY are required", file=sys.stderr)
        return 1
    if session is None:
        import requests

        session = requests.Session()
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=int(args.years * 365.25))).date().isoformat()
    end = (now - timedelta(minutes=16)).isoformat(timespec="seconds").replace("+00:00", "Z")
    members = fetch_constituents(session)
    closes = fetch_closes(session, [*members, "SPY"], key=key, secret=secret, start=start, end=end)
    spy = closes.pop("SPY", {})
    if not spy or not closes:
        print("ERROR: Alpaca returned no bars", file=sys.stderr)
        return 1
    dates = sorted(spy)
    rows = build_rows(spy, raw_breadth(closes, dates), dates)
    if not rows:
        print(f"ERROR: not enough history for a {MA_LONG}-day average of breadth", file=sys.stderr)
        return 1
    detail, summ = write_csvs(rows, summary_rows(rows), Path(args.output_dir))
    meta = {
        "members_requested": len(members),
        "members_with_bars": len(closes),
        "rows": len(rows),
        "first": rows[0]["Date"],
        "last": rows[-1]["Date"],
        "latest_raw": rows[-1]["Breadth_Index_Raw"],
        "latest_8ma": rows[-1]["Breadth_Index_8MA"],
        "latest_200ma": rows[-1]["Breadth_Index_200MA"],
    }
    print(json.dumps(meta))
    print(f"Detail: {detail}\nSummary: {summ}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
