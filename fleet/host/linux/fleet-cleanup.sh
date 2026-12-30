#!/usr/bin/env bash
# Self-cleaning retention & maintenance script for a Linux marrow-fleet host.
# Safe to run concurrently with active tests (checks per-run .active flock).
set -euo pipefail

SCRIPT_ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
FLEET_ROOT="${FLEET_ROOT:-$SCRIPT_ROOT}"
JSON_OUT=0
QUIET=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --root) FLEET_ROOT="$2"; shift 2 ;;
        --json) JSON_OUT=1; shift ;;
        --quiet) QUIET=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done

[[ -f "$FLEET_ROOT/retention.env" ]] && source "$FLEET_ROOT/retention.env"

RETENTION_DAYS="${RETENTION_DAYS:-7}"
MAX_RUNS="${MAX_RUNS:-50}"
MAX_RUNS_GB="${MAX_RUNS_GB:-10}"
TMP_MAX_AGE_HOURS="${TMP_MAX_AGE_HOURS:-4}"
CACHE_RETENTION_DAYS="${CACHE_RETENTION_DAYS:-14}"
MAX_CACHE_GB="${MAX_CACHE_GB:-5}"
RUNTIME_RETENTION_DAYS="${RUNTIME_RETENTION_DAYS:-14}"
MAX_CUSTOM_RUNTIMES="${MAX_CUSTOM_RUNTIMES:-5}"
RUNTIMES_DIR="${RUNTIMES_DIR:-}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-5242880}"

mkdir -p "$FLEET_ROOT/runs" "$FLEET_ROOT/tmp" "$FLEET_ROOT/cache/clots" "$FLEET_ROOT/cache/src" "$FLEET_ROOT/cache/jars" "$FLEET_ROOT/cache/scenarios" "$FLEET_ROOT/cache/configs" "$FLEET_ROOT/locks" "$FLEET_ROOT/logs"

python3 - "$FLEET_ROOT" "$RETENTION_DAYS" "$MAX_RUNS" "$MAX_RUNS_GB" "$TMP_MAX_AGE_HOURS" "$CACHE_RETENTION_DAYS" "$MAX_CACHE_GB" "$LOG_MAX_BYTES" "$DRY_RUN" "$JSON_OUT" "$QUIET" "$RUNTIMES_DIR" "$RUNTIME_RETENTION_DAYS" "$MAX_CUSTOM_RUNTIMES" <<'PY'
import fcntl
import json
import os
import shutil
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
retention_days = int(sys.argv[2])
max_runs = int(sys.argv[3])
max_runs_bytes = int(sys.argv[4]) * 1024 * 1024 * 1024
tmp_max_age_sec = int(sys.argv[5]) * 3600
cache_retention_sec = int(sys.argv[6]) * 86400
max_cache_bytes = int(sys.argv[7]) * 1024 * 1024 * 1024
log_max_bytes = int(sys.argv[8])
dry_run = bool(int(sys.argv[9]))
json_out = bool(int(sys.argv[10]))
quiet = bool(int(sys.argv[11]))
runtimes_dir = Path(sys.argv[12]) if len(sys.argv) > 12 and sys.argv[12] else None
runtime_retention_sec = int(sys.argv[13]) * 86400 if len(sys.argv) > 13 else 14 * 86400
max_custom_runtimes = int(sys.argv[14]) if len(sys.argv) > 14 else 5

now = time.time()
removed_runs = 0
removed_tmp = 0
removed_cache = 0
removed_runtimes = 0
freed_bytes = 0


def dir_size(p: Path) -> int:
    total = 0
    if p.is_file() or p.is_symlink():
        try:
            return p.stat().st_size
        except OSError:
            return 0
    for dp, _dn, fns in os.walk(p):
        for fn in fns:
            fp = os.path.join(dp, fn)
            try:
                total += os.lstat(fp).st_size
            except OSError:
                pass
    return total


def is_locked(lock_file: Path) -> bool:
    if not lock_file.exists():
        return False
    try:
        fd = os.open(str(lock_file), os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def rm_path(p: Path) -> int:
    sz = dir_size(p)
    if dry_run:
        return sz
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p, ignore_errors=True)
    else:
        try:
            p.unlink()
        except OSError:
            pass
    return sz


# 1. Prune stale tmp entries
tmp_dir = root / "tmp"
if tmp_dir.is_dir():
    for entry in list(tmp_dir.iterdir()):
        lock_file = entry / ".active.lock" if entry.is_dir() else None
        if lock_file and is_locked(lock_file):
            continue
        try:
            age = now - entry.stat().st_mtime
        except OSError:
            continue
        if age >= tmp_max_age_sec:
            freed_bytes += rm_path(entry)
            removed_tmp += 1

