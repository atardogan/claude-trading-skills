# Order Executor Safety Model

The executor sits between rule output and a broker. Each lock answers one failure that would otherwise send an unwanted order.

## Failure → lock

| Failure | Lock |
|---------|------|
| A script or agent runs the executor by accident | Dry-run is the default and makes no network call |
| Paper keys and live keys are mixed up | Paper mode refuses `ALPACA_PAPER=false`; live mode requires it |
| Live mode started by automation | Live needs an env token, a CLI flag and a typed confirmation on an interactive terminal; a non-TTY stdin aborts |
| The trader wants everything stopped now | Kill-switch file, checked at start and before every order |
| Trading after a drawdown limit | Fresh circuit-breaker decision required (today, `TRADING_ALLOWED`) |
| Account shrank since the plan was built | Risk and size use the smaller of broker equity and plan equity |
| A bad plan produces a huge order | Per-trade risk, position-size and run-total limits; max orders per run |
| Yesterday's plan sent today | Session check against the broker clock |
| The same signal sent twice (retry, rerun) | `client_order_id = signal_id`; journal and broker lookup before sending |
| Adding to a position unintentionally | Skip symbols with a position or open order |
| Orders not visible to later reviews | Journal line per order and a trader-memory-core thesis |

## Kill switch

Stop all sending:

```bash
mkdir -p state/order-executor && touch state/order-executor/KILL_SWITCH
```

Resume by deleting the file. The kill switch does not cancel orders already at the broker; cancel those in the Alpaca dashboard.

## Bracket order shape

```json
{
  "symbol": "NVDA", "qty": "64", "side": "buy",
  "type": "stop_limit", "stop_price": "120.62", "limit_price": "122.90",
  "time_in_force": "day", "order_class": "bracket",
  "take_profit": {"limit_price": "138.30"},
  "stop_loss": {"stop_price": "115.20"},
  "client_order_id": "sig_nvda_20261217_abcd1234"
}
```

A `day` entry that does not trigger expires at the close together with its bracket legs.

## Recommended rollout

1. Dry-run daily and compare the orders with the plan by hand.
2. Paper for several weeks; review fills, slippage and journal entries weekly.
3. Live only by the user's own decision, starting with smaller `--max-risk-pct-per-trade`.
