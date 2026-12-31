#!/usr/bin/env bash
# Self-contained Linux host worker for marrow-fleet.
# Supports: doctor | status | server | client | fuzz | unit | prune
# Includes cross-process flock-based slot queueing so multiple parallel/queued
# test instances never collide on ports, temp dirs, or GPU slots.
set -euo pipefail

SCRIPT_ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
FLEET_ROOT="${FLEET_ROOT:-$SCRIPT_ROOT}"
[[ -f "$FLEET_ROOT/host.env" ]] && source "$FLEET_ROOT/host.env"

MARROW_RUNTIME_DIR="${MARROW_RUNTIME_DIR:-$FLEET_ROOT/runtime/0.3.22}"
PRISM_DIR="${PRISM_DIR:-$FLEET_ROOT/mc-cache/prism}"
JAVA_BIN="${JAVA_BIN:-$(command -v java || true)}"
BLOOD_BIN="${BLOOD_BIN:-$HOME/.blood/bin/blood}"
MAX_CPU_SLOTS="${MAX_CPU_SLOTS:-3}"
MAX_GPU_SLOTS="${MAX_GPU_SLOTS:-1}"
HOST_MAX_GPU_SLOTS="$MAX_GPU_SLOTS"
QUEUE_TIMEOUT_SEC="${QUEUE_TIMEOUT_SEC:-900}"

MARROW_BIN="${MARROW_BIN:-$MARROW_RUNTIME_DIR/bin/marrow}"
MARROW_DLL="${MARROW_DLL:-$MARROW_RUNTIME_DIR/lib/libmarrow.so}"
MARROW_AGENT_JAR="${MARROW_AGENT_JAR:-$MARROW_RUNTIME_DIR/lib/marrow-agent-core.jar}"
MARROW_BRIDGE_JAR="${MARROW_BRIDGE_JAR:-$MARROW_RUNTIME_DIR/lib/marrow-bridge-core.jar}"
MARROW_SDK="${MARROW_SDK:-$MARROW_RUNTIME_DIR/sdk}"
SERVER_JAR="${SERVER_JAR:-$FLEET_ROOT/mc-cache/server/26.4.1/server.jar}"

mkdir -p "$FLEET_ROOT/runs" "$FLEET_ROOT/tmp" "$FLEET_ROOT/locks" "$FLEET_ROOT/logs" "$FLEET_ROOT/cache/clots" "$FLEET_ROOT/cache/jars" "$FLEET_ROOT/cache/configs"

# Allow global --runtime-dir <dir> before OR inside subcommands without mutating host.env.
apply_runtime_dir() {
    local rt="$1"
    [[ -n "$rt" ]] || return 0
    MARROW_RUNTIME_DIR="$rt"
    MARROW_BIN="$rt/bin/marrow"
    MARROW_DLL="$rt/lib/libmarrow.so"
    MARROW_AGENT_JAR="$rt/lib/marrow-agent-core.jar"
    MARROW_BRIDGE_JAR="$rt/lib/marrow-bridge-core.jar"
    MARROW_SDK="$rt/sdk"
}

if [[ "${1:-}" == "--runtime-dir" ]]; then
    apply_runtime_dir "$2"
    shift 2
fi

CMD="${1:-}"
shift || true

SLOT_FDS=()
SLOT_OWNER_FILES=()
QUEUE_TICKET_FD=""
QUEUE_TICKET_FILE=""
QUEUE_WAIT_OUT=""
ACTIVE_LOCK_FD=""
RUN_TMP=""
ACTIVE_CHILD_PID=""

gen_run_nonce() {
    od -An -tx1 -N4 /dev/urandom 2>/dev/null | tr -d ' \n' || printf '%08x' "$((RANDOM * 65536 + RANDOM))"
}

