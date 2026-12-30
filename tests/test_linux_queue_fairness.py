#!/usr/bin/env python3
"""Linux slot owner-metadata & FIFO starvation-protection regression tests.

Runs entirely inside isolated temporary FLEET_ROOT directories (zero interference
with live fleet runs or locks). Verifies:
  1. Active holder's slot owner metadata (.owner and .lock) remains intact and
     non-empty in `fleet-host.sh status` under heavy concurrent contention.
  2. Oldest queued waiter acquires the slot next even when new callers continue
     arriving right across slot handoff (FIFO starvation protection).
  3. A SIGKILLed queued waiter does not stall younger waiters; its stale ticket
     is pruned automatically via flock liveness.
  4. On multi-slot pools (cpu), a younger caller compatible with a free slot
     proceeds immediately without blocking on a narrower older waiter, while
     never stealing the older waiter's compatible slot when it frees.
  5. Neither the driver nor its child inherits any .lock or .wait FDs.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FLEET_DIR = Path(__file__).resolve().parent.parent / "fleet"
HOST_SH = FLEET_DIR / "host/linux/fleet-host.sh"


def make_queue_env(root: Path, *, max_cpu: int = 2, max_gpu: int = 1) -> tuple[Path, Path]:
    for sub in ("bin", "runs", "tmp", "locks", "logs", "cache/clots", "cache/jars", "cache/configs", "rt/bin", "rt/lib", "prism"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    shutil.copy2(HOST_SH, root / "bin/fleet-host.sh")
    (root / "bin/fleet-host.sh").chmod(0o755)
    (root / "rt/lib/libmarrow.so").write_bytes(b"fake")
    (root / "rt/lib/marrow-agent-core.jar").write_bytes(b"fake")
    (root / "rt/lib/marrow-bridge-core.jar").write_bytes(b"fake")
    scenario = root / "scenario.json"
    scenario.write_text('{"id":"queue_test","steps":[]}\n', encoding="utf-8")

    # Fake marrow driver used by `client` (gpu pool) and `fuzz` (cpu pool):
    # - records its RUN_ID to <root>/start_order.jsonl on start,
    # - records any leaked .lock/.wait FDs,
    # - holds the slot until a release flag file appears (or a short hold_sec expires).
    fake_marrow = root / "rt/bin/marrow"
    fake_marrow.write_text(
        f"""#!/usr/bin/env python3
import fcntl, json, os, sys, time
from pathlib import Path

root = Path({str(root)!r})
run_id = os.environ.get("TEST_RUN_ID", "unknown")
hold_sec = float(os.environ.get("TEST_HOLD_SEC", "0.25"))
release_file = os.environ.get("TEST_RELEASE_FILE", "")

leaked = []
for p in list(Path("/proc/self/fd").iterdir()):
    try:
        t = os.readlink(p)
    except OSError:
        continue
    if ".lock" in t or ".wait" in t:
        leaked.append((p.name, t))

order_log = root / "start_order.jsonl"
lock_path = root / "start_order.lock"
fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
try:
    fcntl.flock(fd, fcntl.LOCK_EX)
    with order_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"run_id": run_id, "ts": time.monotonic(), "pid": os.getpid(), "leaked": leaked}}) + "\\n")
finally:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)

started_marker = root / f"started-{{run_id}}"
started_marker.write_text(str(os.getpid()), encoding="utf-8")

if release_file:
    rf = Path(release_file)
    deadline = time.monotonic() + 30.0
    while not rf.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
else:
    time.sleep(hold_sec)

# If invoked as client mc-driver, write minimal passing result.json inside --out-dir
if "--out-dir" in sys.argv:
    out_dir = Path(sys.argv[sys.argv.index("--out-dir") + 1])
    (out_dir / "result.json").write_text(json.dumps({{"ok": True, "steps": []}}), encoding="utf-8")
