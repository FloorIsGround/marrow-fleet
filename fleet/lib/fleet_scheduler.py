"""Parallel and queued multi-instance job scheduler with per-host CPU/GPU slot limits."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable

from fleet_config import HostConfig


@dataclass
class FleetJob:
    job_id: str
    host: HostConfig
    kind: str  # "server" | "client" | "fuzz" | "bench"
    pool: str  # "cpu" | "gpu"
    mod_source: str | None = None
    client_mod_source: str | None = None
    registry_build: bool = False
    allow_input_write: bool = False
    client_allow_input_write: bool = False
    sound_test: bool = False
    max_fps: int | None = None
    gpu_exclusive: bool = True
    scenario: str | None = None
    render: str = "auto"
    timeout_sec: int = 180
    expect_logs: list[str] = field(default_factory=list)
    forbid_logs: list[str] = field(default_factory=list)
    expect_shots: list[str] = field(default_factory=list)
    regex_logs: bool = False
    server_cmds: list[str] = field(default_factory=list)
    stage1_expect_logs: list[str] = field(default_factory=list)
    stage1_forbid_logs: list[str] = field(default_factory=list)
    restart_phases: list[dict[str, Any]] = field(default_factory=list)
    server_xmx: str = "2G"
    client_xmx: str = "1536M"
    mp_clients: list[tuple[str, str]] = field(default_factory=list)
    mp_width: int = 640
    mp_height: int = 360
    op_clients: bool = False
    server_expect_logs: list[str] = field(default_factory=list)
    server_forbid_logs: list[str] = field(default_factory=list)
    server_bin: str | None = None
    server_args: list[str] = field(default_factory=list)
    server_env: list[str] = field(default_factory=list)
    server_ready_pattern: str | None = None
    server_stop_mode: str = "stdin"
    server_rcon_password: str | None = None
    external_server: str | None = None
    level_type: str = "flat"
    level_seed: str | None = None
    jvm_args: list[str] = field(default_factory=list)
    cmd_delay_sec: float = 1.0
    post_cmd_wait_sec: float = 1.0
    stop_timeout_sec: int = 60
    agent_jar: str | None = None
    bridge_jar: str | None = None
    probe_jars: list[str] = field(default_factory=list)
    mod_configs: list[tuple[str, str]] = field(default_factory=list)
    marrow_runtime: str | None = None
    bench_jars: list[str] = field(default_factory=list)
    main_class: str | None = None
    bench_args: list[str] = field(default_factory=list)
    use_agent: bool = True
    accept_eula: bool = False
    fuzz_runs: int = 40
    fuzz_steps: int = 40
    fuzz_fault_rate: float = 0.1
    seed: str | None = None
    instance_index: int = 1
    round_index: int = 1


@dataclass
class JobOutcome:
    job: FleetJob
    ok: bool
    elapsed_sec: float
    queue_wait_sec: float
    result: dict[str, Any]
    local_out_dir: str
    error: str | None = None


def execute_jobs(
    jobs: list[FleetJob],
    runner: Callable[[FleetJob], JobOutcome],
    *,
    schedule: str = "parallel",
    max_concurrency: int | None = None,
    host_cpu_override: int | None = None,
    host_gpu_override: int | None = None,
    on_start: Callable[[FleetJob, float], None] | None = None,
    on_done: Callable[[JobOutcome], None] | None = None,
) -> list[JobOutcome]:
    """Run jobs either strictly queued (FIFO) or in parallel honoring per-host CPU/GPU caps.

    Even in 'parallel' mode, per-host semaphores prevent overloading any single host's CPU
    or GPU slot pool; overflow jobs automatically queue locally and also honor cross-process
    host-side locks (flock on Linux, FileShare.None on Windows).
    """
    if not jobs:
        return []

    if schedule == "queue":
        workers = max(1, max_concurrency or 1)
        if workers == 1:
            outcomes: list[JobOutcome] = []
            for job in jobs:
                t0 = time.monotonic()
                if on_start:
                    on_start(job, 0.0)
                out = runner(job)
                out.elapsed_sec = round(time.monotonic() - t0, 2)
                if on_done:
                    on_done(out)
                outcomes.append(out)
            return outcomes
    else:
        total_slots = sum(
            max(1, (host_cpu_override or h.max_parallel_cpu) + (host_gpu_override or h.max_parallel_gpu))
            for h in {j.host.name: j.host for j in jobs}.values()
        )
        workers = max(1, min(len(jobs), max_concurrency or total_slots))

    # Use a per-(host, pool) FIFO worker pool so cap=1 (e.g. interleaved A/B rounds or GPU)
    # runs in exact submission order per host while all hosts execute concurrently.
    global_sem = threading.Semaphore(max(1, max_concurrency)) if max_concurrency else None
    groups: dict[tuple[str, str], list[FleetJob]] = {}
    caps: dict[tuple[str, str], int] = {}
    for job in jobs:
        key = (job.host.name, job.pool)
        groups.setdefault(key, []).append(job)
        if key not in caps:
            if job.pool == "gpu":
                cap = host_gpu_override if host_gpu_override is not None else job.host.max_parallel_gpu
            else:
                cap = host_cpu_override if host_cpu_override is not None else job.host.max_parallel_cpu
            caps[key] = max(1, cap)

    def run_wrapped(job: FleetJob, submit_ts: float) -> JobOutcome:
        if global_sem is not None:
            global_sem.acquire()
        try:
            q_wait = round(time.monotonic() - submit_ts, 2)
            if on_start:
                on_start(job, q_wait)
            run_start = time.monotonic()
            try:
                out = runner(job)
                out.queue_wait_sec = q_wait
                out.elapsed_sec = round(time.monotonic() - run_start, 2)
            except Exception as exc:
                out = JobOutcome(
                    job=job,
                    ok=False,
                    elapsed_sec=round(time.monotonic() - run_start, 2),
                    queue_wait_sec=q_wait,
                    result={"ok": False, "errors": [str(exc)]},
                    local_out_dir="",
                    error=str(exc),
                )
            if on_done:
                on_done(out)
            return out
        finally:
            if global_sem is not None:
                global_sem.release()

    def run_group(key: tuple[str, str], group_jobs: list[FleetJob]) -> list[JobOutcome]:
        cap = caps[key]
        t_submit = time.monotonic()
        if cap == 1 or len(group_jobs) == 1:
            return [run_wrapped(j, t_submit) for j in group_jobs]

        # For GPU pools with cap > 1, honor per-job shared vs exclusive locking in strict
        # submission (FIFO) order so exclusive jobs never share the GPU or starve.
        if key[1] == "gpu" and any(j.gpu_exclusive for j in group_jobs):
            cond = threading.Condition()
            queue = list(group_jobs)
            in_flight = 0
            exclusive_active = False
            out_map: dict[str, JobOutcome] = {}
            threads: list[threading.Thread] = []

            def worker(job: FleetJob) -> None:
                nonlocal in_flight, exclusive_active
                try:
                    o = run_wrapped(job, t_submit)
                    with cond:
                        out_map[job.job_id] = o
                finally:
                    with cond:
                        in_flight -= 1
                        if job.gpu_exclusive:
                            exclusive_active = False
                        cond.notify_all()

            with cond:
                while queue:
                    nxt = queue[0]
                    if nxt.gpu_exclusive:
                        while in_flight > 0:
                            cond.wait()
                        queue.pop(0)
                        in_flight += 1
                        exclusive_active = True
                    else:
                        while exclusive_active or in_flight >= cap:
                            cond.wait()
                        queue.pop(0)
                        in_flight += 1
                    t = threading.Thread(target=worker, args=(nxt,), daemon=True)
                    threads.append(t)
                    t.start()
            for t in threads:
                t.join()
            return [out_map[j.job_id] for j in group_jobs]

        out_map: dict[str, JobOutcome] = {}
        with ThreadPoolExecutor(max_workers=min(cap, len(group_jobs))) as gpool:
            futs = {gpool.submit(run_wrapped, j, t_submit): j for j in group_jobs}
            for fut in as_completed(futs):
                o = fut.result()
                out_map[o.job.job_id] = o
        return [out_map[j.job_id] for j in group_jobs]

    outcomes_by_key: dict[tuple[str, str], JobOutcome] = {}
    with ThreadPoolExecutor(max_workers=max(1, len(groups))) as outer:
        futs = [outer.submit(run_group, k, gjobs) for k, gjobs in groups.items()]
        for fut in as_completed(futs):
            for o in fut.result():
                outcomes_by_key[(o.job.host.name, o.job.job_id)] = o

    # Preserve input order for deterministic reporting
    return [outcomes_by_key[(j.host.name, j.job_id)] for j in jobs]