claim_run_out_dir() {
    local rid="$1"
    if [[ -z "$rid" || "$rid" == */* || "$rid" == "." || "$rid" == ".." ]]; then
        echo "error: invalid RUN_ID='$rid'" >&2
        exit 2
    fi
    mkdir -p "$FLEET_ROOT/runs"
    OUT_DIR="$FLEET_ROOT/runs/$rid"
    if ! mkdir "$OUT_DIR" 2>/dev/null; then
        echo "error: run directory already exists for RUN_ID='$rid': $OUT_DIR (refusing to mix artifacts)" >&2
        exit 2
    fi
    exec 8>"$OUT_DIR/.active.lock"
    flock -x 8
    ACTIVE_LOCK_FD=8
}

terminate_active_child() {
    local cpid="${ACTIVE_CHILD_PID:-}"
    ACTIVE_CHILD_PID=""
    if [[ -n "$cpid" ]]; then
        kill -TERM "$cpid" 2>/dev/null || true
        local waited=0
        while kill -0 "$cpid" 2>/dev/null && (( waited < 50 )); do
            sleep 0.1
            waited=$((waited + 1))
        done
        if kill -0 "$cpid" 2>/dev/null; then
            kill -KILL "$cpid" 2>/dev/null || true
        fi
        wait "$cpid" 2>/dev/null || true
    fi
}

release_locks() {
    terminate_active_child
    if [[ -n "$RUN_TMP" && -d "$RUN_TMP" ]]; then
        rm -rf "$RUN_TMP" || true
    fi
    if [[ -n "$QUEUE_WAIT_OUT" ]]; then
        rm -f "$QUEUE_WAIT_OUT" 2>/dev/null || true
        QUEUE_WAIT_OUT=""
    fi
    if [[ -n "$QUEUE_TICKET_FILE" ]]; then
        rm -f "$QUEUE_TICKET_FILE" 2>/dev/null || true
        QUEUE_TICKET_FILE=""
    fi
    if [[ -n "$QUEUE_TICKET_FD" ]]; then
        eval "exec ${QUEUE_TICKET_FD}>&-" 2>/dev/null || true
        QUEUE_TICKET_FD=""
    fi
    if [[ -n "$ACTIVE_LOCK_FD" ]]; then
        eval "exec ${ACTIVE_LOCK_FD}>&-" 2>/dev/null || true
        ACTIVE_LOCK_FD=""
    fi
    if [[ ${#SLOT_FDS[@]} -gt 0 ]]; then
        # Remove sidecar owner metadata while we still hold the exclusive slot flocks.
        local of fd
        for of in "${SLOT_OWNER_FILES[@]+"${SLOT_OWNER_FILES[@]}"}"; do
            [[ -n "$of" ]] && rm -f "$of" 2>/dev/null || true
        done
        SLOT_OWNER_FILES=()
        for fd in "${SLOT_FDS[@]}"; do
            [[ -n "$fd" ]] && eval "exec ${fd}>&-" 2>/dev/null || true
        done
        SLOT_FDS=()
    fi
}

on_signal() {
    local sig="$1"
    local code="$2"
    trap - INT TERM HUP
    echo "[fleet-host] received SIG${sig}; terminating active child tree and releasing slot..." >&2
    terminate_active_child
    exit "$code"
}
trap 'on_signal INT 130' INT
trap 'on_signal TERM 143' TERM
trap 'on_signal HUP 129' HUP
trap release_locks EXIT

# Supervise a child command in an isolated session/process group with:
# - lock FDs 8 & 9 closed so no descendant ever holds slot/.active locks,
# - PR_SET_PDEATHSIG(SIGTERM) so even SIGKILL of fleet-host.sh tears down the child tree,
# - PR_SET_CHILD_SUBREAPER so orphaned grandchildren (e.g. Minecraft JVM after mc-driver exits)
#   are adopted here instead of systemd and killed on exit or cancellation.
_ISOLATED_SUPERVISOR_PY='
import ctypes, os, signal, subprocess, sys, time
from pathlib import Path

# Close any inherited host slot/ticket/active lock FDs (7, 8, 9, 10, ...) before spawning children.
os.closerange(3, 64)

args = sys.argv[1:]
cwd = None
if len(args) >= 2 and args[0] == "--cwd":
    cwd = args[1]
    args = args[2:]
if not args:
    sys.exit(2)

initial_ppid = os.getppid()
try:
    libc = ctypes.CDLL("libc.so.6")
    libc.prctl(1, signal.SIGTERM, 0, 0, 0)   # PR_SET_PDEATHSIG = 1
    libc.prctl(36, 1, 0, 0, 0)               # PR_SET_CHILD_SUBREAPER = 36
except Exception:
    pass

if os.getppid() != initial_ppid:
    sys.exit(143)

def list_descendants(root_pid):
    found = []
    stack = [root_pid]
    seen = {root_pid}
    while stack:
        pid = stack.pop()
        for child_file in Path(f"/proc/{pid}/task").glob("*/children"):
            try:
                raw = child_file.read_text(encoding="ascii", errors="ignore").split()
            except OSError:
                continue
            for tok in raw:
                if tok.isdigit():
                    cp = int(tok)
                    if cp not in seen:
                        seen.add(cp)
                        found.append(cp)
                        stack.append(cp)
    return found

def reap_nonblocking():
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
            if pid <= 0:
                break
        except ChildProcessError:
            break

def pgid_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

stop_sig = 0
hard_kill = False
proc = None

def on_sig(signum, _frame):
    global stop_sig, hard_kill
    stop_sig = signum
    if signum == signal.SIGUSR1:
        hard_kill = True
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    elif proc is not None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

for _s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGUSR1):
    signal.signal(_s, on_sig)

proc = subprocess.Popen(args, cwd=cwd, start_new_session=True, close_fds=True)
pgid = proc.pid
rc = 0
try:
    while True:
        res = proc.poll()
        if res is not None:
            rc = res
            break
        if stop_sig:
            rc = 128 + stop_sig
            break
        if os.getppid() != initial_ppid:
            stop_sig = signal.SIGTERM
            rc = 143
            break
        time.sleep(0.05)
finally:
    my_pid = os.getpid()
    def send_all(sig):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        for dp in list_descendants(my_pid):
            try:
                os.kill(dp, sig)
            except ProcessLookupError:
                pass
    reap_nonblocking()
    if pgid_alive(pgid) or list_descendants(my_pid):
        if hard_kill:
            send_all(signal.SIGKILL)
            rc = 137
        else:
            send_all(signal.SIGTERM)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                reap_nonblocking()
                if not pgid_alive(pgid) and not list_descendants(my_pid):
                    break
                time.sleep(0.05)
        if pgid_alive(pgid) or list_descendants(my_pid):
            send_all(signal.SIGKILL)
            kill_deadline = time.monotonic() + 1.0
            while time.monotonic() < kill_deadline:
                reap_nonblocking()
                if not pgid_alive(pgid) and not list_descendants(my_pid):
                    break
                time.sleep(0.05)
    reap_nonblocking()

sys.exit(rc)
'

run_isolated() {
    local rc=0
    python3 -c "$_ISOLATED_SUPERVISOR_PY" "$@" 7>&- 8>&- 9>&- &
    ACTIVE_CHILD_PID=$!
    wait "$ACTIVE_CHILD_PID" || rc=$?
    ACTIVE_CHILD_PID=""
    return "$rc"
}

# Fair FIFO slot-queue & non-truncating owner-metadata helper.
# Waiters hold an exclusive flock on FD 7 for their per-waiter ticket inode BEFORE
# the ticket is atomically renamed into locks/queue/<pool>/, so any crash/SIGKILL
# immediately releases the ticket flock and allows younger waiters to prune it.
# Slot locks (FD 9) are NEVER opened with O_TRUNC before acquiring flock, and owner
# metadata is written atomically via <lock>.owner rename plus in-place FD 9 update.
_SLOT_QUEUE_PY='
import ctypes, fcntl, json, os, re, signal, sys, time
from pathlib import Path

mode = sys.argv[1]


def safe_name(s: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", s or "unknown").strip("_")
    return (cleaned or "unknown")[:80]


def parse_ticket_seq(p: Path) -> int:
    head = p.name.split("-", 1)[0]
    try:
        return int(head)
    except ValueError:
        return 0


def prune_stale_staging(staging_dir: Path, max_age_sec: float = 60.0) -> None:
    now = time.time()
    try:
        entries = list(staging_dir.iterdir())
    except OSError:
        return
    for ent in entries:
        if not ent.is_file():
            continue
        try:
            if (now - ent.stat().st_mtime) < max_age_sec:
                continue
            fd = os.open(str(ent), os.O_RDWR)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            try:
                if os.fstat(fd).st_ino == os.stat(ent).st_ino:
                    os.unlink(ent)
            except OSError:
                pass
        finally:
            os.close(fd)


if mode == "mint":
    locks_dir = Path(sys.argv[2])
    pool = sys.argv[3]
    max_slots = max(1, int(sys.argv[4]))
    pid = int(sys.argv[5])
    run_id = sys.argv[6]
    staging_file = Path(sys.argv[7])
    exclusive = bool(int(sys.argv[8])) if len(sys.argv) > 8 else False
    queue_dir = locks_dir / "queue" / pool
    staging_dir = locks_dir / "queue" / ".staging"
    queue_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    qlock_path = locks_dir / f"{pool}-queue.lock"
    qseq_path = locks_dir / f"{pool}-queue.seq"
    qfd = os.open(str(qlock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(qfd, fcntl.LOCK_EX)
        prev = 0
        if qseq_path.is_file():
            try:
                prev = int(qseq_path.read_text(encoding="ascii", errors="ignore").strip() or "0")
            except ValueError:
                prev = 0
        seq = prev + 1
        seq_tmp = locks_dir / f"{pool}-queue.seq.{pid}.tmp"
        seq_tmp.write_text(f"{seq}\n", encoding="ascii")
        os.replace(seq_tmp, qseq_path)

        payload = json.dumps({
            "seq": seq,
            "pid": pid,
            "run_id": run_id,
            "pool": pool,
            "max_slots": max_slots,
            "exclusive": exclusive,
            "enqueued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }).encode("utf-8") + b"\n"

        sfd = os.open(str(staging_file), os.O_RDWR)
        try:
            os.lseek(sfd, 0, os.SEEK_SET)
            os.write(sfd, payload)
            os.ftruncate(sfd, len(payload))
        finally:
            os.close(sfd)

        ticket_path = queue_dir / f"{seq:020d}-{pid}-{safe_name(run_id)}.wait"
        os.replace(staging_file, ticket_path)
        prune_stale_staging(staging_dir)
    finally:
        fcntl.flock(qfd, fcntl.LOCK_UN)
        os.close(qfd)

    print(f"{seq}\t{ticket_path}")
    sys.exit(0)

elif mode == "wait":
    locks_dir = Path(sys.argv[2])
    pool = sys.argv[3]
    max_slots = max(1, int(sys.argv[4]))
    timeout_sec = float(sys.argv[5])
    start_ts = float(sys.argv[6])
    my_seq = int(sys.argv[7])
    my_ticket = Path(sys.argv[8])
    exclusive = bool(int(sys.argv[9])) if len(sys.argv) > 9 else False
    queue_dir = locks_dir / "queue" / pool

    initial_ppid = os.getppid()
    try:
        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
    except Exception:
        pass

    elapsed_already = max(0.0, time.time() - start_ts)
    deadline = time.monotonic() + max(0.0, timeout_sec - elapsed_already)
    last_log_bucket = -1

    def check_older_waiter(wf: Path):
        try:
            fd = os.open(str(wf), os.O_RDWR)
        except OSError:
            return (False, 0)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                omax = 999999
                try:
                    raw = wf.read_text(encoding="utf-8", errors="replace").strip()
                    if raw:
                        obj = json.loads(raw)
                        if isinstance(obj, dict) and isinstance(obj.get("max_slots"), int) and obj["max_slots"] > 0:
                            omax = obj["max_slots"]
                except Exception:
                    pass
                return (True, omax)
            # Lock succeeded -> dead/finished waiter; unlink safely if same inode.
            try:
                if os.fstat(fd).st_ino == os.stat(wf).st_ino:
                    os.unlink(wf)
            except OSError:
                pass
            return (False, 0)
        finally:
            os.close(fd)

    def is_slot_free(lock_path: Path) -> bool:
        try:
            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
        except OSError:
            return False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                return True
            except BlockingIOError:
                return False
        finally:
            os.close(fd)

    while True:
        if os.getppid() != initial_ppid:
            sys.exit(143)

        older_live = []
        try:
            wait_files = sorted(queue_dir.glob("*.wait"))
        except OSError:
            wait_files = []

        for wf in wait_files:
            if wf.name == my_ticket.name:
                continue
            oseq = parse_ticket_seq(wf)
            if oseq <= 0 or oseq >= my_seq:
                continue
            alive, omax = check_older_waiter(wf)
            if alive:
                older_live.append(omax)

        if exclusive:
            # Exclusive jobs wait until no older live waiter exists in this pool
            # and every slot 0..max_slots-1 is simultaneously free.
            if not older_live and all(is_slot_free(locks_dir / f"{pool}-slot-{s}.lock") for s in range(max_slots)):
                waited = int(max(0.0, time.time() - start_ts))
                print(f"all\t{waited}")
                sys.exit(0)
        else:
            for slot_idx in range(max_slots):
                # Reserve slot_idx for any older live waiter that can also use slot_idx.
                if any(omax > slot_idx for omax in older_live):
                    continue
                if is_slot_free(locks_dir / f"{pool}-slot-{slot_idx}.lock"):
                    waited = int(max(0.0, time.time() - start_ts))
                    print(f"{slot_idx}\t{waited}")
                    sys.exit(0)

        waited = int(max(0.0, time.time() - start_ts))
        if time.monotonic() >= deadline:
            print(f"[slot] timed out after {waited}s waiting for {pool} slot (max={max_slots}, ticket={my_seq}, ahead={len(older_live)})", file=sys.stderr)
            sys.exit(124)

        bucket = waited // 10
        if bucket > last_log_bucket:
            last_log_bucket = bucket
            print(f"[slot] queued waiting for {pool} slot (max={max_slots}, waited={waited}s, ticket={my_seq}, ahead={len(older_live)})...", file=sys.stderr, flush=True)

        time.sleep(0.1)

elif mode == "write-owner":
    lock_file = Path(sys.argv[2])
    owner_file = Path(sys.argv[3])
    pid = sys.argv[4]
    run_id = sys.argv[5]
    fd_num = int(sys.argv[6]) if len(sys.argv) > 6 else 9
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    payload = f"{pid} {ts} {run_id}\n".encode("utf-8")

    # 1. Atomically replace sidecar .owner metadata so readers never observe truncation or torn writes.
    tmp = Path(f"{owner_file}.{pid}.tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, owner_file)

    # 2. Update the already-locked .lock file via inherited lock FD (write before ftruncate so never 0-byte).
    os.lseek(fd_num, 0, os.SEEK_SET)
    os.write(fd_num, payload)
    os.ftruncate(fd_num, len(payload))
    sys.exit(0)
else:
    sys.exit(2)
'

acquire_slot() {
    local pool="$1"
    local max_slots="$2"
    local timeout_sec="$3"
    local exclusive="${4:-0}"
    local start_ts
    start_ts="$(date +%s)"

    local queue_dir="$FLEET_ROOT/locks/queue/${pool}"
    local staging_dir="$FLEET_ROOT/locks/queue/.staging"
    mkdir -p "$queue_dir" "$staging_dir"

    # Acquire exclusive flock on FD 7 for our ticket inode BEFORE moving it into the queue dir.
    local staging_file="$staging_dir/${pool}-$$-$(gen_run_nonce).wait"
    exec 7<>"$staging_file"
    flock -x 7
    QUEUE_TICKET_FD=7
    QUEUE_TICKET_FILE="$staging_file"

    local minted=""
    minted="$(python3 -c "$_SLOT_QUEUE_PY" mint "$FLEET_ROOT/locks" "$pool" "$max_slots" "$$" "${RUN_ID:-unknown}" "$staging_file" "$exclusive" 7>&- 8>&- 9>&-)"
    local my_seq="${minted%%$'\t'*}"
    local ticket_path="${minted#*$'\t'}"
    if [[ -z "$my_seq" || -z "$ticket_path" || "$ticket_path" == "$minted" ]]; then
        echo "[slot] failed to enqueue ticket for ${pool}" >&2
        return 1
    fi
    QUEUE_TICKET_FILE="$ticket_path"

    local wait_out="$staging_dir/wait-$$-$(gen_run_nonce).out"
    QUEUE_WAIT_OUT="$wait_out"

    while true; do
        : > "$wait_out"
        local wrc=0
        python3 -c "$_SLOT_QUEUE_PY" wait "$FLEET_ROOT/locks" "$pool" "$max_slots" "$timeout_sec" "$start_ts" "$my_seq" "$QUEUE_TICKET_FILE" "$exclusive" 7>&- 8>&- 9>&- >"$wait_out" &
        ACTIVE_CHILD_PID=$!
        wait "$ACTIVE_CHILD_PID" || wrc=$?
        ACTIVE_CHILD_PID=""

        if (( wrc != 0 )); then
            rm -f "$wait_out" 2>/dev/null || true
            QUEUE_WAIT_OUT=""
            rm -f "$QUEUE_TICKET_FILE" 2>/dev/null || true
            QUEUE_TICKET_FILE=""
            exec 7>&-
            QUEUE_TICKET_FD=""
            return 1
        fi

        local line=""
        IFS= read -r line < "$wait_out" || true
        local slot_idx="${line%%$'\t'*}"
        local waited="${line#*$'\t'}"
        [[ -n "$slot_idx" ]] || continue

        if [[ "$exclusive" == "1" ]]; then
            # Acquire every slot 0..max_slots-1 in ascending order non-blocking; release all on any race.
            local acquired_fds=()
            local acquired_locks=()
            local failed=0
            local i fd lf
            for (( i = 0; i < max_slots; i++ )); do
                fd=$(( 9 + i ))
                lf="$FLEET_ROOT/locks/${pool}-slot-${i}.lock"
                eval "exec ${fd}<>\"\$lf\""
                if flock -n "$fd"; then
                    acquired_fds+=("$fd")
                    acquired_locks+=("$lf")
                else
                    eval "exec ${fd}>&-" 2>/dev/null || true
                    failed=1
                    break
                fi
            done
            if (( failed == 0 )); then
                SLOT_FDS=("${acquired_fds[@]}")
                SLOT_OWNER_FILES=()
                local owner_tag="${RUN_ID:-unknown}"
                (( max_slots > 1 )) && owner_tag="${owner_tag} [exclusive]"
                for (( i = 0; i < ${#acquired_fds[@]}; i++ )); do
                    fd="${acquired_fds[$i]}"
                    lf="${acquired_locks[$i]}"
                    SLOT_OWNER_FILES+=("${lf}.owner")
                    python3 -c "$_SLOT_QUEUE_PY" write-owner "$lf" "${lf}.owner" "$$" "$owner_tag" "$fd" 7>&- 8>&-
                done
                rm -f "$wait_out" 2>/dev/null || true
                QUEUE_WAIT_OUT=""
                rm -f "$QUEUE_TICKET_FILE" 2>/dev/null || true
                QUEUE_TICKET_FILE=""
                exec 7>&-
                QUEUE_TICKET_FD=""
                echo "[slot] acquired ${pool} exclusive (all ${max_slots} slots, waited ${waited}s, ticket=${my_seq})" >&2
                return 0
            fi
            for (( i = ${#acquired_fds[@]} - 1; i >= 0; i-- )); do
                eval "exec ${acquired_fds[$i]}>&-" 2>/dev/null || true
            done
            sleep 0.05
            continue
        fi

        local lock_file="$FLEET_ROOT/locks/${pool}-slot-${slot_idx}.lock"
        # Open WITHOUT O_TRUNC so unsuccessful contenders never erase the active holder's metadata.
        exec 9<>"$lock_file"
        if flock -n 9; then
            SLOT_FDS=(9)
            SLOT_OWNER_FILES=("${lock_file}.owner")
            local owner_tag="${RUN_ID:-unknown}"
            [[ "$pool" == "gpu" && "$max_slots" -gt 1 ]] && owner_tag="${owner_tag} [shared]"
            python3 -c "$_SLOT_QUEUE_PY" write-owner "$lock_file" "${lock_file}.owner" "$$" "$owner_tag" 9 7>&- 8>&-
            # Release our queue ticket ONLY AFTER holding the slot lock and recording owner metadata.
            rm -f "$wait_out" 2>/dev/null || true
            QUEUE_WAIT_OUT=""
            rm -f "$QUEUE_TICKET_FILE" 2>/dev/null || true
            QUEUE_TICKET_FILE=""
            exec 7>&-
            QUEUE_TICKET_FD=""
            echo "[slot] acquired ${pool} slot ${slot_idx}/${max_slots} (waited ${waited}s, ticket=${my_seq})" >&2
            return 0
        fi
        exec 9>&-
        # Rare race with a non-queued caller: keep our head-of-line ticket on FD 7 and re-wait.
    done
}

resolve_vk_icd() {
    local mode="$1"
    local preferred_list="$2"
    if [[ "$mode" == "software" ]]; then
        if [[ -f /usr/share/vulkan/icd.d/lvp_icd.json ]]; then
            echo "/usr/share/vulkan/icd.d/lvp_icd.json"
            return 0
        fi
    fi
    if [[ "$mode" == "gpu" ]]; then
        local gpu_list="${GPU_VK_ICD:-nvidia}"
        IFS=',' read -r -a cands <<< "$gpu_list"
        for c in "${cands[@]}"; do
            local f="/usr/share/vulkan/icd.d/${c}_icd.json"
            [[ -f "$f" ]] && { echo "$f"; return 0; }
        done
    fi
    IFS=',' read -r -a cands <<< "$preferred_list"
    for c in "${cands[@]}"; do
        local f="/usr/share/vulkan/icd.d/${c}_icd.json"
        if [[ -f "$f" ]]; then
            case "$c" in
                radeon) grep -qsx "0x1002" /sys/class/drm/card*/device/vendor 2>/dev/null || continue ;;
                intel)  grep -qsx "0x8086" /sys/class/drm/card*/device/vendor 2>/dev/null || continue ;;
            esac
            echo "$f"
            return 0
        fi
    done
    [[ -f /usr/share/vulkan/icd.d/lvp_icd.json ]] && echo "/usr/share/vulkan/icd.d/lvp_icd.json" || echo ""
}

resolve_x11_display() {
    # Auto-detect an active X11 display socket when DISPLAY is unset and xvfb-run is unavailable.
    local sock disp auth=""
    [[ -f "$HOME/.Xauthority" ]] && auth="$HOME/.Xauthority"
    local cands=()
    [[ -S /tmp/.X11-unix/X0 ]] && cands+=(/tmp/.X11-unix/X0)
    for sock in /tmp/.X11-unix/X*; do
        [[ -S "$sock" && "$sock" != "/tmp/.X11-unix/X0" ]] && cands+=("$sock")
    done
    for sock in "${cands[@]}"; do
        disp=":${sock##*/X}"
        if command -v xdpyinfo >/dev/null 2>&1; then
            if env DISPLAY="$disp" ${auth:+XAUTHORITY="$auth"} xdpyinfo >/dev/null 2>&1; then
                echo "$disp"
                return 0
            fi
        else
            echo "$disp"
            return 0
        fi
    done
    return 1
}

free_tcp_port() {
    python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'
}

trigger_background_cleanup() {
    # Release slot and run locks before cleanup so queued jobs can proceed immediately
    # and idle-only custom runtime pruning can run on the last job out.
    release_locks
    local cleanup_bin="$FLEET_ROOT/bin/fleet-cleanup.sh"
    if [[ -x "$cleanup_bin" ]]; then
        "$cleanup_bin" --root "$FLEET_ROOT" --quiet >/dev/null 2>&1 8>&- 9>&- || true
    fi
}

# Stage an isolated sibling pair (marrow-agent-core.jar + marrow-bridge-core.jar) inside RUN_TMP
# whenever --agent-jar or --bridge-jar is overridden so Boot-Class-Path resolves cleanly
# without ever mutating runtime/<ver>/lib/.
stage_host_jars() {
    local ov_agent="$1"
    local ov_bridge="$2"
    if [[ -z "$ov_agent" && -z "$ov_bridge" ]]; then
        EFF_AGENT_JAR="$MARROW_AGENT_JAR"
        EFF_BRIDGE_JAR="$MARROW_BRIDGE_JAR"
        return 0
    fi
    local src_agent="${ov_agent:-$MARROW_AGENT_JAR}"
    local src_bridge="${ov_bridge:-$MARROW_BRIDGE_JAR}"
    [[ -f "$src_agent" ]] || { echo "missing agent jar: $src_agent" >&2; return 1; }
    [[ -f "$src_bridge" ]] || { echo "missing bridge jar: $src_bridge" >&2; return 1; }
    mkdir -p "$RUN_TMP/host-jars"
    cp "$src_agent" "$RUN_TMP/host-jars/marrow-agent-core.jar"
    cp "$src_bridge" "$RUN_TMP/host-jars/marrow-bridge-core.jar"
    EFF_AGENT_JAR="$RUN_TMP/host-jars/marrow-agent-core.jar"
    EFF_BRIDGE_JAR="$RUN_TMP/host-jars/marrow-bridge-core.jar"
}

stage_mod_configs() {
    local game_dir="$1"
    shift || true
    local spec src dest dst_path
    for spec in "$@"; do
        [[ -n "$spec" ]] || continue
        if [[ "$spec" == *=* ]]; then
            src="${spec%=*}"
            dest="${spec##*=}"
        else
            src="$spec"
            dest="$(basename "$spec")"
        fi
        dest="${dest#config/}"
        if [[ -z "$dest" || "$dest" == /* || "$dest" == *".."* ]]; then
            echo "unsafe --mod-config destination: $dest" >&2
            return 1
        fi
        [[ -f "$src" ]] || { echo "missing --mod-config file: $src" >&2; return 1; }
        dst_path="$game_dir/config/$dest"
        mkdir -p "$(dirname "$dst_path")"
        cp -L "$src" "$dst_path"
    done
}

# Build exact MC <ver> classpath (bench jars + bridge + agent + MC 26.4.1 non-native libs + client jar).
build_mc_classpath() {
    local prism_dir="$1"
    local mc_ver="$2"
    local bridge_jar="$3"
    local agent_jar="$4"
    shift 4
    python3 - "$prism_dir" "$mc_ver" "$bridge_jar" "$agent_jar" "$@" <<'PY'
import json, os, sys
from pathlib import Path

prism = Path(sys.argv[1])
mc_ver = sys.argv[2]
bridge_jar = sys.argv[3]
agent_jar = sys.argv[4]
bench_jars = [x for x in sys.argv[5:] if x]

cp: list[str] = []
seen: set[str] = set()

def add_path(p: str) -> None:
    if not p or p in seen:
        return
    if os.path.isfile(p):
        seen.add(p)
        cp.append(p)

for bj in bench_jars:
    add_path(bj)
add_path(bridge_jar)
add_path(agent_jar)

def maven_rel(coord: str) -> str:
    parts = coord.split(":")
    g, a, v = parts[0].replace(".", "/"), parts[1], parts[2]
    if len(parts) > 3:
        return f"libraries/{g}/{a}/{v}/{a}-{v}-{parts[3]}.jar"
    return f"libraries/{g}/{a}/{v}/{a}-{v}.jar"

def rule_ok(rules) -> bool:
    if not rules:
        return True
    allowed = False
    for r in rules:
        act = r.get("action", "allow")
        oc = r.get("os")
        m = True
        if oc and oc.get("name"):
            m = oc["name"] == "linux"
        if m:
            allowed = (act == "allow")
    return allowed

meta_path = prism / f"meta/net.minecraft/{mc_ver}.json"
if meta_path.is_file():
    mc_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    docs = [mc_meta]
    for req in mc_meta.get("requires", []):
        if req.get("uid") == "org.lwjgl3":
            lv = req.get("suggests") or req.get("equals")
            if lv:
                lp = prism / f"meta/org.lwjgl3/{lv}.json"
                if lp.is_file():
                    docs.append(json.loads(lp.read_text(encoding="utf-8")))
    mj = mc_meta.get("mainJar", {})
    if mj.get("name"):
        add_path(str(prism / maven_rel(mj["name"])))
    for doc in docs:
        for lib in doc.get("libraries", []):
            if not rule_ok(lib.get("rules")):
                continue
            name = lib.get("name", "")
            if "natives-" in name.lower():
                continue
            art = lib.get("downloads", {}).get("artifact")
            if art:
                rel = f"libraries/{art['path']}" if art.get("path") else maven_rel(name)
                if "natives-" not in rel.lower():
                    add_path(str(prism / rel))
else:
    libs_root = prism / "libraries"
    if libs_root.is_dir():
        for p in sorted(libs_root.rglob("*.jar")):
            if "natives-" not in p.name.lower():
                add_path(str(p))

print(":".join(cp))
PY
}

case "$CMD" in
    doctor)
        python3 - "$FLEET_ROOT" "$MARROW_BIN" "$MARROW_DLL" "$MARROW_AGENT_JAR" "$MARROW_BRIDGE_JAR" "$JAVA_BIN" "$SERVER_JAR" "$PRISM_DIR" "$BLOOD_BIN" <<'PY'
import json, os, shutil, subprocess, sys
from pathlib import Path

fleet_root, marrow_bin, dll, agent_jar, bridge_jar, java_bin, server_jar, prism_dir, blood_bin = sys.argv[1:10]

def run_ver(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        out = (r.stdout + "\n" + r.stderr).strip().splitlines()
        return out[0] if out else ""
    except Exception as e:
        return f"ERR: {e}"

checks = {
    "hostname": os.uname().nodename,
    "os": "linux",
    "fleet_root": fleet_root,
    "marrow_bin": {"path": marrow_bin, "exists": os.path.isfile(marrow_bin), "version": run_ver([marrow_bin, "--version"]) if os.path.isfile(marrow_bin) else None},
    "libmarrow": {"path": dll, "exists": os.path.isfile(dll), "size": os.path.getsize(dll) if os.path.isfile(dll) else 0},
    "agent_jar": {"path": agent_jar, "exists": os.path.isfile(agent_jar)},
    "bridge_jar": {"path": bridge_jar, "exists": os.path.isfile(bridge_jar)},
    "java": {"path": java_bin, "exists": bool(java_bin and os.path.isfile(java_bin)), "version": run_ver([java_bin, "-version"]) if java_bin and os.path.isfile(java_bin) else None},
    "blood": {"path": blood_bin, "exists": bool(blood_bin and os.path.isfile(blood_bin))},
    "server_jar": {"path": server_jar, "exists": os.path.isfile(server_jar)},
    "prism_meta": {"path": os.path.join(prism_dir, "meta/net.minecraft/26.4.1.json"), "exists": os.path.isfile(os.path.join(prism_dir, "meta/net.minecraft/26.4.1.json"))},
    "disk_free_gb": round(shutil.disk_usage(fleet_root).free / (1024**3), 2),
}
checks["ok"] = all([
    checks["marrow_bin"]["exists"],
    checks["libmarrow"]["exists"],
    checks["agent_jar"]["exists"],
    checks["bridge_jar"]["exists"],
    checks["java"]["exists"],
    checks["server_jar"]["exists"],
    checks["prism_meta"]["exists"],
])
print(json.dumps(checks))
PY
        ;;

    status)
        python3 - "$FLEET_ROOT" <<'PY'
import fcntl, json, os, shutil, sys, time
from pathlib import Path

root = Path(sys.argv[1])
locks_dir = root / "locks"


def read_slot_info(lf: Path) -> str:
    owner_f = Path(f"{lf}.owner")
    # Prefer atomically-replaced sidecar .owner metadata; fall back to .lock for legacy holders.
    # Retry briefly only if metadata is momentarily empty or carries a dead PID from a prior SIGKILL.
    for attempt in range(5):
        for cand in (owner_f, lf):
            if not cand.is_file():
                continue
            try:
                text = cand.read_text(errors="replace").strip()
            except OSError:
                text = ""
            if text:
                tok = text.split(None, 1)[0]
                if not tok.isdigit() or Path(f"/proc/{tok}").exists():
                    return text
        if attempt < 4:
            time.sleep(0.02)
    for cand in (owner_f, lf):
        try:
            text = cand.read_text(errors="replace").strip()
            if text:
                return text
        except OSError:
            pass
    return ""


active_slots = []
queued = []
if locks_dir.is_dir():
    for lf in sorted(locks_dir.glob("*-slot-*.lock")):
        try:
            fd = os.open(str(lf), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                active_slots.append({"slot": lf.stem, "info": read_slot_info(lf)})
            finally:
                os.close(fd)
        except OSError:
            pass

    queue_root = locks_dir / "queue"
    if queue_root.is_dir():
        for pool_dir in sorted(p for p in queue_root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for wf in sorted(pool_dir.glob("*.wait")):
                try:
                    fd = os.open(str(wf), os.O_RDWR)
                except OSError:
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BlockingIOError:
                    entry = {"pool": pool_dir.name, "ticket": wf.name}
                    try:
                        raw = wf.read_text(errors="replace").strip()
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            entry.update(parsed)
                    except Exception:
                        pass
                    queued.append(entry)
                finally:
                    os.close(fd)

def dir_mb(p: Path) -> float:
    total = 0
    if p.is_dir():
        for dp, _, fns in os.walk(p):
            for fn in fns:
                try:
                    total += os.lstat(os.path.join(dp, fn)).st_size
                except OSError:
                    pass
    return round(total / (1024 * 1024), 2)

runs_dir = root / "runs"
run_count = len([x for x in runs_dir.iterdir() if x.is_dir()]) if runs_dir.is_dir() else 0
du = shutil.disk_usage(root)
print(json.dumps({
    "hostname": os.uname().nodename,
    "fleet_root": str(root),
    "active_slots": active_slots,
    "queued": queued,
    "run_count": run_count,
    "runs_mb": dir_mb(runs_dir),
    "cache_mb": dir_mb(root / "cache"),
    "mc_cache_mb": dir_mb(root / "mc-cache"),
    "disk_free_gb": round(du.free / (1024**3), 2),
}))
PY
        ;;

    prune)
        "$FLEET_ROOT/bin/fleet-cleanup.sh" --root "$FLEET_ROOT" "$@"
        ;;

    server)
        RUN_ID=""
        CLOT=""
        MC_VERSION="26.4.1"
        TIMEOUT_SEC="120"
        SERVER_XMX="2G"
        LEVEL_TYPE="flat"
        LEVEL_SEED=""
        CMD_DELAY_SEC="1"
        POST_CMD_WAIT_SEC="1"
        STOP_TIMEOUT_SEC="60"
        REGEX_LOGS="0"
        OVERRIDE_AGENT_JAR=""
        OVERRIDE_BRIDGE_JAR=""
        PROBE_JARS=()
        MOD_CONFIGS=()
        JVM_EXTRA=()
        EXPECT_LOGS=()
        FORBID_LOGS=()
        SERVER_CMDS=()
        STAGE1_EXPECT_LOGS=()
        STAGE1_FORBID_LOGS=()
        RESTART_ENABLED="0"
        RESTART_CMDS=()
        RESTART_EXPECT_LOGS=()
        RESTART_FORBID_LOGS=()
        RESTART_PHASES_B64=""
        ACCEPT_EULA="${MARROW_FLEET_ACCEPT_EULA:-0}"

        while [[ $# -gt 0 ]]; do
            case "$1" in
                --run-id) RUN_ID="$2"; shift 2 ;;
                --runtime-dir) apply_runtime_dir "$2"; shift 2 ;;
                --clot) CLOT="$2"; shift 2 ;;
                --client-clot) CLIENT_CLOT="$2"; shift 2 ;;
                --no-client-clot) NO_CLIENT_CLOT="1"; shift ;;
                --agent-jar) OVERRIDE_AGENT_JAR="$2"; shift 2 ;;
                --bridge-jar) OVERRIDE_BRIDGE_JAR="$2"; shift 2 ;;
                --probe-jar) PROBE_JARS+=("$2"); shift 2 ;;
                --mod-config) MOD_CONFIGS+=("$2"); shift 2 ;;
                --mc) MC_VERSION="$2"; shift 2 ;;
                --timeout) TIMEOUT_SEC="$2"; shift 2 ;;
                --xmx) SERVER_XMX="$2"; shift 2 ;;
                --level-type) LEVEL_TYPE="$2"; shift 2 ;;
                --level-seed) LEVEL_SEED="$2"; shift 2 ;;
                --jvm-arg) JVM_EXTRA+=("$2"); shift 2 ;;
                --cmd-delay) CMD_DELAY_SEC="$2"; shift 2 ;;
                --post-cmd-wait) POST_CMD_WAIT_SEC="$2"; shift 2 ;;
                --stop-timeout) STOP_TIMEOUT_SEC="$2"; shift 2 ;;
                --regex) REGEX_LOGS="1"; shift ;;
                --accept-eula) ACCEPT_EULA="1"; shift ;;
                --expect-log) EXPECT_LOGS+=("$2"); shift 2 ;;
                --forbid-log) FORBID_LOGS+=("$2"); shift 2 ;;
                --server-cmd) SERVER_CMDS+=("$2"); shift 2 ;;
                --stage1-expect-log) STAGE1_EXPECT_LOGS+=("$2"); shift 2 ;;
                --stage1-forbid-log) STAGE1_FORBID_LOGS+=("$2"); shift 2 ;;
                --restart) RESTART_ENABLED="1"; shift ;;
                --restart-cmd) RESTART_ENABLED="1"; RESTART_CMDS+=("$2"); shift 2 ;;
                --restart-expect-log) RESTART_ENABLED="1"; RESTART_EXPECT_LOGS+=("$2"); shift 2 ;;
                --restart-forbid-log) RESTART_ENABLED="1"; RESTART_FORBID_LOGS+=("$2"); shift 2 ;;
                --restart-phases-b64) RESTART_PHASES_B64="$2"; shift 2 ;;
                --max-slots) MAX_CPU_SLOTS="$2"; shift 2 ;;
                --queue-timeout) QUEUE_TIMEOUT_SEC="$2"; shift 2 ;;
                *) echo "unknown server option: $1" >&2; exit 2 ;;
            esac
        done
        if [[ "$ACCEPT_EULA" != "1" && "$ACCEPT_EULA" != "true" ]]; then
            echo "error: Mojang Minecraft EULA (https://aka.ms/MinecraftEULA) must be explicitly accepted (--accept-eula or MARROW_FLEET_ACCEPT_EULA=1)" >&2
            exit 2
        fi
        RUN_ID="${RUN_ID:-srv-$(date -u +%Y%m%dT%H%M%SZ)-$$-$(gen_run_nonce)}"
        claim_run_out_dir "$RUN_ID"

        acquire_slot "cpu" "$MAX_CPU_SLOTS" "$QUEUE_TIMEOUT_SEC"

        RUN_TMP="$FLEET_ROOT/tmp/$RUN_ID"
        mkdir -p "$RUN_TMP/server"
        PORT="$(free_tcp_port)"
        echo "eula=true" > "$RUN_TMP/server/eula.txt"

        case "$LEVEL_TYPE" in
            default|normal|minecraft:normal) PROP_LEVEL_TYPE='minecraft\:normal' ;;
            flat|superflat|minecraft:flat) PROP_LEVEL_TYPE='minecraft\:flat' ;;
            large_biomes|largeBiomes|minecraft:large_biomes) PROP_LEVEL_TYPE='minecraft\:large_biomes' ;;
            amplified|minecraft:amplified) PROP_LEVEL_TYPE='minecraft\:amplified' ;;
            *) PROP_LEVEL_TYPE="${LEVEL_TYPE//:/\\:}" ;;
        esac

        cat > "$RUN_TMP/server/server.properties" <<EOF
server-port=$PORT
online-mode=false
level-type=$PROP_LEVEL_TYPE
gamemode=creative
difficulty=peaceful
pvp=false
max-players=4
view-distance=4
simulation-distance=4
spawn-protection=0
pause-when-empty-seconds=0
sync-chunk-writes=false
enable-rcon=false
enable-query=false
motd=marrow-fleet $RUN_ID
EOF
        if [[ -n "$LEVEL_SEED" ]]; then
            printf 'level-seed=%s\n' "$LEVEL_SEED" >> "$RUN_TMP/server/server.properties"
        fi
        if [[ "$PROP_LEVEL_TYPE" == 'minecraft\:flat' ]]; then
            printf 'generator-settings={"layers":[{"block":"minecraft:bedrock","height":1},{"block":"minecraft:dirt","height":2},{"block":"minecraft:grass_block","height":1}],"biome":"minecraft:plains"}\n' >> "$RUN_TMP/server/server.properties"
        fi

        stage_host_jars "$OVERRIDE_AGENT_JAR" "$OVERRIDE_BRIDGE_JAR"
        if [[ ${#MOD_CONFIGS[@]} -gt 0 ]]; then
            stage_mod_configs "$RUN_TMP/server" "${MOD_CONFIGS[@]}"
        fi

        JVM_BASE_ARGS=(
            -Xms512M "-Xmx${SERVER_XMX}" -Xss8m
            --enable-native-access=ALL-UNNAMED
            "-javaagent:${EFF_AGENT_JAR}"
            -Dmarrow.server=true
            -Dmarrow.headless=true
            "-Dmarrow.mc=${MC_VERSION}"
            "-Dmarrow.dll=${MARROW_DLL}"
        )
        for pj in "${PROBE_JARS[@]+"${PROBE_JARS[@]}"}"; do
            pj="${pj//\{out_dir\}/$OUT_DIR}"
            JVM_BASE_ARGS+=("-javaagent:${pj}")
        done
        for ja in "${JVM_EXTRA[@]+"${JVM_EXTRA[@]}"}"; do
            JVM_BASE_ARGS+=("${ja//\{out_dir\}/$OUT_DIR}")
        done

        PHASES_FILE="$RUN_TMP/phases.json"
        python3 - "$PHASES_FILE" "$RESTART_PHASES_B64" "$RESTART_ENABLED" "$CLOT" \
            "${SERVER_CMDS[@]+"${SERVER_CMDS[@]}"}" -- \
            "${STAGE1_EXPECT_LOGS[@]+"${STAGE1_EXPECT_LOGS[@]}"}" -- \
            "${STAGE1_FORBID_LOGS[@]+"${STAGE1_FORBID_LOGS[@]}"}" -- \
            "${RESTART_CMDS[@]+"${RESTART_CMDS[@]}"}" -- \
            "${RESTART_EXPECT_LOGS[@]+"${RESTART_EXPECT_LOGS[@]}"}" -- \
            "${RESTART_FORBID_LOGS[@]+"${RESTART_FORBID_LOGS[@]}"}" <<'PY'
import base64, json, sys
from pathlib import Path

phases_file = Path(sys.argv[1])
b64 = sys.argv[2]
restart_enabled = bool(int(sys.argv[3]))
default_clot = sys.argv[4]
rest = sys.argv[5:]
s1 = rest.index("--")
stage1_cmds = [x for x in rest[:s1] if x]
rem = rest[s1 + 1:]
s1e = rem.index("--")
stage1_exps = [x for x in rem[:s1e] if x]
rem = rem[s1e + 1:]
s1f = rem.index("--")
stage1_forbs = [x for x in rem[:s1f] if x]
rem = rem[s1f + 1:]
s2 = rem.index("--")
r_cmds = [x for x in rem[:s2] if x]
rem = rem[s2 + 1:]
s3 = rem.index("--")
r_exps = [x for x in rem[:s3] if x]
r_forbs = [x for x in rem[s3 + 1:] if x]

stages = [{"cmds": stage1_cmds, "expect_logs": stage1_exps, "forbid_logs": stage1_forbs, "clot": default_clot, "stop_mode": "clean"}]
if b64:
    decoded = json.loads(base64.b64decode(b64).decode("utf-8"))
    for ph in decoded:
        st_clot = str(ph["clot"]) if "clot" in ph and ph["clot"] is not None else default_clot
        prev_sm = str(ph.get("prev_stop_mode") or "").strip().lower()
        if prev_sm == "kill" and stages:
            stages[-1]["stop_mode"] = "kill"
        st_sm = str(ph.get("stop_mode") or "clean").strip().lower()
        if st_sm not in ("clean", "kill"):
            st_sm = "clean"
        stages.append({
            "cmds": [str(x) for x in (ph.get("cmds") or ph.get("server_cmds") or [])],
            "expect_logs": [str(x) for x in (ph.get("expect_logs") or [])],
            "forbid_logs": [str(x) for x in (ph.get("forbid_logs") or [])],
            "clot": st_clot,
            "stop_mode": st_sm,
        })
if restart_enabled or r_cmds or r_exps or r_forbs:
    stages.append({"cmds": r_cmds, "expect_logs": r_exps, "forbid_logs": r_forbs, "clot": default_clot, "stop_mode": "clean"})

phases_file.write_text(json.dumps(stages), encoding="utf-8")
PY

        NUM_STAGES="$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$PHASES_FILE")"
        STAGES_META="$RUN_TMP/stages-meta.jsonl"
        : > "$STAGES_META"

        OVERALL_READY=1
        TOTAL_READY_SEC=0
        FIRST_NONZERO_EXIT=0
        FIRST_FAIL_REASON=""
        ABORT_REST=0

        for (( STAGE_NUM = 1; STAGE_NUM <= NUM_STAGES; STAGE_NUM++ )); do
            STAGE_IDX=$(( STAGE_NUM - 1 ))
            if [[ "$NUM_STAGES" -gt 1 ]]; then
                STAGE_CONSOLE_NAME="console-stage${STAGE_NUM}.log"
                STAGE_LATEST_NAME="latest-stage${STAGE_NUM}.log"
            else
                STAGE_CONSOLE_NAME="console.log"
                STAGE_LATEST_NAME="latest.log"
            fi
            STAGE_CONSOLE="$OUT_DIR/$STAGE_CONSOLE_NAME"
            STAGE_LATEST="$OUT_DIR/$STAGE_LATEST_NAME"

            if [[ "$ABORT_REST" -eq 1 ]]; then
                python3 - "$STAGES_META" "$STAGE_NUM" "$STAGE_CONSOLE_NAME" "$STAGE_LATEST_NAME" <<'PY'
import json, sys
with open(sys.argv[1], "a", encoding="utf-8") as f:
    f.write(json.dumps({
        "stage": int(sys.argv[2]),
        "skipped": True,
        "ready": False,
        "ready_sec": 0,
        "exit_code": -1,
        "fail_reason": "skipped because earlier stage failed",
        "console_log": sys.argv[3],
        "latest_log": sys.argv[4],
    }) + "\n")
PY
                continue
            fi

            STAGE_CLOT="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[int(sys.argv[2])].get("clot",""))' "$PHASES_FILE" "$STAGE_IDX")"
            STAGE_STOP_MODE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[int(sys.argv[2])].get("stop_mode","clean"))' "$PHASES_FILE" "$STAGE_IDX")"
            STAGE_JVM_ARGS=("${JVM_BASE_ARGS[@]}")
            if [[ -n "$STAGE_CLOT" ]]; then
                STAGE_JVM_ARGS+=("-Dmarrow.clot=${STAGE_CLOT}")
            fi

            FIFO="$RUN_TMP/server-stage${STAGE_NUM}.in"
            rm -f "$FIFO"
            mkfifo "$FIFO"
            START_TS="$(date +%s)"

            python3 -c "$_ISOLATED_SUPERVISOR_PY" --cwd "$RUN_TMP/server" \
                "$JAVA_BIN" "${STAGE_JVM_ARGS[@]}" -jar "$SERVER_JAR" nogui \
                <"$FIFO" >"$STAGE_CONSOLE" 2>&1 8>&- 9>&- &
            SRV_PID=$!
            ACTIVE_CHILD_PID="$SRV_PID"
            exec 3>"$FIFO"

            READY=0
            FAIL_REASON=""
            while true; do
                if grep -qE "Done \([^)]+\)! For help" "$STAGE_CONSOLE" 2>/dev/null; then
                    READY=1
                    break
                fi
                if ! kill -0 "$SRV_PID" 2>/dev/null; then
                    FAIL_REASON="stage ${STAGE_NUM}: server exited before Done"
                    break
                fi
                NOW_TS="$(date +%s)"
                if (( NOW_TS - START_TS >= TIMEOUT_SEC )); then
                    FAIL_REASON="stage ${STAGE_NUM}: timed out after ${TIMEOUT_SEC}s waiting for Done"
                    break
                fi
                sleep 0.5
            done

            READY_SEC=$(( $(date +%s) - START_TS ))
            TOTAL_READY_SEC=$(( TOTAL_READY_SEC + READY_SEC ))
            if [[ $READY -eq 1 ]]; then
                STAGE_CMDS_FILE="$RUN_TMP/stage${STAGE_NUM}-cmds.txt"
                python3 - "$PHASES_FILE" "$STAGE_IDX" "$STAGE_CMDS_FILE" <<'PY'
import json, sys
cmds = json.load(open(sys.argv[1]))[int(sys.argv[2])]["cmds"]
with open(sys.argv[3], "w", encoding="utf-8") as f:
    for c in cmds:
        f.write(c.replace("\n", " ") + "\n")
PY
                CMD_COUNT=0
                while IFS= read -r scmd || [[ -n "$scmd" ]]; do
                    [[ -z "$scmd" ]] && continue
                    printf '%s\n' "$scmd" >&3
                    CMD_COUNT=$(( CMD_COUNT + 1 ))
                    sleep "$CMD_DELAY_SEC"
                done < "$STAGE_CMDS_FILE"
                if [[ "$CMD_COUNT" -gt 0 && "$POST_CMD_WAIT_SEC" != "0" ]]; then
                    sleep "$POST_CMD_WAIT_SEC"
                fi
                if [[ "$STAGE_STOP_MODE" == "kill" ]]; then
                    kill -USR1 "$SRV_PID" 2>/dev/null || true
                else
                    printf 'stop\n' >&3
                fi
            else
                kill -TERM "$SRV_PID" 2>/dev/null || true
            fi
            exec 3>&-

            STOP_START="$(date +%s)"
            while kill -0 "$SRV_PID" 2>/dev/null; do
                if (( $(date +%s) - STOP_START >= STOP_TIMEOUT_SEC )); then
                    terminate_active_child
                    FAIL_REASON="${FAIL_REASON:-stage ${STAGE_NUM}: server did not stop cleanly within ${STOP_TIMEOUT_SEC}s}"
                    break
                fi
                sleep 0.5
            done
            SRV_EXIT=0
            wait "$SRV_PID" 2>/dev/null || SRV_EXIT=$?
            ACTIVE_CHILD_PID=""

            [[ -f "$RUN_TMP/server/logs/latest.log" ]] && cp "$RUN_TMP/server/logs/latest.log" "$STAGE_LATEST"

            if [[ $READY -ne 1 ]]; then
                OVERALL_READY=0
                ABORT_REST=1
            fi
            if [[ $SRV_EXIT -ne 0 && "$STAGE_STOP_MODE" != "kill" ]]; then
                [[ $FIRST_NONZERO_EXIT -eq 0 ]] && FIRST_NONZERO_EXIT=$SRV_EXIT
                ABORT_REST=1
            fi
            if [[ -n "$FAIL_REASON" && -z "$FIRST_FAIL_REASON" ]]; then
                FIRST_FAIL_REASON="$FAIL_REASON"
            fi

            python3 - "$STAGES_META" "$STAGE_NUM" "$READY" "$READY_SEC" "$SRV_EXIT" "$FAIL_REASON" "$STAGE_CONSOLE_NAME" "$STAGE_LATEST_NAME" "$STAGE_STOP_MODE" <<'PY'
import json, sys
with open(sys.argv[1], "a", encoding="utf-8") as f:
    f.write(json.dumps({
        "stage": int(sys.argv[2]),
        "skipped": False,
        "ready": bool(int(sys.argv[3])),
        "ready_sec": int(sys.argv[4]),
        "exit_code": int(sys.argv[5]),
        "stop_mode": sys.argv[9],
        "fail_reason": sys.argv[6],
        "console_log": sys.argv[7],
        "latest_log": sys.argv[8],
    }) + "\n")
PY
        done

        python3 - "$OUT_DIR" "$RUN_ID" "$PORT" "$OVERALL_READY" "$TOTAL_READY_SEC" "$FIRST_NONZERO_EXIT" "$FIRST_FAIL_REASON" "$CLOT" "$LEVEL_TYPE" "$LEVEL_SEED" "$REGEX_LOGS" "$PHASES_FILE" "$STAGES_META" "${EXPECT_LOGS[@]+"${EXPECT_LOGS[@]}"}" -- "${FORBID_LOGS[@]+"${FORBID_LOGS[@]}"}" <<'PY'
import json, os, re, sys
from pathlib import Path

out_dir = Path(sys.argv[1])
run_id = sys.argv[2]
port = int(sys.argv[3])
overall_ready = bool(int(sys.argv[4]))
ready_sec = int(sys.argv[5])
srv_exit = int(sys.argv[6])
fail_reason = sys.argv[7]
clot = sys.argv[8]
level_type = sys.argv[9]
level_seed = sys.argv[10]
regex_default = bool(int(sys.argv[11]))
phases_spec = json.loads(Path(sys.argv[12]).read_text(encoding="utf-8"))
stages_meta = [json.loads(line) for line in Path(sys.argv[13]).read_text(encoding="utf-8").splitlines() if line.strip()]
rest = sys.argv[14:]
sep = rest.index("--")
expect_pats = [x for x in rest[:sep] if x]
forbid_pats = [x for x in rest[sep+1:] if x]

num_stages = len(stages_meta)

if num_stages > 1:
    combined_console_parts = []
    combined_latest_parts = []
    for st in stages_meta:
        sn = st["stage"]
        cp = out_dir / st["console_log"]
        lp = out_dir / st["latest_log"]
        ct = cp.read_text(errors="replace") if cp.exists() else ""
        lt = lp.read_text(errors="replace") if lp.exists() else ""
        combined_console_parts.append(f"=== STAGE {sn} ===\n{ct}")
        combined_latest_parts.append(f"=== STAGE {sn} ===\n{lt}")
    (out_dir / "console.log").write_text("\n".join(combined_console_parts), encoding="utf-8")
    (out_dir / "latest.log").write_text("\n".join(combined_latest_parts), encoding="utf-8")

console_text = (out_dir / "console.log").read_text(errors="replace") if (out_dir / "console.log").exists() else ""
latest_text = (out_dir / "latest.log").read_text(errors="replace") if (out_dir / "latest.log").exists() else ""
combined = console_text + "\n" + latest_text


def match_pattern(pat: str, text: str, force_literal: bool = False) -> tuple[bool, str | None]:
    if not force_literal and (regex_default or pat.startswith("re:")):
        raw = pat[3:] if pat.startswith("re:") else pat
        try:
            return (re.search(raw, text) is not None), None
        except re.error as exc:
            return False, f"invalid regex '{pat}': {exc}"
    return (pat in text), None


errors = []
stages_out = []
for idx, st in enumerate(stages_meta):
    sn = st["stage"]
    prefix = f"stage {sn}: " if num_stages > 1 else ""
    st_errors = []
    if st.get("fail_reason"):
        fr = st["fail_reason"]
        st_errors.append(fr)
        errors.append(fr)
    if not st.get("skipped"):
        if not st.get("ready"):
            msg = f"{prefix}server never reached ready state"
            st_errors.append(msg)
            errors.append(msg)
        if st.get("exit_code", 0) != 0 and st.get("stop_mode", "clean") != "kill":
            msg = f"{prefix}non-zero exit code: {st['exit_code']}"
            st_errors.append(msg)
            errors.append(msg)
    cp = out_dir / st["console_log"]
    lp = out_dir / st["latest_log"]
    st_text = (cp.read_text(errors="replace") if cp.exists() else "") + "\n" + (lp.read_text(errors="replace") if lp.exists() else "")
    spec = phases_spec[idx] if idx < len(phases_spec) else {}
    for pat in spec.get("forbid_logs", []):
        matched, err = match_pattern(pat, st_text)
        if err:
            st_errors.append(err)
            errors.append(err)
        elif matched:
            msg = f"stage {sn}: forbidden log matched: {pat}"
            st_errors.append(msg)
            errors.append(msg)
    for pat in spec.get("expect_logs", []):
        matched, err = match_pattern(pat, st_text)
        if err:
            st_errors.append(err)
            errors.append(err)
        elif not matched:
            msg = f"stage {sn}: expected log missing: {pat}"
            st_errors.append(msg)
            errors.append(msg)
    stages_out.append({
        "stage": sn,
        "clot": spec.get("clot", ""),
        "stop_mode": st.get("stop_mode", "clean"),
        "ready": st["ready"],
        "ready_sec": st["ready_sec"],
        "exit_code": st["exit_code"],
        "skipped": st.get("skipped", False),
        "console_log": st["console_log"],
        "latest_log": st["latest_log"],
        "errors": st_errors,
    })

default_forbid = ["TRAP_", "FATAL", "Minecraft Crash Report", "UnsatisfiedLinkError"]
for pat in default_forbid:
    if pat in combined:
        errors.append(f"forbidden log matched: {pat}")

for pat in forbid_pats:
    matched, err = match_pattern(pat, combined)
    if err:
        errors.append(err)
    elif matched:
        errors.append(f"forbidden log matched: {pat}")

for pat in expect_pats:
    matched, err = match_pattern(pat, combined)
    if err:
        errors.append(err)
    elif not matched:
        errors.append(f"expected log missing: {pat}")

result = {
    "ok": len(errors) == 0,
    "kind": "server",
    "host": os.uname().nodename,
    "os": "linux",
    "run_id": run_id,
    "port": port,
    "clot": clot,
    "level_type": level_type,
    "level_seed": level_seed or None,
    "ready": overall_ready,
    "ready_sec": ready_sec,
    "exit_code": srv_exit,
    "errors": errors,
    "out_dir": str(out_dir),
}
if num_stages > 1:
    result["stages"] = stages_out
    result["restart_clot"] = stages_out[1]["clot"]
    result["stage_clots"] = [s["clot"] for s in stages_out]
(out_dir / "result.json").write_text(json.dumps(result, indent=2) + "\n")
print(json.dumps(result))
sys.exit(0 if result["ok"] else 1)
PY
        RES_RC=$?
        trigger_background_cleanup
        exit $RES_RC
        ;;

    client)
        RUN_ID=""
        CLOT=""
        SCENARIO=""
        MC_VERSION="26.4.1"
        TIMEOUT_SEC="180"
        RENDER_MODE="auto"
        SOUND_TEST="0"
        MAX_FPS=""
        GPU_EXCLUSIVE="0"
        REGEX_LOGS="0"
        OVERRIDE_AGENT_JAR=""
        OVERRIDE_BRIDGE_JAR=""
        PROBE_JARS=()
        MOD_CONFIGS=()
        JVM_EXTRA=()
        EXPECT_LOGS=()
        FORBID_LOGS=()
        EXPECT_SHOTS=()

        while [[ $# -gt 0 ]]; do
            case "$1" in
                --run-id) RUN_ID="$2"; shift 2 ;;
                --runtime-dir) apply_runtime_dir "$2"; shift 2 ;;
                --clot) CLOT="$2"; shift 2 ;;
                --client-clot) CLIENT_CLOT="$2"; shift 2 ;;
                --no-client-clot) NO_CLIENT_CLOT="1"; shift ;;
                --agent-jar) OVERRIDE_AGENT_JAR="$2"; shift 2 ;;
                --bridge-jar) OVERRIDE_BRIDGE_JAR="$2"; shift 2 ;;
                --probe-jar) PROBE_JARS+=("$2"); shift 2 ;;
                --mod-config) MOD_CONFIGS+=("$2"); shift 2 ;;
                --scenario) SCENARIO="$2"; shift 2 ;;
                --mc) MC_VERSION="$2"; shift 2 ;;
                --timeout) TIMEOUT_SEC="$2"; shift 2 ;;
                --render) RENDER_MODE="$2"; shift 2 ;;
                --sound-test) SOUND_TEST="1"; shift ;;
                --max-fps) MAX_FPS="$2"; shift 2 ;;
                --gpu-exclusive) GPU_EXCLUSIVE="1"; shift ;;
                --jvm-arg) JVM_EXTRA+=("$2"); shift 2 ;;
                --regex) REGEX_LOGS="1"; shift ;;
                --accept-eula) ACCEPT_EULA="1"; shift ;;
                --expect-log) EXPECT_LOGS+=("$2"); shift 2 ;;
                --forbid-log) FORBID_LOGS+=("$2"); shift 2 ;;
                --expect-shot) EXPECT_SHOTS+=("$2"); shift 2 ;;
                --max-cpu-slots) MAX_CPU_SLOTS="$2"; shift 2 ;;
                --max-gpu-slots) MAX_GPU_SLOTS="$2"; shift 2 ;;
                --queue-timeout) QUEUE_TIMEOUT_SEC="$2"; shift 2 ;;
                *) echo "unknown client option: $1" >&2; exit 2 ;;
            esac
        done
        [[ -n "$SCENARIO" && -f "$SCENARIO" ]] || { echo "missing --scenario $SCENARIO" >&2; exit 2; }
        RUN_ID="${RUN_ID:-cli-$(date -u +%Y%m%dT%H%M%SZ)-$$-$(gen_run_nonce)}"
        claim_run_out_dir "$RUN_ID"

        # Validate --max-fps and resolve effective maxFps before slot acquisition so GPU
        # shared vs exclusive locking is enforced consistently on the host side too.
        if [[ -n "$MAX_FPS" ]]; then
            if ! [[ "$MAX_FPS" =~ ^[0-9]+$ ]] || (( MAX_FPS < 10 || MAX_FPS > 260 )); then
                echo "invalid --max-fps: $MAX_FPS (expected integer 10..260)" >&2
                exit 2
            fi
        fi
        EFF_MAX_FPS="$MAX_FPS"
        if [[ -z "$EFF_MAX_FPS" ]]; then
            EFF_MAX_FPS="$(python3 - "$SCENARIO" <<'PY'
import json, sys
from pathlib import Path
try:
    obj = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    opts = obj.get("options") if isinstance(obj, dict) else None
    val = opts.get("maxFps") if isinstance(opts, dict) else None
    if isinstance(val, int) and not isinstance(val, bool):
        print(val)
except Exception:
    pass
PY
)"
        fi
        EFF_GPU_EXCLUSIVE=0
        if [[ "$GPU_EXCLUSIVE" == "1" || "$RENDER_MODE" != "headless" || ${#PROBE_JARS[@]} -gt 0 || -z "$EFF_MAX_FPS" ]] || (( EFF_MAX_FPS > 120 )); then
            EFF_GPU_EXCLUSIVE=1
        fi

        # GPU/hardware rendering uses the gpu slot pool; software/lavapipe uses cpu pool if desired
        GPU_LOCK_MODE="exclusive"
        if [[ "$RENDER_MODE" == "software" ]]; then
            GPU_LOCK_MODE="cpu"
            acquire_slot "cpu" "$MAX_CPU_SLOTS" "$QUEUE_TIMEOUT_SEC" 0
        elif (( EFF_GPU_EXCLUSIVE == 1 )); then
            GPU_LOCK_MODE="exclusive"
            EFF_GPU_SLOTS=$(( MAX_GPU_SLOTS > HOST_MAX_GPU_SLOTS ? MAX_GPU_SLOTS : HOST_MAX_GPU_SLOTS ))
            acquire_slot "gpu" "$EFF_GPU_SLOTS" "$QUEUE_TIMEOUT_SEC" 1
        else
            GPU_LOCK_MODE="shared"
            acquire_slot "gpu" "$MAX_GPU_SLOTS" "$QUEUE_TIMEOUT_SEC" 0
        fi

        RUN_TMP="$FLEET_ROOT/tmp/$RUN_ID"
        mkdir -p "$RUN_TMP"
        AGENT_PORT="$(free_tcp_port)"
        ICD="$(resolve_vk_icd "$RENDER_MODE" "${DEFAULT_VK_ICD:-radeon,intel,lvp}")"

        EFFECTIVE_JAVA="$JAVA_BIN"
        if [[ ${#JVM_EXTRA[@]} -gt 0 || ${#PROBE_JARS[@]} -gt 0 || ${#MOD_CONFIGS[@]} -gt 0 ]]; then
            EFFECTIVE_JAVA="$RUN_TMP/java-wrap.sh"
            {
                echo "#!/usr/bin/env bash"
                if [[ ${#MOD_CONFIGS[@]} -gt 0 ]]; then
                    echo 'GD=""; prev=""'
                    echo 'for arg in "$@"; do'
                    echo '  if [[ "$prev" == "--gameDir" ]]; then GD="$arg"; break; fi'
                    echo '  prev="$arg"'
                    echo 'done'
                    echo 'if [[ -n "$GD" ]]; then'
                    for mc in "${MOD_CONFIGS[@]}"; do
                        if [[ "$mc" == *=* ]]; then
                            mc_src="${mc%=*}"
                            mc_dest="${mc##*=}"
                        else
                            mc_src="$mc"
                            mc_dest="$(basename "$mc")"
                        fi
                        mc_dest="${mc_dest#config/}"
                        printf '  mkdir -p "$(dirname "$GD/config/"%q)" && cp -L %q "$GD/config/"%q\n' "$mc_dest" "$mc_src" "$mc_dest"
                    done
                    echo 'fi'
                fi
                printf 'exec %q' "$JAVA_BIN"
                for pj in "${PROBE_JARS[@]+"${PROBE_JARS[@]}"}"; do
                    pj="${pj//\{out_dir\}/$OUT_DIR}"
                    printf ' %q' "-javaagent:${pj}"
                done
                for ja in "${JVM_EXTRA[@]+"${JVM_EXTRA[@]}"}"; do
                    printf ' %q' "${ja//\{out_dir\}/$OUT_DIR}"
                done
                echo ' "$@"'
            } > "$EFFECTIVE_JAVA"
            chmod +x "$EFFECTIVE_JAVA"
        fi

        stage_host_jars "$OVERRIDE_AGENT_JAR" "$OVERRIDE_BRIDGE_JAR"

        EFF_SCENARIO="$SCENARIO"
        SOUND_WAV=""
        if [[ -n "$MAX_FPS" ]]; then
            if ! [[ "$MAX_FPS" =~ ^[0-9]+$ ]] || (( MAX_FPS < 10 || MAX_FPS > 260 )); then
                echo "invalid --max-fps: $MAX_FPS (expected integer 10..260)" >&2
                exit 2
            fi
        fi
        if [[ "$SOUND_TEST" == "1" || -n "$MAX_FPS" ]]; then
            EFF_SCENARIO="$RUN_TMP/scenario-overlay.json"
            [[ "$SOUND_TEST" == "1" ]] && SOUND_WAV="$RUN_TMP/sound-test.wav"
            python3 - "$SCENARIO" "$EFF_SCENARIO" "$SOUND_TEST" "$MAX_FPS" <<'PY'
import json, sys
from pathlib import Path
src, dst = Path(sys.argv[1]), Path(sys.argv[2])
sound_test = bool(int(sys.argv[3]))
max_fps_raw = sys.argv[4]
obj = json.loads(src.read_text(encoding="utf-8"))
if not isinstance(obj, dict):
    raise ValueError("scenario JSON must be an object")
opts = obj.get("options")
if opts is None:
    opts = {}
elif not isinstance(opts, dict):
    raise ValueError("scenario 'options' must be an object")
if sound_test:
    opts["soundCategory_master"] = 1.0
    opts["soundCategory_music"] = 0.0
    opts["soundCategory_record"] = 0.0
    opts["showSubtitles"] = True
if max_fps_raw:
    opts["maxFps"] = int(max_fps_raw)
obj["options"] = opts
dst.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
PY
        fi

        DRIVER=(
            "$MARROW_BIN" mc-driver
            --mc "$MC_VERSION"
            --java "$EFFECTIVE_JAVA"
            --prism "$PRISM_DIR"
            --dll "$MARROW_DLL"
            --agent-jar "$EFF_AGENT_JAR"
            --agent-port "$AGENT_PORT"
            --scenario "$EFF_SCENARIO"
            --out-dir "$OUT_DIR"
            --strict-logs
            --keep-gamedir
            --timeout-sec "$TIMEOUT_SEC"
        )
        [[ -n "$CLOT" ]] && DRIVER+=(--clot "$CLOT")
        [[ -n "$SOUND_WAV" ]] && DRIVER+=(--audio-wav "$SOUND_WAV")

        USE_XVFB=0
        GPU_DISPLAY="${DISPLAY:-}"
        GPU_XAUTH="${XAUTHORITY:-}"
        if [[ "$RENDER_MODE" == "gpu" ]]; then
            DRIVER+=(--no-headless)
            if [[ -z "$GPU_DISPLAY" ]]; then
                if command -v xvfb-run >/dev/null 2>&1; then
                    USE_XVFB=1
                elif DETECTED_DISP="$(resolve_x11_display)"; then
                    GPU_DISPLAY="$DETECTED_DISP"
                    [[ -z "$GPU_XAUTH" && -f "$HOME/.Xauthority" ]] && GPU_XAUTH="$HOME/.Xauthority"
                    echo "[gpu] auto-detected active X11 DISPLAY=$GPU_DISPLAY" >&2
                fi
            fi
        else
            DRIVER+=(--headless)
        fi

        START_TS="$(date +%s)"
        DRV_RC=0
        ALSOFT_ENV=()
        [[ "$SOUND_TEST" != "1" ]] && ALSOFT_ENV=(ALSOFT_DRIVERS=null)
        if [[ $USE_XVFB -eq 1 ]]; then
            run_isolated env TMPDIR="$RUN_TMP" TMP="$RUN_TMP" TEMP="$RUN_TMP" \
                "${ALSOFT_ENV[@]}" ${ICD:+VK_DRIVER_FILES="$ICD"} \
                xvfb-run -a -s "-screen 0 1280x720x24" \
                "${DRIVER[@]}" >"$OUT_DIR/driver.log" 2>&1 || DRV_RC=$?
        elif [[ "$RENDER_MODE" == "gpu" ]]; then
            run_isolated env TMPDIR="$RUN_TMP" TMP="$RUN_TMP" TEMP="$RUN_TMP" \
                ${GPU_DISPLAY:+DISPLAY="$GPU_DISPLAY"} ${GPU_XAUTH:+XAUTHORITY="$GPU_XAUTH"} \
                "${ALSOFT_ENV[@]}" ${ICD:+VK_DRIVER_FILES="$ICD"} \
                "${DRIVER[@]}" >"$OUT_DIR/driver.log" 2>&1 || DRV_RC=$?
        else
            run_isolated env TMPDIR="$RUN_TMP" TMP="$RUN_TMP" TEMP="$RUN_TMP" \
                SDL_VIDEO_DRIVER=offscreen "${ALSOFT_ENV[@]}" ${ICD:+VK_DRIVER_FILES="$ICD"} \
                "${DRIVER[@]}" >"$OUT_DIR/driver.log" 2>&1 || DRV_RC=$?
        fi
        ELAPSED=$(( $(date +%s) - START_TS ))

        # Harvest kept gamedir latest.log and stdout.log into OUT_DIR before RUN_TMP cleanup
        if [[ ! -f "$OUT_DIR/latest.log" ]]; then
            FOUND_LATEST="$(find "$RUN_TMP" -maxdepth 5 -type f -name "latest.log" 2>/dev/null | head -n1 || true)"
            [[ -n "$FOUND_LATEST" ]] && cp "$FOUND_LATEST" "$OUT_DIR/latest.log" || true
        fi
        if [[ ! -f "$OUT_DIR/stdout.log" ]]; then
            FOUND_STDOUT="$(find "$RUN_TMP" -maxdepth 5 -type f -name "stdout.log" 2>/dev/null | head -n1 || true)"
            [[ -n "$FOUND_STDOUT" ]] && cp "$FOUND_STDOUT" "$OUT_DIR/stdout.log" || true
        fi

        python3 - "$OUT_DIR" "$RUN_ID" "$DRV_RC" "$ELAPSED" "$RENDER_MODE" "$ICD" "$CLOT" "$REGEX_LOGS" "$SOUND_TEST" "$MAX_FPS" "$EFF_SCENARIO" "$GPU_LOCK_MODE" "${EXPECT_LOGS[@]+"${EXPECT_LOGS[@]}"}" -- "${FORBID_LOGS[@]+"${FORBID_LOGS[@]}"}" -- "${EXPECT_SHOTS[@]+"${EXPECT_SHOTS[@]}"}" <<'PY'
import json, os, re, sys
from pathlib import Path

out_dir = Path(sys.argv[1])
run_id = sys.argv[2]
drv_rc = int(sys.argv[3])
elapsed = int(sys.argv[4])
render_mode = sys.argv[5]
vk_icd = sys.argv[6]
clot = sys.argv[7]
regex_default = bool(int(sys.argv[8]))
sound_test = bool(int(sys.argv[9]))
max_fps_arg = sys.argv[10]
eff_scenario_path = Path(sys.argv[11])
gpu_lock_mode = sys.argv[12]
effective_max_fps = int(max_fps_arg) if max_fps_arg else None
if effective_max_fps is None:
    try:
        sc_obj = json.loads(eff_scenario_path.read_text(encoding="utf-8"))
        sc_opts = sc_obj.get("options") if isinstance(sc_obj, dict) else None
        if isinstance(sc_opts, dict) and isinstance(sc_opts.get("maxFps"), int) and not isinstance(sc_opts.get("maxFps"), bool):
            effective_max_fps = sc_opts["maxFps"]
    except Exception:
        pass
rest = sys.argv[13:]
sep1 = rest.index("--")
expect_logs = [x for x in rest[:sep1] if x]
rest2 = rest[sep1 + 1:]
sep2 = rest2.index("--")
forbid_logs = [x for x in rest2[:sep2] if x]
expect_shots = [x for x in rest2[sep2 + 1:] if x]

log_parts = []
for fn in ("driver.log", "latest.log", "stdout.log"):
    p = out_dir / fn
    if p.exists():
        log_parts.append(p.read_text(errors="replace"))
combined_logs = "\n".join(log_parts)

report = None
if (out_dir / "report.json").exists():
    try:
        report = json.loads((out_dir / "report.json").read_text(errors="replace"))
    except Exception:
        report = None

shots = sorted(p.name for p in out_dir.glob("*.png") if p.stat().st_size > 0)
errors = []
if drv_rc != 0:
    errors.append(f"mc-driver exited with code {drv_rc}")


def match_pattern(pat: str, text: str) -> tuple[bool, str | None]:
    if regex_default or pat.startswith("re:"):
        raw = pat[3:] if pat.startswith("re:") else pat
        try:
            return (re.search(raw, text) is not None), None
        except re.error as exc:
            return False, f"invalid regex '{pat}': {exc}"
    return (pat in text), None


for pat in forbid_logs:
    matched, err = match_pattern(pat, combined_logs)
    if err:
        errors.append(err)
    elif matched:
        errors.append(f"forbidden log matched: {pat}")

for pat in expect_logs:
    matched, err = match_pattern(pat, combined_logs)
    if err:
        errors.append(err)
    elif not matched:
        errors.append(f"expected log missing: {pat}")

for shot in expect_shots:
    p = out_dir / shot
    if not p.is_file() or p.stat().st_size == 0:
        errors.append(f"expected screenshot missing or empty: {shot}")

result = {
    "ok": len(errors) == 0,
    "kind": "client",
    "host": os.uname().nodename,
    "os": "linux",
    "run_id": run_id,
    "clot": clot,
    "render_mode": render_mode,
    "vk_icd": vk_icd,
    "sound_test": sound_test,
    "max_fps": effective_max_fps,
    "gpu_lock_mode": gpu_lock_mode,
    "elapsed_sec": elapsed,
    "exit_code": drv_rc,
    "screenshots": shots,
    "report_present": report is not None,
    "latest_log_present": (out_dir / "latest.log").is_file(),
    "errors": errors,
    "out_dir": str(out_dir),
}
(out_dir / "result.json").write_text(json.dumps(result, indent=2) + "\n")
print(json.dumps(result))
sys.exit(0 if result["ok"] else 1)
PY
        RES_RC=$?
        trigger_background_cleanup
        exit $RES_RC
        ;;

    fuzz)
        RUN_ID=""
        CLOT=""
        RUNS="40"
        STEPS="40"
        FAULT_RATE="0.1"
        SEED=""

        while [[ $# -gt 0 ]]; do
            case "$1" in
                --run-id) RUN_ID="$2"; shift 2 ;;
                --runtime-dir) apply_runtime_dir "$2"; shift 2 ;;
                --clot) CLOT="$2"; shift 2 ;;
                --runs) RUNS="$2"; shift 2 ;;
                --steps) STEPS="$2"; shift 2 ;;
                --fault-rate) FAULT_RATE="$2"; shift 2 ;;
                --seed) SEED="$2"; shift 2 ;;
                --max-slots) MAX_CPU_SLOTS="$2"; shift 2 ;;
                --queue-timeout) QUEUE_TIMEOUT_SEC="$2"; shift 2 ;;
                *) echo "unknown fuzz option: $1" >&2; exit 2 ;;
            esac
        done
        [[ -n "$CLOT" && -f "$CLOT" ]] || { echo "missing --clot $CLOT" >&2; exit 2; }
        RUN_ID="${RUN_ID:-fuzz-$(date -u +%Y%m%dT%H%M%SZ)-$$-$(gen_run_nonce)}"
        claim_run_out_dir "$RUN_ID"

        acquire_slot "cpu" "$MAX_CPU_SLOTS" "$QUEUE_TIMEOUT_SEC"
        RUN_TMP="$FLEET_ROOT/tmp/$RUN_ID"
        mkdir -p "$RUN_TMP"

        FUZZ_CMD=("$MARROW_BIN" fuzz --clot "$CLOT" --dll "$MARROW_DLL" --runs "$RUNS" --steps "$STEPS" --fault-rate "$FAULT_RATE")
        [[ -n "$SEED" ]] && FUZZ_CMD+=(--seed "$SEED")

        START_TS="$(date +%s)"
        FUZZ_RC=0
        run_isolated env TMPDIR="$RUN_TMP" "${FUZZ_CMD[@]}" >"$OUT_DIR/fuzz.log" 2>&1 || FUZZ_RC=$?
        ELAPSED=$(( $(date +%s) - START_TS ))

        python3 - "$OUT_DIR" "$RUN_ID" "$FUZZ_RC" "$ELAPSED" "$CLOT" <<'PY'
import json, os, sys
from pathlib import Path
out_dir, run_id, rc, elapsed, clot = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), sys.argv[5]
result = {
    "ok": rc == 0,
    "kind": "fuzz",
    "host": os.uname().nodename,
    "os": "linux",
    "run_id": run_id,
    "clot": clot,
    "elapsed_sec": elapsed,
    "exit_code": rc,
    "errors": [] if rc == 0 else [f"marrow fuzz exited with code {rc}"],
    "out_dir": str(out_dir),
}
(out_dir / "result.json").write_text(json.dumps(result, indent=2) + "\n")
print(json.dumps(result))
sys.exit(0 if result["ok"] else 1)
PY
        RES_RC=$?
        trigger_background_cleanup
        exit $RES_RC
        ;;

    bench|java)
        RUN_ID=""
        CLOT=""
        MC_VERSION="26.4.1"
        TIMEOUT_SEC="180"
        SERVER_XMX="2G"
        MAIN_CLASS=""
        USE_AGENT="1"
        REGEX_LOGS="0"
        OVERRIDE_AGENT_JAR=""
        OVERRIDE_BRIDGE_JAR=""
        PROBE_JARS=()
        MOD_CONFIGS=()
        BENCH_JARS=()
        BENCH_ARGS=()
        JVM_EXTRA=()
        EXPECT_LOGS=()
        FORBID_LOGS=()

        while [[ $# -gt 0 ]]; do
            case "$1" in
                --run-id) RUN_ID="$2"; shift 2 ;;
                --runtime-dir) apply_runtime_dir "$2"; shift 2 ;;
                --clot) CLOT="$2"; shift 2 ;;
                --client-clot) CLIENT_CLOT="$2"; shift 2 ;;
                --no-client-clot) NO_CLIENT_CLOT="1"; shift ;;
                --agent-jar) OVERRIDE_AGENT_JAR="$2"; shift 2 ;;
                --bridge-jar) OVERRIDE_BRIDGE_JAR="$2"; shift 2 ;;
                --probe-jar) PROBE_JARS+=("$2"); shift 2 ;;
                --mod-config) MOD_CONFIGS+=("$2"); shift 2 ;;
                --bench-jar) BENCH_JARS+=("$2"); shift 2 ;;
                --main-class) MAIN_CLASS="$2"; shift 2 ;;
                --bench-arg) BENCH_ARGS+=("$2"); shift 2 ;;
                --no-agent) USE_AGENT="0"; shift ;;
                --mc) MC_VERSION="$2"; shift 2 ;;
                --timeout) TIMEOUT_SEC="$2"; shift 2 ;;
                --xmx) SERVER_XMX="$2"; shift 2 ;;
                --jvm-arg) JVM_EXTRA+=("$2"); shift 2 ;;
                --regex) REGEX_LOGS="1"; shift ;;
                --accept-eula) ACCEPT_EULA="1"; shift ;;
                --expect-log) EXPECT_LOGS+=("$2"); shift 2 ;;
                --forbid-log) FORBID_LOGS+=("$2"); shift 2 ;;
                --max-slots) MAX_CPU_SLOTS="$2"; shift 2 ;;
                --queue-timeout) QUEUE_TIMEOUT_SEC="$2"; shift 2 ;;
                *) echo "unknown bench option: $1" >&2; exit 2 ;;
            esac
        done
        if [[ -z "$MAIN_CLASS" && ${#BENCH_JARS[@]} -eq 0 ]]; then
            echo "bench requires --main-class <fqcn> or --bench-jar <jar>" >&2
            exit 2
        fi
        RUN_ID="${RUN_ID:-bench-$(date -u +%Y%m%dT%H%M%SZ)-$$-$(gen_run_nonce)}"
        claim_run_out_dir "$RUN_ID"

        acquire_slot "cpu" "$MAX_CPU_SLOTS" "$QUEUE_TIMEOUT_SEC"
        RUN_TMP="$FLEET_ROOT/tmp/$RUN_ID"
        mkdir -p "$RUN_TMP/bench"

        stage_host_jars "$OVERRIDE_AGENT_JAR" "$OVERRIDE_BRIDGE_JAR"
        if [[ ${#MOD_CONFIGS[@]} -gt 0 ]]; then
            stage_mod_configs "$RUN_TMP/bench" "${MOD_CONFIGS[@]}"
        fi
        CP="$(build_mc_classpath "$PRISM_DIR" "$MC_VERSION" "$EFF_BRIDGE_JAR" "$EFF_AGENT_JAR" "${BENCH_JARS[@]+"${BENCH_JARS[@]}"}")"

        JAVA_CMD=("$JAVA_BIN" -Xms512M "-Xmx${SERVER_XMX}" -Xss8m --enable-native-access=ALL-UNNAMED)
        if [[ "$USE_AGENT" == "1" ]]; then
            JAVA_CMD+=(
                "-javaagent:${EFF_AGENT_JAR}"
                -Dmarrow.server=true
                -Dmarrow.headless=true
                "-Dmarrow.mc=${MC_VERSION}"
                "-Dmarrow.dll=${MARROW_DLL}"
            )
            [[ -n "$CLOT" ]] && JAVA_CMD+=("-Dmarrow.clot=${CLOT}")
        fi
        for pj in "${PROBE_JARS[@]+"${PROBE_JARS[@]}"}"; do
            pj="${pj//\{out_dir\}/$OUT_DIR}"
            JAVA_CMD+=("-javaagent:${pj}")
        done
        for ja in "${JVM_EXTRA[@]+"${JVM_EXTRA[@]}"}"; do
            JAVA_CMD+=("${ja//\{out_dir\}/$OUT_DIR}")
        done
        if [[ -n "$MAIN_CLASS" ]]; then
            JAVA_CMD+=(-cp "$CP" "$MAIN_CLASS")
        else
            JAVA_CMD+=(-jar "${BENCH_JARS[0]}")
        fi
        for ba in "${BENCH_ARGS[@]+"${BENCH_ARGS[@]}"}"; do
            JAVA_CMD+=("$ba")
        done

        START_MS="$(python3 -c 'import time; print(int(time.time()*1000))')"
        BENCH_RC=0
        TIMED_OUT=0
        run_isolated --cwd "$RUN_TMP/bench" \
            timeout --signal=TERM --kill-after=10 "${TIMEOUT_SEC}" "${JAVA_CMD[@]}" \
            >"$OUT_DIR/stdout.log" 2>"$OUT_DIR/stderr.log" || BENCH_RC=$?
        if [[ $BENCH_RC -eq 124 || $BENCH_RC -eq 137 ]]; then
            TIMED_OUT=1
        fi
        END_MS="$(python3 -c 'import time; print(int(time.time()*1000))')"
        ELAPSED_MS=$((END_MS - START_MS))

        python3 - "$OUT_DIR" "$RUN_ID" "$BENCH_RC" "$TIMED_OUT" "$ELAPSED_MS" "$MAIN_CLASS" "$EFF_AGENT_JAR" "$EFF_BRIDGE_JAR" "$REGEX_LOGS" "${EXPECT_LOGS[@]+"${EXPECT_LOGS[@]}"}" -- "${FORBID_LOGS[@]+"${FORBID_LOGS[@]}"}" <<'PY'
import json, os, re, sys
from pathlib import Path

out_dir = Path(sys.argv[1])
run_id = sys.argv[2]
rc = int(sys.argv[3])
timed_out = bool(int(sys.argv[4]))
elapsed_ms = int(sys.argv[5])
main_class = sys.argv[6]
agent_jar = sys.argv[7]
bridge_jar = sys.argv[8]
regex_default = bool(int(sys.argv[9]))
rest = sys.argv[10:]
sep = rest.index("--")
expect_pats = [x for x in rest[:sep] if x]
forbid_pats = [x for x in rest[sep + 1:] if x]

stdout_text = (out_dir / "stdout.log").read_text(errors="replace") if (out_dir / "stdout.log").exists() else ""
stderr_text = (out_dir / "stderr.log").read_text(errors="replace") if (out_dir / "stderr.log").exists() else ""
combined = stdout_text + "\n" + stderr_text

errors = []
if timed_out:
    errors.append(f"bench timed out (rc={rc})")
elif rc != 0:
    errors.append(f"bench exited with code {rc}")


def match_pattern(pat: str, text: str) -> tuple[bool, str | None]:
    if regex_default or pat.startswith("re:"):
        raw = pat[3:] if pat.startswith("re:") else pat
        try:
            return (re.search(raw, text) is not None), None
        except re.error as exc:
            return False, f"invalid regex '{pat}': {exc}"
    return (pat in text), None


for pat in forbid_pats:
    matched, err = match_pattern(pat, combined)
    if err:
        errors.append(err)
    elif matched:
        errors.append(f"forbidden log matched: {pat}")

for pat in expect_pats:
    matched, err = match_pattern(pat, combined)
    if err:
        errors.append(err)
    elif not matched:
        errors.append(f"expected log missing: {pat}")

result = {
    "ok": len(errors) == 0,
    "kind": "bench",
    "host": os.uname().nodename,
    "os": "linux",
    "run_id": run_id,
    "main_class": main_class or None,
    "agent_jar": agent_jar,
    "bridge_jar": bridge_jar,
    "elapsed_ms": elapsed_ms,
    "exit_code": rc,
    "timed_out": timed_out,
    "errors": errors,
    "out_dir": str(out_dir),
}
(out_dir / "result.json").write_text(json.dumps(result, indent=2) + "\n")
print(json.dumps(result))
sys.exit(0 if result["ok"] else 1)
PY
        RES_RC=$?
        trigger_background_cleanup
        exit $RES_RC
        ;;

    multiplayer)
        RUN_ID=""
        CLOT=""
        CLIENT_CLOT=""
        NO_CLIENT_CLOT="0"
        MC_VERSION="26.4.1"
        TIMEOUT_SEC="180"
        STOP_TIMEOUT_SEC="60"
        RENDER_MODE="auto"
        WIDTH="640"
        HEIGHT="360"
        SERVER_XMX="1536M"
        CLIENT_XMX="1536M"
        LEVEL_TYPE="flat"
        LEVEL_SEED=""
        CMD_DELAY_SEC="1.0"
        POST_CMD_WAIT_SEC="1.0"
        OP_CLIENTS="0"
        VANILLA_SERVER="0"
        SERVER_BIN=""
        SERVER_ARGS=()
        SERVER_ENVS=()
        SERVER_READY_PATTERN=""
        SERVER_STOP_MODE=""
        SERVER_RCON_PASSWORD=""
        EXTERNAL_SERVER=""
        SOUND_TEST="0"
        MAX_FPS=""
        ACCEPT_EULA="${MARROW_FLEET_ACCEPT_EULA:-0}"
        REGEX_LOGS="0"
        OVERRIDE_AGENT_JAR=""
        OVERRIDE_BRIDGE_JAR=""
        MP_CLIENTS=()
        SERVER_CMDS=()
        PROBE_JARS=()
        MOD_CONFIGS=()
        JVM_EXTRA=()
        EXPECT_LOGS=()
        FORBID_LOGS=()
        SERVER_EXPECT_LOGS=()
        SERVER_FORBID_LOGS=()

        while [[ $# -gt 0 ]]; do
            case "$1" in
                --run-id) RUN_ID="$2"; shift 2 ;;
                --runtime-dir) apply_runtime_dir "$2"; shift 2 ;;
                --clot) CLOT="$2"; shift 2 ;;
                --client-clot) CLIENT_CLOT="$2"; shift 2 ;;
                --no-client-clot) NO_CLIENT_CLOT="1"; shift ;;
                --agent-jar) OVERRIDE_AGENT_JAR="$2"; shift 2 ;;
                --bridge-jar) OVERRIDE_BRIDGE_JAR="$2"; shift 2 ;;
                --probe-jar) PROBE_JARS+=("$2"); shift 2 ;;
                --mod-config) MOD_CONFIGS+=("$2"); shift 2 ;;
                --mc) MC_VERSION="$2"; shift 2 ;;
                --render) RENDER_MODE="$2"; shift 2 ;;
                --width) WIDTH="$2"; shift 2 ;;
                --height) HEIGHT="$2"; shift 2 ;;
                --server-xmx) SERVER_XMX="$2"; shift 2 ;;
                --client-xmx) CLIENT_XMX="$2"; shift 2 ;;
                --level-type) LEVEL_TYPE="$2"; shift 2 ;;
                --level-seed) LEVEL_SEED="$2"; shift 2 ;;
                --timeout) TIMEOUT_SEC="$2"; shift 2 ;;
                --stop-timeout) STOP_TIMEOUT_SEC="$2"; shift 2 ;;
                --cmd-delay) CMD_DELAY_SEC="$2"; shift 2 ;;
                --post-cmd-wait) POST_CMD_WAIT_SEC="$2"; shift 2 ;;
                --op-clients) OP_CLIENTS="1"; shift ;;
                --vanilla-server|--no-agent) VANILLA_SERVER="1"; shift ;;
                --server-bin) SERVER_BIN="$2"; shift 2 ;;
                --server-arg) SERVER_ARGS+=("$2"); shift 2 ;;
                --server-env) SERVER_ENVS+=("$2"); shift 2 ;;
                --server-ready-pattern) SERVER_READY_PATTERN="$2"; shift 2 ;;
                --server-stop-mode) SERVER_STOP_MODE="$2"; shift 2 ;;
                --server-rcon-password) SERVER_RCON_PASSWORD="$2"; shift 2 ;;
                --external-server) EXTERNAL_SERVER="$2"; shift 2 ;;
                --sound-test) SOUND_TEST="1"; shift ;;
                --max-fps) MAX_FPS="$2"; shift 2 ;;
                --gpu-exclusive) GPU_EXCLUSIVE="1"; shift ;;
                --accept-eula) ACCEPT_EULA="1"; shift ;;
                --regex) REGEX_LOGS="1"; shift ;;
                --client) MP_CLIENTS+=("$2"); shift 2 ;;
                --server-cmd) SERVER_CMDS+=("$2"); shift 2 ;;
                --jvm-arg) JVM_EXTRA+=("$2"); shift 2 ;;
                --expect-log) EXPECT_LOGS+=("$2"); shift 2 ;;
                --forbid-log) FORBID_LOGS+=("$2"); shift 2 ;;
                --server-expect-log) SERVER_EXPECT_LOGS+=("$2"); shift 2 ;;
                --server-forbid-log) SERVER_FORBID_LOGS+=("$2"); shift 2 ;;
                --max-cpu-slots) MAX_CPU_SLOTS="$2"; shift 2 ;;
                --max-gpu-slots) MAX_GPU_SLOTS="$2"; shift 2 ;;
                --queue-timeout) QUEUE_TIMEOUT_SEC="$2"; shift 2 ;;
                *) echo "unknown multiplayer option: $1" >&2; exit 2 ;;
            esac
        done
        [[ ${#MP_CLIENTS[@]} -gt 0 ]] || { echo "multiplayer requires at least one --client NAME=SCENARIO" >&2; exit 2; }
        if [[ "$ACCEPT_EULA" != "1" && "$ACCEPT_EULA" != "true" ]]; then
            echo "error: Mojang Minecraft EULA (https://aka.ms/MinecraftEULA) must be explicitly accepted (--accept-eula or MARROW_FLEET_ACCEPT_EULA=1)" >&2
            exit 2
        fi
        RUN_ID="${RUN_ID:-mp-$(date -u +%Y%m%dT%H%M%SZ)-$$-$(gen_run_nonce)}"
        claim_run_out_dir "$RUN_ID"

        if [[ "$RENDER_MODE" == "software" ]]; then
            acquire_slot "cpu" "$MAX_CPU_SLOTS" "$QUEUE_TIMEOUT_SEC" 0
        else
            EFF_GPU_SLOTS=$(( MAX_GPU_SLOTS > HOST_MAX_GPU_SLOTS ? MAX_GPU_SLOTS : HOST_MAX_GPU_SLOTS ))
            acquire_slot "gpu" "$EFF_GPU_SLOTS" "$QUEUE_TIMEOUT_SEC" 1
        fi

        RUN_TMP="$FLEET_ROOT/tmp/$RUN_ID"
        mkdir -p "$RUN_TMP"
        ICD="$(resolve_vk_icd "$RENDER_MODE" "${DEFAULT_VK_ICD:-radeon,intel,lvp}")"
        MP_AGENT="${OVERRIDE_AGENT_JAR:-$MARROW_AGENT_JAR}"
        MP_BRIDGE="${OVERRIDE_BRIDGE_JAR:-$MARROW_BRIDGE_JAR}"

        MP_CMD=(
            python3 "$FLEET_ROOT/bin/fleet-mp.py"
            --run-id "$RUN_ID"
            --out-dir "$OUT_DIR"
            --tmp-dir "$RUN_TMP"
            --prism-dir "$PRISM_DIR"
            --server-jar "$SERVER_JAR"
            --dll "$MARROW_DLL"
            --agent-jar "$MP_AGENT"
            --bridge-jar "$MP_BRIDGE"
            --java-bin "$JAVA_BIN"
            --mc "$MC_VERSION"
            --width "$WIDTH"
            --height "$HEIGHT"
            --server-xmx "$SERVER_XMX"
            --client-xmx "$CLIENT_XMX"
            --level-type "$LEVEL_TYPE"
            --timeout "$TIMEOUT_SEC"
            --stop-timeout "$STOP_TIMEOUT_SEC"
            --cmd-delay "$CMD_DELAY_SEC"
            --post-cmd-wait "$POST_CMD_WAIT_SEC"
        )
        [[ -n "$CLOT" ]] && MP_CMD+=(--clot "$CLOT")
        [[ -n "$CLIENT_CLOT" ]] && MP_CMD+=(--client-clot "$CLIENT_CLOT")
        [[ "$NO_CLIENT_CLOT" == "1" ]] && MP_CMD+=(--no-client-clot)
        [[ -n "$ICD" ]] && MP_CMD+=(--vk-icd "$ICD")
        [[ -n "$LEVEL_SEED" ]] && MP_CMD+=(--level-seed "$LEVEL_SEED")
        [[ "$OP_CLIENTS" == "1" ]] && MP_CMD+=(--op-clients)
        [[ "$VANILLA_SERVER" == "1" ]] && MP_CMD+=(--vanilla-server)
        [[ -n "$SERVER_BIN" ]] && MP_CMD+=(--server-bin "$SERVER_BIN")
        for sa in "${SERVER_ARGS[@]+"${SERVER_ARGS[@]}"}"; do MP_CMD+=(--server-arg "$sa"); done
        for se in "${SERVER_ENVS[@]+"${SERVER_ENVS[@]}"}"; do MP_CMD+=(--server-env "$se"); done
        [[ -n "$SERVER_READY_PATTERN" ]] && MP_CMD+=(--server-ready-pattern "$SERVER_READY_PATTERN")
        [[ -n "$SERVER_STOP_MODE" ]] && MP_CMD+=(--server-stop-mode "$SERVER_STOP_MODE")
        [[ -n "$SERVER_RCON_PASSWORD" ]] && MP_CMD+=(--server-rcon-password "$SERVER_RCON_PASSWORD")
        [[ -n "$EXTERNAL_SERVER" ]] && MP_CMD+=(--external-server "$EXTERNAL_SERVER")
        [[ "$SOUND_TEST" == "1" ]] && MP_CMD+=(--sound-test)
        [[ -n "$MAX_FPS" ]] && MP_CMD+=(--max-fps "$MAX_FPS")
        [[ "$ACCEPT_EULA" == "1" || "$ACCEPT_EULA" == "true" ]] && MP_CMD+=(--accept-eula)
        [[ "$REGEX_LOGS" == "1" ]] && MP_CMD+=(--regex)
        for mc in "${MP_CLIENTS[@]}"; do MP_CMD+=(--client "$mc"); done
        for sc in "${SERVER_CMDS[@]+"${SERVER_CMDS[@]}"}"; do MP_CMD+=(--server-cmd "$sc"); done
        for pj in "${PROBE_JARS[@]+"${PROBE_JARS[@]}"}"; do MP_CMD+=(--probe-jar "$pj"); done
        for mcfg in "${MOD_CONFIGS[@]+"${MOD_CONFIGS[@]}"}"; do MP_CMD+=(--mod-config "$mcfg"); done
        for ja in "${JVM_EXTRA[@]+"${JVM_EXTRA[@]}"}"; do MP_CMD+=(--jvm-arg "$ja"); done
        for p in "${EXPECT_LOGS[@]+"${EXPECT_LOGS[@]}"}"; do MP_CMD+=(--expect-log "$p"); done
        for p in "${FORBID_LOGS[@]+"${FORBID_LOGS[@]}"}"; do MP_CMD+=(--forbid-log "$p"); done
        for p in "${SERVER_EXPECT_LOGS[@]+"${SERVER_EXPECT_LOGS[@]}"}"; do MP_CMD+=(--server-expect-log "$p"); done
        for p in "${SERVER_FORBID_LOGS[@]+"${SERVER_FORBID_LOGS[@]}"}"; do MP_CMD+=(--server-forbid-log "$p"); done

        USE_XVFB=0
        GPU_DISPLAY="${DISPLAY:-}"
        GPU_XAUTH="${XAUTHORITY:-}"
        if [[ "$RENDER_MODE" == "gpu" ]]; then
            MP_CMD+=(--no-headless)
            if [[ -z "$GPU_DISPLAY" ]]; then
                if command -v Xvfb >/dev/null 2>&1; then
                    MP_CMD+=(--per-client-xvfb)
                elif command -v xvfb-run >/dev/null 2>&1; then
                    USE_XVFB=1
                elif DETECTED_DISP="$(resolve_x11_display)"; then
                    GPU_DISPLAY="$DETECTED_DISP"
                    [[ -z "$GPU_XAUTH" && -f "$HOME/.Xauthority" ]] && GPU_XAUTH="$HOME/.Xauthority"
                    echo "[gpu] auto-detected active X11 DISPLAY=$GPU_DISPLAY" >&2
                fi
            fi
        fi

        RES_RC=0
        if [[ $USE_XVFB -eq 1 ]]; then
            XVFB_W=$(( WIDTH > 1280 ? WIDTH : 1280 ))
            XVFB_H=$(( HEIGHT > 720 ? HEIGHT : 720 ))
            run_isolated xvfb-run -a -s "-screen 0 ${XVFB_W}x${XVFB_H}x24" "${MP_CMD[@]}" || RES_RC=$?
        elif [[ "$RENDER_MODE" == "gpu" ]]; then
            run_isolated env ${GPU_DISPLAY:+DISPLAY="$GPU_DISPLAY"} ${GPU_XAUTH:+XAUTHORITY="$GPU_XAUTH"} "${MP_CMD[@]}" || RES_RC=$?
        else
            run_isolated "${MP_CMD[@]}" || RES_RC=$?
        fi
        trigger_background_cleanup
        exit $RES_RC
        ;;

    *)
        echo "usage: fleet-host.sh <doctor|status|server|client|multiplayer|fuzz|bench|prune> [args...]" >&2
        exit 2
        ;;
esac