sys.exit(0)
""",
        encoding="utf-8",
    )
    fake_marrow.chmod(0o755)
    (root / "dummy.clot").write_bytes(b"fake-clot")

    host_env = (
        f'FLEET_ROOT="{root}"\n'
        f'MARROW_RUNTIME_DIR="{root}/rt"\n'
        f'PRISM_DIR="{root}/prism"\n'
        f'JAVA_BIN="/usr/bin/env"\n'
        f'MAX_CPU_SLOTS="{max_cpu}"\n'
        f'MAX_GPU_SLOTS="{max_gpu}"\n'
        f'QUEUE_TIMEOUT_SEC="30"\n'
    )
    (root / "host.env").write_text(host_env, encoding="utf-8")
    return root / "bin/fleet-host.sh", scenario


def get_status(host_sh: Path, root: Path) -> dict:
    proc = subprocess.run(
        [str(host_sh), "status"],
        env=dict(os.environ, FLEET_ROOT=str(root)),
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return json.loads(proc.stdout)


def wait_file(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for {path}")


def wait_ticket(root: Path, pool: str, run_id: str, timeout: float = 10.0) -> Path:
    qdir = root / "locks" / "queue" / pool
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if qdir.is_dir():
            for p in sorted(qdir.glob("*.wait")):
                if run_id in p.name:
                    return p
        time.sleep(0.03)
    raise TimeoutError(f"Timed out waiting for queue ticket for {run_id} in {qdir}")


def spawn_gpu_job(
    host_sh: Path,
    root: Path,
    scenario: Path,
    run_id: str,
    *,
    hold_sec: float = 0.2,
    release_file: Path | None = None,
) -> subprocess.Popen:
    env = dict(os.environ, FLEET_ROOT=str(root), TEST_RUN_ID=run_id, TEST_HOLD_SEC=str(hold_sec))
    if release_file is not None:
        env["TEST_RELEASE_FILE"] = str(release_file)
    return subprocess.Popen(
        [str(host_sh), "client", "--run-id", run_id, "--scenario", str(scenario), "--render", "headless", "--timeout", "30"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def spawn_cpu_job(
    host_sh: Path,
    root: Path,
    run_id: str,
    *,
    max_slots: int,
    hold_sec: float = 0.2,
    release_file: Path | None = None,
) -> subprocess.Popen:
    env = dict(os.environ, FLEET_ROOT=str(root), TEST_RUN_ID=run_id, TEST_HOLD_SEC=str(hold_sec))
    if release_file is not None:
        env["TEST_RELEASE_FILE"] = str(release_file)
    return subprocess.Popen(
        [str(host_sh), "fuzz", "--run-id", run_id, "--clot", str(root / "dummy.clot"), "--max-slots", str(max_slots)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def read_order(root: Path) -> list[dict]:
    p = root / "start_order.jsonl"
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_owner_metadata_under_contention() -> None:
    with tempfile.TemporaryDirectory(prefix="fleet-q-owner-") as td:
        root = Path(td)
        host_sh, scenario = make_queue_env(root, max_gpu=1)
        rel = root / "release-holder"
        procs: list[subprocess.Popen] = []
        try:
            holder = spawn_gpu_job(host_sh, root, scenario, "holder-alpha", release_file=rel)
            procs.append(holder)
            wait_file(root / "started-holder-alpha")

            # Launch 5 independent contenders while holder-alpha owns gpu-slot-0
            for idx in range(5):
                procs.append(spawn_gpu_job(host_sh, root, scenario, f"contender-{idx}", hold_sec=0.1))

            for idx in range(5):
                wait_ticket(root, "gpu", f"contender-{idx}")

            # Continuously poll status + raw .lock file under heavy contention for ~1.2s
            lock_path = root / "locks/gpu-slot-0.lock"
            owner_path = root / "locks/gpu-slot-0.lock.owner"
            for sample in range(12):
                st = get_status(host_sh, root)
                gpu_entries = [s for s in st["active_slots"] if s["slot"] == "gpu-slot-0"]
                assert len(gpu_entries) == 1, f"sample {sample}: missing gpu-slot-0 in status: {st}"
                info = gpu_entries[0]["info"]
                assert "holder-alpha" in info, f"sample {sample}: holder metadata corrupted/empty: {info!r}"
                raw_lock = lock_path.read_text(encoding="utf-8").strip()
                raw_owner = owner_path.read_text(encoding="utf-8").strip()
                assert "holder-alpha" in raw_lock, f"sample {sample}: .lock truncated/overwritten: {raw_lock!r}"
                assert "holder-alpha" in raw_owner, f"sample {sample}: .owner corrupted: {raw_owner!r}"
                queued_ids = [q.get("run_id") for q in st.get("queued", []) if q.get("pool") == "gpu"]
                assert len(queued_ids) == 5, f"sample {sample}: expected 5 queued gpu waiters, got {queued_ids}"
                time.sleep(0.1)

            rel.write_text("go\n", encoding="utf-8")
            for p in procs:
                so, se = p.communicate(timeout=20)
                assert p.returncode == 0, f"job failed rc={p.returncode}\nstdout={so}\nstderr={se}"

            entries = read_order(root)
            assert len(entries) == 6, f"expected 6 started jobs, got {len(entries)}"
            for e in entries:
                assert e["leaked"] == [], f"leaked lock/ticket FDs in {e['run_id']}: {e['leaked']}"
            st_end = get_status(host_sh, root)
            assert st_end["active_slots"] == [], f"expected idle slots at end: {st_end}"
            assert st_end.get("queued", []) == [], f"expected empty queue at end: {st_end}"
            print("[PASS] 1_owner_metadata_intact_under_contention: 12/12 status & .lock polls intact under 5 contenders, 0 leaked FDs")
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()


def test_fifo_starvation_protection() -> None:
    with tempfile.TemporaryDirectory(prefix="fleet-q-fifo-") as td:
        root = Path(td)
        host_sh, scenario = make_queue_env(root, max_gpu=1)
        rel0 = root / "release-0"
        procs: list[subprocess.Popen] = []
        try:
            procs.append(spawn_gpu_job(host_sh, root, scenario, "job-0-holder", release_file=rel0))
            wait_file(root / "started-job-0-holder")

            # Enqueue oldest & second-oldest deterministically
            procs.append(spawn_gpu_job(host_sh, root, scenario, "job-1-oldest", hold_sec=0.35))
            wait_ticket(root, "gpu", "job-1-oldest")
            procs.append(spawn_gpu_job(host_sh, root, scenario, "job-2-second", hold_sec=0.25))
            wait_ticket(root, "gpu", "job-2-second")

            # Add more waiters already waiting
            for idx in (3, 4):
                procs.append(spawn_gpu_job(host_sh, root, scenario, f"job-{idx}-mid", hold_sec=0.15))
                wait_ticket(root, "gpu", f"job-{idx}-mid")

            # Release holder AND simultaneously keep spawning fresh callers during handoffs!
            rel0.write_text("go\n", encoding="utf-8")
            for idx in (5, 6, 7):
                time.sleep(0.08)
                procs.append(spawn_gpu_job(host_sh, root, scenario, f"job-{idx}-late", hold_sec=0.1))

            for p in procs:
                so, se = p.communicate(timeout=30)
                assert p.returncode == 0, f"job failed rc={p.returncode}\nstdout={so}\nstderr={se}"

            entries = read_order(root)
            order = [e["run_id"] for e in entries]
            assert order[:5] == [
                "job-0-holder",
                "job-1-oldest",
                "job-2-second",
                "job-3-mid",
                "job-4-mid",
            ], f"FIFO violated under continuous arrivals: {order}"
            for e in entries:
                assert e["leaked"] == [], f"leaked lock/ticket FDs in {e['run_id']}: {e['leaked']}"
            print(f"[PASS] 2_fifo_starvation_protection: strict arrival order preserved across 8 jobs ({' -> '.join(order[:5])} -> ...)")
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()


def test_sigkilled_waiter_does_not_block_queue() -> None:
    with tempfile.TemporaryDirectory(prefix="fleet-q-kill-") as td:
        root = Path(td)
        host_sh, scenario = make_queue_env(root, max_gpu=1)
        rel0 = root / "release-0"
        procs: list[subprocess.Popen] = []
        try:
            holder = spawn_gpu_job(host_sh, root, scenario, "job-0-holder", release_file=rel0)
            procs.append(holder)
            wait_file(root / "started-job-0-holder")

            doomed = spawn_gpu_job(host_sh, root, scenario, "job-1-doomed", hold_sec=0.2)
            procs.append(doomed)
            doomed_ticket = wait_ticket(root, "gpu", "job-1-doomed")

            survivor = spawn_gpu_job(host_sh, root, scenario, "job-2-survivor", hold_sec=0.15)
            procs.append(survivor)
            wait_ticket(root, "gpu", "job-2-survivor")

            # SIGKILL the head-of-line waiter while it is waiting
            os.kill(doomed.pid, signal.SIGKILL)
            doomed.wait(timeout=5)
            # Release the holder; survivor must prune doomed_ticket and run promptly
            rel0.write_text("go\n", encoding="utf-8")

            so, se = survivor.communicate(timeout=10)
            assert survivor.returncode == 0, f"survivor failed rc={survivor.returncode}\nstdout={so}\nstderr={se}"
            holder.communicate(timeout=10)
            assert not doomed_ticket.exists(), f"stale ticket was not pruned: {doomed_ticket}"
            order = [e["run_id"] for e in read_order(root)]
            assert order == ["job-0-holder", "job-2-survivor"], f"unexpected order: {order}"
            print("[PASS] 3_sigkilled_waiter_does_not_block_queue: stale ticket auto-pruned, survivor proceeded cleanly")
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()


def test_compatible_slot_bypass_without_stealing() -> None:
    with tempfile.TemporaryDirectory(prefix="fleet-q-compat-") as td:
        root = Path(td)
        host_sh, _ = make_queue_env(root, max_cpu=2)
        rel_slot0 = root / "release-slot0"
        rel_wide = root / "release-wide"
        procs: list[subprocess.Popen] = []
        try:
            # Occupy cpu-slot-0 only (max_slots=1), leaving cpu-slot-1 free.
            p0 = spawn_cpu_job(host_sh, root, "cpu-0-holder", max_slots=1, release_file=rel_slot0)
            procs.append(p0)
            wait_file(root / "started-cpu-0-holder")

            # Enqueue an older narrow job (only compatible with cpu-slot-0).
            p_narrow = spawn_cpu_job(host_sh, root, "cpu-1-narrow-oldest", max_slots=1, hold_sec=0.25)
            procs.append(p_narrow)
            wait_ticket(root, "cpu", "cpu-1-narrow-oldest")

            # Submit a newer wide job (max_slots=2) -> must acquire free cpu-slot-1 immediately!
            p_wide = spawn_cpu_job(host_sh, root, "cpu-2-wide-bypass", max_slots=2, release_file=rel_wide)
            procs.append(p_wide)
            wait_file(root / "started-cpu-2-wide-bypass", timeout=5.0)

            # Now BOTH cpu-slot-0 and cpu-slot-1 are busy, and cpu-1-narrow-oldest is queued for slot 0.
            # Enqueue another wide job (max_slots=2) AFTER cpu-1-narrow-oldest.
            p_late_wide = spawn_cpu_job(host_sh, root, "cpu-3-wide-late", max_slots=2, hold_sec=0.15)
            procs.append(p_late_wide)
            wait_ticket(root, "cpu", "cpu-3-wide-late")

            # Release cpu-slot-0 ONLY (keep cpu-slot-1 occupied): cpu-1-narrow-oldest MUST get slot 0 before cpu-3-wide-late!
            rel_slot0.write_text("go\n", encoding="utf-8")
            wait_file(root / "started-cpu-1-narrow-oldest", timeout=5.0)

            # Now release cpu-slot-1 so cpu-3-wide-late can finish too.
            rel_wide.write_text("go\n", encoding="utf-8")
            for p in procs:
                so, se = p.communicate(timeout=15)
                assert p.returncode == 0, f"cpu job failed rc={p.returncode}\nstdout={so}\nstderr={se}"

            order = [e["run_id"] for e in read_order(root)]
            assert order == [
                "cpu-0-holder",
                "cpu-2-wide-bypass",
                "cpu-1-narrow-oldest",
                "cpu-3-wide-late",
            ], f"unexpected compatible-slot order: {order}"
            print(f"[PASS] 4_compatible_slot_bypass_without_stealing: {' -> '.join(order)}")
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()


def test_sigterm_while_queued_cleans_ticket() -> None:
    with tempfile.TemporaryDirectory(prefix="fleet-q-term-") as td:
        root = Path(td)
        host_sh, scenario = make_queue_env(root, max_gpu=1)
        rel0 = root / "release-0"
        procs: list[subprocess.Popen] = []
        try:
            holder = spawn_gpu_job(host_sh, root, scenario, "job-0-holder", release_file=rel0)
            procs.append(holder)
            wait_file(root / "started-job-0-holder")

            waiter = spawn_gpu_job(host_sh, root, scenario, "job-1-cancelled", hold_sec=0.2)
            procs.append(waiter)
            ticket = wait_ticket(root, "gpu", "job-1-cancelled")

            os.kill(waiter.pid, signal.SIGTERM)
            waiter.wait(timeout=5)
            assert not ticket.exists(), f"SIGTERM waiter left ticket behind: {ticket}"
            staging = root / "locks/queue/.staging"
            leftover = list(staging.glob("*")) if staging.is_dir() else []
            assert leftover == [], f"SIGTERM waiter left staging files behind: {leftover}"

            rel0.write_text("go\n", encoding="utf-8")
            holder.communicate(timeout=10)
            assert holder.returncode == 0
            print("[PASS] 5_sigterm_while_queued_cleans_ticket: queued SIGTERM removed ticket & staging files immediately")
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()


def main() -> int:
    test_owner_metadata_under_contention()
    test_fifo_starvation_protection()
    test_sigkilled_waiter_does_not_block_queue()
    test_compatible_slot_bypass_without_stealing()
    test_sigterm_while_queued_cleans_ticket()
    print("ALL 5 LINUX QUEUE FAIRNESS & OWNER METADATA REGRESSION CASES PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
