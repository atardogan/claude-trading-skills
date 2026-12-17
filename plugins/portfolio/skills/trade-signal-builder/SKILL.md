---
name: trade-signal-builder
description: Combine a breakout-trade-planner plan with the drawdown-circuit-breaker decision and the optional pre-trade-discipline-gate decision into a gated BUY signal list (entry trigger, limit, stop, target, whole-share quantity) as machine-readable JSON plus a short summary. Use when the user wants a clean signal list from VCP breakout plans before placing or handing orders to order-executor. Signals are mechanical rule output, not investment advice. Never contacts a broker.
---

# Trade Signal Builder

## Overview

Turn the actionable orders of a breakout trade plan into a short, gated list of BUY signals. Re-check every order against account-level gates and hard limits, and record every rejected candidate with its reason. The result feeds `order-executor` or manual order entry.

This skill makes no network calls and places no orders.

## When to Use

- After `breakout-trade-planner` has produced a plan and the user asks for "the signals", "what to buy today" or a clean order list
- Before handing orders to `order-executor`
- When the user wants one artifact that shows which candidates passed the circuit breaker and discipline gate and which were blocked

## Prerequisites

- Python 3.9+ and `requirements.txt` installed (`tzdata` supplies the America/New_York time zone on Windows)
- A `breakout_trade_plan_*.json` from `breakout-trade-planner` (schema_version `1.0`)
- A `circuit_breaker_decision_*.json` from `drawdown-circuit-breaker` (required, fail closed)
- Optional: a `pre_trade_discipline_decision` JSON from `pre-trade-discipline-gate`
- No API keys

## Workflow

### Step 1: Produce the upstream artifacts

Run the chain in order: `vcp-screener` → `breakout-trade-planner` → `drawdown-circuit-breaker` (and optionally `pre-trade-discipline-gate`). Use the account equity from the broker as `--account-size` for both the planner and the circuit breaker.

### Step 2: Build the signals

```bash
python3 skills/trade-signal-builder/scripts/build_trade_signals.py \
  --plan reports/breakout_trade_plan_YYYY-MM-DD_HHMMSS.json \
  --circuit-breaker reports/circuit_breaker_decision_YYYY-MM-DD_HHMMSS.json \
  --discipline-gate reports/pre-trade-discipline/pre_trade_discipline_decision_YYYY-MM-DD.json \
  --max-risk-pct-per-trade 1.0 \
  --max-position-pct 10 \
  --output-dir reports/
```

Use `--as-of 2026-12-17T09:00:00-05:00` for deterministic runs.

### Step 3: Present the result

Show the summary lines exactly as written, for example:

`BUY NVDA: entry above 120.62 (limit 122.90), stop 115.20, target 138.30, 64 shares`

Then list blocked candidates with their reasons and any warnings. State the disclaimer: the signals are the mechanical output of the user's rules, not investment advice. Do not add buy or sell opinions of your own.

## Gating Rules

| Check | Result when it fails |
|-------|----------------------|
| Circuit breaker `recommendation` is `TRADING_ALLOWED` | Every order blocked; `trading_allowed: false` |
| Prices finite and ordered: stop < entry trigger <= entry limit < target | Order blocked |
| Quantity is a whole positive number of shares | Order blocked |
| `plan_valid_for_session` is today (ET) or later | Order blocked as stale |
| Risk (larger of planner figure and `qty × (limit − stop)`) <= `--max-risk-pct-per-trade` of account | Order blocked |
| Position value (larger of planner figure and `qty × limit`) <= `--max-position-pct` of account | Order blocked |
| Discipline gate (when given) has decision `GO` for the symbol | Order blocked |
| Symbol appears once | Later duplicates blocked |
| Planner `revalidation` (already broken out) | Always blocked: needs live revalidation |

A missing or unknown circuit-breaker recommendation fails closed.

## Output Format

`reports/trade_signals_YYYY-MM-DD_HHMMSS.json` and a matching `.md` summary (omit with `--json-only`). See `references/signal_contract.md` for every field. Each signal carries a deterministic `signal_id` (`sig_<symbol>_<session>_<hash>`) derived from symbol, session, prices and quantity; `order-executor` uses it as the idempotency key.

Exit codes: `0` success (also with zero signals), `1` input error, `2` missing time-zone dependency.

## Resources

- `scripts/build_trade_signals.py` - CLI and pure `build_signals()` function
- `references/signal_contract.md` - Signal JSON contract consumed by `order-executor`
