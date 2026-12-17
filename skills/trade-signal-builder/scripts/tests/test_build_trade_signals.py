"""Tests for build_trade_signals.py (trade-signal-builder)."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone

import pytest
from build_trade_signals import (
    DISCLAIMER,
    build_signals,
    format_signal_line,
    load_json_artifact,
    main,
)

AS_OF = datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc)  # 09:00 ET, session 2026-12-17


def _actionable(symbol="NVDA", **trade_overrides):
    trade_plan = {
        "signal_entry": 120.62,
        "worst_entry": 122.90,
        "stop_loss_price": 115.20,
        "risk_per_share": 7.70,
        "risk_pct_signal": 4.5,
        "risk_pct_worst": 6.27,
        "target_price": 138.30,
        "reward_risk_ratio": 2.0,
        "shares": 64,
        "position_value": 7865.60,
        "risk_dollars": 492.80,
        "cumulative_risk_pct": 0.49,
        "binding_constraint": "risk",
    }
    trade_plan.update(trade_overrides)
    return {
        "symbol": symbol,
        "company_name": f"{symbol} Corp",
        "sector": "Technology",
        "composite_score": 82.5,
        "rating_band": "strong",
        "execution_state": "Pre-breakout",
        "plan_type": "pending_breakout",
        "decision_code": "ACTIONABLE_PREBREAKOUT",
        "plan_valid_for_session": "2026-12-17",
        "trade_plan": trade_plan,
    }


def _plan(*orders, revalidation=None, account_size=100000.0):
    return {
        "schema_version": "1.0",
        "generated_at": "2026-12-17T13:30:00+00:00",
        "parameters": {"account_size": account_size, "base_risk_pct": 0.5},
        "actionable_orders": list(orders),
        "revalidation": revalidation or [],
        "watchlist": [],
        "rejected": [],
    }


def _breaker(recommendation="TRADING_ALLOWED", data_quality="OK"):
    return {
        "schema_version": "1.0",
        "as_of_date": "2026-12-17",
        "recommendation": recommendation,
        "triggered_rules": [] if recommendation == "TRADING_ALLOWED" else [{"rule": "x"}],
        "data_quality": data_quality,
    }


def _gate(**decisions):
    return {
        "schema_version": "1.0",
        "overall_decision": "GO" if all(d == "GO" for d in decisions.values()) else "NO_GO",
        "candidate_results": [
            {"symbol": sym, "decision": dec, "actionable": True, "reasons": []}
            for sym, dec in decisions.items()
        ],
    }


def _build(plan, breaker=None, gate=None, **kwargs):
    kwargs.setdefault("as_of", AS_OF)
    kwargs.setdefault("max_risk_pct_per_trade", 1.0)
    return build_signals(
        plan,
        breaker if breaker is not None else _breaker(),
        discipline_gate=gate,
        **kwargs,
    )


# --- happy path -------------------------------------------------------------


def test_actionable_order_becomes_buy_signal():
    out = _build(_plan(_actionable()))

    assert out["trading_allowed"] is True
    assert len(out["signals"]) == 1
    sig = out["signals"][0]
    assert sig["action"] == "BUY"
    assert sig["symbol"] == "NVDA"
    assert sig["entry_type"] == "stop_limit"
    assert sig["entry_trigger"] == 120.62
    assert sig["entry_limit"] == 122.90
    assert sig["stop_loss"] == 115.20
    assert sig["take_profit"] == 138.30
    assert sig["qty"] == 64
    assert sig["risk_dollars"] == 492.80
    assert sig["risk_pct_of_account"] == pytest.approx(0.49, abs=0.01)
    assert sig["valid_for_session"] == "2026-12-17"
    assert out["blocked"] == []


def test_output_carries_disclaimer_and_schema():
    out = _build(_plan(_actionable()))
    assert out["schema_version"] == "1.0"
    assert out["disclaimer"] == DISCLAIMER
    assert "not investment advice" in DISCLAIMER.lower()


def test_signal_id_is_deterministic_and_sensitive_to_order_fields():
    a = _build(_plan(_actionable()))["signals"][0]["signal_id"]
    b = _build(_plan(_actionable()))["signals"][0]["signal_id"]
    c = _build(_plan(_actionable(shares=65)))["signals"][0]["signal_id"]
    assert a == b
    assert a != c
    assert a.startswith("sig_nvda_20261217_")
    assert len(a) <= 48  # fits a broker client_order_id


def test_format_signal_line():
    sig = _build(_plan(_actionable()))["signals"][0]
    line = format_signal_line(sig)
    assert line == (
        "BUY NVDA: entry above 120.62 (limit 122.90), stop 115.20, target 138.30, 64 shares"
    )


# --- account gate -----------------------------------------------------------


@pytest.mark.parametrize("rec", ["COOLDOWN", "HALTED"])
def test_circuit_breaker_stop_blocks_all_signals(rec):
    out = _build(_plan(_actionable("NVDA"), _actionable("AMD")), breaker=_breaker(rec))
    assert out["trading_allowed"] is False
    assert out["signals"] == []
    assert {b["symbol"] for b in out["blocked"]} == {"NVDA", "AMD"}
    assert all(any(rec in r for r in b["reasons"]) for b in out["blocked"])


def test_unknown_circuit_breaker_recommendation_fails_closed():
    out = _build(_plan(_actionable()), breaker=_breaker("SOMETHING_NEW"))
    assert out["trading_allowed"] is False
    assert out["signals"] == []


def test_circuit_breaker_without_recommendation_fails_closed():
    breaker = _breaker()
    del breaker["recommendation"]
    out = _build(_plan(_actionable()), breaker=breaker)
    assert out["trading_allowed"] is False
    assert out["signals"] == []


# --- per-candidate checks ---------------------------------------------------


def test_revalidation_candidates_are_blocked_not_signalled():
    reval = {"symbol": "TSLA", "plan_type": "late_breakout_revalidation", "pivot": 300.0}
    out = _build(_plan(_actionable(), revalidation=[reval]))
    assert [s["symbol"] for s in out["signals"]] == ["NVDA"]
    blocked = {b["symbol"]: b for b in out["blocked"]}
    assert "requires live revalidation" in blocked["TSLA"]["reasons"][0]


def test_risk_above_per_trade_limit_is_blocked():
    big = _actionable(risk_dollars=1500.0)  # 1.5% of 100k
    out = _build(_plan(big), max_risk_pct_per_trade=1.0)
    assert out["signals"] == []
    assert "risk" in out["blocked"][0]["reasons"][0]


def test_position_above_max_position_pct_is_blocked():
    big = _actionable(position_value=30000.0)
    out = _build(_plan(big), max_position_pct=25.0)
    assert out["signals"] == []
    assert "position" in out["blocked"][0]["reasons"][0]


@pytest.mark.parametrize(
    "overrides",
    [
        {"stop_loss_price": 121.0},  # stop above trigger
        {"worst_entry": 119.0},  # limit below trigger
        {"target_price": 122.0},  # target below limit
        {"shares": 0},
        {"shares": 10.5},
        {"signal_entry": None},
        {"stop_loss_price": float("nan")},
    ],
)
def test_invalid_prices_or_qty_are_blocked(overrides):
    out = _build(_plan(_actionable(**overrides)))
    assert out["signals"] == []
    assert out["blocked"][0]["symbol"] == "NVDA"


def test_stale_plan_is_blocked():
    order = _actionable()
    order["plan_valid_for_session"] = "2026-12-16"
    out = _build(_plan(order))
    assert out["signals"] == []
    assert "stale" in out["blocked"][0]["reasons"][0]


def test_plan_for_next_session_is_kept():
    order = _actionable()
    order["plan_valid_for_session"] = "2026-12-18"
    out = _build(_plan(order))
    assert len(out["signals"]) == 1


def test_duplicate_symbol_keeps_first_and_blocks_rest():
    out = _build(_plan(_actionable("NVDA"), _actionable("NVDA", shares=10)))
    assert len(out["signals"]) == 1
    assert out["signals"][0]["qty"] == 64
    assert "duplicate" in out["blocked"][0]["reasons"][0]


# --- discipline gate --------------------------------------------------------


def test_discipline_gate_go_keeps_signal():
    out = _build(_plan(_actionable()), gate=_gate(NVDA="GO"))
    assert len(out["signals"]) == 1
    assert out["gate"]["discipline_gate"] == "GO"


def test_discipline_gate_no_go_blocks_symbol():
    out = _build(_plan(_actionable("NVDA"), _actionable("AMD")), gate=_gate(NVDA="GO", AMD="NO_GO"))
    assert [s["symbol"] for s in out["signals"]] == ["NVDA"]
    assert out["blocked"][0]["symbol"] == "AMD"
    assert "NO_GO" in out["blocked"][0]["reasons"][0]


def test_symbol_missing_from_discipline_gate_is_blocked():
    out = _build(_plan(_actionable("NVDA"), _actionable("AMD")), gate=_gate(NVDA="GO"))
    assert [s["symbol"] for s in out["signals"]] == ["NVDA"]
    assert "not checked" in out["blocked"][0]["reasons"][0]


def test_missing_discipline_gate_adds_warning():
    out = _build(_plan(_actionable()))
    assert out["gate"]["discipline_gate"] is None
    assert any("discipline" in w for w in out["warnings"])


# --- input validation -------------------------------------------------------


def test_wrong_plan_schema_raises():
    plan = _plan(_actionable())
    plan["schema_version"] = "2.0"
    with pytest.raises(ValueError, match="schema_version"):
        _build(plan)


def test_plan_without_account_size_raises():
    plan = _plan(_actionable())
    del plan["parameters"]["account_size"]
    with pytest.raises(ValueError, match="account_size"):
        _build(plan)


def test_build_does_not_mutate_inputs():
    plan = _plan(_actionable())
    before = copy.deepcopy(plan)
    _build(plan)
    assert plan == before


def test_load_json_artifact_rejects_non_object(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError):
        load_json_artifact(p, "plan")


# --- CLI --------------------------------------------------------------------


def _write(tmp_path, name, data):
    p = tmp_path / name
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def test_cli_writes_json_and_markdown(tmp_path):
    plan = _write(tmp_path, "plan.json", _plan(_actionable()))
    breaker = _write(tmp_path, "cb.json", _breaker())
    out_dir = tmp_path / "reports"
    rc = main(
        [
            "--plan",
            str(plan),
            "--circuit-breaker",
            str(breaker),
            "--as-of",
            "2026-12-17T09:00:00-05:00",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert rc == 0
    json_files = list(out_dir.glob("trade_signals_*.json"))
    md_files = list(out_dir.glob("trade_signals_*.md"))
    assert len(json_files) == 1 and len(md_files) == 1
    data = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert data["signals"][0]["symbol"] == "NVDA"
    md = md_files[0].read_text(encoding="utf-8")
    assert "BUY NVDA" in md
    assert "not investment advice" in md.lower()


def test_cli_missing_circuit_breaker_file_exits_1(tmp_path, capsys):
    plan = _write(tmp_path, "plan.json", _plan(_actionable()))
    rc = main(
        [
            "--plan",
            str(plan),
            "--circuit-breaker",
            str(tmp_path / "missing.json"),
            "--output-dir",
            str(tmp_path),
        ]
    )
    assert rc == 1
    assert "ERROR" in capsys.readouterr().err


def test_missing_zone_data_exits_2_with_requirements_hint(tmp_path, monkeypatch, capsys):
    """Absence path for the optional tzdata dependency."""
    import zoneinfo

    import build_trade_signals as mod

    def _no_zone(_name):
        raise zoneinfo.ZoneInfoNotFoundError("no tz db")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", _no_zone)
    plan = _write(tmp_path, "plan.json", _plan(_actionable()))
    breaker = _write(tmp_path, "cb.json", _breaker())
    rc = mod.main(
        [
            "--plan",
            str(plan),
            "--circuit-breaker",
            str(breaker),
            "--as-of",
            "2026-12-17T09:00:00-05:00",
            "--output-dir",
            str(tmp_path),
        ]
    )
    assert rc == 2
    assert "requirements.txt" in capsys.readouterr().err


def test_cli_rejects_naive_as_of(tmp_path):
    plan = _write(tmp_path, "plan.json", _plan(_actionable()))
    breaker = _write(tmp_path, "cb.json", _breaker())
    rc = main(
        [
            "--plan",
            str(plan),
            "--circuit-breaker",
            str(breaker),
            "--as-of",
            "2026-12-17T09:00:00",
            "--output-dir",
            str(tmp_path),
        ]
    )
    assert rc == 1
