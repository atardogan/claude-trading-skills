---
name: order-executor
description: Send trade-signal-builder BUY signals to Alpaca as bracket orders (stop-limit entry + stop loss + take profit) behind safety locks - dry-run by default, then paper; live only with an explicit flag, an environment token and a typed terminal confirmation. Enforces kill switch, fresh circuit breaker, per-trade/position/run risk limits, whole shares, market clock, idempotent client_order_id, and records every order in trader-memory-core. Use when the user wants to preview or place the orders from a trade_signals JSON.
---

# Order Executor

## Overview

Turn a `trade_signals_*.json` file from `trade-signal-builder` into Alpaca bracket orders. The executor previews by default and places nothing until the mode is changed. Every lock below fails closed. The signals are the mechanical output of the user's own rules; this skill is not investment advice.

**Live mode is run by the user, never by Claude.** Claude may run `dry-run` and, when the user asks, `paper`. Claude never sets the live token, never answers the live confirmation prompt, and never runs `--mode live`.

## When to Use

- The user has a `trade_signals_*.json` and wants to see the exact orders (dry-run)
- The user asks to place those orders in the Alpaca paper account
- The user wants to check why a signal was not sent

## Prerequisites

- `requirements.txt` installed (`requests`; `tzdata` on Windows)
- For paper/live: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` in the environment or a git-ignored `.env` passed with `--env-file .env`. Keys are never printed and never committed.
- For paper/live: a `circuit_breaker_decision_*.json` from `drawdown-circuit-breaker` dated today (America/New_York)
- trader-memory-core in the same repository (orders are recorded there)

## Workflow

### Daily chain in one command

`run_daily_pipeline.py` loads `.env`, builds the watchlist, screens it, plans, checks the circuit breaker, builds signals and runs the executor (dry-run unless `--mode paper`), then backs up when `--backup-dest` is given. It stops at the first failing step and refuses keys marked `ALPACA_PAPER=false`; it has no live mode.

```bash
python3 skills/order-executor/scripts/run_daily_pipeline.py --backup-dest ../trading-backups
python3 skills/order-executor/scripts/run_daily_pipeline.py --mode paper --backup-dest ../trading-backups
```

Account size defaults to the Alpaca account equity (`--account-size` overrides).

Before the chain, it runs the market reports and exposure-coach on whatever they produced, and prints the posture line. Breadth comes first: `market-breadth-analyzer/scripts/build_breadth_alpaca.py` rebuilds the breadth CSVs from Alpaca bars, the breadth analyzer reads them, and market-top-detector gets the latest share above the 200-day average through `--breadth-200dma`. Then uptrend-analyzer, ftd-detector, macro-regime-detector and market-top-detector. A failing report is skipped with a warning. `--skip-market-report` leaves them out.

Then the position desk, also before the chain: `track_positions.py` follows the orders already sent, and exit-manager (profile `aggressive`, advisory) plans exits for open positions. After the orders, weekly-performance-digest summarizes closed theses. A failure in these is skipped with a warning; `--skip-desk` leaves them out.

pre-trade-discipline-gate runs between the circuit breaker and the signals, with checklist answers taken from the written plan, and only GO candidates become signals. It reads the exposure posture: with `CASH_PRIORITY` or `REDUCE_ONLY` it blocks every new entry, so the posture decides whether new orders go out at all. With no market reports the regime is unknown and the gate asks for review, which also blocks. On by default; `--no-discipline-gate` turns it off, and then the posture is only informational.

### Step 1: Preview (dry-run, default)

```bash
python3 skills/order-executor/scripts/execute_orders.py \
  --signals reports/trade_signals_YYYY-MM-DD_HHMMSS.json \
  --output-dir reports/
```

No network call is made. Present each order: symbol, qty, entry stop/limit, stop loss, take profit, and every blocked signal with its reason.

### Step 2: Paper

Only after the user asks:

```bash
python3 skills/order-executor/scripts/execute_orders.py \
  --signals reports/trade_signals_YYYY-MM-DD_HHMMSS.json \
  --circuit-breaker reports/circuit_breaker_decision_YYYY-MM-DD_HHMMSS.json \
  --mode paper --env-file .env --output-dir reports/
```

Paper mode refuses keys marked `ALPACA_PAPER=false`.

### Step 3: Live (user only)

The user runs this in their own terminal after several weeks of paper results:

```bash
# set ORDER_EXECUTOR_ALLOW_LIVE=I_ACCEPT_REAL_MONEY_RISK and ALPACA_PAPER=false first
python3 skills/order-executor/scripts/execute_orders.py \
  --signals reports/trade_signals_YYYY-MM-DD_HHMMSS.json \
  --circuit-breaker reports/circuit_breaker_decision_YYYY-MM-DD_HHMMSS.json \
  --mode live --output-dir reports/
