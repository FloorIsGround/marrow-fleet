#!/usr/bin/env python3
"""Regression tests for shared vs exclusive GPU slot locking (scheduler + Linux host)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "fleet" / "lib"))

import fleet_cli
from fleet_config import HostConfig
from fleet_scheduler import FleetJob, JobOutcome, execute_jobs

FLEET_HOST = REPO_ROOT / "fleet" / "host" / "linux" / "fleet-host.sh"


def test_compute_gpu_exclusive_matrix() -> None:
    with tempfile.TemporaryDirectory() as td:
        sc_capped = Path(td) / "capped.json"
        sc_capped.write_text(json.dumps({"options": {"maxFps": 60}, "steps": []}), encoding="utf-8")
        sc_uncapped = Path(td) / "uncapped.json"
        sc_uncapped.write_text(json.dumps({"steps": []}), encoding="utf-8")
        sc_high = Path(td) / "high.json"
        sc_high.write_text(json.dumps({"options": {"maxFps": 180}, "steps": []}), encoding="utf-8")

        assert not fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=60, scenario=str(sc_uncapped),
            probe_jars=[], rounds=1, force_exclusive=False,
        )
        assert not fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=120, scenario=str(sc_uncapped),
            probe_jars=[], rounds=1, force_exclusive=False,
        )
        assert not fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=None, scenario=str(sc_capped),
            probe_jars=[], rounds=1, force_exclusive=False,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=None, scenario=str(sc_uncapped),
            probe_jars=[], rounds=1, force_exclusive=False,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=121, scenario=str(sc_capped),
            probe_jars=[], rounds=1, force_exclusive=False,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=260, scenario=str(sc_capped),
            probe_jars=[], rounds=1, force_exclusive=False,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=None, scenario=str(sc_high),
            probe_jars=[], rounds=1, force_exclusive=False,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="client", render="gpu", max_fps=60, scenario=str(sc_capped),
            probe_jars=[], rounds=1, force_exclusive=False,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=60, scenario=str(sc_capped),
            probe_jars=["probe.jar"], rounds=1, force_exclusive=False,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=60, scenario=str(sc_capped),
            probe_jars=[], rounds=2, force_exclusive=False,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="client", render="headless", max_fps=60, scenario=str(sc_capped),
            probe_jars=[], rounds=1, force_exclusive=True,
        )
        assert fleet_cli._compute_gpu_exclusive(
            kind="multiplayer", render="headless", max_fps=45, scenario=None,
            probe_jars=[], rounds=1, force_exclusive=False,
        )
    print("[PASS] 1_compute_gpu_exclusive_matrix: 12/12 classification cases verified")


def test_scheduler_shared_exclusive_fifo() -> None:
    host = HostConfig(
        name="h1", label="h1", ip="127.0.0.1", os_name="linux", arch="x86_64",
        transport="local", ssh_host=None, fleet_root="/tmp", marrow_runtime_dir="/tmp",
        prism_dir="/tmp", java_bin="java", blood_bin=None, blood_toolchain=None,
        blood_cpu=None, can_compile=False, max_parallel_cpu=2, max_parallel_gpu=2,
        default_vk_icd=None, gpu_vk_icd=None, default_render="headless", max_runs_gb=1, enabled=True,
    )
    jobs = [
        FleetJob(job_id="s1", host=host, kind="client", pool="gpu", gpu_exclusive=False),
        FleetJob(job_id="s2", host=host, kind="client", pool="gpu", gpu_exclusive=False),
        FleetJob(job_id="e1", host=host, kind="client", pool="gpu", gpu_exclusive=True),
        FleetJob(job_id="s3", host=host, kind="client", pool="gpu", gpu_exclusive=False),
        FleetJob(job_id="s4", host=host, kind="client", pool="gpu", gpu_exclusive=False),
    ]
    lock = threading.Lock()
    active: set[str] = set()
    max_shared_overlap = 0
    excl_overlap = False
    events: list[tuple[str, str]] = []

    def fake_runner(j: FleetJob) -> JobOutcome:
        nonlocal max_shared_overlap, excl_overlap
        with lock:
            if j.gpu_exclusive and active:
                excl_overlap = True
            if any(a.startswith("e") for a in active):
                excl_overlap = True
            active.add(j.job_id)
            if not j.gpu_exclusive:
                max_shared_overlap = max(max_shared_overlap, len(active))
            events.append(("start", j.job_id))
        time.sleep(0.25)
        with lock:
            active.remove(j.job_id)
            events.append(("end", j.job_id))
        return JobOutcome(job=j, ok=True, elapsed_sec=0.25, queue_wait_sec=0.0, result={"ok": True}, local_out_dir="")

    outs = execute_jobs(jobs, fake_runner, schedule="parallel")
    assert all(o.ok for o in outs)
    assert not excl_overlap, f"exclusive overlapped: {events}"
    assert max_shared_overlap == 2, f"expected 2x shared overlap, got {max_shared_overlap}"
    starts = [jid for ev, jid in events if ev == "start"]
    assert starts.index("e1") < starts.index("s3") and starts.index("e1") < starts.index("s4"), f"FIFO violated: {starts}"
    print(f"[PASS] 2_scheduler_shared_exclusive_fifo: starts={starts}, max_shared={max_shared_overlap}")


def test_linux_host_shared_exclusive_and_sigkill() -> None:
    with tempfile.TemporaryDirectory(prefix="fleet-gpu-se-") as td:
        root = Path(td)
        for sub in ("bin", "locks", "runs", "tmp"):
            (root / sub).mkdir()
        fake_rt = root / "rt"
        (fake_rt / "bin").mkdir(parents=True)
        (fake_rt / "lib").mkdir(parents=True)
        (fake_rt / "sdk").mkdir(parents=True)
        for fn in ("libmarrow.so", "marrow-agent-core.jar", "marrow-bridge-core.jar"):
            (fake_rt / "lib" / fn).write_text("", encoding="utf-8")
        events_log = root / "events.log"
        fake_marrow = fake_rt / "bin" / "marrow"
        fake_marrow.write_text(
            f"""#!/usr/bin/env bash
