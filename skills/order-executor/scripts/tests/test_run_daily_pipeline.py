"""Tests for run_daily_pipeline.py with a fake subprocess runner (no network)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import run_daily_pipeline as rdp

OUTPUTS = {
    "build_watchlist.py": ("state", "watchlist.txt", "NVDA\nAAPL\n"),
    "screen_vcp.py": ("reports", "vcp_screener_1.json", "{}"),
    "plan_breakout_trades.py": ("reports", "breakout_trade_plan_1.json", "{}"),
    "check_circuit_breaker.py": ("reports", "circuit_breaker_decision_1.json", "{}"),
    "build_trade_signals.py": ("reports", "trade_signals_1.json", "{}"),
}


def _env_file(tmp_path, text):
    p = tmp_path / ".env"
    p.write_text(text)
    return p


def _fake_runner(tmp_path, calls, fail_on=None):
    def run(cmd, cwd=None, env=None, timeout=None, check=None):
        script = Path(cmd[1]).name
        calls.append((script, cmd[2:], env))
        if script == fail_on:
            return SimpleNamespace(returncode=1)
        if script in OUTPUTS:
            folder, name, text = OUTPUTS[script]
            out = tmp_path / folder / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text)
            now = time.time()
            os.utime(out, (now, now))
        return SimpleNamespace(returncode=0)

    return run


def _args(tmp_path, *extra):
    env = _env_file(tmp_path, "ALPACA_API_KEY=k\nALPACA_SECRET_KEY=s\nFMP_PLAN=free\n")
    return [
        "--env-file",
        str(env),
        "--account-size",
        "100000",
        "--state-dir",
        str(tmp_path / "state"),
        "--output-dir",
        str(tmp_path / "reports"),
        *extra,
    ]


def test_runs_all_steps_in_order_dry_run(tmp_path, monkeypatch):
    for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "ALPACA_PAPER", "FMP_PLAN"):
        monkeypatch.delenv(k, raising=False)
    calls = []
    assert rdp.main(_args(tmp_path), runner=_fake_runner(tmp_path, calls)) == 0
    assert [c[0] for c in calls] == [
        "build_watchlist.py",
        "screen_vcp.py",
        "plan_breakout_trades.py",
        "check_circuit_breaker.py",
        "build_trade_signals.py",
        "execute_orders.py",
    ]
    screen_args = calls[1][1]
    assert screen_args[:3] == ["--universe", "NVDA", "AAPL"]
    exec_args = calls[-1][1]
    assert exec_args[exec_args.index("--mode") + 1] == "dry-run"
    assert exec_args[exec_args.index("--signals") + 1].endswith("trade_signals_1.json")
    assert calls[0][2]["FMP_PLAN"] == "free"  # .env loaded into child env


def test_paper_mode_passed_through(tmp_path):
    calls = []
    assert rdp.main(_args(tmp_path, "--mode", "paper"), runner=_fake_runner(tmp_path, calls)) == 0
    exec_args = calls[-1][1]
    assert exec_args[exec_args.index("--mode") + 1] == "paper"


def test_live_mode_not_offered(tmp_path, capsys):
    try:
        rdp.main(_args(tmp_path, "--mode", "live"), runner=_fake_runner(tmp_path, []))
    except SystemExit as exc:
        assert exc.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_live_keys_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ALPACA_PAPER", "false")
    assert rdp.main(_args(tmp_path), runner=_fake_runner(tmp_path, [])) == 3
    assert "paper keys" in capsys.readouterr().err


def test_stops_at_first_failed_step(tmp_path, capsys):
    calls = []
    rc = rdp.main(_args(tmp_path), runner=_fake_runner(tmp_path, calls, fail_on="screen_vcp.py"))
    assert rc == 1
    assert [c[0] for c in calls] == ["build_watchlist.py", "screen_vcp.py"]
    assert "VCP screen exited with code 1" in capsys.readouterr().err


def test_missing_keys_exit_1(tmp_path, monkeypatch, capsys):
    for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
        monkeypatch.delenv(k, raising=False)
    env = _env_file(tmp_path, "FMP_PLAN=free\n")
    assert rdp.main(["--env-file", str(env)], runner=_fake_runner(tmp_path, [])) == 1
    assert "ALPACA_API_KEY" in capsys.readouterr().err


def test_backup_step_runs_when_requested(tmp_path):
    calls = []
    dest = tmp_path / "backups"
    assert (
        rdp.main(_args(tmp_path, "--backup-dest", str(dest)), runner=_fake_runner(tmp_path, calls))
        == 0
    )
    assert calls[-1][0] == "backup_trading_data.py"


def test_stale_outputs_are_not_reused(tmp_path):
    old = tmp_path / "reports" / "vcp_screener_old.json"
    old.parent.mkdir(parents=True)
    old.write_text("{}")
    os.utime(old, (1, 1))
    try:
        rdp.newest(old.parent, "vcp_screener_*.json", time.time())
    except rdp.StepFailed as exc:
        assert "no new" in str(exc)
    else:
        raise AssertionError("stale output reused")
