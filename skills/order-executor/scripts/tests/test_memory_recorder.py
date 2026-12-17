"""Tests for memory_recorder.py.

The integration test runs the real trader-memory-core CLI against a temporary
state directory, so it needs the repository's trader-memory-core skill and its
dependencies (jsonschema, PyYAML). It is skipped when they are unavailable.
"""

from __future__ import annotations

import importlib.util

import pytest
from memory_recorder import DEFAULT_CLI, MemoryRecordError, TraderMemoryRecorder

SIGNAL = {
    "signal_id": "sig_nvda_20261217_abcd1234",
    "symbol": "NVDA",
    "entry_trigger": 120.62,
    "entry_limit": 122.90,
    "stop_loss": 115.20,
    "take_profit": 138.30,
    "qty": 64,
    "valid_for_session": "2026-12-17",
}

_deps_ok = all(importlib.util.find_spec(m) for m in ("jsonschema", "yaml"))


def test_missing_cli_raises(tmp_path):
    rec = TraderMemoryRecorder(tmp_path / "theses", cli_path=tmp_path / "nope.py")
    with pytest.raises(MemoryRecordError, match="not found"):
        rec.record(SIGNAL, {"id": "ord-1"}, "paper")


@pytest.mark.skipif(
    not (DEFAULT_CLI.is_file() and _deps_ok), reason="trader-memory-core not available"
)
def test_records_entry_ready_thesis(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADER_MEMORY_CLI_INNER", "1")  # never re-exec through uv in tests
    state = tmp_path / "theses"
    out = TraderMemoryRecorder(state).record(SIGNAL, {"id": "ord-1"}, "paper")
    assert out["status"] == "ENTRY_READY"
    assert out["thesis_id"].startswith("th_nvda_")
    files = list(state.glob("th_*.yaml"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "ENTRY_READY" in text
    assert "ord-1" in text
