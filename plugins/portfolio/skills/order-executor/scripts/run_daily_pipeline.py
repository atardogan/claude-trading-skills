#!/usr/bin/env python3
"""One command for the daily chain: market reports, then watchlist -> VCP screen -> plan ->
breaker -> signals -> orders.

Market reports (uptrend, FTD, macro regime, market top, exposure posture) run
first and are informational: a failing report is noted and the chain goes on.

Loads missing environment variables from ``.env`` (values are never printed),
runs each skill's own CLI in order from the repository root, and stops at the
first failing step. Orders run in dry-run unless ``--mode paper`` is given.
Live mode is not offered here: live orders are placed only by the user with
``execute_orders.py --mode live`` and its own confirmations.

Each step's start and end is appended to ``state/pipeline_events.jsonl`` (one
JSON object per line) so the trading office view can follow a run live.

After the run, a verified backup of ``state/`` and ``reports/`` is written when
``--backup-dest`` is given.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from execute_orders import load_env_file  # noqa: E402

REPO_ROOT = _SCRIPTS_DIR.parents[2]
SKILLS = REPO_ROOT / "skills"
STEP_TIMEOUT = 1800


class StepFailed(RuntimeError):
    pass


EVENTS_NAME = "pipeline_events.jsonl"
_EVENTS: dict = {"path": None, "run": None, "mode": None}


def emit(step: str, status: str, **extra) -> None:
    """Append one event line for the office view; never breaks the run."""
    path = _EVENTS.get("path")
    if not path:
        return
    event = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run": _EVENTS.get("run"),
        "mode": _EVENTS.get("mode"),
        "step": step,
        "status": status,
        **extra,
    }
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
    except OSError:
        pass


def newest(directory: Path, pattern: str, since: float) -> Path:
    """Newest file matching *pattern* written at or after *since* (epoch seconds)."""
    files = [p for p in Path(directory).glob(pattern) if p.stat().st_mtime >= since - 1]
    if not files:
        raise StepFailed(f"no new {pattern} in {directory}")
    return max(files, key=lambda p: p.stat().st_mtime)


def run_step(name: str, args: list[str], *, env: dict, runner=subprocess.run) -> None:
    print(f"\n=== {name} ===", flush=True)
    emit(name, "start")
    try:
        proc = runner(
            [sys.executable, *args],
            cwd=str(REPO_ROOT),
            env=env,
            timeout=STEP_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        emit(name, "fail", error=type(exc).__name__)
        raise
    if proc.returncode != 0:
        emit(name, "fail", code=proc.returncode)
        raise StepFailed(f"{name} exited with code {proc.returncode}")
    emit(name, "ok")


MARKET_REPORTS = (
    ("uptrend", "uptrend-analyzer/scripts/uptrend_analyzer.py", "uptrend_analysis_*.json"),
    ("ftd", "ftd-detector/scripts/ftd_detector.py", "ftd_detector_*.json"),
    ("regime", "macro-regime-detector/scripts/macro_regime_detector.py", "macro_regime_*.json"),
    ("top-risk", "market-top-detector/scripts/market_top_detector.py", "market_top_*.json"),
)


def run_market_reports(
    *, env: dict, reports: Path, started: float, runner=subprocess.run
) -> dict | None:
    """Run the market reports, then exposure-coach on whatever they produced.

    Never raises for a failing report: each one is optional context. Returns the
    exposure posture JSON, or None when it could not be built.
    """
    inputs = []
    for flag, script, pattern in MARKET_REPORTS:
        try:
            run_step(
                f"market report: {flag}",
                [str(SKILLS / script), "--output-dir", str(reports)],
                env=env,
                runner=runner,
            )
            inputs += [f"--{flag}", str(newest(reports, pattern, started))]
        except (StepFailed, OSError, subprocess.TimeoutExpired) as exc:
            print(f"WARN: market report {flag} skipped: {exc}", flush=True)
    if not inputs:
        return None
    try:
        run_step(
            "market report: exposure posture",
            [
                str(SKILLS / "exposure-coach/scripts/calculate_exposure.py"),
                *inputs,
                "--output-dir",
                str(reports),
            ],
            env=env,
            runner=runner,
        )
        posture_file = newest(reports, "exposure_posture_*.json", started)
        posture = json.loads(posture_file.read_text(encoding="utf-8"))
    except (StepFailed, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"WARN: exposure posture skipped: {exc}", flush=True)
        return None
    print(
        "Market posture: {rec} | exposure ceiling {ceil}% | confidence {conf} "
        "(informational, orders are not changed)".format(
            rec=posture.get("recommendation"),
            ceil=posture.get("exposure_ceiling_pct"),
            conf=posture.get("confidence"),
        ),
        flush=True,
    )
    return posture


def account_equity(env: dict) -> float:
    """Paper (or live-keyed) account equity from Alpaca, for sizing."""
    from alpaca_broker import AlpacaBroker

    paper = str(env.get("ALPACA_PAPER", "true")).lower() != "false"
    broker = AlpacaBroker(env["ALPACA_API_KEY"], env["ALPACA_SECRET_KEY"], paper=paper)
    return float(broker.get_account()["equity"])


def build_steps(args, *, account_size: float, reports: Path, state: Path, started: float):
    """Yield (name, argv-builder) pairs; builders run lazily to find the previous outputs."""
    py = SKILLS
    watchlist = state / "watchlist.txt"
    yield (
        "1/6 watchlist",
        lambda: [
            str(py / "vcp-screener/scripts/build_watchlist.py"),
            "--top",
            str(args.top),
            "--output",
            str(watchlist),
            "--output-dir",
            str(reports),
        ],
    )
    yield (
        "2/6 VCP screen",
        lambda: [
            str(py / "vcp-screener/scripts/screen_vcp.py"),
            "--universe",
            *[s for s in watchlist.read_text(encoding="utf-8").split() if s],
            "--output-dir",
            str(reports),
        ],
    )
    yield (
        "3/6 breakout plan",
        lambda: [
            str(py / "breakout-trade-planner/scripts/plan_breakout_trades.py"),
            "--input",
            str(newest(reports, "vcp_screener_*.json", started)),
            "--account-size",
            str(account_size),
            "--risk-pct",
            str(args.risk_pct),
            "--output-dir",
            str(reports),
        ],
    )
    yield (
        "4/6 circuit breaker",
        lambda: [
            str(py / "drawdown-circuit-breaker/scripts/check_circuit_breaker.py"),
            "--state-dir",
            str(state / "theses"),
            "--account-size",
            str(account_size),
            "--output-dir",
            str(reports),
        ],
    )
    yield (
        "5/6 trade signals",
        lambda: [
            str(py / "trade-signal-builder/scripts/build_trade_signals.py"),
            "--plan",
            str(newest(reports, "breakout_trade_plan_*.json", started)),
            "--circuit-breaker",
            str(newest(reports, "circuit_breaker_decision_*.json", started)),
            "--max-risk-pct-per-trade",
            str(args.max_risk_pct_per_trade),
            "--output-dir",
            str(reports),
        ],
    )
    yield (
        f"6/6 orders ({args.mode})",
        lambda: [
            str(py / "order-executor/scripts/execute_orders.py"),
            "--signals",
            str(newest(reports, "trade_signals_*.json", started)),
            "--circuit-breaker",
            str(newest(reports, "circuit_breaker_decision_*.json", started)),
            "--mode",
            args.mode,
            "--state-dir",
            str(state),
            "--max-risk-pct-per-trade",
            str(args.max_risk_pct_per_trade),
            "--output-dir",
            str(reports),
        ],
    )


def main(argv: list[str] | None = None, *, runner=subprocess.run) -> int:
    parser = argparse.ArgumentParser(description="Run the daily VCP signal and order chain")
    parser.add_argument("--mode", choices=("dry-run", "paper"), default="dry-run")
    parser.add_argument("--env-file", default=str(REPO_ROOT / ".env"))
    parser.add_argument("--account-size", type=float, help="default: Alpaca account equity")
    parser.add_argument("--risk-pct", type=float, default=0.5, help="planner risk %% per trade")
    parser.add_argument("--max-risk-pct-per-trade", type=float, default=1.0)
    parser.add_argument("--top", type=int, default=80, help="watchlist size")
    parser.add_argument("--state-dir", default=str(REPO_ROOT / "state"))
    parser.add_argument("--output-dir", default=str(REPO_ROOT / "reports"))
    parser.add_argument("--backup-dest", help="folder outside the repo for a verified backup")
    parser.add_argument(
        "--skip-market-report", action="store_true", help="skip the market reports step"
    )
    args = parser.parse_args(argv)

    env = dict(os.environ)
    env_file = Path(args.env_file)
    if env_file.is_file():
        load_env_file(env_file, env)
    env.setdefault("PYTHONUTF8", "1")
    if str(env.get("ALPACA_PAPER", "true")).lower() == "false":
        print("ERROR: ALPACA_PAPER=false: this runner only uses paper keys", file=sys.stderr)
        return 3
    if not env.get("ALPACA_API_KEY") or not env.get("ALPACA_SECRET_KEY"):
        print("ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY are required (.env)", file=sys.stderr)
        return 1

    reports, state = Path(args.output_dir), Path(args.state_dir)
    reports.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc).timestamp()
    _EVENTS.update(
        path=state / EVENTS_NAME,
        run=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S"),
        mode=args.mode,
    )
    emit("run", "start")
    if not args.skip_market_report:
        run_market_reports(env=env, reports=reports, started=started, runner=runner)
    try:
        account_size = args.account_size or account_equity(env)
        print(f"Account size used: ${account_size:,.2f} | orders: {args.mode}")
        for name, build in build_steps(
            args, account_size=account_size, reports=reports, state=state, started=started
        ):
            run_step(name, build(), env=env, runner=runner)
        if args.backup_dest:
            run_step(
                "backup",
                [
                    str(SKILLS / "order-executor/scripts/backup_trading_data.py"),
                    "--repo-root",
                    str(REPO_ROOT),
                    "--dest",
                    args.backup_dest,
                ],
                env=env,
                runner=runner,
            )
    except (StepFailed, OSError, KeyError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        emit("run", "fail")
        return 1
    emit("run", "ok")
    print("\nDone. Reports are in", reports)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
