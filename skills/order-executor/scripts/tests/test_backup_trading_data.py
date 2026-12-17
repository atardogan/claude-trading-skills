"""Tests for backup_trading_data.py."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from backup_trading_data import MANIFEST, create_backup, main, verify_backup

NOW = datetime(2026, 12, 17, 16, 0, tzinfo=timezone.utc)


def _repo(tmp_path):
    root = tmp_path / "repo"
    (root / "state" / "order-executor").mkdir(parents=True)
    (root / "state" / "theses").mkdir(parents=True)
    (root / "reports").mkdir()
    (root / "state" / "order-executor" / "journal_paper.jsonl").write_text('{"a":1}\n')
    (root / "state" / "theses" / "th_nvda.yaml").write_text("status: ENTRY_READY\n")
    (root / "reports" / "trade_signals_x.json").write_text("{}")
    (root / "state" / ".env").write_text("FMP_API_KEY=secret")  # pragma: allowlist secret
    (root / ".env").write_text("ALPACA_SECRET_KEY=secret")  # pragma: allowlist secret
    (root / "watchlist.txt").write_text("NVDA\nAAPL\n")
    return root


def test_backup_copies_records_and_skips_secrets(tmp_path):
    root = _repo(tmp_path)
    target = create_backup(
        root,
        tmp_path / "backups",
        sources=["state", "reports", "watchlist.txt", ".env"],
        now=NOW,
        fmp_plan="free",
    )
    assert target.name == "trading-backup_2026-12-17_160000"
    assert (target / "state/order-executor/journal_paper.jsonl").read_text() == '{"a":1}\n'
    assert (target / "state/theses/th_nvda.yaml").exists()
    assert (target / "reports/trade_signals_x.json").exists()
    assert (target / "watchlist.txt").exists()
    assert not (target / "state/.env").exists()
    assert not (target / ".env").exists()
    manifest = json.loads((target / MANIFEST).read_text())
    assert manifest["fmp_plan"] == "free"
    assert manifest["file_count"] == 4
    assert "secret" not in (target / MANIFEST).read_text()
    assert verify_backup(target) == []


def test_verify_detects_changed_and_missing_files(tmp_path):
    root = _repo(tmp_path)
    target = create_backup(root, tmp_path / "b", sources=["state", "reports"], now=NOW)
    (target / "reports/trade_signals_x.json").write_text('{"tampered": true}')
    (target / "state/theses/th_nvda.yaml").unlink()
    problems = verify_backup(target)
    assert any("changed" in p for p in problems)
    assert any("missing" in p for p in problems)


def test_destination_inside_repo_refused(tmp_path):
    root = _repo(tmp_path)
    with pytest.raises(ValueError, match="outside the repository"):
        create_backup(root, root / "backups", sources=["state"], now=NOW)


def test_missing_source_is_reported_not_fatal(tmp_path):
    root = _repo(tmp_path)
    target = create_backup(root, tmp_path / "b", sources=["state", "nope"], now=NOW)
    assert json.loads((target / MANIFEST).read_text())["missing_sources"] == ["nope"]


def test_same_timestamp_twice_refused(tmp_path):
    root = _repo(tmp_path)
    create_backup(root, tmp_path / "b", sources=["state"], now=NOW)
    with pytest.raises(ValueError, match="already exists"):
        create_backup(root, tmp_path / "b", sources=["state"], now=NOW)


def test_cli_backup_and_verify(tmp_path, capsys):
    root = _repo(tmp_path)
    dest = tmp_path / "b"
    assert main(["--repo-root", str(root), "--dest", str(dest)]) == 0
    assert "Verified: yes" in capsys.readouterr().out
    backup = next(dest.iterdir())
    assert main(["--verify", str(backup)]) == 0
    (backup / MANIFEST).unlink()
    assert main(["--verify", str(backup)]) == 1
    assert "MANIFEST.json not found" in capsys.readouterr().err


def test_fmp_plan_read_from_env_file(tmp_path, monkeypatch):
    from backup_trading_data import detect_fmp_plan

    monkeypatch.delenv("FMP_PLAN", raising=False)
    root = _repo(tmp_path)
    assert detect_fmp_plan(root) == "paid"
    (root / ".env").write_text("FMP_API_KEY=x\nFMP_PLAN=free\n")  # pragma: allowlist secret
    assert detect_fmp_plan(root) == "free"
    target = create_backup(root, tmp_path / "b", sources=["state"], now=NOW)
    assert json.loads((target / MANIFEST).read_text())["fmp_plan"] == "free"


def test_cli_inside_repo_exit_1(tmp_path, capsys):
    root = _repo(tmp_path)
    assert main(["--repo-root", str(root), "--dest", str(root / "x")]) == 1
    assert "outside the repository" in capsys.readouterr().err
