"""Tests for the trading office state API (no network beyond localhost)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import office_server as office
import pytest


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "reports"
    s = tmp_path / "state"
    _write(
        r / "uptrend_analysis_1.json", {"composite": {"composite_score": 31.0, "zone": "Cautious"}}
    )
    _write(
        r / "ftd_detector_1.json",
        {
            "market_state": {"market_status": "uptrend_under_pressure"},
            "quality_score": {"total_score": 59},
        },
    )
    _write(
        r / "macro_regime_1.json",
        {"regime": {"current_regime": "contraction"}, "composite": {"composite_score": 60.7}},
    )
    _write(
        r / "market_top_1.json", {"composite": {"composite_score": 62.2, "zone": "Red (High Risk)"}}
    )
    _write(
        r / "exposure_posture_1.json",
        {"recommendation": "CASH_PRIORITY", "exposure_ceiling_pct": 10},
    )
    _write(
        r / "vcp_screener_1.json",
        {"summary": {"total": 63}, "results": [{"symbol": "GEN", "composite_score": 69.8}]},
    )
    _write(
        r / "breakout_trade_plan_1.json",
        {"summary": {"actionable_count": 0, "watchlist_count": 1, "rejected_count": 19}},
    )
    _write(r / "circuit_breaker_decision_1.json", {"recommendation": "TRADING_ALLOWED"})
    _write(r / "trade_signals_1.json", {"summary": {"signal_count": 2, "blocked_count": 1}})
    _write(
        r / "order_execution_paper_1.json",
        {"mode": "paper", "summary": {"submitted": 2, "blocked": 0, "errors": 0}},
    )
    _write(s / "watchlist.txt", "NVDA\nAAPL\nGEN\n")
    _write(s / "theses" / "th_a.yaml", "id: a\n")
    _write(s / "order-executor" / "journal_paper.jsonl", '{"a":1}\n{"a":2}\n')
    events = [
        {"step": "run", "status": "start", "run": "R1"},
        {"step": "1/6 watchlist", "status": "start", "run": "R1"},
        "not json",
        {"step": "1/6 watchlist", "status": "ok", "run": "R1"},
    ]
    _write(
        s / office.EVENTS_NAME,
        "\n".join(e if isinstance(e, str) else json.dumps(e) for e in events) + "\n",
    )
    return tmp_path


def test_workers_read_newest_reports(repo):
    w = office.build_state(repo)["workers"]
    assert w["trend"]["text"] == "31/100 · Cautious" and w["trend"]["level"] == "warn"
    assert w["ftd"]["text"] == "yükseliş baskı altında · kalite 59"
    assert w["macro"]["text"].startswith("daralma")
    assert w["top"]["level"] == "bad"
    assert w["coach"]["text"] == "CASH_PRIORITY · tavan %10"
    assert w["list"]["text"] == "3 hisse listede"
    assert "en iyi GEN 69.8" in w["vcp"]["text"]
    assert w["planner"]["level"] == "idle"
    assert w["breaker"]["level"] == "ok"
    assert w["signal"]["text"] == "2 sinyal · 1 engellendi"
    assert w["executor"]["text"].startswith("paper: 2 gönderildi")
    assert w["memory"]["text"] == "1 tez · 2 emir kaydı"
    assert w["guard"]["level"] == "ok"
    assert w["trend"]["at"]


def test_events_keep_line_index_and_skip_bad_lines(repo):
    st = office.build_state(repo)
    assert st["event_count"] == 4
    assert [e["i"] for e in st["events"]] == [0, 1, 3]
    assert st["events"][-1]["status"] == "ok"


def test_event_limit_keeps_newest(repo):
    events, total = office.read_events(repo / "state", limit=2)
    assert total == 4 and [e["i"] for e in events] == [3]


def test_empty_repo_reports_idle(tmp_path):
    st = office.build_state(tmp_path)
    assert st["events"] == [] and st["event_count"] == 0
    assert st["workers"]["trend"] == {"text": "henüz rapor yok", "at": None, "level": "idle"}
    assert st["workers"]["backup"]["level"] == "idle"


def test_newest_report_wins(repo):
    import os
    import time

    newer = repo / "reports" / "trade_signals_2.json"
    _write(newer, {"summary": {"signal_count": 0, "blocked_count": 0}})
    later = time.time() + 5
    os.utime(newer, (later, later))
    assert office.build_state(repo)["workers"]["signal"]["text"].startswith("0 sinyal")


def test_kill_switch_shows_on_guard(repo):
    _write(repo / "state" / "order-executor" / "KILL_SWITCH", "")
    assert office.build_state(repo)["workers"]["guard"]["level"] == "bad"


def test_backup_desk(repo, tmp_path):
    dest = tmp_path / "backups"
    (dest / "trading-backup_2026-12-18_054608").mkdir(parents=True)
    w = office.build_state(repo, dest)["workers"]["backup"]
    assert w["text"] == "son yedek 2026-12-18_054608"


def test_corrupt_report_is_idle(repo):
    _write(repo / "reports" / "market_top_9.json", "{broken")
    import os
    import time

    later = time.time() + 5
    os.utime(repo / "reports" / "market_top_9.json", (later, later))
    assert office.build_state(repo)["workers"]["top"]["level"] == "idle"


@pytest.fixture
def server(repo, tmp_path):
    page = tmp_path / "index.html"
    page.write_text("<html>office</html>", encoding="utf-8")
    srv = office.OfficeServer(("127.0.0.1", 0), office.make_handler(repo, None, page))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_http_routes(server):
    with urllib.request.urlopen(server + "/") as resp:
        assert b"office" in resp.read()
        assert resp.headers["Cache-Control"] == "no-store"
    with urllib.request.urlopen(server + "/api/state?t=1") as resp:
        body = json.loads(resp.read())
        assert body["workers"]["trend"]["text"] == "31/100 · Cautious"
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(server + "/../.env")
    assert err.value.code == 404


def test_second_server_on_same_port_is_refused(server):
    port = int(server.rsplit(":", 1)[1])
    with pytest.raises(OSError):
        office.OfficeServer(("127.0.0.1", port), office.make_handler(None, None))


def test_port_in_use_exits_1(monkeypatch, capsys):
    def refuse(*args, **kwargs):
        raise OSError("in use")

    monkeypatch.setattr(office, "OfficeServer", refuse)
    assert office.main(["--port", "8765"]) == 1
    assert "cannot listen" in capsys.readouterr().err


def test_new_desks_read_their_reports(repo):
    r = repo / "reports"
    _write(
        r / "market_breadth_1.json", {"composite": {"composite_score": 26.6, "zone": "Weakening"}}
    )
    _write(
        r / "position_tracker_paper_1.json",
        {"summary": {"waiting": 2, "active": 1, "closed": 0, "unfilled": 0, "warnings": 1}},
    )
    _write(r / "exit_manager_1.json", {"total_positions": 1, "sells": 1})
    _write(
        r / "weekly_digest_2026-12-18.json",
        {"summary": {"total_trades": 2, "win_rate": 50.0, "total_realized_pnl": 120.0}},
    )
    _write(r / "pre_trade_discipline_decision_1.json", {"overall_decision": "NO_GO"})
    w = office.build_state(repo)["workers"]
    assert w["breadth"]["text"] == "27/100 · zayıflıyor" and w["breadth"]["level"] == "warn"
    assert w["tracker"]["text"].startswith("2 bekleyen · 1 açık")
    assert w["tracker"]["level"] == "bad"
    assert w["exitmgr"]["text"] == "1 pozisyon · 1 çıkış önerisi"
    assert w["perf"]["text"] == "2 işlem · kazanma %50 · K/Z +120$"
    assert w["gate"]["text"] == "karar NO_GO" and w["gate"]["level"] == "warn"


def test_new_desks_idle_without_reports(tmp_path):
    w = office.build_state(tmp_path)["workers"]
    assert w["exitmgr"]["text"] == "açık pozisyon yok"
    assert w["gate"]["text"].startswith("kapalı")
    assert w["tracker"]["level"] == "idle"


def test_exit_desk_ignores_old_plan_when_nothing_is_open(repo):
    r = repo / "reports"
    _write(r / "exit_manager_1.json", {"total_positions": 1, "sells": 1})
    _write(r / "position_tracker_paper_1.json", {"summary": {"active": 0}})
    w = office.build_state(repo)["workers"]
    assert w["exitmgr"]["text"] == "açık pozisyon yok"


def test_reduce_only_is_a_warning(repo):
    _write(
        repo / "reports" / "exposure_posture_9.json",
        {"recommendation": "REDUCE_ONLY", "exposure_ceiling_pct": 24},
    )
    assert office.build_state(repo)["workers"]["coach"]["level"] == "warn"
