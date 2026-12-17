# Trade Signal Contract (schema_version 1.0)

The `trade_signals_*.json` artifact is the only input `order-executor` accepts. Fields not listed here may be added later; consumers must ignore unknown fields.

## Top level

| Field | Type | Meaning |
|-------|------|---------|
| `schema_version` | string | Always `"1.0"` for this contract |
| `skill` | string | `"trade-signal-builder"` |
| `generated_at` | ISO-8601 | Wall-clock time the file was written (UTC) |
| `as_of` | ISO-8601 | Decision time used for the staleness check |
| `disclaimer` | string | Fixed statement that signals are rule output, not investment advice |
| `account_size` | number | Account equity taken from the plan |
| `limits` | object | `max_risk_pct_per_trade`, `max_position_pct` used for the checks |
| `gate.circuit_breaker` | string or null | Circuit-breaker recommendation as read |
| `gate.circuit_breaker_data_quality` | string or null | Circuit-breaker data quality as read |
| `gate.discipline_gate` | string or null | Discipline-gate `overall_decision`, or null when not provided |
| `trading_allowed` | bool | False when the circuit breaker does not allow new entries |
| `summary` | object | `signal_count`, `blocked_count`, `total_risk_dollars`, `total_risk_pct` |
| `signals` | array | Signals that passed every check |
| `blocked` | array | `{symbol, reasons[]}` for every candidate that did not pass |
| `warnings` | array of string | Non-blocking notes (e.g. discipline gate not provided) |
| `inputs` | object | Source file paths |

## Signal

| Field | Type | Meaning |
|-------|------|---------|
| `signal_id` | string | Deterministic id: `sig_<symbol>_<YYYYMMDD>_<8 hex>`; the hash covers symbol, session, the four prices and qty |
| `action` | string | `"BUY"` (long entries only) |
| `symbol` | string | Upper-case ticker |
| `entry_type` | string | `"stop_limit"`: buy when price trades at `entry_trigger`, pay at most `entry_limit` |
| `entry_trigger` | number | Stop price of the entry (pivot + buffer) |
| `entry_limit` | number | Limit price of the entry (worst acceptable fill) |
| `stop_loss` | number | Protective stop price |
| `take_profit` | number | Profit-target limit price |
| `qty` | integer | Whole shares |
| `risk_per_share` | number | `entry_limit − stop_loss` |
| `risk_dollars` | number | Larger of planner figure and `qty × risk_per_share` |
| `risk_pct_of_account` | number | `risk_dollars / account_size × 100` |
| `position_value` | number | Larger of planner figure and `qty × entry_limit` |
| `valid_for_session` | date | XNYS session the plan was built for |
| `source` | object | `decision_code`, `rating_band`, `composite_score`, `sector` from the plan |

## Consumer rules

- Treat `trading_allowed: false` as "send nothing", even if `signals` were edited by hand.
- Re-check `valid_for_session` against the current ET date at send time.
- Use `signal_id` as the broker `client_order_id` so a signal can be sent at most once.
