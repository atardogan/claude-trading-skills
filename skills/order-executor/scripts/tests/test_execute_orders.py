"""Tests for execute_orders.py (order-executor). The broker is always a fake."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from execute_orders import (
    ExecConfig,
    SafetyRefusal,
    build_bracket_payload,
    execute,
    live_mode_unlocked,
    load_env_file,
    main,
    read_journal,
)

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)  # 10:00 ET, market open


# --- fixtures ---------------------------------------------------------------


def _signal(symbol="NVDA", **over):
    sig = {
        "signal_id": f"sig_{symbol.lower()}_20261217_abcd1234",
        "action": "BUY",
        "symbol": symbol,
        "entry_type": "stop_limit",
        "entry_trigger": 120.62,
        "entry_limit": 122.90,
        "stop_loss": 115.20,
        "take_profit": 138.30,
        "qty": 64,
        "risk_dollars": 492.80,
        "risk_pct_of_account": 0.49,
        "position_value": 7865.60,
        "valid_for_session": "2026-12-17",
    }
    sig.update(over)
    return sig


def _doc(*signals, trading_allowed=True, account_size=100000.0):
    return {
        "schema_version": "1.0",
        "skill": "trade-signal-builder",
        "account_size": account_size,
        "trading_allowed": trading_allowed,
        "signals": list(signals),
        "blocked": [],
    }


def _breaker(rec="TRADING_ALLOWED", as_of_date="2026-12-17"):
    return {"schema_version": "1.0", "recommendation": rec, "as_of_date": as_of_date}


class FakeBroker:
    def __init__(
        self,
        *,
        equity="100000",
        is_open=True,
        next_open="2026-12-18T09:30:00-05:00",
        account_status="ACTIVE",
        trading_blocked=False,
        existing_client_ids=(),
        positions=(),
        open_order_symbols=(),
        fail_symbols=(),
    ):
        self.equity = equity
        self.is_open = is_open
        self.next_open = next_open
        self.account_status = account_status
        self.trading_blocked = trading_blocked
        self.existing_client_ids = set(existing_client_ids)
        self.positions = set(positions)
        self.open_order_symbols = set(open_order_symbols)
        self.fail_symbols = set(fail_symbols)
        self.submitted: list[dict] = []

    def get_account(self):
        return {
            "status": self.account_status,
            "equity": self.equity,
            "trading_blocked": self.trading_blocked,
            "account_blocked": False,
        }

    def get_clock(self):
        return {
            "is_open": self.is_open,
            "timestamp": NOW.isoformat(),
            "next_open": self.next_open,
            "next_close": "2026-12-17T16:00:00-05:00",
        }

    def get_order_by_client_id(self, client_order_id):
        if client_order_id in self.existing_client_ids:
            return {"id": "existing", "client_order_id": client_order_id, "status": "new"}
        return None

    def has_position(self, symbol):
        return symbol in self.positions

    def has_open_orders(self, symbol):
        return symbol in self.open_order_symbols

    def submit_order(self, payload):
        if payload["symbol"] in self.fail_symbols:
            raise RuntimeError("broker rejected: insufficient buying power")
        self.submitted.append(payload)
        self.existing_client_ids.add(payload["client_order_id"])
        return {"id": f"ord-{len(self.submitted)}", "status": "accepted", **payload}


class FakeRecorder:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def record(self, signal, order, mode):
        self.calls.append((signal["signal_id"], order["id"], mode))
        if self.fail:
            raise RuntimeError("thesis store locked")
        return {"thesis_id": f"th_{signal['symbol'].lower()}_x"}


def _cfg(tmp_path, mode="paper", **over):
    kw = {
        "mode": mode,
        "kill_switch_path": tmp_path / "KILL_SWITCH",
        "journal_dir": tmp_path / "journal",
    }
    kw.update(over)
    return ExecConfig(**kw)


def _run(tmp_path, doc, *, mode="paper", broker=None, recorder=None, breaker=None, **cfg):
    return execute(
        doc,
        config=_cfg(tmp_path, mode=mode, **cfg),
        broker=broker if broker is not None else (None if mode == "dry-run" else FakeBroker()),
        recorder=recorder if recorder is not None else FakeRecorder(),
        circuit_breaker=breaker if breaker is not None else _breaker(),
        now=NOW,
        confirm=lambda ready: True,
    )


def _statuses(report):
    return {r["symbol"]: r["status"] for r in report["results"]}


# --- payload ----------------------------------------------------------------


def test_bracket_payload_shape():
    p = build_bracket_payload(_signal())
    assert p == {
        "symbol": "NVDA",
        "qty": "64",
        "side": "buy",
        "type": "stop_limit",
        "stop_price": "120.62",
        "limit_price": "122.90",
        "time_in_force": "day",
        "order_class": "bracket",
        "take_profit": {"limit_price": "138.30"},
        "stop_loss": {"stop_price": "115.20"},
        "client_order_id": "sig_nvda_20261217_abcd1234",
    }


# --- modes ------------------------------------------------------------------


def test_default_mode_is_dry_run():
    assert ExecConfig().mode == "dry-run"


def test_dry_run_never_touches_broker_or_memory(tmp_path):
    rec = FakeRecorder()
    report = _run(tmp_path, _doc(_signal()), mode="dry-run", broker=None, recorder=rec)
    assert _statuses(report) == {"NVDA": "dry_run"}
    assert report["results"][0]["payload"]["client_order_id"] == "sig_nvda_20261217_abcd1234"
    assert rec.calls == []


def test_dry_run_does_not_need_circuit_breaker_freshness(tmp_path):
    report = execute(
        _doc(_signal()),
        config=_cfg(tmp_path, mode="dry-run"),
        broker=None,
        recorder=FakeRecorder(),
        circuit_breaker=None,
        now=NOW,
        confirm=lambda r: True,
    )
    assert _statuses(report) == {"NVDA": "dry_run"}


def test_paper_submits_and_records(tmp_path):
    broker, rec = FakeBroker(), FakeRecorder()
    report = _run(tmp_path, _doc(_signal()), broker=broker, recorder=rec)
    assert _statuses(report) == {"NVDA": "submitted"}
    assert broker.submitted[0]["client_order_id"] == "sig_nvda_20261217_abcd1234"
    assert rec.calls == [("sig_nvda_20261217_abcd1234", "ord-1", "paper")]
    assert report["results"][0]["memory"]["thesis_id"] == "th_nvda_x"
    journal = read_journal(tmp_path / "journal", "paper")
    assert journal[-1]["status"] == "submitted"
    assert journal[-1]["broker_order_id"] == "ord-1"


def test_unknown_mode_rejected(tmp_path):
    with pytest.raises(ValueError):
        _cfg(tmp_path, mode="yolo")


def test_live_mode_requires_confirmation(tmp_path):
    broker = FakeBroker()
    with pytest.raises(SafetyRefusal, match="confirm"):
        execute(
            _doc(_signal()),
            config=_cfg(tmp_path, mode="live"),
            broker=broker,
            recorder=FakeRecorder(),
            circuit_breaker=_breaker(),
            now=NOW,
            confirm=lambda ready: False,
        )
    assert broker.submitted == []


@pytest.mark.parametrize(
    "env,ok",
    [
        ({}, False),
        ({"ORDER_EXECUTOR_ALLOW_LIVE": "I_ACCEPT_REAL_MONEY_RISK"}, False),
        ({"ALPACA_PAPER": "false"}, False),
        (
            {"ORDER_EXECUTOR_ALLOW_LIVE": "yes", "ALPACA_PAPER": "false"},
            False,
        ),
        (
            {"ORDER_EXECUTOR_ALLOW_LIVE": "I_ACCEPT_REAL_MONEY_RISK", "ALPACA_PAPER": "false"},
            True,
        ),
    ],
)
def test_live_unlock_needs_env_token_and_paper_false(env, ok):
    assert live_mode_unlocked(env) is ok


# --- safety refusals --------------------------------------------------------


def test_kill_switch_refuses_everything(tmp_path):
    (tmp_path / "KILL_SWITCH").write_text("stop", encoding="utf-8")
    broker = FakeBroker()
    with pytest.raises(SafetyRefusal, match="kill switch"):
        _run(tmp_path, _doc(_signal()), broker=broker)
    assert broker.submitted == []


def test_kill_switch_also_blocks_dry_run(tmp_path):
    (tmp_path / "KILL_SWITCH").write_text("", encoding="utf-8")
    with pytest.raises(SafetyRefusal):
        _run(tmp_path, _doc(_signal()), mode="dry-run")


def test_kill_switch_appearing_midway_stops_remaining(tmp_path):
    kill = tmp_path / "KILL_SWITCH"

    class TrippingBroker(FakeBroker):
        def submit_order(self, payload):
            out = super().submit_order(payload)
            kill.write_text("tripped", encoding="utf-8")
            return out

    broker = TrippingBroker()
    report = _run(tmp_path, _doc(_signal("NVDA"), _signal("AMD")), broker=broker)
    assert _statuses(report) == {"NVDA": "submitted", "AMD": "halted_kill_switch"}
    assert len(broker.submitted) == 1


def test_signal_file_with_trading_not_allowed_is_refused(tmp_path):
    with pytest.raises(SafetyRefusal, match="trading_allowed"):
        _run(tmp_path, _doc(_signal(), trading_allowed=False))


@pytest.mark.parametrize(
    "breaker",
    [
        _breaker("HALTED"),
        _breaker("COOLDOWN"),
        _breaker(as_of_date="2026-12-16"),  # stale decision
        {"schema_version": "1.0"},
    ],
)
def test_circuit_breaker_must_allow_and_be_fresh(tmp_path, breaker):
    broker = FakeBroker()
    with pytest.raises(SafetyRefusal, match="circuit breaker"):
        _run(tmp_path, _doc(_signal()), broker=broker, breaker=breaker)
    assert broker.submitted == []


def test_missing_circuit_breaker_refused_outside_dry_run(tmp_path):
    with pytest.raises(SafetyRefusal, match="circuit breaker"):
        execute(
            _doc(_signal()),
            config=_cfg(tmp_path),
            broker=FakeBroker(),
            recorder=FakeRecorder(),
            circuit_breaker=None,
            now=NOW,
            confirm=lambda r: True,
        )


@pytest.mark.parametrize(
    "broker",
    [FakeBroker(account_status="ACCOUNT_CLOSED"), FakeBroker(trading_blocked=True)],
)
def test_blocked_account_refused(tmp_path, broker):
    with pytest.raises(SafetyRefusal, match="account"):
        _run(tmp_path, _doc(_signal()), broker=broker)


def test_wrong_schema_is_value_error(tmp_path):
    doc = _doc(_signal())
    doc["schema_version"] = "9"
    with pytest.raises(ValueError):
        _run(tmp_path, doc)


# --- per-signal limits ------------------------------------------------------


def test_risk_limit_uses_smaller_of_broker_equity_and_signal_account(tmp_path):
    # Broker equity fell to 40k: 492.80 risk is 1.23% > 1% limit
    report = _run(tmp_path, _doc(_signal()), broker=FakeBroker(equity="40000"))
    assert _statuses(report) == {"NVDA": "blocked"}
    assert "risk" in report["results"][0]["reasons"][0]


def test_position_limit(tmp_path):
    report = _run(tmp_path, _doc(_signal()), max_position_pct=5.0)
    assert _statuses(report) == {"NVDA": "blocked"}
    assert "position" in report["results"][0]["reasons"][0]


def test_total_risk_limit_across_run(tmp_path):
    sigs = [_signal(s, signal_id=f"sig_{s.lower()}_20261217_00000000") for s in "ABCD"]
    # each signal risks 0.49%: A 0.49, B 0.99, C would make 1.48 > 1.2
    report = _run(tmp_path, _doc(*sigs), max_total_risk_pct=1.2)
    st = _statuses(report)
    assert [st[s] for s in "ABCD"] == ["submitted", "submitted", "blocked", "blocked"]


def test_max_orders_per_run(tmp_path):
    sigs = [_signal(s, signal_id=f"sig_{s.lower()}_20261217_00000000") for s in "ABC"]
    report = _run(tmp_path, _doc(*sigs), max_orders=2)
    assert list(_statuses(report).values()) == ["submitted", "submitted", "blocked"]


@pytest.mark.parametrize(
    "over",
    [
        {"qty": 10.5},
        {"qty": 0},
        {"qty": True},
        {"stop_loss": 125.0},
        {"take_profit": 120.0},
        {"entry_limit": 0.9, "entry_trigger": 0.85, "stop_loss": 0.5, "take_profit": 1.2},
        {"action": "SELL"},
        {"signal_id": ""},
        {"entry_trigger": float("inf")},
    ],
)
def test_invalid_signal_blocked(tmp_path, over):
    broker = FakeBroker()
    report = _run(tmp_path, _doc(_signal(**over)), broker=broker)
    assert report["results"][0]["status"] == "blocked"
    assert broker.submitted == []


def test_duplicate_symbols_in_one_file_only_first_sent(tmp_path):
    a = _signal("NVDA")
    b = _signal("NVDA", signal_id="sig_nvda_20261217_ffffffff", qty=10)
    broker = FakeBroker()
    report = _run(tmp_path, _doc(a, b), broker=broker)
    assert [r["status"] for r in report["results"]] == ["submitted", "blocked"]
    assert len(broker.submitted) == 1


# --- session / market hours -------------------------------------------------


def test_stale_signal_blocked(tmp_path):
    report = _run(tmp_path, _doc(_signal(valid_for_session="2026-12-16")))
    assert _statuses(report) == {"NVDA": "blocked"}
    assert "session" in report["results"][0]["reasons"][0]


def test_closed_market_next_session_must_match(tmp_path):
    # Market closed, next open is 12-18 but the signal is for 12-17 -> blocked
    broker = FakeBroker(is_open=False, next_open="2026-12-18T09:30:00-05:00")
    report = _run(tmp_path, _doc(_signal()), broker=broker)
    assert _statuses(report) == {"NVDA": "blocked"}


def test_closed_market_queue_for_matching_next_session(tmp_path):
    early = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)  # 07:00 ET pre-market
    broker = FakeBroker(is_open=False, next_open="2026-12-17T09:30:00-05:00")
    report = execute(
        _doc(_signal()),
        config=_cfg(tmp_path),
        broker=broker,
        recorder=FakeRecorder(),
        circuit_breaker=_breaker(),
        now=early,
        confirm=lambda r: True,
    )
    assert _statuses(report) == {"NVDA": "submitted"}


def test_require_open_blocks_when_closed(tmp_path):
    broker = FakeBroker(is_open=False, next_open="2026-12-17T09:30:00-05:00")
    report = _run(tmp_path, _doc(_signal()), broker=broker, require_open=True)
    assert _statuses(report) == {"NVDA": "blocked"}


# --- idempotency / exposure -------------------------------------------------


def test_second_run_does_not_resubmit(tmp_path):
    broker = FakeBroker()
    _run(tmp_path, _doc(_signal()), broker=broker)
    report = _run(tmp_path, _doc(_signal()), broker=broker)
    assert _statuses(report) == {"NVDA": "skipped_duplicate"}
    assert len(broker.submitted) == 1


def test_broker_side_duplicate_detected_without_journal(tmp_path):
    broker = FakeBroker(existing_client_ids={"sig_nvda_20261217_abcd1234"})
    report = _run(tmp_path, _doc(_signal()), broker=broker)
    assert _statuses(report) == {"NVDA": "skipped_duplicate"}
    assert broker.submitted == []


def test_existing_position_or_open_order_skipped(tmp_path):
    broker = FakeBroker(positions={"NVDA"}, open_order_symbols={"AMD"})
    report = _run(
        tmp_path,
        _doc(_signal("NVDA"), _signal("AMD", signal_id="sig_amd_20261217_00000000")),
        broker=broker,
    )
    assert _statuses(report) == {
        "NVDA": "skipped_existing_exposure",
        "AMD": "skipped_existing_exposure",
    }
    assert broker.submitted == []


# --- errors -----------------------------------------------------------------


def test_broker_error_is_reported_and_others_continue(tmp_path):
    broker = FakeBroker(fail_symbols={"NVDA"})
    report = _run(
        tmp_path,
        _doc(_signal("NVDA"), _signal("AMD", signal_id="sig_amd_20261217_00000000")),
        broker=broker,
    )
    assert _statuses(report) == {"NVDA": "error", "AMD": "submitted"}
    assert "insufficient" in report["results"][0]["reasons"][0]
    assert report["summary"]["errors"] == 1


def test_memory_failure_does_not_hide_submitted_order(tmp_path):
    report = _run(tmp_path, _doc(_signal()), recorder=FakeRecorder(fail=True))
    res = report["results"][0]
    assert res["status"] == "submitted"
    assert "thesis store locked" in res["memory"]["error"]
    assert report["summary"]["memory_errors"] == 1


# --- env file ---------------------------------------------------------------


def test_load_env_file_does_not_override_and_strips_quotes(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text(
        "# comment\nALPACA_API_KEY='abc'\nALPACA_SECRET_KEY=\nEXISTING=new\n",
        encoding="utf-8",
    )
    env = {"EXISTING": "old"}
    loaded = load_env_file(p, env)
    assert env["ALPACA_API_KEY"] == "abc"
    assert "ALPACA_SECRET_KEY" not in env
    assert env["EXISTING"] == "old"
    assert loaded == ["ALPACA_API_KEY"]


# --- CLI --------------------------------------------------------------------


def _write(tmp_path, name, data):
    p = tmp_path / name
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def test_cli_dry_run_writes_report(tmp_path, capsys):
    sig = _write(tmp_path, "signals.json", _doc(_signal()))
    rc = main(
        [
            "--signals",
            str(sig),
            "--state-dir",
            str(tmp_path / "state"),
            "--output-dir",
            str(tmp_path / "reports"),
            "--now",
            "2026-12-17T10:00:00-05:00",
        ]
    )
    assert rc == 0
    files = list((tmp_path / "reports").glob("order_execution_*.json"))
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["mode"] == "dry-run"
    assert data["results"][0]["status"] == "dry_run"
    assert "DRY-RUN" in capsys.readouterr().out


def test_cli_kill_switch_exit_3(tmp_path):
    sig = _write(tmp_path, "signals.json", _doc(_signal()))
    state = tmp_path / "state"
    (state / "order-executor").mkdir(parents=True)
    (state / "order-executor" / "KILL_SWITCH").write_text("", encoding="utf-8")
    rc = main(
        [
            "--signals",
            str(sig),
            "--state-dir",
            str(state),
            "--output-dir",
            str(tmp_path / "reports"),
        ]
    )
    assert rc == 3


def test_cli_live_without_unlock_exit_3(tmp_path, monkeypatch):
    monkeypatch.delenv("ORDER_EXECUTOR_ALLOW_LIVE", raising=False)
    sig = _write(tmp_path, "signals.json", _doc(_signal()))
    rc = main(
        [
            "--signals",
            str(sig),
            "--mode",
            "live",
            "--state-dir",
            str(tmp_path / "state"),
            "--output-dir",
            str(tmp_path / "reports"),
        ]
    )
    assert rc == 3


def test_cli_paper_refuses_when_alpaca_paper_false(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPACA_PAPER", "false")
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    sig = _write(tmp_path, "signals.json", _doc(_signal()))
    cb = _write(tmp_path, "cb.json", _breaker())
    rc = main(
        [
            "--signals",
            str(sig),
            "--mode",
            "paper",
            "--circuit-breaker",
            str(cb),
            "--state-dir",
            str(tmp_path / "state"),
            "--output-dir",
            str(tmp_path / "reports"),
        ]
    )
    assert rc == 3


def test_missing_tzdata_zone_exits_2(tmp_path, monkeypatch, capsys):
    """Absence path for the optional tzdata dependency: exit 2 with a requirements hint."""
    import zoneinfo

    def _no_zone(_name):
        raise zoneinfo.ZoneInfoNotFoundError("no tz db")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", _no_zone)
    sig = _write(tmp_path, "signals.json", _doc(_signal()))
    rc = main(
        [
            "--signals",
            str(sig),
            "--state-dir",
            str(tmp_path / "state"),
            "--output-dir",
            str(tmp_path / "reports"),
            "--now",
            "2026-12-17T10:00:00-05:00",
        ]
    )
    assert rc == 2
    assert "requirements.txt" in capsys.readouterr().err


def test_cli_missing_signals_file_exit_1(tmp_path):
    rc = main(["--signals", str(tmp_path / "nope.json"), "--output-dir", str(tmp_path)])
    assert rc == 1
