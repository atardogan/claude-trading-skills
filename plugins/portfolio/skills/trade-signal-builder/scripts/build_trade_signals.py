#!/usr/bin/env python3
"""Trade Signal Builder - turn a breakout trade plan into a gated BUY signal list.

Reads a breakout-trade-planner JSON plan, the drawdown-circuit-breaker decision
and (optionally) the pre-trade-discipline-gate decision, re-validates every
actionable order, and writes machine-readable signals plus a short summary.

Signals are the mechanical output of the user's configured rules. They are not
investment advice, and this script never contacts a broker.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import re
import sys
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any

try:  # optional: bundled IANA zone data (needed on Windows, where no system database exists)
    import tzdata  # noqa: F401
except ImportError:  # degraded path: rely on the operating system's zone database
    tzdata = None

SCHEMA_VERSION = "1.0"
ACCEPTED_PLAN_VERSIONS = {"1.0"}
DISCLAIMER = (
    "Signals are the mechanical output of user-configured rules. They are not investment advice."
)
ALLOWED_BREAKER_STATE = "TRADING_ALLOWED"
GATE_PASS = "GO"
ET_NAME = "America/New_York"


class DependencyMissingError(RuntimeError):
    """Raised when the IANA time-zone database is unavailable."""


def _et_zone():
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        return ZoneInfo(ET_NAME)
    except ZoneInfoNotFoundError as exc:  # Windows without the tzdata package
        raise DependencyMissingError(
            "time-zone data for America/New_York not found; install "
            "skills/trade-signal-builder/requirements.txt (tzdata)"
        ) from exc


# --- input loading ----------------------------------------------------------


def load_json_artifact(path: str | Path, label: str) -> dict[str, Any]:
    """Load a JSON object from *path*; raise ValueError with a clear message otherwise."""
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"{label} file not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} file is not valid JSON: {p} ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} file must contain a JSON object: {p}")
    return data


def _validate_plan(plan: dict[str, Any]) -> float:
    version = plan.get("schema_version")
    if version not in ACCEPTED_PLAN_VERSIONS:
        raise ValueError(
            f"Unsupported plan schema_version {version!r} (expected {ACCEPTED_PLAN_VERSIONS})"
        )
    account_size = (plan.get("parameters") or {}).get("account_size")
    if not _is_finite_number(account_size) or account_size <= 0:
        raise ValueError("Plan parameters.account_size must be a positive number")
    if not isinstance(plan.get("actionable_orders", []), list):
        raise ValueError("Plan actionable_orders must be a list")
    return float(account_size)


# --- numeric helpers --------------------------------------------------------


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _as_int_qty(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


# --- per-order checks -------------------------------------------------------


def _extract_prices(order: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Return normalized order fields, or (None, reason) when they are unusable."""
    tp = order.get("trade_plan")
    if not isinstance(tp, dict):
        return None, "missing trade_plan"
    fields = {
        "entry_trigger": tp.get("signal_entry"),
        "entry_limit": tp.get("worst_entry"),
        "stop_loss": tp.get("stop_loss_price"),
        "take_profit": tp.get("target_price"),
    }
    for name, value in fields.items():
        if not _is_finite_number(value) or value <= 0:
            return None, f"invalid price: {name}={value!r}"
    qty = _as_int_qty(tp.get("shares"))
    if qty is None or qty <= 0:
        return None, f"invalid qty: shares={tp.get('shares')!r} (whole positive shares only)"
    if not (
        fields["stop_loss"] < fields["entry_trigger"] <= fields["entry_limit"]
        and fields["entry_limit"] < fields["take_profit"]
    ):
        return None, (
            "invalid price order: need stop < entry trigger <= entry limit < target "
            f"(got {fields['stop_loss']} / {fields['entry_trigger']} / "
            f"{fields['entry_limit']} / {fields['take_profit']})"
        )
    fields = {k: round(float(v), 2) for k, v in fields.items()}
    fields["qty"] = qty
    reported_risk = tp.get("risk_dollars")
    reported_value = tp.get("position_value")
    computed_risk = qty * (fields["entry_limit"] - fields["stop_loss"])
    computed_value = qty * fields["entry_limit"]
    # Conservative: use the larger of the planner's figure and our recomputation.
    fields["risk_dollars"] = round(
        max(computed_risk, reported_risk if _is_finite_number(reported_risk) else 0.0), 2
    )
    fields["position_value"] = round(
        max(computed_value, reported_value if _is_finite_number(reported_value) else 0.0), 2
    )
    fields["risk_per_share"] = round(fields["entry_limit"] - fields["stop_loss"], 2)
    return fields, None


