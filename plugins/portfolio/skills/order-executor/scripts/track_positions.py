#!/usr/bin/env python3
"""Follow submitted bracket orders after they are sent (the fill tracker).

For every order in the executor journal that is not finished yet it asks
Alpaca what happened and keeps trader-memory-core in step:

* entry filled              -> thesis ACTIVE (``open-position``) at the fill price
* entry ended unfilled      -> thesis INVALIDATED ("entry order expired unfilled")
* stop or target leg filled -> thesis CLOSED (``stop_hit`` / ``target_hit``)

It never sends, changes or cancels an order. It also writes the open positions
in the shape exit-manager reads, with the highest price seen since entry kept
between runs, and warns when a position has no live protective stop.

    python3 track_positions.py --mode paper --state-dir state --output-dir reports
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from execute_orders import load_env_file  # noqa: E402

REPO_ROOT = _SCRIPTS_DIR.parents[2]
WAITING = {
    "new",
    "accepted",
    "pending_new",
    "accepted_for_bidding",
    "held",
    "partially_filled",
    "calculated",
    "pending_replace",
    "replaced",
    "suspended",
    "stopped",
}
ENDED = {"canceled", "expired", "rejected", "done_for_day", "pending_cancel"}
LIVE_LEG = WAITING | {"pending_cancel"}
FINAL_STAGES = {"closed", "unfilled", "closed_outside"}


def _date(ts: str | None) -> str:
    return (ts or datetime.now(timezone.utc).isoformat())[:10]


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --- inputs -------------------------------------------------------------------


def load_submitted(journal: Path) -> dict[str, dict]:
    """Submitted rows of the executor journal, by signal id (last row wins)."""
    rows: dict[str, dict] = {}
    if not journal.is_file():
        return rows
    for line in journal.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("status") == "submitted" and row.get("signal_id"):
            rows[row["signal_id"]] = row
    return rows


def find_thesis(theses_dir: Path, signal_id: str) -> str | None:
    """The thesis the executor registered for this signal (its id is in the text)."""
    if not theses_dir.is_dir():
        return None
    for path in sorted(theses_dir.rglob("th_*.yaml")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if signal_id in text:
            return path.stem
    return None


def load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# --- reading an order -----------------------------------------------------------


def leg_kind(leg: dict) -> str:
    return "stop_loss" if str(leg.get("type", "")).startswith("stop") else "take_profit"


def read_order(order: dict) -> dict:
    """What the entry and its two legs did, in plain fields."""
    status = str(order.get("status", "")).lower()
    filled = _num(order.get("filled_qty")) or 0.0
    if status == "filled" or (status in ENDED and filled > 0):
        entry = "filled"
    elif status in ENDED:
        entry = "unfilled"
    else:
        entry = "waiting"
    legs = []
    for leg in order.get("legs") or []:
        legs.append(
            {
                "kind": leg_kind(leg),
                "status": str(leg.get("status", "")).lower(),
                "price": _num(leg.get("filled_avg_price")),
                "at": leg.get("filled_at"),
            }
        )
    return {
        "broker_status": status,
        "entry": entry,
        "fill_price": _num(order.get("filled_avg_price")),
        "fill_at": order.get("filled_at"),
        "filled_qty": filled,
        "ended_at": order.get("canceled_at") or order.get("expired_at") or order.get("failed_at"),
        "legs": legs,
    }


def filled_leg(info: dict) -> dict | None:
    for leg in info["legs"]:
        if leg["status"] == "filled":
            return leg
    return None


def has_live_stop(info: dict) -> bool:
    return any(leg["kind"] == "stop_loss" and leg["status"] in LIVE_LEG for leg in info["legs"])


# --- one signal -------------------------------------------------------------------


def step_signal(track: dict, info: dict, held: bool) -> tuple[str | None, list[str]]:
    """Return (action, warnings); action is open / close / unfilled / None."""
    stage = track.get("stage", "submitted")
    warnings: list[str] = []
    if stage == "submitted":
        if info["entry"] == "filled":
            return "open", warnings
        if info["entry"] == "unfilled":
            return "unfilled", warnings
        return None, warnings
    if stage != "active":
        return None, warnings
    if filled_leg(info):
        return "close", warnings
    if not held:
        warnings.append(
            f"{track['symbol']}: position is gone but neither bracket leg filled; "
            "it was closed outside the system, so the thesis is left for you to close"
        )
        return "outside", warnings
    if not has_live_stop(info):
        states = ", ".join(f"{leg['kind']}={leg['status']}" for leg in info["legs"]) or "no legs"
        warnings.append(
            f"{track['symbol']}: open position has no live stop order ({states}); "
            "it is unprotected until a stop is placed"
        )
    return None, warnings


def plan_action(action: str, info: dict) -> tuple[dict, tuple | None]:
    """Local stage update and the trader-memory-core call (name, kwargs) it needs."""
    if action == "open":
        date = _date(info["fill_at"])
        update = {
            "stage": "active",
            "entry_price": info["fill_price"],
            "entry_date": date,
            "qty": info["filled_qty"],
            "highest_price": info["fill_price"],
        }
        call = (
            "open_position",
            {
                "price": info["fill_price"],
                "date": date,
                "shares": info["filled_qty"],
                "reason": f"bracket entry filled at {info['fill_price']}",
            },
        )
        return update, call
    if action == "close":
        leg = filled_leg(info)
        reason = "stop_hit" if leg["kind"] == "stop_loss" else "target_hit"
        date = _date(leg["at"])
        update = {
            "stage": "closed",
            "exit_reason": reason,
            "exit_price": leg["price"],
            "exit_date": date,
        }
        return update, ("close", {"exit_reason": reason, "price": leg["price"], "date": date})
    if action == "unfilled":
        date = _date(info["ended_at"])
        reason = f"entry order {info['broker_status']} unfilled"
        return {"stage": "unfilled", "ended": date}, (
            "invalidate",
            {"reason": reason, "date": date},
        )
    return {"stage": "closed_outside"}, None


def apply_action(action: str, track: dict, info: dict, memory: Any) -> None:
    """Record in trader-memory-core first; move the local stage only if that worked.

    A failed write leaves the stage as it was, so the next run sees the same
    change again and retries it.
    """
    update, call = plan_action(action, info)
    thesis = track.get("thesis_id")
    if call and thesis:
        name, kwargs = call
        try:
            getattr(memory, name)(thesis, **kwargs)
        except Exception as exc:  # noqa: BLE001 - reported, retried next run
            track["memory_error"] = str(exc)
            return
    track.update(update)
    track.pop("memory_error", None)


# --- positions for exit-manager -------------------------------------------------


def positions_for_exit(positions: list[dict], tracks: dict[str, dict], today: str) -> list[dict]:
    by_symbol = {t["symbol"]: t for t in tracks.values() if t.get("stage") == "active"}
    out = []
    for pos in positions:
        symbol = pos.get("symbol")
        current = _num(pos.get("current_price"))
        entry = _num(pos.get("avg_entry_price"))
        qty = _num(pos.get("qty"))
        if not symbol or not current or not entry or not qty or qty <= 0:
            continue
        track = by_symbol.get(symbol, {})
        highest = max(_num(track.get("highest_price")) or entry, current)
        if track:
            track["highest_price"] = highest
        days = 0
        if track.get("entry_date"):
            days = (
                datetime.fromisoformat(today) - datetime.fromisoformat(track["entry_date"])
            ).days
        out.append(
            {
                "symbol": symbol,
                "qty": qty,
                "avg_entry_price": entry,
                "current_price": current,
                "highest_price": highest,
                "unrealized_plpc": _num(pos.get("unrealized_plpc")) or 0.0,
                "days_held": max(days, 0),
            }
        )
    return out


# --- run --------------------------------------------------------------------------


def track(
    *, broker: Any, memory: Any, journal: Path, theses_dir: Path, state_path: Path, today: str
) -> dict:
    tracks: dict[str, dict] = load_json(state_path, {})
    for sid, row in load_submitted(journal).items():
        tracks.setdefault(
            sid,
            {"symbol": row["symbol"], "order_id": row.get("broker_order_id"), "stage": "submitted"},
        )
    positions = broker.list_positions()
    held = {p.get("symbol") for p in positions}
    events, warnings, errors = [], [], []
    for sid, t in tracks.items():
        if t.get("stage") in FINAL_STAGES:
            continue
        if not t.get("thesis_id"):
            t["thesis_id"] = find_thesis(theses_dir, sid)
        try:
            order = broker.get_order(t["order_id"]) if t.get("order_id") else None
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{t['symbol']}: {exc}")
            continue
        if order is None:
            errors.append(f"{t['symbol']}: broker does not know order {t.get('order_id')}")
            continue
        info = read_order(order)
        t["broker_status"] = info["broker_status"]
        t["legs"] = info["legs"]
        action, warns = step_signal(t, info, t["symbol"] in held)
        warnings.extend(warns)
        if action:
            apply_action(action, t, info, memory)
            events.append({"signal_id": sid, "symbol": t["symbol"], "action": action})
        if t.get("memory_error"):
            errors.append(f"{t['symbol']}: trader-memory-core: {t['memory_error']}")
    exits = positions_for_exit(positions, tracks, today)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(tracks, indent=2, default=str), encoding="utf-8")
    return {
        "tracks": tracks,
        "events": events,
        "warnings": warnings,
        "errors": errors,
        "exits": exits,
    }


def summarize(result: dict) -> dict:
    stages: dict[str, int] = {}
    for t in result["tracks"].values():
        stages[t.get("stage", "?")] = stages.get(t.get("stage", "?"), 0) + 1
    return {
        "waiting": stages.get("submitted", 0),
        "active": stages.get("active", 0),
        "closed": stages.get("closed", 0) + stages.get("closed_outside", 0),
        "unfilled": stages.get("unfilled", 0),
        "events": len(result["events"]),
        "warnings": len(result["warnings"]),
        "errors": len(result["errors"]),
    }


ACTION_TR = {
    "open": "entry filled, thesis ACTIVE",
    "close": "bracket leg filled, thesis CLOSED",
    "unfilled": "entry ended unfilled, thesis INVALIDATED",
    "outside": "closed outside the system",
}


def write_reports(result: dict, out_dir: Path, mode: str, now: datetime) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y-%m-%d_%H%M%S")
    summary = summarize(result)
    doc = {
        "schema_version": "1.0",
        "generated_at": now.isoformat(),
        "mode": mode,
        "summary": summary,
        "events": result["events"],
        "warnings": result["warnings"],
        "errors": result["errors"],
        "positions": result["exits"],
        "orders": result["tracks"],
    }
    js = out_dir / f"position_tracker_{mode}_{stamp}.json"
    js.write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")
    exits = out_dir / f"positions_for_exit_{mode}_{stamp}.json"
    exits.write_text(json.dumps({"positions": result["exits"]}, indent=2), encoding="utf-8")
    lines = [
        f"# Position tracker ({mode}) {now:%Y-%m-%d %H:%M} UTC",
        "",
        "Reads Alpaca only; it never sends, changes or cancels an order.",
        "",
        "| Waiting | Open | Closed | Unfilled |",
        "|---|---|---|---|",
        f"| {summary['waiting']} | {summary['active']} | {summary['closed']} | {summary['unfilled']} |",
        "",
    ]
    for title, items in (
        (
            "Changes this run",
            [f"{e['symbol']}: {ACTION_TR[e['action']]}" for e in result["events"]],
        ),
        ("Warnings", result["warnings"]),
        ("Errors", result["errors"]),
    ):
        if items:
            lines += [f"## {title}", "", *[f"- {i}" for i in items], ""]
    if result["exits"]:
        lines += ["## Open positions", "", "| Symbol | Qty | Entry | Now | High | Days |"]
        lines.append("|---|---|---|---|---|---|")
        for p in result["exits"]:
            lines.append(
                f"| {p['symbol']} | {p['qty']:g} | {p['avg_entry_price']:.2f} | "
                f"{p['current_price']:.2f} | {p['highest_price']:.2f} | {p['days_held']} |"
            )
    md = js.with_suffix(".md")
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return js, exits


def main(argv: list[str] | None = None, *, broker=None, memory=None) -> int:
    parser = argparse.ArgumentParser(description="Follow submitted bracket orders (read-only)")
    parser.add_argument("--mode", choices=("paper",), default="paper")
    parser.add_argument("--env-file", default=str(REPO_ROOT / ".env"))
    parser.add_argument("--state-dir", default=str(REPO_ROOT / "state"))
    parser.add_argument("--output-dir", default=str(REPO_ROOT / "reports"))
    args = parser.parse_args(argv)

    state = Path(args.state_dir)
    if broker is None:
        env = dict(os.environ)
        if Path(args.env_file).is_file():
            load_env_file(Path(args.env_file), env)
        if not env.get("ALPACA_API_KEY") or not env.get("ALPACA_SECRET_KEY"):
            print("ERROR: ALPACA_API_KEY and ALPACA_SECRET_KEY are required", file=sys.stderr)
            return 1
        from alpaca_broker import AlpacaBroker

        broker = AlpacaBroker(env["ALPACA_API_KEY"], env["ALPACA_SECRET_KEY"], paper=True)
    if memory is None:
        from memory_recorder import TraderMemoryRecorder

        memory = TraderMemoryRecorder(state / "theses")
    now = datetime.now(timezone.utc)
    result = track(
        broker=broker,
        memory=memory,
        journal=state / "order-executor" / f"journal_{args.mode}.jsonl",
        theses_dir=state / "theses",
        state_path=state / "order-executor" / f"positions_state_{args.mode}.json",
        today=now.date().isoformat(),
    )
    js, exits = write_reports(result, Path(args.output_dir), args.mode, now)
    s = summarize(result)
    print(
        f"waiting={s['waiting']} open={s['active']} closed={s['closed']} unfilled={s['unfilled']} "
        f"changes={s['events']} warnings={s['warnings']} errors={s['errors']}"
    )
    for w in result["warnings"]:
        print(f"WARNING: {w}")
    print(f"Report: {js}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
