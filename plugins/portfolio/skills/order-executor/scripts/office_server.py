#!/usr/bin/env python3
"""Local server for the 3D trading office view.

Serves ``assets/office/index.html`` and a read-only ``/api/state`` JSON built
from the repository's ``state/`` and ``reports/`` folders: the daily runner's
step events (``state/pipeline_events.jsonl``) plus one live line per office
worker taken from the newest report each skill wrote. It binds to 127.0.0.1
only, reads no keys, and changes nothing on disk.

Usage:
    python3 skills/order-executor/scripts/office_server.py
    python3 skills/order-executor/scripts/office_server.py --port 8765 --backup-dest ../trading-backups
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPTS_DIR.parent
REPO_ROOT = SKILL_DIR.parents[1]
PAGE = SKILL_DIR / "assets" / "office" / "index.html"
EVENTS_NAME = "pipeline_events.jsonl"
MAX_EVENTS = 400

FTD_STATUS = {
    "confirmed_uptrend": "yükseliş onaylı",
    "uptrend_under_pressure": "yükseliş baskı altında",
    "market_in_correction": "piyasa düzeltmede",
    "rally_attempt": "dönüş denemesi",
}
REGIME = {
    "contraction": "daralma",
    "expansion": "genişleme",
    "recovery": "toparlanma",
    "late_cycle": "geç döngü",
    "transitional": "geçiş",
}


def _mtime_iso(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")


def newest(folder: Path, pattern: str) -> Path | None:
    files = [p for p in folder.glob(pattern) if p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def _load(folder: Path, pattern: str) -> tuple[dict | None, str | None]:
    path = newest(folder, pattern)
    if path is None:
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), _mtime_iso(path)
    except (OSError, ValueError):
        return None, _mtime_iso(path)


def read_events(state: Path, limit: int = MAX_EVENTS) -> tuple[list[dict], int]:
    """Last *limit* events with their absolute line index, and the total count."""
    path = state / EVENTS_NAME
    if not path.is_file():
        return [], 0
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out = []
    start = max(0, len(lines) - limit)
    for index in range(start, len(lines)):
        try:
            event = json.loads(lines[index])
        except ValueError:
            continue
        if isinstance(event, dict):
            out.append({**event, "i": index})
    return out, len(lines)


def _metric(text: str | None, at: str | None, level: str = "ok") -> dict:
    return {"text": text or "henüz rapor yok", "at": at, "level": level if text else "idle"}


def _trend(reports: Path) -> dict:
    d, at = _load(reports, "uptrend_analysis_*.json")
    c = (d or {}).get("composite") or {}
    if "composite_score" not in c:
        return _metric(None, at)
    score = c["composite_score"]
    return _metric(f"{score:.0f}/100 · {c.get('zone', '')}", at, "warn" if score < 40 else "ok")


def _ftd(reports: Path) -> dict:
    d, at = _load(reports, "ftd_detector_*.json")
    state = (d or {}).get("market_state") or {}
    if not state:
        return _metric(None, at)
    status = state.get("market_status", "")
    quality = ((d or {}).get("quality_score") or {}).get("total_score")
    text = FTD_STATUS.get(status, status)
    if quality is not None:
        text += f" · kalite {quality}"
    return _metric(text, at, "ok" if status == "confirmed_uptrend" else "warn")


def _macro(reports: Path) -> dict:
    d, at = _load(reports, "macro_regime_*.json")
    regime = ((d or {}).get("regime") or {}).get("current_regime")
    if not regime:
        return _metric(None, at)
    score = ((d or {}).get("composite") or {}).get("composite_score")
    level = "warn" if regime in ("contraction", "late_cycle") else "ok"
    return _metric(f"{REGIME.get(regime, regime)} · geçiş {score}/100", at, level)


def _top(reports: Path) -> dict:
    d, at = _load(reports, "market_top_*.json")
    c = (d or {}).get("composite") or {}
    if "composite_score" not in c:
        return _metric(None, at)
    zone = str(c.get("zone", ""))
    level = "bad" if zone.lower().startswith(("red", "critical")) else "warn"
    return _metric(f"risk {c['composite_score']}/100 · {zone}", at, level)


def _coach(reports: Path) -> dict:
    d, at = _load(reports, "exposure_posture_*.json")
    if not d or "recommendation" not in d:
        return _metric(None, at)
    rec = d["recommendation"]
    level = {"CASH_PRIORITY": "bad", "REDUCE_ONLY": "warn"}.get(rec, "ok")
    return _metric(f"{rec} · tavan %{d.get('exposure_ceiling_pct')}", at, level)


BREADTH_ZONE = {
    "Strong": "güçlü",
    "Healthy": "sağlıklı",
    "Neutral": "nötr",
    "Weakening": "zayıflıyor",
    "Critical": "kritik",
}


def _breadth(reports: Path) -> dict:
    d, at = _load(reports, "market_breadth_*.json")
    c = (d or {}).get("composite") or {}
    if "composite_score" not in c:
        return _metric(None, at)
    score = c["composite_score"]
    zone = BREADTH_ZONE.get(c.get("zone", ""), c.get("zone", ""))
    return _metric(f"{score:.0f}/100 · {zone}", at, "warn" if score < 40 else "ok")


def _tracker(reports: Path) -> dict:
    d, at = _load(reports, "position_tracker_*.json")
    s = (d or {}).get("summary")
    if s is None:
        return _metric(None, at)
    text = (
        f"{s.get('waiting', 0)} bekleyen · {s.get('active', 0)} açık · "
        f"{s.get('closed', 0)} kapandı · {s.get('unfilled', 0)} dolmadı"
    )
    level = "bad" if s.get("warnings") or s.get("errors") else "ok"
    return _metric(text, at, level)


def _exits(reports: Path) -> dict:
    tracker, _ = _load(reports, "position_tracker_*.json")
    if tracker is not None and not ((tracker.get("summary") or {}).get("active")):
        return _metric("açık pozisyon yok", None, "idle")
    d, at = _load(reports, "exit_manager_*.json")
    if not d or "total_positions" not in d:
        return _metric("açık pozisyon yok", None, "idle")
    sells = d.get("sells", 0)
    text = f"{d['total_positions']} pozisyon · {sells} çıkış önerisi"
    return _metric(text, at, "warn" if sells else "ok")


def _performance(reports: Path) -> dict:
    d, at = _load(reports, "weekly_digest_*.json")
    s = (d or {}).get("summary")
    if s is None:
        return _metric(None, at)
    n = s.get("total_trades", 0)
    if not n:
        return _metric("haftalık kapanan işlem yok", at, "idle")
    text = f"{n} işlem · kazanma %{s.get('win_rate', 0):.0f} · K/Z {s.get('total_realized_pnl', 0):+.0f}$"
    return _metric(text, at, "ok" if s.get("total_realized_pnl", 0) >= 0 else "warn")


def _gate(reports: Path) -> dict:
    d, at = _load(reports, "pre_trade_discipline_decision_*.json")
    if not d or "overall_decision" not in d:
        return _metric("kapalı (--discipline-gate ile açılır)", None, "idle")
    decision = d["overall_decision"]
    return _metric(f"karar {decision}", at, "ok" if decision == "GO" else "warn")


def _watchlist(state: Path) -> dict:
    path = state / "watchlist.txt"
    if not path.is_file():
        return _metric(None, None)
    count = len([s for s in path.read_text(encoding="utf-8").split() if s])
    return _metric(f"{count} hisse listede", _mtime_iso(path))


def _vcp(reports: Path) -> dict:
    d, at = _load(reports, "vcp_screener_*.json")
    if not d:
        return _metric(None, at)
    results = d.get("results") or []
    total = (d.get("summary") or {}).get("total", len(results))
    text = f"{total} hisse puanlandı"
    if results:
        best = results[0]
        text += f" · en iyi {best.get('symbol')} {best.get('composite_score')}"
    return _metric(text, at)


def _plan(reports: Path) -> dict:
    d, at = _load(reports, "breakout_trade_plan_*.json")
    s = (d or {}).get("summary") or {}
    if not s:
        return _metric(None, at)
    n = s.get("actionable_count", 0)
    return _metric(
        f"{n} uygun · {s.get('watchlist_count', 0)} izlemede · {s.get('rejected_count', 0)} elendi",
        at,
        "ok" if n else "idle",
    )


def _breaker(reports: Path) -> dict:
    d, at = _load(reports, "circuit_breaker_decision_*.json")
    rec = (d or {}).get("recommendation")
    if not rec:
        return _metric(None, at)
    return _metric(rec, at, "ok" if rec == "TRADING_ALLOWED" else "bad")


def _signals(reports: Path) -> dict:
    d, at = _load(reports, "trade_signals_*.json")
    s = (d or {}).get("summary")
    if s is None:
        return _metric(None, at)
    n = s.get("signal_count", 0)
    return _metric(
        f"{n} sinyal · {s.get('blocked_count', 0)} engellendi", at, "ok" if n else "idle"
    )


def _orders(reports: Path) -> dict:
    d, at = _load(reports, "order_execution_*.json")
    s = (d or {}).get("summary")
    if s is None:
        return _metric(None, at)
    text = (
        f"{d.get('mode', '')}: {s.get('submitted', 0)} gönderildi · "
        f"{s.get('blocked', 0)} engellendi · {s.get('errors', 0)} hata"
    )
    return _metric(text, at, "bad" if s.get("errors") else "ok")


def _guard(state: Path) -> dict:
    kill = state / "order-executor" / "KILL_SWITCH"
    if kill.exists():
        return _metric("ACİL DURDURMA AÇIK", _mtime_iso(kill), "bad")
    return _metric("tüm kilitler aktif · live kapalı", None)


def _memory(state: Path) -> dict:
    theses = state / "theses"
    files = list(theses.rglob("*.yaml")) if theses.is_dir() else []
    journal = state / "order-executor" / "journal_paper.jsonl"
    entries = 0
    if journal.is_file():
        entries = len(journal.read_text(encoding="utf-8", errors="replace").splitlines())
    return _metric(f"{len(files)} tez · {entries} emir kaydı", None)


def _backup(dest: Path | None) -> dict:
    if not dest or not dest.is_dir():
        return _metric(None, None)
    dirs = [p for p in dest.glob("trading-backup_*") if p.is_dir()]
    if not dirs:
        return _metric(None, None)
    last = max(dirs, key=lambda p: p.stat().st_mtime)
    return _metric(f"son yedek {last.name.removeprefix('trading-backup_')}", _mtime_iso(last))


def build_state(repo_root: Path = REPO_ROOT, backup_dest: Path | None = None) -> dict:
    state, reports = repo_root / "state", repo_root / "reports"
    events, total = read_events(state)
    workers = {
        "breadth": _breadth(reports),
        "tracker": _tracker(reports),
        "exitmgr": _exits(reports),
        "perf": _performance(reports),
        "gate": _gate(reports),
        "trend": _trend(reports),
        "ftd": _ftd(reports),
        "macro": _macro(reports),
        "top": _top(reports),
        "coach": _coach(reports),
        "list": _watchlist(state),
        "vcp": _vcp(reports),
        "planner": _plan(reports),
        "breaker": _breaker(reports),
        "signal": _signals(reports),
        "executor": _orders(reports),
        "guard": _guard(state),
        "memory": _memory(state),
        "backup": _backup(backup_dest),
    }
    return {
        "now": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "events": events,
        "event_count": total,
        "workers": workers,
    }


class OfficeServer(ThreadingHTTPServer):
    """Refuses a port another program holds (Windows would otherwise share it)."""

    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_handler(repo_root: Path, backup_dest: Path | None, page: Path = PAGE):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - http.server naming
            route = self.path.split("?", 1)[0]
            if route in ("/", "/index.html"):
                try:
                    self._send(200, page.read_bytes(), "text/html; charset=utf-8")
                except OSError:
                    self._send(500, b"office page missing", "text/plain; charset=utf-8")
            elif route == "/api/state":
                body = json.dumps(build_state(repo_root, backup_dest)).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")

        def log_message(self, fmt, *args):
            pass

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the 3D trading office on localhost")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    parser.add_argument("--backup-dest", help="backup folder shown on the archive desk")
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root)
    backup = Path(args.backup_dest) if args.backup_dest else None
    try:
        server = OfficeServer(("127.0.0.1", args.port), make_handler(repo_root, backup))
    except OSError as exc:
        print(f"ERROR: cannot listen on 127.0.0.1:{args.port}: {exc}", file=sys.stderr)
        return 1
    print(f"Trading office: http://127.0.0.1:{args.port}/  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