def _session_date(order: dict[str, Any]) -> date | None:
    raw = order.get("plan_valid_for_session")
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def _signal_id(symbol: str, session: date, f: dict[str, Any]) -> str:
    key = "|".join(
        str(x)
        for x in (
            symbol,
            session.isoformat(),
            f"{f['entry_trigger']:.2f}",
            f"{f['entry_limit']:.2f}",
            f"{f['stop_loss']:.2f}",
            f"{f['take_profit']:.2f}",
            f["qty"],
        )
    )
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9]+", "-", symbol.lower()).strip("-")[:12] or "sym"
    return f"sig_{slug}_{session.strftime('%Y%m%d')}_{digest}"


def _gate_lookup(discipline_gate: dict[str, Any] | None) -> dict[str, str]:
    if discipline_gate is None:
        return {}
    lookup: dict[str, str] = {}
    for row in discipline_gate.get("candidate_results") or []:
        if isinstance(row, dict) and isinstance(row.get("symbol"), str):
            sym = row["symbol"].strip().upper()
            # If a symbol appears twice, the stricter (non-GO) result wins.
            if lookup.get(sym, GATE_PASS) == GATE_PASS:
                lookup[sym] = str(row.get("decision"))
    return lookup


def _check_order(
    order: dict[str, Any],
    *,
    account_size: float,
    as_of_et_date: date,
    max_risk_pct_per_trade: float,
    max_position_pct: float,
    gate_decisions: dict[str, str] | None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Return (signal fields, []) when the order passes, else (None, reasons)."""
    fields, reason = _extract_prices(order)
    if fields is None:
        return None, [reason or "invalid order"]

    session = _session_date(order)
    if session is None:
        return None, ["missing or invalid plan_valid_for_session"]
    if session < as_of_et_date:
        return None, [f"stale plan: valid for {session.isoformat()}, now {as_of_et_date}"]

    risk_pct = fields["risk_dollars"] / account_size * 100
    if risk_pct > max_risk_pct_per_trade:
        return None, [
            f"risk {risk_pct:.2f}% of account exceeds per-trade limit {max_risk_pct_per_trade}%"
        ]
    position_pct = fields["position_value"] / account_size * 100
    if position_pct > max_position_pct:
        return None, [
            f"position value {position_pct:.2f}% of account exceeds max position "
            f"{max_position_pct}%"
        ]

    if gate_decisions is not None:
        symbol = str(order.get("symbol", "")).strip().upper()
        decision = gate_decisions.get(symbol)
        if decision is None:
            return None, ["not checked by pre-trade discipline gate"]
        if decision != GATE_PASS:
            return None, [f"pre-trade discipline gate decision {decision}"]

    fields["risk_pct_of_account"] = round(risk_pct, 2)
    fields["valid_for_session"] = session.isoformat()
    fields["_session"] = session
    return fields, []


# --- main builder -----------------------------------------------------------


def _breaker_state(breaker: dict[str, Any]) -> tuple[str | None, list[str]]:
    rec = breaker.get("recommendation")
    if rec == ALLOWED_BREAKER_STATE:
        return rec, []
    if rec is None:
        return None, ["circuit breaker decision has no recommendation: no new entries"]
    return str(rec), [f"circuit breaker recommendation {rec}: no new entries"]


def build_signals(
    plan: dict[str, Any],
    circuit_breaker: dict[str, Any],
    *,
    discipline_gate: dict[str, Any] | None = None,
    as_of: datetime,
    max_risk_pct_per_trade: float = 1.0,
    max_position_pct: float = 10.0,
    source_paths: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Combine plan + account gates into a gated signal list (pure function)."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    plan = copy.deepcopy(plan)
    account_size = _validate_plan(plan)
    as_of_et = as_of.astimezone(_et_zone())

    breaker_rec, breaker_reasons = _breaker_state(circuit_breaker)
    trading_allowed = not breaker_reasons
    gate_decisions = _gate_lookup(discipline_gate) if discipline_gate is not None else None

    warnings: list[str] = []
    if discipline_gate is None:
        warnings.append("pre-trade discipline gate not provided; signals were not checklist-gated")
    if circuit_breaker.get("data_quality") not in (None, "OK", "EMPTY_STATE"):
        warnings.append(f"circuit breaker data_quality={circuit_breaker.get('data_quality')}")

    signals: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    seen: set[str] = set()

    for order in plan.get("actionable_orders") or []:
        if not isinstance(order, dict):
            blocked.append({"symbol": "UNKNOWN", "reasons": ["order entry is not an object"]})
            continue
        symbol = str(order.get("symbol", "")).strip().upper()
        if not symbol:
            blocked.append({"symbol": "UNKNOWN", "reasons": ["order has no symbol"]})
            continue
        if symbol in seen:
            blocked.append({"symbol": symbol, "reasons": ["duplicate symbol in plan"]})
            continue
        seen.add(symbol)

        if not trading_allowed:
            blocked.append({"symbol": symbol, "reasons": list(breaker_reasons)})
            continue

        fields, reasons = _check_order(
            order,
            account_size=account_size,
            as_of_et_date=as_of_et.date(),
            max_risk_pct_per_trade=max_risk_pct_per_trade,
            max_position_pct=max_position_pct,
            gate_decisions=gate_decisions,
        )
        if fields is None:
            blocked.append({"symbol": symbol, "reasons": reasons})
            continue

        session = fields.pop("_session")
        signals.append(
            {
                "signal_id": _signal_id(symbol, session, fields),
                "action": "BUY",
                "symbol": symbol,
                "entry_type": "stop_limit",
                **fields,
                "source": {
                    "decision_code": order.get("decision_code"),
                    "rating_band": order.get("rating_band"),
                    "composite_score": order.get("composite_score"),
                    "sector": order.get("sector"),
                },
            }
        )

    for item in plan.get("revalidation") or []:
        sym = str((item or {}).get("symbol", "UNKNOWN")).strip().upper()
        blocked.append(
            {"symbol": sym, "reasons": ["breakout already triggered: requires live revalidation"]}
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "skill": "trade-signal-builder",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "as_of": as_of.isoformat(timespec="seconds"),
        "disclaimer": DISCLAIMER,
        "account_size": account_size,
        "limits": {
            "max_risk_pct_per_trade": max_risk_pct_per_trade,
            "max_position_pct": max_position_pct,
        },
        "gate": {
            "circuit_breaker": breaker_rec,
            "circuit_breaker_data_quality": circuit_breaker.get("data_quality"),
            "discipline_gate": (discipline_gate or {}).get("overall_decision")
            if discipline_gate is not None
            else None,
        },
        "trading_allowed": trading_allowed,
        "summary": {
            "signal_count": len(signals),
            "blocked_count": len(blocked),
            "total_risk_dollars": round(sum(s["risk_dollars"] for s in signals), 2),
            "total_risk_pct": round(sum(s["risk_pct_of_account"] for s in signals), 2),
        },
        "signals": signals,
        "blocked": blocked,
        "warnings": warnings,
        "inputs": source_paths or {},
    }


# --- output -----------------------------------------------------------------


def format_signal_line(sig: dict[str, Any]) -> str:
    return (
        f"{sig['action']} {sig['symbol']}: entry above {sig['entry_trigger']:.2f} "
        f"(limit {sig['entry_limit']:.2f}), stop {sig['stop_loss']:.2f}, "
        f"target {sig['take_profit']:.2f}, {sig['qty']} shares"
    )


def generate_markdown(result: dict[str, Any]) -> str:
    gate = result["gate"]
    lines = [
        "# Trade Signals",
        f"**As of:** {result['as_of']}  ",
        f"**Circuit breaker:** {gate['circuit_breaker']} | "
        f"**Discipline gate:** {gate['discipline_gate'] or 'not provided'} | "
        f"**Trading allowed:** {'yes' if result['trading_allowed'] else 'NO'}",
        "",
        f"> {result['disclaimer']}",
        "",
        f"## Signals ({result['summary']['signal_count']})",
        "",
    ]
    if result["signals"]:
        for sig in result["signals"]:
            lines.append(
                f"- {format_signal_line(sig)} | risk ${sig['risk_dollars']:,.2f} "
                f"({sig['risk_pct_of_account']:.2f}%) | valid {sig['valid_for_session']} "
                f"| `{sig['signal_id']}`"
            )
        lines.append("")
        lines.append(
            f"Total risk: ${result['summary']['total_risk_dollars']:,.2f} "
            f"({result['summary']['total_risk_pct']:.2f}%)"
        )
    else:
        lines.append("No signals.")
    lines.append("")
    if result["blocked"]:
        lines.append(f"## Blocked ({len(result['blocked'])})")
        lines.append("")
        for b in result["blocked"]:
            lines.append(f"- {b['symbol']}: {'; '.join(b['reasons'])}")
        lines.append("")
    if result["warnings"]:
        lines.append("## Warnings")
        lines.append("")
        lines.extend(f"- {w}" for w in result["warnings"])
        lines.append("")
    return "\n".join(lines)


def _parse_as_of(value: str | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    text = value.strip()
    if len(text) == 10:
        return datetime.combine(date.fromisoformat(text), time.min, tzinfo=_et_zone())
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("--as-of must be YYYY-MM-DD or carry a UTC offset")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build gated BUY signals from a breakout trade plan (no broker calls)"
    )
    parser.add_argument("--plan", required=True, help="breakout-trade-planner JSON")
    parser.add_argument(
        "--circuit-breaker", required=True, help="drawdown-circuit-breaker decision JSON"
    )
    parser.add_argument("--discipline-gate", help="pre-trade-discipline-gate decision JSON")
    parser.add_argument("--as-of", help="YYYY-MM-DD (00:00 ET) or offset-bearing ISO-8601")
    parser.add_argument("--max-risk-pct-per-trade", type=float, default=1.0)
    parser.add_argument("--max-position-pct", type=float, default=10.0)
    parser.add_argument("--output-dir", default="reports/")
    parser.add_argument("--json-only", action="store_true")
    args = parser.parse_args(argv)

    try:
        as_of = _parse_as_of(args.as_of)
        plan = load_json_artifact(args.plan, "plan")
        breaker = load_json_artifact(args.circuit_breaker, "circuit breaker")
        gate = (
            load_json_artifact(args.discipline_gate, "discipline gate")
            if args.discipline_gate
            else None
        )
        result = build_signals(
            plan,
            breaker,
            discipline_gate=gate,
            as_of=as_of,
            max_risk_pct_per_trade=args.max_risk_pct_per_trade,
            max_position_pct=args.max_position_pct,
            source_paths={
                "plan": args.plan,
                "circuit_breaker": args.circuit_breaker,
                "discipline_gate": args.discipline_gate,
            },
        )
    except DependencyMissingError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = as_of.astimezone(_et_zone()).strftime("%Y-%m-%d_%H%M%S")
    json_path = out_dir / f"trade_signals_{stamp}.json"
    json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"JSON signals saved to: {json_path}")
    if not args.json_only:
        md_path = out_dir / f"trade_signals_{stamp}.md"
        md_path.write_text(generate_markdown(result), encoding="utf-8")
        print(f"Markdown summary saved to: {md_path}")
    for sig in result["signals"]:
        print(format_signal_line(sig))
    print(
        f"Signals: {result['summary']['signal_count']} | "
        f"Blocked: {result['summary']['blocked_count']} | "
        f"Trading allowed: {result['trading_allowed']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