out=""
for ((i=1; i<=$#; i++)); do
  if [[ "${{!i}}" == "--out-dir" ]]; then j=$((i+1)); out="${{!j}}"; fi
done
rid="$(basename "$out")"
echo "START $(date +%s.%N) $rid" >> "{events_log}"
sleep "${{FAKE_SLEEP:-1.2}}"
echo "END $(date +%s.%N) $rid" >> "{events_log}"
echo '{{"ok":true}}' > "$out/report.json"
exit 0
""",
            encoding="utf-8",
        )
        fake_marrow.chmod(0o755)
        sc = root / "sc.json"
        sc.write_text(json.dumps({"steps": []}), encoding="utf-8")
        (root / "host.env").write_text(
            f'FLEET_ROOT="{root}"\nMARROW_RUNTIME_DIR="{fake_rt}"\nMAX_CPU_SLOTS="2"\nMAX_GPU_SLOTS="2"\nJAVA_BIN="/bin/true"\nPRISM_DIR="{root}"\n',
            encoding="utf-8",
        )

        def spawn_client(rid: str, max_fps: int | None, sleep_s: float = 1.2) -> subprocess.Popen[str]:
            env = {**os.environ, "FLEET_ROOT": str(root), "FAKE_SLEEP": str(sleep_s)}
            cmd = [str(FLEET_HOST), "client", "--run-id", rid, "--scenario", str(sc), "--render", "headless", "--timeout", "30"]
            if max_fps is not None:
                cmd += ["--max-fps", str(max_fps)]
            return subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def get_status() -> dict:
            return json.loads(
                subprocess.check_output([str(FLEET_HOST), "status"], env={**os.environ, "FLEET_ROOT": str(root)}, text=True)
            )

        p1 = spawn_client("sh1", 60, sleep_s=1.4)
        p2 = spawn_client("sh2", 60, sleep_s=1.4)
        time.sleep(0.5)
        slots = {s["slot"]: s["info"] for s in get_status()["active_slots"]}
        assert "gpu-slot-0" in slots and "gpu-slot-1" in slots, f"expected 2 shared slots: {slots}"
        assert "[shared]" in slots["gpu-slot-0"] and "[shared]" in slots["gpu-slot-1"], f"missing [shared]: {slots}"

        pe = spawn_client("ex1", None, sleep_s=1.2)
        time.sleep(0.25)
        p3 = spawn_client("sh3", 60, sleep_s=0.4)
        time.sleep(0.25)
        q_ids = [q["run_id"] for q in get_status()["queued"]]
        assert q_ids == ["ex1", "sh3"], f"expected queued [ex1, sh3], got {q_ids}"

        p1.wait(timeout=10)
        p2.wait(timeout=10)
        time.sleep(0.4)
        eslots = {s["slot"]: s["info"] for s in get_status()["active_slots"]}
        assert len(eslots) == 2 and all("ex1 [exclusive]" in v for v in eslots.values()), f"ex1 should hold all slots: {eslots}"

        pe.wait(timeout=10)
        p3.wait(timeout=10)
        assert all(p.returncode == 0 for p in (p1, p2, pe, p3))

        r1 = json.loads((root / "runs/sh1/result.json").read_text(encoding="utf-8"))
        re_res = json.loads((root / "runs/ex1/result.json").read_text(encoding="utf-8"))
        assert r1["gpu_lock_mode"] == "shared" and r1["max_fps"] == 60
        assert re_res["gpu_lock_mode"] == "exclusive" and re_res["max_fps"] is None

        evs: dict[tuple[str, str], float] = {}
        for line in events_log.read_text(encoding="utf-8").splitlines():
            k, ts, rid = line.split()
            evs[(k, rid)] = float(ts)
        assert evs[("START", "sh2")] < evs[("END", "sh1")], f"sh1/sh2 did not overlap: {evs}"
        assert evs[("START", "ex1")] >= max(evs[("END", "sh1")], evs[("END", "sh2")]), f"ex1 overlapped shared: {evs}"
        assert evs[("START", "sh3")] >= evs[("END", "ex1")], f"sh3 bypassed ex1: {evs}"
        print("[PASS] 3_linux_shared_exclusive_host_locking: 2x shared overlap + exclusive holds both slots + FIFO no starvation")

        pk = spawn_client("ex_kill", None, sleep_s=10.0)
        time.sleep(0.5)
        os.kill(pk.pid, signal.SIGKILL)
        pk.wait(timeout=5)
        p4 = spawn_client("sh4", 60, sleep_s=0.3)
        p5 = spawn_client("sh5", 60, sleep_s=0.3)
        p4.wait(timeout=10)
        p5.wait(timeout=10)
        assert p4.returncode == 0 and p5.returncode == 0
        st_end = get_status()
        assert st_end["active_slots"] == [] and st_end["queued"] == [], f"leaked locks: {st_end}"
        print("[PASS] 4_linux_sigkill_exclusive_releases_all_slots: 0 leaked locks")


def main() -> int:
    test_compute_gpu_exclusive_matrix()
    test_scheduler_shared_exclusive_fifo()
    test_linux_host_shared_exclusive_and_sigkill()
    print("ALL 4 GPU SHARED/EXCLUSIVE REGRESSION CASES PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
