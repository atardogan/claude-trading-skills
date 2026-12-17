---
layout: default
title: "Trade Signal Builder"
grand_parent: English
parent: Skill Guides
nav_order: 72
lang_peer: /ja/skills/trade-signal-builder/
permalink: /en/skills/trade-signal-builder/
generated: true
---

# Trade Signal Builder
{: .no_toc }

Combine a breakout-trade-planner plan with the drawdown-circuit-breaker decision and the optional pre-trade-discipline-gate decision into a gated BUY signal list (entry trigger, limit, stop, target, whole-share quantity) as machine-readable JSON plus a short summary. Use when the user wants a clean signal list from VCP breakout plans before placing or handing orders to order-executor. Signals are mechanical rule output, not investment advice. Never contacts a broker.
{: .fs-6 .fw-300 }

<span class="badge badge-free">No API</span>

[Download Skill Package (.skill)](https://github.com/tradermonty/claude-trading-skills/raw/main/skill-packages/trade-signal-builder.skill){: .btn .btn-primary .fs-5 .mb-4 .mb-md-0 .mr-2 }
[View Source on GitHub](https://github.com/tradermonty/claude-trading-skills/tree/main/skills/trade-signal-builder){: .btn .fs-5 .mb-4 .mb-md-0 }

<details open markdown="block">
  <summary>Table of Contents</summary>
  {: .text-delta }
- TOC
{:toc}
</details>

---

## 1. Overview

Turn the actionable orders of a breakout trade plan into a short, gated list of BUY signals. Re-check every order against account-level gates and hard limits, and record every rejected candidate with its reason. The result feeds `order-executor` or manual order entry.

This skill makes no network calls and places no orders.

---

## 2. When to Use

- After `breakout-trade-planner` has produced a plan and the user asks for "the signals", "what to buy today" or a clean order list
- Before handing orders to `order-executor`
- When the user wants one artifact that shows which candidates passed the circuit breaker and discipline gate and which were blocked

---

## 3. Prerequisites

- Python 3.9+ and `requirements.txt` installed (`tzdata` supplies the America/New_York time zone on Windows)
- A `breakout_trade_plan_*.json` from `breakout-trade-planner` (schema_version `1.0`)
- A `circuit_breaker_decision_*.json` from `drawdown-circuit-breaker` (required, fail closed)
- Optional: a `pre_trade_discipline_decision` JSON from `pre-trade-discipline-gate`
- No API keys

---

## 4. Quick Start

```bash
python3 skills/trade-signal-builder/scripts/build_trade_signals.py \
  --plan reports/breakout_trade_plan_YYYY-MM-DD_HHMMSS.json \
  --circuit-breaker reports/circuit_breaker_decision_YYYY-MM-DD_HHMMSS.json \
  --discipline-gate reports/pre-trade-discipline/pre_trade_discipline_decision_YYYY-MM-DD.json \
  --max-risk-pct-per-trade 1.0 \
  --max-position-pct 10 \
  --output-dir reports/
```

---

## 5. Workflow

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

---

## 6. Resources

**References:**

- `skills/trade-signal-builder/references/signal_contract.md`

**Scripts:**

- `skills/trade-signal-builder/scripts/build_trade_signals.py`