# 2. Prune completed runs by age, count, and total size
runs_dir = root / "runs"
run_entries = []
if runs_dir.is_dir():
    for entry in runs_dir.iterdir():
        if not entry.is_dir():
            continue
        if is_locked(entry / ".active.lock"):
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        run_entries.append((mtime, entry))

# Oldest first
run_entries.sort(key=lambda x: x[0])
kept = []
for mtime, entry in run_entries:
    age_days = (now - mtime) / 86400.0
    if age_days > retention_days:
        freed_bytes += rm_path(entry)
        removed_runs += 1
    else:
        kept.append((mtime, entry, dir_size(entry)))

# Count cap
while len(kept) > max_runs:
    _mt, entry, _sz = kept.pop(0)
    freed_bytes += rm_path(entry)
    removed_runs += 1

# Size cap
total_runs_bytes = sum(x[2] for x in kept)
while kept and total_runs_bytes > max_runs_bytes:
    _mt, entry, sz = kept.pop(0)
    freed_bytes += rm_path(entry)
    total_runs_bytes -= sz
    removed_runs += 1

# 3. Prune build & artifact cache (clots + src + jars + scenarios) by age and size
cache_items = []
for sub in ("clots", "src", "jars", "scenarios", "configs"):
    cdir = root / "cache" / sub
    if not cdir.is_dir():
        continue
    for entry in cdir.iterdir():
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if (now - mtime) > cache_retention_sec:
            freed_bytes += rm_path(entry)
            removed_cache += 1
        else:
            cache_items.append((mtime, entry, dir_size(entry)))

cache_items.sort(key=lambda x: x[0])
total_cache_bytes = sum(x[2] for x in cache_items)
while cache_items and total_cache_bytes > max_cache_bytes:
    _mt, entry, sz = cache_items.pop(0)
    freed_bytes += rm_path(entry)
    total_cache_bytes -= sz
    removed_cache += 1

# 3b. Prune custom commit-built runtimes (ONLY git-* / local-* dirs; never touch pinned releases)
# Skip custom runtime pruning whenever any host slot lock or queued waiter is currently active.
any_slot_active = False
locks_dir = root / "locks"
if locks_dir.is_dir():
    for lf in locks_dir.glob("*-slot-*.lock"):
        if is_locked(lf):
            any_slot_active = True
            break
    queue_dir = locks_dir / "queue"
    if not any_slot_active and queue_dir.is_dir():
        for wf in queue_dir.glob("*/*.wait"):
            if wf.parent.name.startswith("."):
                continue
            if is_locked(wf):
                any_slot_active = True
                break

if runtimes_dir and runtimes_dir.is_dir() and not any_slot_active:
    custom_rts = []
    for entry in runtimes_dir.iterdir():
        if not entry.is_dir():
            continue
        if not (entry.name.startswith("git-") or entry.name.startswith("local-")):
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        custom_rts.append((mtime, entry))
    custom_rts.sort(key=lambda x: x[0])
    kept_rts = []
    for mtime, entry in custom_rts:
        if (now - mtime) > runtime_retention_sec:
            freed_bytes += rm_path(entry)
            removed_runtimes += 1
        else:
            kept_rts.append((mtime, entry))
    while len(kept_rts) > max_custom_runtimes:
        _mt, entry = kept_rts.pop(0)
        freed_bytes += rm_path(entry)
        removed_runtimes += 1

# 4. Rotate maintenance log if oversized
log_file = root / "logs" / "maintenance.log"
if log_file.exists() and log_file.stat().st_size > log_max_bytes and not dry_run:
    data = log_file.read_bytes()[-(log_max_bytes // 2):]
    log_file.write_bytes(data)

summary = {
    "ok": True,
    "root": str(root),
    "dry_run": dry_run,
    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
    "removed_runs": removed_runs,
    "removed_tmp": removed_tmp,
    "removed_cache": removed_cache,
    "removed_runtimes": removed_runtimes,
    "freed_mb": round(freed_bytes / (1024 * 1024), 2),
    "remaining_runs": len(kept),
    "runs_mb": round(total_runs_bytes / (1024 * 1024), 2),
    "cache_mb": round(total_cache_bytes / (1024 * 1024), 2),
}

if not dry_run:
    with log_file.open("a", encoding="utf-8") as lf:
        lf.write(json.dumps(summary) + "\n")

if json_out:
    print(json.dumps(summary))
elif not quiet:
    print(
        f"[cleanup] root={root} removed_runs={removed_runs} removed_tmp={removed_tmp} "
        f"removed_cache={removed_cache} freed={summary['freed_mb']}MiB "
        f"remaining_runs={summary['remaining_runs']} ({summary['runs_mb']}MiB)"
    )
PY
