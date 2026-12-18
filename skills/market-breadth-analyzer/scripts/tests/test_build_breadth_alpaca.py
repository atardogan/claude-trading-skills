"""Tests for the local Alpaca breadth builder (pure parts, no network)."""

from __future__ import annotations

import csv
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_breadth_alpaca as bb  # noqa: E402
import csv_client  # noqa: E402


def _dates(n):
    first = date(2023, 1, 2)
    return [(first + timedelta(days=i)).isoformat() for i in range(n)]


def test_raw_breadth_counts_members_above_their_200_day_average():
    dates = _dates(201)
    rising = {d: 100.0 + i for i, d in enumerate(dates)}
    falling = {d: 500.0 - i for i, d in enumerate(dates)}
    raw = bb.raw_breadth({"UP": rising, "DOWN": falling}, dates)
    assert raw[198] is None  # no member has 200 sessions yet
    assert raw[199] == 0.5 and raw[200] == 0.5


def test_member_without_enough_history_is_left_out():
    dates = _dates(201)
    young = {d: 10.0 for d in dates[150:]}
    old = {d: 100.0 + i for i, d in enumerate(dates)}
    raw = bb.raw_breadth({"OLD": old, "YOUNG": young}, dates)
    assert raw[200] == 1.0


def test_extremes_need_a_full_window():
    values = [0, 1, 2, 3, 9, 3, 2, 1, 0]
    assert bb._is_extreme(values, 4, 4, high=True)
    assert not bb._is_extreme(values, 4, 5, high=True)
    assert bb._is_extreme([5, 4, 1, 4, 5], 2, 2, high=False)


def test_build_rows_flags_and_summary(tmp_path):
    n = 480
    dates = _dates(n)
    # breadth falls from 0.8 to 0.2 then recovers: trend turns down, 8MA dips under 0.4
    raw = [0.8 - 0.6 * i / 300 if i < 300 else 0.2 + 0.5 * (i - 300) / 180 for i in range(n)]
    spy = {d: 400.0 + i for i, d in enumerate(dates)}
    rows = bb.build_rows(spy, raw, dates)
    assert len(rows) == n - bb.MA_LONG + 1
    assert set(rows[0]) == set(bb.DETAIL_FIELDS)
    assert any(r["Bearish_Signal"] for r in rows)
    assert any(r["Is_Trough_8MA_Below_04"] for r in rows)
    assert all(r["Breadth_200MA_Trend"] in (1, -1) for r in rows)
    summary = dict(bb.summary_rows(rows))
    assert summary["Average Troughs (8MA < 0.4)"]
    detail, summ = bb.write_csvs(rows, bb.summary_rows(rows), tmp_path)
    with open(detail, encoding="utf-8") as fh:
        assert next(csv.reader(fh)) == bb.DETAIL_FIELDS
    assert summ.read_text(encoding="utf-8").startswith("Metric,Value")


def test_analyzer_client_reads_the_local_files(tmp_path):
    n = 480
    dates = _dates(n)
    raw = [0.5 + 0.3 * ((i % 60) / 60) for i in range(n)]
    rows = bb.build_rows({d: 400.0 for d in dates}, raw, dates)
    detail, summ = bb.write_csvs(rows, bb.summary_rows(rows), tmp_path)
    parsed = csv_client.fetch_detail_csv(str(detail))
    assert len(parsed) == len(rows)
    assert parsed[-1]["Date"] == rows[-1]["Date"]
    summary = csv_client.fetch_summary_csv(str(summ))
    assert "Average Peaks (200MA)" in summary


def test_missing_keys_exit_1(monkeypatch, capsys):
    monkeypatch.delenv("ALPACA_API_KEY", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    assert bb.main([]) == 1
    assert "ALPACA_API_KEY" in capsys.readouterr().err
