#!/usr/bin/env python3
"""Order Executor - send trade-signal-builder signals to Alpaca as bracket orders.

Modes: dry-run (default, no network), paper, live. Live needs --mode live,
ORDER_EXECUTOR_ALLOW_LIVE=I_ACCEPT_REAL_MONEY_RISK, ALPACA_PAPER=false and a
typed confirmation on an interactive terminal.

Safety locks: kill-switch file, fresh circuit-breaker decision, per-trade risk,
position and per-run total-risk limits, max orders per run, whole shares,
session / market-clock check, idempotent client_order_id (journal + broker
lookup), skip symbols with an open position or open order, account status.
Every submitted order is journaled and recorded in trader-memory-core.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

try:  # optional: bundled IANA zone data (needed on Windows, where no system database exists)
    import tzdata  # noqa: F401
except ImportError:  # degraded path: rely on the operating system's zone database
    tzdata = None

MODES = ("dry-run", "paper", "live")
LIVE_ENV = "ORDER_EXECUTOR_ALLOW_LIVE"
LIVE_TOKEN = "I_ACCEPT_REAL_MONEY_RISK"
ACCEPTED_SIGNAL_VERSIONS = {"1.0"}
MIN_PRICE = 1.0
ET_NAME = "America/New_York"


class SafetyRefusal(RuntimeError):
    """A safety lock refused the whole run; nothing was sent."""


class DependencyMissingError(RuntimeError):
    pass


def _et_zone():
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        return ZoneInfo(ET_NAME)
    except ZoneInfoNotFoundError as exc:
        raise DependencyMissingError(
            "time-zone data for America/New_York not found; install "
            "skills/order-executor/requirements.txt (tzdata)"
        ) from exc


@dataclass
class ExecConfig:
    mode: str = "dry-run"
    max_risk_pct_per_trade: float = 1.0
    max_position_pct: float = 10.0
    max_total_risk_pct: float = 3.0
    max_orders: int = 5
    require_open: bool = False
    kill_switch_path: Path = field(default_factory=lambda: Path("state/order-executor/KILL_SWITCH"))
    journal_dir: Path = field(default_factory=lambda: Path("state/order-executor"))

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}, got {self.mode!r}")
        self.kill_switch_path = Path(self.kill_switch_path)
        self.journal_dir = Path(self.journal_dir)


# --- small helpers ----------------------------------------------------------


def _finite(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def live_mode_unlocked(env: MutableMapping[str, str]) -> bool:
    """True only when both the live token and ALPACA_PAPER=false are set."""
    return (
        env.get(LIVE_ENV) == LIVE_TOKEN and str(env.get("ALPACA_PAPER", "true")).lower() == "false"
    )


def load_env_file(path: Path, env: MutableMapping[str, str]) -> list[str]:
    """Load KEY=VALUE lines into *env* without overriding existing keys.

    Returns the names loaded. Values are never printed.
    """
    loaded: list[str] = []
    for raw in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name, value = name.strip(), value.strip().strip("\"'")
        if name and value and name not in env:
            env[name] = value
            loaded.append(name)
    return loaded


def build_bracket_payload(signal: dict[str, Any]) -> dict[str, Any]:
    return {
        "symbol": signal["symbol"],
        "qty": str(int(signal["qty"])),
        "side": "buy",
        "type": "stop_limit",
        "stop_price": f"{float(signal['entry_trigger']):.2f}",
        "limit_price": f"{float(signal['entry_limit']):.2f}",
        "time_in_force": "day",
        "order_class": "bracket",
        "take_profit": {"limit_price": f"{float(signal['take_profit']):.2f}"},
        "stop_loss": {"stop_price": f"{float(signal['stop_loss']):.2f}"},
        "client_order_id": signal["signal_id"],
    }


# --- journal ----------------------------------------------------------------


def _journal_path(journal_dir: Path, mode: str) -> Path:
    return Path(journal_dir) / f"journal_{mode.replace('-', '_')}.jsonl"


def read_journal(journal_dir: Path, mode: str) -> list[dict[str, Any]]:
    path = _journal_path(journal_dir, mode)
    if not path.is_file():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


def _append_journal(journal_dir: Path, mode: str, entry: dict[str, Any]) -> None:
    path = _journal_path(journal_dir, mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


# --- validation -------------------------------------------------------------


def _validate_doc(doc: dict[str, Any]) -> float:
    if doc.get("schema_version") not in ACCEPTED_SIGNAL_VERSIONS:
        raise ValueError(f"unsupported signals schema_version {doc.get('schema_version')!r}")
    if doc.get("skill") != "trade-signal-builder":
        raise ValueError("signals file was not produced by trade-signal-builder")
    if not isinstance(doc.get("signals"), list):
        raise ValueError("signals file has no 'signals' list")
    account = doc.get("account_size")
    if not _finite(account) or account <= 0:
        raise ValueError("signals file account_size must be a positive number")
    return float(account)


def _validate_signal(sig: Any) -> str | None:
    """Return a reason string when the signal is unusable, else None."""
    if not isinstance(sig, dict):
        return "signal is not an object"
    if not isinstance(sig.get("signal_id"), str) or not sig["signal_id"].strip():
        return "missing signal_id"
    if len(sig["signal_id"]) > 128:
        return "signal_id longer than 128 characters"
    if not isinstance(sig.get("symbol"), str) or not sig["symbol"].strip():
        return "missing symbol"
    if sig.get("action") != "BUY":
        return f"unsupported action {sig.get('action')!r} (long entries only)"
    if sig.get("entry_type", "stop_limit") != "stop_limit":
        return f"unsupported entry_type {sig.get('entry_type')!r}"
    qty = sig.get("qty")
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        return f"qty must be a whole positive number of shares, got {qty!r}"
    prices = {k: sig.get(k) for k in ("entry_trigger", "entry_limit", "stop_loss", "take_profit")}
    for name, value in prices.items():
        if not _finite(value) or value <= 0:
            return f"invalid {name}: {value!r}"
    if not (
        prices["stop_loss"] < prices["entry_trigger"] <= prices["entry_limit"]
        and prices["entry_limit"] < prices["take_profit"]
    ):
        return "price order must be stop < entry trigger <= entry limit < target"
    if prices["entry_limit"] < MIN_PRICE or prices["stop_loss"] < MIN_PRICE:
        return f"prices below ${MIN_PRICE:.2f} are not supported"
    try:
        date.fromisoformat(str(sig.get("valid_for_session")))
    except ValueError:
        return "missing or invalid valid_for_session"
    return None


def _check_breaker(breaker: dict[str, Any] | None, today_et: date) -> None:
    if breaker is None:
        raise SafetyRefusal("circuit breaker decision is required outside dry-run")
    rec = breaker.get("recommendation")
    if rec != "TRADING_ALLOWED":
        raise SafetyRefusal(f"circuit breaker recommendation is {rec!r}: no new orders")
    as_of = str(breaker.get("as_of_date", ""))[:10]
    if as_of != today_et.isoformat():
        raise SafetyRefusal(
            f"circuit breaker decision is for {as_of or 'unknown date'}, not today "
            f"({today_et}); rerun drawdown-circuit-breaker"
        )


def _check_account(account: dict[str, Any]) -> float:
    if account.get("status") != "ACTIVE":
        raise SafetyRefusal(f"broker account status is {account.get('status')!r}")
    if account.get("trading_blocked") or account.get("account_blocked"):
        raise SafetyRefusal("broker account is blocked for trading")
    try:
        equity = float(account.get("equity"))
    except (TypeError, ValueError) as exc:
        raise SafetyRefusal("broker account equity is unreadable") from exc
    if not math.isfinite(equity) or equity <= 0:
        raise SafetyRefusal("broker account equity is not positive")
    return equity


def _target_session(clock: dict[str, Any], now_et: datetime) -> tuple[date, bool]:
    """Session an order sent now would trade in, and whether the market is open."""
    is_open = bool(clock.get("is_open"))
    if is_open:
        return now_et.date(), True
    raw = str(clock.get("next_open", ""))
    try:
        nxt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SafetyRefusal(f"broker clock next_open is unreadable: {raw!r}") from exc
    return nxt.astimezone(now_et.tzinfo).date(), False


# --- main engine ------------------------------------------------------------


def _result(sig: dict[str, Any], status: str, reasons: list[str] | None = None, **extra):
    return {
        "signal_id": sig.get("signal_id") if isinstance(sig, dict) else None,
        "symbol": (sig.get("symbol") if isinstance(sig, dict) else None) or "UNKNOWN",
        "status": status,
        "reasons": reasons or [],
        **extra,
    }


@dataclass
class _RunContext:
    config: ExecConfig
    broker: Any
    today_et: date
    target_session: date
    market_open: bool
    equity: float
    already_sent: set[str]

    @property
    def dry(self) -> bool:
        return self.config.mode == "dry-run"


def _check_session(sig: dict[str, Any], ctx: _RunContext) -> str | None:
    session = date.fromisoformat(sig["valid_for_session"])
    if session < ctx.today_et:
        return f"stale session: signal for {session}, today {ctx.today_et}"
    if ctx.dry:
        return None
    if session != ctx.target_session:
        return f"session mismatch: signal for {session}, order would reach {ctx.target_session}"
    if ctx.config.require_open and not ctx.market_open:
        return "market closed (--require-open)"
    return None


def _check_risk(sig: dict[str, Any], ctx: _RunContext, total_risk_pct: float):
    """Return (reason, risk_pct); reason is None when every risk limit holds."""
    cfg = ctx.config
    risk_pct = sig["qty"] * (float(sig["entry_limit"]) - float(sig["stop_loss"])) / ctx.equity * 100
    if risk_pct > cfg.max_risk_pct_per_trade:
        return (
            f"risk {risk_pct:.2f}% of equity exceeds per-trade limit {cfg.max_risk_pct_per_trade}%",
            risk_pct,
        )
    position_pct = sig["qty"] * float(sig["entry_limit"]) / ctx.equity * 100
    if position_pct > cfg.max_position_pct:
        return (
            f"position {position_pct:.2f}% of equity exceeds max position {cfg.max_position_pct}%",
            risk_pct,
        )
    if total_risk_pct + risk_pct > cfg.max_total_risk_pct:
        return (
            f"run total risk would reach {total_risk_pct + risk_pct:.2f}% "
            f"> {cfg.max_total_risk_pct}%",
            risk_pct,
        )
    return None, risk_pct


def _check_duplicates(sig: dict[str, Any], ctx: _RunContext) -> dict[str, Any] | None:
    """Return a skip result when the order already exists or the symbol has exposure."""
    if sig["signal_id"] in ctx.already_sent:
        return _result(sig, "skipped_duplicate", ["already submitted (journal)"])
    if ctx.dry:
        return None
    existing = ctx.broker.get_order_by_client_id(sig["signal_id"])
    if existing:
        return _result(
            sig,
            "skipped_duplicate",
            ["order with this client_order_id already exists at broker"],
            broker_order_id=existing.get("id"),
        )
    symbol = sig["symbol"]
    if ctx.broker.has_position(symbol) or ctx.broker.has_open_orders(symbol):
        return _result(
            sig,
            "skipped_existing_exposure",
            ["symbol already has an open position or open order"],
        )
    return None


def _evaluate_signals(signals: list[Any], ctx: _RunContext):
    """Apply every per-signal lock; return (results, ready) with ready = (index, sig, payload)."""
    results: list[dict[str, Any]] = []
    ready: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    seen_symbols: set[str] = set()
    total_risk_pct = 0.0
    for raw in signals:
        reason = _validate_signal(raw)
        if reason:
            results.append(_result(raw, "blocked", [reason]))
            continue
        sig = {**raw, "symbol": raw["symbol"].strip().upper()}
        if sig["symbol"] in seen_symbols:
            results.append(_result(sig, "blocked", ["duplicate symbol in signals file"]))
            continue
        seen_symbols.add(sig["symbol"])
        if len(ready) >= ctx.config.max_orders:
            reason = f"max orders per run ({ctx.config.max_orders})"
        else:
            reason = _check_session(sig, ctx)
        risk_pct = 0.0
        if not reason:
            reason, risk_pct = _check_risk(sig, ctx, total_risk_pct)
        if reason:
            results.append(_result(sig, "blocked", [reason]))
            continue
        skip = _check_duplicates(sig, ctx)
        if skip:
            results.append(skip)
            continue
        total_risk_pct += risk_pct
        payload = build_bracket_payload(sig)
        results.append(
            _result(sig, "pending", [], payload=payload, risk_pct_of_equity=round(risk_pct, 2))
        )
        ready.append((len(results) - 1, sig, payload))
    return results, ready


def _submit_one(
    res: dict[str, Any],
    sig: dict[str, Any],
    payload: dict[str, Any],
    *,
    ctx: _RunContext,
    recorder: Any,
    now: datetime,
) -> None:
    mode = ctx.config.mode
    base = {"at": now.isoformat(), "signal_id": sig["signal_id"], "symbol": sig["symbol"]}
    try:
        order = ctx.broker.submit_order(payload)
    except Exception as exc:
        res["status"] = "error"
        res["reasons"] = [str(exc)]
        _append_journal(
            ctx.config.journal_dir, mode, {**base, "status": "error", "error": str(exc)}
        )
        return
    res["status"] = "submitted"
    res["broker_order_id"] = order.get("id")
    res["broker_status"] = order.get("status")
    _append_journal(
        ctx.config.journal_dir,
        mode,
        {
            **base,
            "status": "submitted",
            "broker_order_id": order.get("id"),
            "broker_status": order.get("status"),
            "payload": payload,
        },
    )
    try:
        res["memory"] = recorder.record(sig, order, mode)
    except Exception as exc:
        res["memory"] = {"error": str(exc)}


def _send_ready(results, ready, *, ctx: _RunContext, recorder: Any, now: datetime) -> None:
    halted = False
    for idx, sig, payload in ready:
        res = results[idx]
        if ctx.dry:
            res["status"] = "dry_run"
            _append_journal(
                ctx.config.journal_dir,
                ctx.config.mode,
                {"at": now.isoformat(), "signal_id": sig["signal_id"], "status": "dry_run"},
            )
            continue
        if halted or ctx.config.kill_switch_path.exists():
            halted = True
            res["status"] = "halted_kill_switch"
            res["reasons"] = ["kill switch appeared during the run"]
            continue
        _submit_one(res, sig, payload, ctx=ctx, recorder=recorder, now=now)


def _build_report(results, *, ctx: _RunContext, now: datetime) -> dict[str, Any]:
    cfg = ctx.config
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {
        "schema_version": "1.0",
        "skill": "order-executor",
        "mode": cfg.mode,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "now": now.isoformat(timespec="seconds"),
        "equity_used": round(ctx.equity, 2),
        "target_session": ctx.target_session.isoformat(),
        "market_open": None if ctx.dry else ctx.market_open,
        "limits": {
            "max_risk_pct_per_trade": cfg.max_risk_pct_per_trade,
            "max_position_pct": cfg.max_position_pct,
            "max_total_risk_pct": cfg.max_total_risk_pct,
            "max_orders": cfg.max_orders,
        },
        "summary": {
            "submitted": counts.get("submitted", 0),
            "dry_run": counts.get("dry_run", 0),
            "blocked": counts.get("blocked", 0),
            "skipped": counts.get("skipped_duplicate", 0)
            + counts.get("skipped_existing_exposure", 0),
            "halted": counts.get("halted_kill_switch", 0),
            "errors": counts.get("error", 0),
            "memory_errors": sum(1 for r in results if "error" in (r.get("memory") or {})),
        },
        "results": results,
    }


def execute(
    doc: dict[str, Any],
    *,
    config: ExecConfig,
    broker: Any,
    recorder: Any,
    circuit_breaker: dict[str, Any] | None,
    now: datetime,
    confirm: Callable[[list[dict[str, Any]]], bool],
) -> dict[str, Any]:
    """Evaluate every signal, then (unless dry-run) submit the ones that pass."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if config.kill_switch_path.exists():
        raise SafetyRefusal(f"kill switch present at {config.kill_switch_path}")

    account_size = _validate_doc(doc)
    if doc.get("trading_allowed") is not True:
        raise SafetyRefusal("signals file has trading_allowed != true")

    dry = config.mode == "dry-run"
    now_et = now.astimezone(_et_zone())
    today_et = now_et.date()
    if not dry or circuit_breaker is not None:
        _check_breaker(circuit_breaker, today_et)

    equity = account_size
    target_session, market_open = today_et, True
    if not dry:
        if broker is None:
            raise ValueError("a broker is required outside dry-run")
        equity = min(_check_account(broker.get_account()), account_size)
        target_session, market_open = _target_session(broker.get_clock(), now_et)

    journal = read_journal(config.journal_dir, config.mode)
    ctx = _RunContext(
        config=config,
        broker=broker,
        today_et=today_et,
        target_session=target_session,
        market_open=market_open,
        equity=equity,
        already_sent={e.get("signal_id") for e in journal if e.get("status") == "submitted"},
    )
    results, ready = _evaluate_signals(doc["signals"], ctx)
    if ready and config.mode == "live" and not confirm([p for _, _, p in ready]):
        raise SafetyRefusal("live orders were not confirmed; nothing sent")
    _send_ready(results, ready, ctx=ctx, recorder=recorder, now=now)
    return _build_report(results, ctx=ctx, now=now)