```

The script lists the orders and sends them only when `LIVE <n>` is typed on an interactive terminal.

### Step 4: After fills

Each submitted order is a trader-memory-core thesis in `ENTRY_READY`. `track_positions.py` (run by the daily chain, or alone) asks Alpaca what each order did and keeps the thesis in step: entry filled → `open-position` at the fill price; entry expired unfilled → `INVALIDATED`; stop or target leg filled → `close` with `stop_hit` or `target_hit`, so `drawdown-circuit-breaker` sees realized P&L. A failed trader-memory-core write is reported and retried next run. It warns when an open position has no live stop order, and leaves a position closed outside the system for the user to close. It never sends, changes or cancels an order.

```bash
python3 skills/order-executor/scripts/track_positions.py --mode paper
```

Outputs: `reports/position_tracker_paper_*.{json,md}` and `reports/positions_for_exit_paper_*.json` (exit-manager input, with the highest price since entry kept in `state/order-executor/positions_state_paper.json`).

### Step 5: Back up records

Journals, theses and reports live in git-ignored `state/` and `reports/` and cannot be downloaded again. Copy them to a folder outside the repository before changing plans, machines or brokers, and regularly during paper trading:

```bash
python3 skills/order-executor/scripts/backup_trading_data.py --dest ../trading-backups
python3 skills/order-executor/scripts/backup_trading_data.py --verify ../trading-backups/trading-backup_YYYY-MM-DD_HHMMSS
```

Each backup is a new timestamped folder with a SHA-256 manifest and the FMP plan in use. `.env` files are never copied; keep keys in a password manager. Market data is not backed up because any FMP plan can fetch it again.

### Step 6: Watch the office (optional)

`office_server.py` serves a 3D office on `http://127.0.0.1:8765/` in which each skill is a worker. It reads the daily runner's step events (`state/pipeline_events.jsonl`) and the newest reports: when a step starts, its worker walks to the desks and data terminals it reads from, then back to its own desk and shows its result. The server binds to localhost only, reads no keys and changes nothing.

```bash
python3 skills/order-executor/scripts/office_server.py --backup-dest ../trading-backups
```

Keep the browser tab in front while a run is going: browsers pause animation in hidden tabs. The "Son çalıştırmayı oynat" button replays the last run.

## Safety Locks

| Lock | Behaviour |
|------|-----------|
| Mode | `dry-run` default; `paper`; `live` needs `--mode live` + `ORDER_EXECUTOR_ALLOW_LIVE=I_ACCEPT_REAL_MONEY_RISK` + `ALPACA_PAPER=false` + typed `LIVE <n>` on a TTY |
| Kill switch | If `<state-dir>/order-executor/KILL_SWITCH` exists nothing runs; checked again before every order |
| Signals file | Must come from trade-signal-builder with `trading_allowed: true` |
| Circuit breaker | Paper/live need `recommendation: TRADING_ALLOWED` with `as_of_date` = today ET |
| Account | Broker status `ACTIVE`, not blocked; equity = smaller of broker equity and the signal file's account size |
| Risk per trade | `qty × (limit − stop)` <= `--max-risk-pct-per-trade` (default 1%) of equity |
| Position size | `qty × limit` <= `--max-position-pct` (default 10%) of equity |
| Run total | Sum of risk <= `--max-total-risk-pct` (default 3%); at most `--max-orders` (default 5) |
| Shares / prices | Whole positive shares; stop < trigger <= limit < target; prices >= $1 |
| Session | Signal session not stale; in paper/live it must equal the session the order would reach per the broker clock; `--require-open` demands an open market |
| Duplicates | `client_order_id = signal_id`; skipped if the journal or the broker already has it |
| Exposure | Skipped if the symbol already has a position or an open order |

## Output

- `reports/order_execution_[mode_]YYYY-MM-DD_HHMMSS.json` and `.md`: per-signal status (`dry_run`, `submitted`, `blocked`, `skipped_duplicate`, `skipped_existing_exposure`, `halted_kill_switch`, `error`), payload, broker order id, trader-memory thesis id
- `<state-dir>/order-executor/journal_<mode>.jsonl`: append-only journal (git-ignored)
- `<state-dir>/theses/th_*.yaml`: trader-memory-core theses for submitted orders

Exit codes: `0` ok, `1` input or broker error before sending, `2` missing dependency, `3` safety refusal (nothing sent), `4` at least one order or memory record failed.

## Resources

- `scripts/execute_orders.py` - CLI and `execute()` engine
- `scripts/alpaca_broker.py` - Alpaca Trading API v2 calls used
- `scripts/memory_recorder.py` - trader-memory-core recording
- `scripts/backup_trading_data.py` - Verified backups of `state/` and `reports/`
- `scripts/run_daily_pipeline.py` - One-command daily chain (dry-run or paper)
- `scripts/track_positions.py` - Fill tracker: fills, expiries and bracket legs into trader-memory-core
- `scripts/office_server.py` - Local server for the 3D office view
- `assets/office/index.html` - The 3D office page (three.js from a CDN)
- `references/safety_model.md` - Why each lock exists and how to operate the kill switch
