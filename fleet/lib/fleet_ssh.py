"""Cross-OS command execution and file transfer over local shell, SSH/rsync, and Windows OpenSSH."""

from __future__ import annotations

import base64
import ctypes
import io
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from fleet_config import HostConfig


SSH_BASE_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=4",
]


@dataclass
class CmdResult:
    returncode: int
    stdout: str
    stderr: str

    def ok(self) -> bool:
        return self.returncode == 0


def encode_ps(script: str) -> str:
    """Encode PowerShell script as UTF-16LE base64 for -EncodedCommand (immune to quoting bugs)."""
    preamble = "$ProgressPreference = 'SilentlyContinue'\n"
    full = preamble + script
    return base64.b64encode(full.encode("utf-16-le")).decode("ascii")


def _make_pdeathsig_preexec():
    """Create a child session and request SIGTERM from the Linux kernel if the launcher dies."""
    parent_pid = os.getpid()

    def _setup() -> None:
        os.setsid()
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.prctl(1, signal.SIGTERM, 0, 0, 0)  # PR_SET_PDEATHSIG
            except Exception:
                pass
            if os.getppid() != parent_pid:
                os.kill(os.getpid(), signal.SIGTERM)

    return _setup


def _terminate_proc_group(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 5.0
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def run_linux(
    host: HostConfig,
    command: str,
    *,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
) -> CmdResult:
    if host.transport == "local":
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        proc = subprocess.Popen(
            ["bash", "-lc", command],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=merged_env,
            preexec_fn=_make_pdeathsig_preexec(),
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            return CmdResult(proc.returncode, stdout, stderr)
        except BaseException:
            _terminate_proc_group(proc)
            raise

    assert host.ssh_host, f"Missing ssh_host for {host.name}"
    prefix = ""
    if env:
        prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items()) + " "
    proc = subprocess.Popen(
        ["ssh", *SSH_BASE_OPTS, host.ssh_host, f"{prefix}bash -lc {shlex.quote(command)}"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        preexec_fn=_make_pdeathsig_preexec(),
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return CmdResult(proc.returncode, stdout, stderr)
    except BaseException:
        _terminate_proc_group(proc)
        raise


def run_windows_ps(
    host: HostConfig,
    script: str,
    *,
    timeout: int | None = None,
    stdin_bytes: bytes | None = None,
) -> CmdResult:
    assert host.ssh_host, f"Missing ssh_host for {host.name}"
    enc = encode_ps(script)
    # Windows cmd.exe limits command lines to 8191 chars; stage longer scripts via scp -File.
    if len(enc) > 3500:
        import uuid
        tag = f"ps-{os.getpid()}-{uuid.uuid4().hex[:8]}.ps1"
        local_ps = Path(f"/tmp/{tag}")
        remote_dir = f"{host.fleet_root}\\tmp"
        remote_ps = f"{remote_dir}\\{tag}"
        try:
            local_ps.write_text("$ProgressPreference = 'SilentlyContinue'\n" + script, encoding="utf-8")
            # Ensure remote tmp directory exists with a tiny EncodedCommand
            mk_enc = encode_ps(f"New-Item -ItemType Directory -Force -Path '{remote_dir}' | Out-Null")
            subprocess.run(
                ["ssh", *SSH_BASE_OPTS, host.ssh_host, f"powershell -NoProfile -NonInteractive -EncodedCommand {mk_enc}"],
                capture_output=True,
                timeout=30,
            )
            win_scp_dst = remote_ps.replace("\\", "/")
            scp_proc = subprocess.run(
                ["scp", *SSH_BASE_OPTS, str(local_ps), f"{host.ssh_host}:{win_scp_dst}"],
                text=True,
                capture_output=True,
            )
            if scp_proc.returncode != 0:
                return CmdResult(scp_proc.returncode, scp_proc.stdout, f"scp ps1 failed: {scp_proc.stderr}")
            run_enc = encode_ps(
                f"try {{ $global:LASTEXITCODE = 0; & '{remote_ps}'; if ($LASTEXITCODE) {{ exit $LASTEXITCODE }} elseif (-not $?) {{ exit 1 }} else {{ exit 0 }} }} finally {{ Remove-Item -Force -ErrorAction SilentlyContinue '{remote_ps}' }}"
            )
            proc = subprocess.run(
                ["ssh", *SSH_BASE_OPTS, host.ssh_host, f"powershell -NoProfile -NonInteractive -EncodedCommand {run_enc}"],
                input=stdin_bytes,
                capture_output=True,
                timeout=timeout,
            )
        finally:
            local_ps.unlink(missing_ok=True)
    else:
        proc = subprocess.run(
            ["ssh", *SSH_BASE_OPTS, host.ssh_host, f"powershell -NoProfile -NonInteractive -EncodedCommand {enc}"],
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout,
        )
    stdout = proc.stdout.decode("utf-8", errors="replace") if isinstance(proc.stdout, bytes) else proc.stdout
    stderr = proc.stderr.decode("utf-8", errors="replace") if isinstance(proc.stderr, bytes) else proc.stderr
    # Strip PowerShell CLIXML noise if present on stderr
    if stderr.startswith("#< CLIXML"):
        stderr = ""
    return CmdResult(proc.returncode, stdout, stderr)


def push_file(host: HostConfig, local_path: Path, remote_path: str, *, executable: bool = False) -> None:
    if host.transport == "local":
        dst = Path(host.expanded_local(remote_path))
        dst.parent.mkdir(parents=True, exist_ok=True)
        # Atomic rename so replacing an active script (e.g. fleet-host.sh) never truncates a running shell's inode.
        tmp = dst.parent / f".{dst.name}.{os.getpid()}.tmp"
        shutil.copy2(local_path, tmp)
        if executable:
            tmp.chmod(0o755)
        os.replace(tmp, dst)
        return

    if not host.is_windows:
        assert host.ssh_host
        remote_parent = os.path.dirname(remote_path)
        res = run_linux(host, f"mkdir -p {shlex.quote(remote_parent)}")
        if not res.ok():
            raise RuntimeError(f"[{host.name}] mkdir failed: {res.stderr}")
        proc = subprocess.run(
            ["rsync", "-az", "-e", "ssh " + " ".join(SSH_BASE_OPTS), str(local_path), f"{host.ssh_host}:{remote_path}"],
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"[{host.name}] rsync push failed: {proc.stderr}")
        if executable:
            run_linux(host, f"chmod +x {shlex.quote(remote_path)}")
        return

    # Windows OpenSSH: ensure parent dir and use scp
    assert host.ssh_host
    parent = remote_path.rsplit("\\", 1)[0]
    res = run_windows_ps(host, f"New-Item -ItemType Directory -Force -Path '{parent}' | Out-Null")
    if not res.ok():
        raise RuntimeError(f"[{host.name}] mkdir failed: {res.stderr}")
    # OpenSSH scp on Windows accepts /F:/path or F:/path; forward slashes work cleanly
    win_scp_dst = remote_path.replace("\\", "/")
    proc = subprocess.run(
        ["scp", *SSH_BASE_OPTS, str(local_path), f"{host.ssh_host}:{win_scp_dst}"],
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"[{host.name}] scp push failed: {proc.stderr}\n{proc.stdout}")


def push_dir_tar(
    host: HostConfig,
    local_dir: Path,
    remote_dir: str,
    *,
    exclude_names: Iterable[str] = (".git", "build", "target", ".marrow", "__pycache__"),
) -> None:
    """Sync a local directory to a host (rsync on Linux, tar-over-scp on Windows)."""
    excludes = set(exclude_names)
    if host.transport == "local":
        dst = Path(host.expanded_local(remote_dir))
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(
            local_dir,
            dst,
            ignore=lambda _src, names: [n for n in names if n in excludes],
        )
        return

    if not host.is_windows:
        assert host.ssh_host
        run_linux(host, f"mkdir -p {shlex.quote(remote_dir)}")
        cmd = ["rsync", "-az", "--delete", "-e", "ssh " + " ".join(SSH_BASE_OPTS)]
        for ex in sorted(excludes):
            cmd.extend(["--exclude", ex])
        cmd.extend([f"{local_dir}/", f"{host.ssh_host}:{remote_dir}/"])
        proc = subprocess.run(cmd, text=True, capture_output=True)
        if proc.returncode != 0:
            raise RuntimeError(f"[{host.name}] rsync dir failed: {proc.stderr}")
        return

    # Windows: pack clean tar.gz locally, scp to remote temp file, extract with Windows tar.exe
    assert host.ssh_host
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for root, dirs, files in os.walk(local_dir):
            dirs[:] = [d for d in dirs if d not in excludes]
            rel_root = Path(root).relative_to(local_dir)
            for fname in files:
                if fname in excludes:
                    continue
                fpath = Path(root) / fname
                arcname = str(rel_root / fname) if str(rel_root) != "." else fname
                tf.add(fpath, arcname=arcname)
    tmp_local = Path(f"/tmp/marrow-fleet-upload-{os.getpid()}-{id(buf)}.tar.gz")
    try:
        tmp_local.write_bytes(buf.getvalue())
        remote_tgz = f"{remote_dir}.upload.tar.gz"
        push_file(host, tmp_local, remote_tgz)
        ps = f"""
$ErrorActionPreference = 'Stop'
if (Test-Path '{remote_dir}') {{ Remove-Item -Recurse -Force '{remote_dir}' }}
New-Item -ItemType Directory -Force -Path '{remote_dir}' | Out-Null
& tar.exe -xzf '{remote_tgz}' -C '{remote_dir}'
if ($LASTEXITCODE -ne 0) {{ throw "tar extract failed ($LASTEXITCODE)" }}
Remove-Item -Force -ErrorAction SilentlyContinue '{remote_tgz}'
"""
        res = run_windows_ps(host, ps)
        if not res.ok():
            raise RuntimeError(f"[{host.name}] remote tar extract failed: {res.stderr}\n{res.stdout}")
    finally:
        tmp_local.unlink(missing_ok=True)


def pull_dir(host: HostConfig, remote_dir: str, local_dir: Path) -> None:
    """Pull a run output directory from a host to local_dir."""
    local_dir.mkdir(parents=True, exist_ok=True)
    if host.transport == "local":
        src = Path(host.expanded_local(remote_dir))
        if src.resolve() == local_dir.resolve():
            return
        if src.exists():
            shutil.copytree(src, local_dir, dirs_exist_ok=True)
        return

    if not host.is_windows:
        assert host.ssh_host
        proc = subprocess.run(
            ["rsync", "-az", "-e", "ssh " + " ".join(SSH_BASE_OPTS), f"{host.ssh_host}:{remote_dir}/", f"{local_dir}/"],
            text=True,
            capture_output=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"[{host.name}] rsync pull failed: {proc.stderr}")
        return

    # Windows: tar.gz on remote, scp back, extract locally
    assert host.ssh_host
    remote_tgz = f"{remote_dir}.pull.tar.gz"
    ps = f"""
$ErrorActionPreference = 'Stop'
if (-not (Test-Path '{remote_dir}')) {{ exit 0 }}
if (Test-Path '{remote_tgz}') {{ Remove-Item -Force '{remote_tgz}' }}
& tar.exe -czf '{remote_tgz}' -C '{remote_dir}' .
if ($LASTEXITCODE -ne 0) {{ throw "tar compress failed ($LASTEXITCODE)" }}
"""
    res = run_windows_ps(host, ps)
    if not res.ok():
        raise RuntimeError(f"[{host.name}] remote tar pack failed: {res.stderr}\n{res.stdout}")

    local_tgz = local_dir / ".pull.tar.gz"
    try:
        win_scp_src = remote_tgz.replace("\\", "/")
        proc = subprocess.run(
            ["scp", *SSH_BASE_OPTS, f"{host.ssh_host}:{win_scp_src}", str(local_tgz)],
            text=True,
            capture_output=True,
        )
        if proc.returncode == 0 and local_tgz.exists():
            with tarfile.open(local_tgz, "r:gz") as tf:
                tf.extractall(local_dir)
    finally:
        local_tgz.unlink(missing_ok=True)
        run_windows_ps(host, f"Remove-Item -Force -ErrorAction SilentlyContinue '{remote_tgz}'")
