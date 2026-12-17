---
layout: default
title: "Order Executor"
grand_parent: 日本語
parent: スキルガイド
nav_order: 49
lang_peer: /en/skills/order-executor/
permalink: /ja/skills/order-executor/
generated: true
---

# Order Executor
{: .no_toc }

Send trade-signal-builder BUY signals to Alpaca as bracket orders (stop-limit entry + stop loss + take profit) behind safety locks - dry-run by default, then paper; live only with an explicit flag, an environment token and a typed terminal confirmation. Enforces kill switch, fresh circuit breaker, per-trade/position/run risk limits, whole shares, market clock, idempotent client_order_id, and records every order in trader-memory-core. Use when the user wants to preview or place the orders from a trade_signals JSON.
{: .fs-6 .fw-300 }

<span class="badge badge-free">API不要</span> <span class="badge badge-optional">Alpaca任意</span>

[スキルパッケージをダウンロード (.skill)](https://github.com/tradermonty/claude-trading-skills/raw/main/skill-packages/order-executor.skill){: .btn .btn-primary .fs-5 .mb-4 .mb-md-0 .mr-2 }
[GitHubでソースを見る](https://github.com/tradermonty/claude-trading-skills/tree/main/skills/order-executor){: .btn .fs-5 .mb-4 .mb-md-0 }

> **Note:** This page has not yet been translated into Japanese.
> Please refer to the [English version]({{ '/en/skills/order-executor/' | relative_url }}) for the full guide.
{: .warning }

---

[English版ガイドを見る]({{ '/en/skills/order-executor/' | relative_url }}){: .btn .btn-primary .fs-5 .mb-4 .mb-md-0 .mr-2 }