# --- CLI --------------------------------------------------------------------


def _load_json(path: str | Path, label: str) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"{label} file not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} file is not valid JSON: {p}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} file must contain a JSON object")
    return data


def _interactive_confirm(payloads: list[dict[str, Any]]) -> bool:
    if not sys.stdin.isatty():
        print("ERROR: live mode needs an interactive terminal to confirm", file=sys.stderr)
        return False
    print("\nLIVE ORDERS (real money):")
    for p in payloads:
        print(
            f"  BUY {p['qty']} {p['symbol']} stop {p['stop_price']} limit {p['limit_price']} "
            f"| SL {p['stop_loss']['stop_price']} TP {p['take_profit']['limit_price']}"
        )
    expected = f"LIVE {len(payloads)}"
    answer = input(f'Type "{expected}" to send these orders, anything else aborts: ')
    return answer.strip() == expected


def _markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Order Execution ({report['mode'].upper()})",
        f"**Now:** {report['now']} | **Target session:** {report['target_session']} | "
        f"**Equity used:** ${report['equity_used']:,.2f}",
        "",
        "| Symbol | Status | Detail |",
        "|--------|--------|--------|",
    ]
    for r in report["results"]:
        detail = "; ".join(r["reasons"]) or (
            f"order {r.get('broker_order_id')}" if r.get("broker_order_id") else ""
        )
        if r.get("memory", {}).get("thesis_id"):
            detail += f" | thesis {r['memory']['thesis_id']}"
        if r.get("memory", {}).get("error"):
            detail += f" | MEMORY ERROR: {r['memory']['error']}"
        lines.append(f"| {r['symbol']} | {r['status']} | {detail} |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send trade signals as Alpaca bracket orders")
    parser.add_argument("--signals", required=True, help="trade_signals_*.json")
    parser.add_argument("--mode", choices=MODES, default="dry-run")
    parser.add_argument("--circuit-breaker", help="circuit_breaker_decision JSON (paper/live)")
    parser.add_argument(
        "--state-dir", default="state", help="root for journal, kill switch, theses"
    )
    parser.add_argument("--env-file", help="load missing env vars from this .env file")
    parser.add_argument("--max-risk-pct-per-trade", type=float, default=1.0)
    parser.add_argument("--max-position-pct", type=float, default=10.0)
    parser.add_argument("--max-total-risk-pct", type=float, default=3.0)
    parser.add_argument("--max-orders", type=int, default=5)
    parser.add_argument("--require-open", action="store_true")
    parser.add_argument("--output-dir", default="reports/")
    parser.add_argument("--now", help="offset-bearing ISO-8601 time for deterministic runs")
    args = parser.parse_args(argv)

    env = os.environ
    state_dir = Path(args.state_dir)
    try:
        if args.env_file:
            load_env_file(Path(args.env_file), env)
        now = (
            datetime.fromisoformat(args.now.replace("Z", "+00:00"))
            if args.now
            else datetime.now(timezone.utc)
        )
        if now.tzinfo is None:
            raise ValueError("--now must carry a UTC offset")
        config = ExecConfig(
            mode=args.mode,
            max_risk_pct_per_trade=args.max_risk_pct_per_trade,
            max_position_pct=args.max_position_pct,
            max_total_risk_pct=args.max_total_risk_pct,
            max_orders=args.max_orders,
            require_open=args.require_open,
            kill_switch_path=state_dir / "order-executor" / "KILL_SWITCH",
            journal_dir=state_dir / "order-executor",
        )
        doc = _load_json(args.signals, "signals")
        breaker = (
            _load_json(args.circuit_breaker, "circuit breaker") if args.circuit_breaker else None
        )

        broker = recorder = None
        if args.mode != "dry-run":
            paper_env = str(env.get("ALPACA_PAPER", "true")).lower()
            if args.mode == "paper" and paper_env == "false":
                raise SafetyRefusal("ALPACA_PAPER=false: refusing to use these keys in paper mode")
            if args.mode == "live" and not live_mode_unlocked(env):
                raise SafetyRefusal(
                    f"live mode is locked: set {LIVE_ENV}={LIVE_TOKEN} and ALPACA_PAPER=false"
                )
            key, secret = env.get("ALPACA_API_KEY"), env.get("ALPACA_SECRET_KEY")
            if not key or not secret:
                raise ValueError("ALPACA_API_KEY and ALPACA_SECRET_KEY must be set")
            from alpaca_broker import AlpacaBroker, requests
            from memory_recorder import TraderMemoryRecorder

            if requests is None:
                raise DependencyMissingError(
                    "the 'requests' package is missing; install skills/order-executor/requirements.txt"
                )
            broker = AlpacaBroker(key, secret, paper=args.mode == "paper")
            recorder = TraderMemoryRecorder(state_dir / "theses")

        report = execute(
            doc,
            config=config,
            broker=broker,
            recorder=recorder,
            circuit_breaker=breaker,
            now=now,
            confirm=_interactive_confirm,
        )
    except DependencyMissingError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except SafetyRefusal as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # input errors, broker errors before any submission
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.astimezone(_et_zone()).strftime("%Y-%m-%d_%H%M%S")
    json_path = out_dir / f"order_execution_{args.mode}_{stamp}.json"
    if args.mode == "dry-run":
        json_path = out_dir / f"order_execution_{stamp}.json"
    json_path.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    json_path.with_suffix(".md").write_text(_markdown(report), encoding="utf-8")

    print(f"[{args.mode.upper()}] report: {json_path}")
    for r in report["results"]:
        print(f"  {r['symbol']:<6} {r['status']:<26} {'; '.join(r['reasons'])}")
    s = report["summary"]
    print(
        f"submitted={s['submitted']} dry_run={s['dry_run']} blocked={s['blocked']} "
        f"skipped={s['skipped']} halted={s['halted']} errors={s['errors']} "
        f"memory_errors={s['memory_errors']}"
    )
    return 4 if (s["errors"] or s["memory_errors"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
