"""Record submitted orders in trader-memory-core through its own CLI.

Each submitted bracket order becomes a manual `pivot_breakout` thesis that is
moved to ENTRY_READY with the broker order id in the reason. Fills (ACTIVE) are
recorded later with trader-memory-core's `open-position` once the entry fills.
Writes are sequential: one order at a time, never concurrent.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_CLI = (
    Path(__file__).resolve().parents[2] / "trader-memory-core" / "scripts" / "trader_memory_cli.py"
)
_REGISTERED_RE = re.compile(r"Registered \d+ thesis\(es\): (\S+)")
SUBPROCESS_TIMEOUT = 120


class MemoryRecordError(RuntimeError):
    pass


class TraderMemoryRecorder:
    def __init__(self, state_dir: Path, cli_path: Path = DEFAULT_CLI, python: str | None = None):
        self.state_dir = Path(state_dir)
        self.cli_path = Path(cli_path)
        self.python = python or sys.executable

    def _run(self, args: list[str]) -> str:
        if not self.cli_path.is_file():
            raise MemoryRecordError(f"trader-memory-core CLI not found: {self.cli_path}")
        proc = subprocess.run(
            [self.python, str(self.cli_path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SUBPROCESS_TIMEOUT,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise MemoryRecordError(f"trader-memory-core {args[0]} failed: {tail}")
        return proc.stdout

    def record(self, signal: dict[str, Any], order: dict[str, Any], mode: str) -> dict[str, Any]:
        order_id = order.get("id")
        record = {
            "ticker": signal["symbol"],
            "thesis_type": "pivot_breakout",
            "thesis_statement": (
                f"{signal['symbol']} VCP breakout bracket order ({mode}) sent by order-executor "
                f"from signal {signal['signal_id']}"
            ),
            "setup_type": "vcp_breakout",
            "direction": "long",
            "entry_price": signal["entry_limit"],
            "entry_date": signal["valid_for_session"],
            "shares": signal["qty"],
            "stop_loss": signal["stop_loss"],
            "take_profit": signal["take_profit"],
            "notes": f"broker_order_id={order_id}; client_order_id={signal['signal_id']}",
        }
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manual_record.json"
            path.write_text(json.dumps(record), encoding="utf-8")
            out = self._run(
                [
                    "ingest",
                    "--source",
                    "manual",
                    "--input",
                    str(path),
                    "--state-dir",
                    str(self.state_dir),
                ]
            )
        match = _REGISTERED_RE.search(out)
        if not match:
            raise MemoryRecordError(f"could not read thesis id from ingest output: {out[-200:]}")
        thesis_id = match.group(1).rstrip(",")
        self._run(
            [
                "store",
                "--state-dir",
                str(self.state_dir),
                "transition",
                thesis_id,
                "ENTRY_READY",
                "--reason",
                f"{mode} bracket order {order_id} submitted (client_order_id {signal['signal_id']})",
            ]
        )
        return {"thesis_id": thesis_id, "status": "ENTRY_READY"}

    # -- lifecycle after submission (used by track_positions.py) -------------

    def _store(self, *args: str) -> str:
        return self._run(["store", "--state-dir", str(self.state_dir), *args])

    def open_position(
        self, thesis_id: str, *, price: float, date: str, shares: float, reason: str
    ) -> None:
        self._store(
            "open-position",
            thesis_id,
            "--actual-price",
            str(price),
            "--actual-date",
            date,
            "--shares",
            str(shares),
            "--allow-gap-fill",
            "--reason",
            reason,
        )

    def close(self, thesis_id: str, *, exit_reason: str, price: float, date: str) -> None:
        self._store(
            "close",
            thesis_id,
            "--exit-reason",
            exit_reason,
            "--actual-price",
            str(price),
            "--actual-date",
            date,
        )

    def invalidate(self, thesis_id: str, *, reason: str, date: str) -> None:
        self._store(
            "terminate",
            thesis_id,
            "--terminal-status",
            "INVALIDATED",
            "--exit-reason",
            reason,
            "--actual-date",
            date,
        )
