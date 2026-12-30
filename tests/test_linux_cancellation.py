#!/usr/bin/env python3
"""Cancellation & orphan-cleanup regression tests for Linux fleet-host.sh and fleet_ssh.py.

Verifies four failure modes in an isolated temporary FLEET_ROOT (zero interference
with live fleet jobs):
  1. Driver (mc-driver) is SIGKILLed while its grandchild ("game JVM") is alive
     -> supervisor kills the orphaned grandchild, no systemd adoption, GPU slot freed,
     and neither driver nor grandchild ever inherits lock FDs 8 or 9.
  2. fleet-host.sh receives SIGTERM -> driver + grandchild terminated, tmp cleaned, slot freed.
  3. fleet-host.sh receives SIGKILL -> kernel releases slot immediately (no leaked FD 9)
     and PR_SET_PDEATHSIG tears down driver + grandchild (even a setsid() grandchild).
  4. Launching marrow-fleet (run_linux local) process is SIGKILLed -> PR_SET_PDEATHSIG
     signals fleet-host.sh -> driver + grandchild terminated, tmp cleaned, slot freed.
"""

from __future__ import annotations

import fcntl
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
sys.path.insert(0, str(FLEET_DIR / "lib"))


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        # Also ignore zombies
        stat_p = Path(f"/proc/{pid}/stat")
        if stat_p.is_file():
            fields = stat_p.read_text(encoding="ascii", errors="ignore").rsplit(")", 1)[-1].split()
            if fields and fields[0] == "Z":
                return False
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def wait_dead(pid: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


def slot_lock_free(lock_path: Path, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not lock_path.exists():
            return True
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
        except BlockingIOError:
            time.sleep(0.05)
        finally:
            os.close(fd)
    return False


def make_fake_env(root: Path) -> tuple[Path, Path, Path]:
    """Create isolated FLEET_ROOT with a fake marrow mc-driver that spawns a persistent grandchild."""
    for sub in ("bin", "runs", "tmp", "locks", "logs", "cache/clots", "cache/jars", "cache/configs", "rt/bin", "rt/lib", "prism"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    shutil.copy2(HOST_SH, root / "bin/fleet-host.sh")
    (root / "bin/fleet-host.sh").chmod(0o755)
    (root / "rt/lib/libmarrow.so").write_bytes(b"fake")
    (root / "rt/lib/marrow-agent-core.jar").write_bytes(b"fake")
    (root / "rt/lib/marrow-bridge-core.jar").write_bytes(b"fake")
    scenario = root / "scenario.json"
    scenario.write_text('{"id":"cancel_test","steps":[]}\n', encoding="utf-8")

    gc_script = root / "rt/bin/fake_gc.py"
    gc_script.write_text(
        """#!/usr/bin/env python3
import os, pathlib, time
p = pathlib.Path(os.environ["GC_FD_OUT"])
leaked = []
for f in list(pathlib.Path("/proc/self/fd").iterdir()):
    try:
        t = os.readlink(f)
    except OSError:
        continue
    if ".lock" in t:
        leaked.append((f.name, t))
p.write_text(str(leaked))
time.sleep(120)
""",
        encoding="utf-8",
    )
    gc_script.chmod(0o755)

    # Fake marrow binary: checks inherited FDs, spawns a grandchild (optionally in new session),
    # records driver_pid, child_pid, and inherited lock FD paths, then sleeps.
    fake_marrow = root / "rt/bin/marrow"
    fake_marrow.write_text(
        f"""#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path

out_dir = Path(sys.argv[sys.argv.index("--out-dir") + 1])
detach_grandchild = os.environ.get("TEST_DETACH_GRANDCHILD") == "1"

def open_lock_fds():
    leaked = []
    for p in list(Path("/proc/self/fd").iterdir()):
        try:
            target = os.readlink(p)
        except OSError:
            continue
        if ".lock" in target:
            leaked.append((p.name, target))
    return leaked

gc = subprocess.Popen(
    [sys.executable, {str(gc_script)!r}],
    start_new_session=detach_grandchild,
    env=dict(os.environ, GC_FD_OUT=str(out_dir / "gc_fds.txt")),
)
(out_dir / "pids.json").write_text(json.dumps({{
    "driver_pid": os.getpid(),
    "grandchild_pid": gc.pid,
    "driver_leaked_fds": open_lock_fds(),
}}))
time.sleep(120)
""",
        encoding="utf-8",
    )
    fake_marrow.chmod(0o755)
    host_env = (
        f'FLEET_ROOT="{root}"\n'
        f'MARROW_RUNTIME_DIR="{root}/rt"\n'
        f'PRISM_DIR="{root}/prism"\n'
        f'JAVA_BIN="/usr/bin/env"\n'
        f'MAX_CPU_SLOTS="2"\n'
        f'MAX_GPU_SLOTS="1"\n'
    )
    (root / "host.env").write_text(host_env, encoding="utf-8")
    return root / "bin/fleet-host.sh", scenario, root / "locks/gpu-slot-0.lock"


def wait_for_pids(out_dir: Path, timeout: float = 10.0) -> dict:
    import json
    pf = out_dir / "pids.json"
    gcf = out_dir / "gc_fds.txt"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pf.is_file() and pf.stat().st_size > 0 and gcf.is_file() and gcf.stat().st_size > 0:
            data = json.loads(pf.read_text(encoding="utf-8"))
            data["gc_leaked_fds"] = gcf.read_text(encoding="utf-8").strip()
            return data
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for fake driver in {out_dir}")


def run_case(name: str, mode: str) -> None:
    with tempfile.TemporaryDirectory(prefix=f"fleet-cancel-{name}-") as td:
        root = Path(td)
        host_sh, scenario, gpu_lock = make_fake_env(root)
        run_id = f"cancel-{name}"
        out_dir = root / "runs" / run_id
        tmp_dir = root / "tmp" / run_id
        env = dict(os.environ, FLEET_ROOT=str(root))
        if mode == "host_sigkill_detached":
            env["TEST_DETACH_GRANDCHILD"] = "1"

        if mode == "launcher_sigkill":
            # Launch via a separate Python launcher using fleet_ssh.run_linux (exact marrow-fleet path)
            launcher_code = (
                f"import sys; sys.path.insert(0, {str(FLEET_DIR / 'lib')!r}); "
                "from fleet_config import HostConfig; from fleet_ssh import run_linux; "
                f"h = HostConfig(name='local', label='local', ip='127.0.0.1', os_name='linux', arch='x86_64', "
                f"transport='local', ssh_host=None, fleet_root={str(root)!r}, marrow_runtime_dir={str(root/'rt')!r}, "
                f"prism_dir={str(root/'prism')!r}, java_bin='/usr/bin/env', blood_bin=None, blood_toolchain=None, "
                f"blood_cpu=None, can_compile=False, max_parallel_cpu=2, max_parallel_gpu=1, default_vk_icd=None, "
                f"gpu_vk_icd=None, default_render='headless', max_runs_gb=1); "
                f"run_linux(h, 'exec {host_sh} client --run-id {run_id} --scenario {scenario} --render headless --timeout 60', env={{'FLEET_ROOT': {str(root)!r}}})"
            )
            proc = subprocess.Popen([sys.executable, "-c", launcher_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        else:
            proc = subprocess.Popen(
                [str(host_sh), "client", "--run-id", run_id, "--scenario", str(scenario), "--render", "headless", "--timeout", "60"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        try:
            try:
                info = wait_for_pids(out_dir, timeout=6.0)
            except TimeoutError:
                dlog = (out_dir / "driver.log").read_text(errors="replace") if (out_dir / "driver.log").is_file() else "<no driver.log>"
                if proc.poll() is not None:
                    so, se = proc.communicate(timeout=2)
                else:
                    proc.terminate()
                    so, se = proc.communicate(timeout=2)
                raise RuntimeError(f"{name} startup failed: rc={proc.returncode}\nstdout={so.decode(errors='replace')}\nstderr={se.decode(errors='replace')}\ndriver.log={dlog}")
            drv_pid = info["driver_pid"]
            gc_pid = info["grandchild_pid"]
            assert info["driver_leaked_fds"] == [], f"{name}: driver inherited lock FDs: {info['driver_leaked_fds']}"
            assert info["gc_leaked_fds"] == "[]", f"{name}: grandchild inherited lock FDs: {info['gc_leaked_fds']}"
            assert not slot_lock_free(gpu_lock, timeout=0.2), f"{name}: expected GPU slot locked while running"

            if mode == "driver_sigkill":
                os.kill(drv_pid, signal.SIGKILL)
            elif mode == "host_sigterm":
                os.kill(proc.pid, signal.SIGTERM)
            elif mode == "host_sigkill_detached":
                os.kill(proc.pid, signal.SIGKILL)
            elif mode == "launcher_sigkill":
                os.kill(proc.pid, signal.SIGKILL)

            proc.wait(timeout=10)
            assert wait_dead(drv_pid), f"{name}: driver PID {drv_pid} still alive!"
            assert wait_dead(gc_pid), f"{name}: grandchild PID {gc_pid} orphaned/still alive!"
            assert slot_lock_free(gpu_lock, timeout=5.0), f"{name}: GPU slot lock remained held!"
            if mode in ("driver_sigkill", "host_sigterm", "launcher_sigkill"):
                # Normal/SIGTERM/launcher-kill exits must also remove RUN_TMP
                deadline = time.monotonic() + 5.0
                while tmp_dir.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert not tmp_dir.exists(), f"{name}: RUN_TMP not cleaned up: {tmp_dir}"
            print(f"[PASS] {name}: driver={drv_pid} grandchild={gc_pid} killed, 0 leaked lock FDs, GPU slot released")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def main() -> int:
    run_case("1_driver_sigkill", "driver_sigkill")
    run_case("2_host_sigterm", "host_sigterm")
    run_case("3_host_sigkill_detached_grandchild", "host_sigkill_detached")
    run_case("4_launcher_sigkill", "launcher_sigkill")
    print("ALL 4 LINUX CANCELLATION REGRESSION CASES PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
