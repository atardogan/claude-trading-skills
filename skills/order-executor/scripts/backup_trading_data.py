#!/usr/bin/env python3
"""Copy the trading records that cannot be re-downloaded to a backup folder.

What is kept: ``state/`` (trader-memory-core theses, order journals) and
``reports/`` (screens, plans, signals, execution reports), plus any extra
paths given with ``--include`` (e.g. a watchlist). Market data is not backed
up: it can be fetched again on any FMP plan. Secrets are never copied:
``.env`` files are skipped even when they sit inside an included folder.

Each backup is a new timestamped folder with ``MANIFEST.json`` (size and
SHA-256 per file, the FMP plan in use) and is verified after copying.
``--verify <backup-folder>`` re-checks an existing backup.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_SOURCES = ("state", "reports")
SECRET_NAMES = {".env", ".envrc"}
MANIFEST = "MANIFEST.json"


def _is_secret(path: Path) -> bool:
    name = path.name.lower()
    return name in SECRET_NAMES or name.startswith(".env.")


def detect_fmp_plan(root: Path) -> str:
    """FMP_PLAN from the environment, else from the repository's .env (only that line is read)."""
    value = os.environ.get("FMP_PLAN")
    env_file = Path(root) / ".env"
    if not value and env_file.is_file():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            name, _, raw = line.strip().partition("=")
            if name.strip() == "FMP_PLAN":
                value = raw.strip().strip("\"'")
    return "free" if (value or "").strip().lower() == "free" else "paid"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_files(root: Path, source: Path):
    if source.is_file():
        if not _is_secret(source):
            yield source
        return
    for path in sorted(source.rglob("*")):
        if path.is_file() and not _is_secret(path):
            yield path


def create_backup(
    root: Path,
    dest: Path,
    *,
    sources: list[str],
    now: datetime | None = None,
    fmp_plan: str | None = None,
) -> Path:
    """Copy *sources* (relative to *root*) into a new folder under *dest*."""
    root = root.resolve()
    dest = dest.resolve()
    if dest == root or root in dest.parents:
        raise ValueError("backup destination must be outside the repository")
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d_%H%M%S")
    target = dest / f"trading-backup_{stamp}"
    if target.exists():
        raise ValueError(f"backup folder already exists: {target}")

    entries = []
    missing = []
    for rel in sources:
        source = (root / rel).resolve()
        if root not in source.parents and source != root:
            raise ValueError(f"source must be inside the repository: {rel}")
        if not source.exists():
            missing.append(rel)
            continue
        for path in _iter_files(root, source):
            relpath = path.relative_to(root).as_posix()
            out = target / relpath
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, out)
            entries.append({"path": relpath, "bytes": path.stat().st_size, "sha256": _sha256(path)})

    target.mkdir(parents=True, exist_ok=True)
    manifest = {
        "created_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "repository": str(root),
        "sources": sources,
        "missing_sources": missing,
        "fmp_plan": fmp_plan or detect_fmp_plan(root),
        "file_count": len(entries),
        "total_bytes": sum(e["bytes"] for e in entries),
        "files": entries,
    }
    (target / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    problems = verify_backup(target)
    if problems:
        raise RuntimeError(f"backup verification failed: {problems[:3]}")
    return target


def verify_backup(target: Path) -> list[str]:
    """Return a list of problems; empty means every file matches the manifest."""
    manifest_path = Path(target) / MANIFEST
    if not manifest_path.is_file():
        return [f"{MANIFEST} not found in {target}"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    problems = []
    for entry in manifest.get("files", []):
        path = Path(target) / entry["path"]
        if not path.is_file():
            problems.append(f"missing: {entry['path']}")
        elif path.stat().st_size != entry["bytes"] or _sha256(path) != entry["sha256"]:
            problems.append(f"changed: {entry['path']}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Back up trading records (state/, reports/)")
    parser.add_argument("--dest", help="folder outside the repository that receives backups")
    parser.add_argument("--repo-root", default=".", help="repository root (default: current dir)")
    parser.add_argument(
        "--include", nargs="*", default=[], help="extra repo-relative paths (e.g. a watchlist)"
    )
    parser.add_argument("--verify", help="verify an existing backup folder instead")
    args = parser.parse_args(argv)

    try:
        if args.verify:
            problems = verify_backup(Path(args.verify))
            if problems:
                for p in problems:
                    print(f"ERROR: {p}", file=sys.stderr)
                return 1
            print(f"OK: backup verified: {args.verify}")
            return 0
        if not args.dest:
            parser.error("--dest is required unless --verify is given")
        target = create_backup(
            Path(args.repo_root),
            Path(args.dest),
            sources=[*DEFAULT_SOURCES, *args.include],
        )
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    manifest = json.loads((target / MANIFEST).read_text(encoding="utf-8"))
    print(f"Backup created: {target}")
    print(
        f"Files: {manifest['file_count']} | Bytes: {manifest['total_bytes']} | "
        f"FMP plan: {manifest['fmp_plan']} | Verified: yes"
    )
    if manifest["missing_sources"]:
        print(f"Not present (skipped): {', '.join(manifest['missing_sources'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
