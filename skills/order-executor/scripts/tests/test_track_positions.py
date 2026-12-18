"""Tests for the fill tracker (track_positions.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import track_positions as tp  # noqa: E402


def leg(kind: str, status: str, price=None, at=None) -> dict:
    return {
        "type": "stop" if kind == "stop" else "limit",
        "status": status,
        "filled_avg_price": price,
        "filled_at": at,
    }


def order(status="accepted", filled_qty="0", price=None, at=None, legs=None) -> dict:
    return {
        "status": status,
        "filled_qty": filled_qty,
        "filled_avg_price": price,
        "filled_at": at,
        "legs": legs if legs is not None else [leg("limit", "held"), leg("stop", "held")],
    }


class FakeBroker:
    def __init__(self, orders: dict, positions: list | None = None):
        self.orders = orders
        self.positions = positions or []

    def get_order(self, order_id):
        return self.orders.get(order_id)

    def list_positions(self):
        return self.positions


class FakeMemory:
    def __init__(self, fail: bool = False):
        self.calls = []
        self.fail = fail

    def _do(self, *call):
        if self.fail:
            raise RuntimeError("cli down")
        self.calls.append(call)

    def open_position(self, thesis_id, *, price, date, shares, reason):
        self._do("open", thesis_id, price, date, shares)

    def close(self, thesis_id, *, exit_reason, price, date):
        self._do("close", thesis_id, exit_reason, price, date)

    def invalidate(self, thesis_id, *, reason, date):
        self._do("invalidate", thesis_id, date)


def setup_state(tmp_path: Path, signal_id="sig_gen_1", symbol="GEN") -> Path:
    state = tmp_path / "state"
    (state / "order-executor").mkdir(parents=True)
    (state / "theses").mkdir()
    row = {
        "signal_id": signal_id,
        "symbol": symbol,
        "status": "submitted",
        "broker_order_id": "ord-1",
    }
    (state / "order-executor" / "journal_paper.jsonl").write_text(
        json.dumps({"signal_id": "x", "status": "dry_run"}) + "\n" + json.dumps(row) + "\n",
        encoding="utf-8",
    )
    (state / "theses" / "th_gen_pvt_1.yaml").write_text(
        f"thesis_id: th_gen_pvt_1\nstatus: ENTRY_READY\nreason: client_order_id {signal_id}\n",
        encoding="utf-8",
    )
    return state


def run(state: Path, broker, memory, today="2026-12-22") -> dict:
    return tp.track(
        broker=broker,
        memory=memory,
        journal=state / "order-executor" / "journal_paper.jsonl",
        theses_dir=state / "theses",
        state_path=state / "order-executor" / "positions_state_paper.json",
        today=today,
    )


def saved(state: Path) -> dict:
    return json.loads((state / "order-executor" / "positions_state_paper.json").read_text())


def test_waiting_order_changes_nothing(tmp_path):
    state = setup_state(tmp_path)
    mem = FakeMemory()
    result = run(state, FakeBroker({"ord-1": order()}), mem)
    assert result["events"] == [] and mem.calls == []
    track = saved(state)["sig_gen_1"]
    assert track["stage"] == "submitted"
    assert track["thesis_id"] == "th_gen_pvt_1"


def test_fill_opens_the_thesis(tmp_path):
    state = setup_state(tmp_path)
    mem = FakeMemory()
    filled = order(
        "filled", "1", "31.30", "2026-12-18T15:01:00Z", [leg("limit", "new"), leg("stop", "new")]
    )
    result = run(state, FakeBroker({"ord-1": filled}), mem)
    assert mem.calls == [("open", "th_gen_pvt_1", 31.3, "2026-12-18", 1.0)]
    assert result["events"][0]["action"] == "open"
    assert saved(state)["sig_gen_1"]["stage"] == "active"


def test_target_leg_closes_the_thesis(tmp_path):
    state = setup_state(tmp_path)
    mem = FakeMemory()
    filled = order(
        "filled", "1", "31.30", "2026-12-18T15:01:00Z", [leg("limit", "new"), leg("stop", "new")]
    )
    run(state, FakeBroker({"ord-1": filled}, [{"symbol": "GEN"}]), mem)
    done = order(
        "filled",
        "1",
        "31.30",
        "2026-12-18T15:01:00Z",
        [leg("limit", "filled", "34.50", "2026-12-22T16:00:00Z"), leg("stop", "canceled")],
    )
    run(state, FakeBroker({"ord-1": done}), mem)
    assert mem.calls[-1] == ("close", "th_gen_pvt_1", "target_hit", 34.5, "2026-12-22")
    assert saved(state)["sig_gen_1"]["stage"] == "closed"


def test_stop_leg_closes_as_stop_hit(tmp_path):
    state = setup_state(tmp_path)
    mem = FakeMemory()
    filled = order(
        "filled", "1", "31.30", "2026-12-18T15:01:00Z", [leg("limit", "new"), leg("stop", "new")]
    )
    run(state, FakeBroker({"ord-1": filled}, [{"symbol": "GEN"}]), mem)
    hit = order(
        "filled",
        "1",
        "31.30",
        "2026-12-18T15:01:00Z",
        [leg("limit", "canceled"), leg("stop", "filled", "29.95", "2026-12-19T15:00:00Z")],
    )
    run(state, FakeBroker({"ord-1": hit}), mem)
    assert mem.calls[-1][2] == "stop_hit"


def test_unfilled_entry_invalidates(tmp_path):
    state = setup_state(tmp_path)
    mem = FakeMemory()
    expired = order("expired", legs=[leg("limit", "canceled"), leg("stop", "canceled")])
    expired["expired_at"] = "2026-12-18T21:00:00Z"
    run(state, FakeBroker({"ord-1": expired}), mem)
    assert mem.calls == [("invalidate", "th_gen_pvt_1", "2026-12-18")]
    assert saved(state)["sig_gen_1"]["stage"] == "unfilled"


def test_open_position_without_live_stop_warns(tmp_path):
    state = setup_state(tmp_path)
    mem = FakeMemory()
    filled = order(
        "filled", "1", "31.30", "2026-12-18T15:01:00Z", [leg("limit", "new"), leg("stop", "new")]
    )
    pos = [{"symbol": "GEN", "qty": "1", "avg_entry_price": "31.3", "current_price": "32"}]
    run(state, FakeBroker({"ord-1": filled}, pos), mem)
    gone = order(
        "filled",
        "1",
        "31.30",
        "2026-12-18T15:01:00Z",
        [leg("limit", "canceled"), leg("stop", "canceled")],
    )
    result = run(state, FakeBroker({"ord-1": gone}, pos), mem)
    assert any("no live stop" in w for w in result["warnings"])


def test_position_closed_outside_is_not_auto_closed(tmp_path):
    state = setup_state(tmp_path)
    mem = FakeMemory()
    filled = order(
        "filled", "1", "31.30", "2026-12-18T15:01:00Z", [leg("limit", "new"), leg("stop", "new")]
    )
    run(state, FakeBroker({"ord-1": filled}, [{"symbol": "GEN"}]), mem)
    result = run(state, FakeBroker({"ord-1": filled}, []), mem)
    assert any("closed outside" in w for w in result["warnings"])
    assert all(c[0] != "close" for c in mem.calls)
    assert saved(state)["sig_gen_1"]["stage"] == "closed_outside"


def test_memory_error_is_reported_and_retried(tmp_path):
    state = setup_state(tmp_path)
    filled = order(
        "filled", "1", "31.30", "2026-12-18T15:01:00Z", [leg("limit", "new"), leg("stop", "new")]
    )
    result = run(state, FakeBroker({"ord-1": filled}), FakeMemory(fail=True))
    assert result["errors"] and "cli down" in result["errors"][0]
    mem = FakeMemory()
    run(state, FakeBroker({"ord-1": filled}), mem)
    assert saved(state)["sig_gen_1"]["stage"] == "active"
    assert "memory_error" not in saved(state)["sig_gen_1"]


def test_unknown_order_is_an_error(tmp_path):
    state = setup_state(tmp_path)
    result = run(state, FakeBroker({}), FakeMemory())
    assert "does not know order" in result["errors"][0]


def test_positions_for_exit_keeps_highest_price(tmp_path):
    state = setup_state(tmp_path)
    mem = FakeMemory()
    filled = order(
        "filled", "2", "31.30", "2026-12-18T15:01:00Z", [leg("limit", "new"), leg("stop", "new")]
    )
    pos = {"symbol": "GEN", "qty": "2", "avg_entry_price": "31.3", "unrealized_plpc": "0.05"}
    run(state, FakeBroker({"ord-1": filled}, [{**pos, "current_price": "34"}]), mem)
    result = run(state, FakeBroker({"ord-1": filled}, [{**pos, "current_price": "33"}]), mem)
    (p,) = result["exits"]
    assert p["highest_price"] == 34.0 and p["current_price"] == 33.0
    assert p["days_held"] == 4 and p["unrealized_plpc"] == 0.05


def test_main_writes_reports(tmp_path):
    state = setup_state(tmp_path)
    out = tmp_path / "reports"
    rc = tp.main(
        ["--state-dir", str(state), "--output-dir", str(out)],
        broker=FakeBroker({"ord-1": order()}),
        memory=FakeMemory(),
    )
    assert rc == 0
    assert list(out.glob("position_tracker_paper_*.json"))
    assert list(out.glob("position_tracker_paper_*.md"))
    exits = list(out.glob("positions_for_exit_paper_*.json"))
    assert json.loads(exits[0].read_text()) == {"positions": []}
