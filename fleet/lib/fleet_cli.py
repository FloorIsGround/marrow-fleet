"""Main CLI orchestrator for marrow-fleet multi-host Blood/Marrow mod testing."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fleet_config import FLEET_DIR, REPO_ROOT, FleetConfig, HostConfig, load_config
from fleet_mc_cache import build_minimal_prism_manifest, resolve_server_jar_info, sha1_file
from fleet_runtime import build_and_install_runtime, list_host_runtimes
from fleet_scheduler import FleetJob, JobOutcome, execute_jobs
from fleet_ssh import (
    SSH_BASE_OPTS,
    pull_dir,
    push_dir_tar,
    push_file,
    run_linux,
    run_windows_ps,
)


PRINT_LOCK = threading.Lock()


def log(msg: str) -> None:
    with PRINT_LOCK:
        print(msg, flush=True)


def compute_source_hash(path: Path, marrow_ver: str, blood_ver: str) -> str:
    h = hashlib.sha256()
    h.update(f"marrow={marrow_ver}|blood={blood_ver}|".encode())
    if path.is_file():
        h.update(path.name.encode())
        h.update(path.read_bytes())
        return h.hexdigest()[:16]
    excludes = {".git", "build", "target", ".marrow", "__pycache__"}
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d not in excludes)
        rel_root = Path(root).relative_to(path)
        for fn in sorted(files):
            if fn in excludes:
                continue
            fp = Path(root) / fn
            h.update(str(rel_root / fn).encode())
            h.update(b"\0")
            try:
                h.update(fp.read_bytes())
            except OSError:
                pass
            h.update(b"\0")
    return h.hexdigest()[:16]


def _extract_last_json(text: str) -> dict[str, Any]:
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                continue
    raise ValueError(f"No JSON object found in output:\n{text[-800:]}")


# ---------------------------------------------------------------------------
# Bootstrap & Maintenance
# ---------------------------------------------------------------------------

def deploy_host_scripts(cfg: FleetConfig, host: HostConfig) -> None:
    """Push fleet-host + fleet-cleanup + host/retention config files to host."""
    ret = cfg.retention
    if not host.is_windows:
        root = host.resolved_fleet_root
        push_file(host, FLEET_DIR / "host/linux/fleet-host.sh", f"{root}/bin/fleet-host.sh", executable=True)
        push_file(host, FLEET_DIR / "host/linux/fleet-cleanup.sh", f"{root}/bin/fleet-cleanup.sh", executable=True)
        if (FLEET_DIR / "host/linux/fleet-mp.py").is_file():
            push_file(host, FLEET_DIR / "host/linux/fleet-mp.py", f"{root}/bin/fleet-mp.py", executable=True)

        host_env = "\n".join([
            f'FLEET_ROOT="{root}"',
            f'MARROW_RUNTIME_DIR="{host.resolved_marrow_runtime_dir}"',
            f'PRISM_DIR="{host.resolved_prism_dir}"',
            f'JAVA_BIN="{host.resolved_java_bin}"',
            f'BLOOD_BIN="{host.resolved_blood_bin or ""}"',
            f'MAX_CPU_SLOTS="{host.max_parallel_cpu}"',
            f'MAX_GPU_SLOTS="{host.max_parallel_gpu}"',
            f'DEFAULT_VK_ICD="{host.default_vk_icd or "lvp"}"',
            f'GPU_VK_ICD="{host.gpu_vk_icd or "nvidia"}"',
            "",
        ])
        ret_env = "\n".join([
            f"RETENTION_DAYS={ret.retention_days}",
            f"MAX_RUNS={ret.max_runs}",
            f"MAX_RUNS_GB={host.max_runs_gb}",
            f"TMP_MAX_AGE_HOURS={ret.tmp_max_age_hours}",
            f"CACHE_RETENTION_DAYS={ret.cache_retention_days}",
            f"MAX_CACHE_GB={ret.max_cache_gb}",
            f"RUNTIME_RETENTION_DAYS={ret.runtime_retention_days}",
            f"MAX_CUSTOM_RUNTIMES={ret.max_custom_runtimes}",
            f'RUNTIMES_DIR="{host.runtimes_parent_dir}"',
            f"LOG_MAX_BYTES={ret.log_max_bytes}",
            "",
        ])
        with tempfile.TemporaryDirectory() as td:
            he = Path(td) / "host.env"
            re_f = Path(td) / "retention.env"
            he.write_text(host_env, encoding="utf-8")
            re_f.write_text(ret_env, encoding="utf-8")
            push_file(host, he, f"{root}/host.env")
            push_file(host, re_f, f"{root}/retention.env")
    else:
        root = host.fleet_root
        push_file(host, FLEET_DIR / "host/windows/fleet-host.ps1", f"{root}\\bin\\fleet-host.ps1")
        push_file(host, FLEET_DIR / "host/windows/fleet-cleanup.ps1", f"{root}\\bin\\fleet-cleanup.ps1")
        if (FLEET_DIR / "host/linux/fleet-mp.py").is_file():
            push_file(host, FLEET_DIR / "host/linux/fleet-mp.py", f"{root}\\bin\\fleet-mp.py")

        host_cfg = {
            "fleet_root": root,
            "marrow_runtime_dir": host.marrow_runtime_dir,
            "prism_dir": host.prism_dir,
            "java_bin": host.java_bin,
            "blood_bin": host.blood_bin,
            "max_parallel_cpu": host.max_parallel_cpu,
            "max_parallel_gpu": host.max_parallel_gpu,
        }
        ret_cfg = {
            "retention_days": ret.retention_days,
            "max_runs": ret.max_runs,
            "max_runs_gb": host.max_runs_gb,
            "tmp_max_age_hours": ret.tmp_max_age_hours,
            "cache_retention_days": ret.cache_retention_days,
            "max_cache_gb": ret.max_cache_gb,
            "runtime_retention_days": ret.runtime_retention_days,
            "max_custom_runtimes": ret.max_custom_runtimes,
            "runtimes_dir": host.runtimes_parent_dir,
            "log_max_bytes": ret.log_max_bytes,
        }
        with tempfile.TemporaryDirectory() as td:
            hc = Path(td) / "host.json"
            rc = Path(td) / "retention.json"
            hc.write_text(json.dumps(host_cfg, indent=2) + "\n", encoding="utf-8")
            rc.write_text(json.dumps(ret_cfg, indent=2) + "\n", encoding="utf-8")
            push_file(host, hc, f"{root}\\host.json")
            push_file(host, rc, f"{root}\\retention.json")


def _runtime_blood_version(rt_dir: Path, fallback: str | None = None) -> str | None:
    """Resolve the Blood toolchain version pinned by a Marrow runtime directory's metadata."""
    for fname, key in (("release.json", "blood"), ("fleet-runtime.json", "blood_version")):
        fp = rt_dir / fname
        if fp.is_file():
            try:
                val = json.loads(fp.read_text(encoding="utf-8")).get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            except Exception:
                pass
    return fallback


def _build_local_linux_marrow_for_cpu(
    cfg: FleetConfig,
    target_cpu: str,
    version: str | None = None,
    blood_version: str | None = None,
) -> Path:
    """Cross-compile marrow + libmarrow.so at tag v<version> for target_cpu (e.g. x86-64-v2 for Ivy Bridge)."""
    ver = (version or cfg.marrow_version).lstrip("v")
    tag = f"v{ver}"
    eff_blood = (blood_version or cfg.blood_version).strip()
    local_host = cfg.controller_host
    cache_rt = Path(local_host.resolved_fleet_root) / "cache" / "runtimes" / f"{ver}-linux-{target_cpu}"
    bin_path = cache_rt / "bin" / "marrow"
    lib_path = cache_rt / "lib" / "libmarrow.so"
    if bin_path.is_file() and lib_path.is_file():
        log(f"[build/marrow-{target_cpu}] cache hit: {cache_rt}")
        return cache_rt

    log(f"[build/marrow-{target_cpu}] compiling Marrow {tag} on {local_host.name} with BLOOD_CPU={target_cpu} (blood {eff_blood})...")
    blood_bin = Path(local_host.resolved_blood_bin or "~/.blood/bin/blood")
    base_cc = Path.home() / ".local/bin/clang-blood"
    base_cc_str = str(base_cc) if base_cc.is_file() else (shutil.which("clang") or "clang")

    tmp_root = Path(local_host.resolved_fleet_root) / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"marrow-src-{target_cpu}-", dir=tmp_root) as td:
        td_path = Path(td)
        src_dir = td_path / "marrow"
        clone = subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", tag, "https://github.com/MarrowMC/marrow.git", str(src_dir)],
            text=True,
            capture_output=True,
        )
        if clone.returncode != 0:
            raise RuntimeError(f"git clone Marrow {tag} failed:\n{clone.stderr}")

        cc_wrap = td_path / "clang-target.sh"
        cc_wrap.write_text(
            f"#!/bin/sh\nexec {shlex.quote(base_cc_str)} -march={shlex.quote(target_cpu)} \"$@\"\n",
            encoding="utf-8",
        )
        cc_wrap.chmod(0o755)

        bcache = td_path / "blood-cache"
        bcache.mkdir(mode=0o700)
        db_dir = td_path / "blood-db"

        env = os.environ.copy()
        env["PATH"] = f"{blood_bin.parent}:{env.get('PATH', '')}"
        env["BLOOD_TOOLCHAIN"] = eff_blood
        env["BLOOD_CPU"] = target_cpu
        env["BLOOD_CC"] = str(cc_wrap)
        env["BLOOD_CACHE_DIR"] = str(bcache)
        env["NO_COLOR"] = "1"

        staging = td_path / "out"
        (staging / "bin").mkdir(parents=True)
        (staging / "lib").mkdir(parents=True)

        for label, cmd in [
            ("cli.main", [str(blood_bin), "--no-color", "--db", str(db_dir), "build", "cli.main", "--opt=2", "-o", str(staging / "bin" / "marrow")]),
            ("runtime", [str(blood_bin), "--no-color", "--db", str(db_dir), "build", "runtime", "--cdylib", "--opt=2", "-o", str(staging / "lib" / "libmarrow.so")]),
        ]:
            log(f"[build/marrow-{target_cpu}] building {label}...")
            p = subprocess.run(cmd, cwd=src_dir, env=env, text=True, capture_output=True)
            if p.returncode != 0:
                raise RuntimeError(f"Marrow {tag} {label} build ({target_cpu}) failed:\n{p.stdout}\n{p.stderr}")

        (staging / "bin" / "marrow").chmod(0o755)
        if cache_rt.exists():
            shutil.rmtree(cache_rt)
        shutil.copytree(staging, cache_rt)
        log(f"[build/marrow-{target_cpu}] built & cached Marrow {tag} ({target_cpu})")
        return cache_rt


def install_linux_marrow_runtime(cfg: FleetConfig, host: HostConfig, version: str | None = None) -> None:
    ver = (version or cfg.marrow_version).lstrip("v")
    tag = f"v{ver}"
    rt_dir = host.runtime_dir_for(ver) if version else host.resolved_marrow_runtime_dir

    # Always check if already installed & runnable on target host first
    chk = run_linux(
        host,
        f"test -x {shlex.quote(rt_dir + '/bin/marrow')} && test -f {shlex.quote(rt_dir + '/lib/libmarrow.so')} "
        f"&& test -f {shlex.quote(rt_dir + '/lib/marrow-agent-core.jar')} && test -d {shlex.quote(rt_dir + '/sdk')} "
        f"&& {shlex.quote(rt_dir + '/bin/marrow')} --version 2>/dev/null | grep -q {shlex.quote(ver)}",
        timeout=30,
    )
    if chk.ok():
        log(f"[{host.name}] marrow {ver} already installed & runnable at {rt_dir}")
        return

    # Download official host JARs + SDK (and prebuilt native bundle when host supports default x86-64-v3)
    need_custom_native = bool(host.blood_cpu)
    bundle_dl = "" if need_custom_native else f' "$BUNDLE"'
    extract_bundle = "" if need_custom_native else 'tar -xzf "$TMP_D/$BUNDLE" -C "$RT_DIR"'
    verify_cmd = "" if need_custom_native else 'chmod +x "$RT_DIR/bin/marrow" && "$RT_DIR/bin/marrow" --version'

    script = f"""
set -euo pipefail
RT_DIR={shlex.quote(rt_dir)}
TMP_D="$(mktemp -d)"
trap 'rm -rf "$TMP_D"' EXIT
BASE="https://github.com/MarrowMC/marrow/releases/download/{tag}"
BUNDLE="marrow-{tag}-linux-x86_64.tar.gz"
SDK="marrow-sdk-{tag}.tar.gz"
curl -fsSL --retry 3 -o "$TMP_D/SHA256SUMS" "$BASE/SHA256SUMS"
for f in{bundle_dl} "$SDK" marrow-agent-core.jar marrow-bridge-core.jar release.json; do
    curl -fsSL --retry 3 -o "$TMP_D/$f" "$BASE/$f"
    exp="$(awk -v fn="$f" '$2 == fn || $2 == "*"fn {{ print tolower($1); exit }}' "$TMP_D/SHA256SUMS")"
    act="$(sha256sum "$TMP_D/$f" | awk '{{ print tolower($1) }}')"
    [[ "$exp" == "$act" ]] || {{ echo "SHA-256 mismatch for $f ($act != $exp)" >&2; exit 1; }}
done
rm -rf "$RT_DIR"
mkdir -p "$RT_DIR/bin" "$RT_DIR/lib" "$RT_DIR/sdk"
{extract_bundle}
tar -xzf "$TMP_D/$SDK" -C "$RT_DIR/sdk"
cp "$TMP_D/marrow-agent-core.jar" "$RT_DIR/lib/marrow-agent-core.jar"
cp "$TMP_D/marrow-bridge-core.jar" "$RT_DIR/lib/marrow-bridge-core.jar"
cp "$TMP_D/release.json" "$RT_DIR/release.json"
RELEASE_BLOOD="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("blood",""))' "$RT_DIR/release.json" 2>/dev/null || true)"
echo "FLEET_RELEASE_BLOOD=$RELEASE_BLOOD"
{verify_cmd}
"""
    res = run_linux(host, script, timeout=300)
    if not res.ok():
        raise RuntimeError(f"[{host.name}] install marrow {ver} failed:\n{res.stdout}\n{res.stderr}")

    rel_blood: str | None = None
    for line in res.stdout.splitlines():
        if line.startswith("FLEET_RELEASE_BLOOD="):
            cand = line.split("=", 1)[1].strip()
            if cand:
                rel_blood = cand

    if need_custom_native:
        assert host.blood_cpu
        built_dir = _build_local_linux_marrow_for_cpu(cfg, host.blood_cpu, version=ver, blood_version=rel_blood)
        push_file(host, built_dir / "bin" / "marrow", f"{rt_dir}/bin/marrow", executable=True)
        push_file(host, built_dir / "lib" / "libmarrow.so", f"{rt_dir}/lib/libmarrow.so", executable=True)
        ver_chk = run_linux(host, f"{shlex.quote(rt_dir + '/bin/marrow')} --version", timeout=30)
        if not ver_chk.ok():
            raise RuntimeError(f"[{host.name}] custom {host.blood_cpu} marrow failed --version:\n{ver_chk.stdout}\n{ver_chk.stderr}")
        log(f"[{host.name}] {ver_chk.stdout.strip()} ({host.blood_cpu})")
    else:
        log(f"[{host.name}] {res.stdout.strip().splitlines()[-1]}")


def install_windows_runtimes(cfg: FleetConfig, host: HostConfig, version: str | None = None) -> None:
    mver = (version or cfg.marrow_version).lstrip("v")
    mtag = f"v{mver}"
    bver = cfg.blood_version
    btag = f"v{bver}"
    rt_dir = host.runtime_dir_for(mver) if version else host.marrow_runtime_dir
    blood_root = f"{host.fleet_root}\\blood\\{bver}"

    ps = f"""
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Verify-Sha256([string]$File, [string]$Sums) {{
  $base = Split-Path -Leaf $File
  $line = Get-Content $Sums | Where-Object {{ $_ -match ("^[0-9a-fA-F]{{64}}\\s+\\*?" + [regex]::Escape($base) + "$") }} | Select-Object -First 1
  if (-not $line) {{ throw "$base missing from checksum file" }}
  $exp = ($line.Trim() -split "\\s+")[0].ToLowerInvariant()
  $act = (Get-FileHash -Algorithm SHA256 -Path $File).Hash.ToLowerInvariant()
  if ($exp -ne $act) {{ throw "SHA-256 mismatch for $base ($act != $exp)" }}
}}

$rtDir = '{rt_dir}'
$marrowExe = Join-Path $rtDir 'bin\\marrow.exe'
$needMarrow = $true
if ((Test-Path $marrowExe) -and (Test-Path (Join-Path $rtDir 'lib\\marrow.dll')) -and (Test-Path (Join-Path $rtDir 'lib\\marrow-agent-core.jar')) -and (Test-Path (Join-Path $rtDir 'sdk'))) {{
  $v = (& $marrowExe --version 2>&1 | Out-String)
  if ($v -match '{mver}') {{ $needMarrow = $false }}
}}

if ($needMarrow) {{
  $tmp = Join-Path '{host.fleet_root}\\tmp' ("inst-marrow-" + [guid]::NewGuid().ToString("N").Substring(0,8))
  New-Item -ItemType Directory -Force $tmp | Out-Null
  try {{
    $base = "https://github.com/MarrowMC/marrow/releases/download/{mtag}"
    $bundle = "marrow-{mtag}-windows-x86_64.zip"
    $sdk = "marrow-sdk-{mtag}.zip"
    & curl.exe -fsSL --retry 3 -o (Join-Path $tmp 'SHA256SUMS') "$base/SHA256SUMS"
    foreach ($f in @($bundle, $sdk, 'marrow-agent-core.jar', 'marrow-bridge-core.jar', 'release.json')) {{
      & curl.exe -fsSL --retry 3 -o (Join-Path $tmp $f) "$base/$f"
      Verify-Sha256 (Join-Path $tmp $f) (Join-Path $tmp 'SHA256SUMS')
    }}
    if (Test-Path $rtDir) {{ Remove-Item -Recurse -Force $rtDir }}
    New-Item -ItemType Directory -Force (Join-Path $rtDir 'bin'), (Join-Path $rtDir 'lib'), (Join-Path $rtDir 'sdk') | Out-Null
    Expand-Archive -Force -Path (Join-Path $tmp $bundle) -DestinationPath $rtDir
    Expand-Archive -Force -Path (Join-Path $tmp $sdk) -DestinationPath (Join-Path $rtDir 'sdk')
    Copy-Item -Force (Join-Path $tmp 'marrow-agent-core.jar') (Join-Path $rtDir 'lib\\marrow-agent-core.jar')
    Copy-Item -Force (Join-Path $tmp 'marrow-bridge-core.jar') (Join-Path $rtDir 'lib\\marrow-bridge-core.jar')
    Copy-Item -Force (Join-Path $tmp 'release.json') (Join-Path $rtDir 'release.json')
    Write-Output ("Installed " + ((& $marrowExe --version 2>&1) | Select-Object -First 1))
  }} finally {{
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmp
  }}
}} else {{
  Write-Output ("marrow {mver} already installed at $rtDir")
}}

$wantBlood = '{bver}'
$rtRelJson = Join-Path $rtDir 'release.json'
if (Test-Path $rtRelJson) {{
  try {{
    $rtMeta = Get-Content -Raw $rtRelJson | ConvertFrom-Json
    if ($rtMeta -and $rtMeta.blood) {{
      $candBlood = "$($rtMeta.blood)".Trim()
      if ($candBlood) {{ $wantBlood = $candBlood }}
    }}
  }} catch {{}}
}}
$bloodRoot = Join-Path '{host.fleet_root}\\blood' $wantBlood
$bloodExe = Join-Path $bloodRoot 'bin\\blood.exe'
$needBlood = $true
if (Test-Path $bloodExe) {{
  $bv = (& $bloodExe --version 2>&1 | Out-String)
  if ($bv -match [regex]::Escape($wantBlood)) {{ $needBlood = $false }}
}}

if ($needBlood) {{
  $tmp = Join-Path '{host.fleet_root}\\tmp' ("inst-blood-" + [guid]::NewGuid().ToString("N").Substring(0,8))
  New-Item -ItemType Directory -Force $tmp | Out-Null
  try {{
    $btag = "v$wantBlood"
    $base = "https://github.com/anomalyco/blood/releases/download/$btag"
    $bzip = "blood-$wantBlood-windows-x86_64.zip"
    & curl.exe -fsSL --retry 3 -o (Join-Path $tmp 'SHA256SUMS.txt') "$base/SHA256SUMS.txt"
    & curl.exe -fsSL --retry 3 -o (Join-Path $tmp $bzip) "$base/$bzip"
    Verify-Sha256 (Join-Path $tmp $bzip) (Join-Path $tmp 'SHA256SUMS.txt')
    $ext = Join-Path $tmp 'ext'
    Expand-Archive -Force -Path (Join-Path $tmp $bzip) -DestinationPath $ext
    if (Test-Path $bloodRoot) {{ Remove-Item -Recurse -Force $bloodRoot }}
    New-Item -ItemType Directory -Force (Join-Path $bloodRoot 'bin') | Out-Null
    $foundExe = Get-ChildItem -Path $ext -Recurse -Filter 'blood.exe' | Select-Object -First 1
    if (-not $foundExe) {{ throw "blood.exe not found inside $bzip" }}
    $srcRoot = $foundExe.Directory.FullName
    if ((Split-Path -Leaf $srcRoot) -ieq 'bin') {{
      Copy-Item -Recurse -Force (Join-Path (Split-Path -Parent $srcRoot) '*') $bloodRoot
    }} else {{
      Copy-Item -Recurse -Force (Join-Path $srcRoot '*') (Join-Path $bloodRoot 'bin')
    }}
    Write-Output ("Installed " + ((& $bloodExe --version 2>&1) | Select-Object -First 1))
  }} finally {{
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmp
  }}
}} else {{
  Write-Output ("blood $wantBlood already installed at $bloodRoot")
}}

# Ensure portable Clang/LLVM 20.1.8 (x86_64-pc-windows-msvc) is available for Blood native .clot builds
$llvmRoot = '{host.fleet_root}\\tools\\llvm'
$clangCands = @(
  (Join-Path $llvmRoot 'bin\\clang.exe'),
  'C:\\Program Files\\LLVM\\bin\\clang.exe',
  'C:\\Program Files\\Microsoft Visual Studio\\2022\\Community\\VC\\Tools\\Llvm\\x64\\bin\\clang.exe'
)
$existingClang = $clangCands | Where-Object {{ Test-Path $_ }} | Select-Object -First 1
if (-not $existingClang) {{
  $cmdClang = Get-Command clang.exe -ErrorAction SilentlyContinue
  if ($cmdClang) {{ $existingClang = $cmdClang.Source }}
}}
if (-not $existingClang) {{
  $tmp = Join-Path '{host.fleet_root}\\tmp' ("inst-llvm-" + [guid]::NewGuid().ToString("N").Substring(0,8))
  New-Item -ItemType Directory -Force $tmp | Out-Null
  try {{
    $llvmArc = 'clang+llvm-20.1.8-x86_64-pc-windows-msvc.tar.xz'
    $llvmUrl = "https://github.com/llvm/llvm-project/releases/download/llvmorg-20.1.8/$llvmArc"
    $arcPath = Join-Path $tmp $llvmArc
    Write-Output "Downloading portable LLVM 20.1.8 ($llvmArc)..."
    & curl.exe -fsSL --retry 3 -o $arcPath $llvmUrl
    if ($LASTEXITCODE -ne 0) {{ throw "curl failed for LLVM" }}
    $ext = Join-Path $tmp 'ext'
    New-Item -ItemType Directory -Force $ext | Out-Null
    & tar.exe -xJf $arcPath -C $ext
    if ($LASTEXITCODE -ne 0) {{ throw "tar.exe failed extracting LLVM" }}
    $inner = Get-ChildItem -Directory $ext | Select-Object -First 1
    if (Test-Path $llvmRoot) {{ Remove-Item -Recurse -Force $llvmRoot }}
    New-Item -ItemType Directory -Force (Split-Path -Parent $llvmRoot) | Out-Null
    Move-Item -Force $inner.FullName $llvmRoot
    $cv = (& (Join-Path $llvmRoot 'bin\\clang.exe') --version 2>&1 | Select-Object -First 1)
    Write-Output "Installed portable $cv at $llvmRoot"
  }} finally {{
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmp
  }}
}} else {{
  Write-Output "clang.exe already available at $existingClang"
}}
"""
    res = run_windows_ps(host, ps, timeout=600)
    if not res.ok():
        raise RuntimeError(f"[{host.name}] Windows runtime install failed:\n{res.stdout}\n{res.stderr}")
    for line in res.stdout.strip().splitlines():
        if line.strip():
            log(f"[{host.name}] {line.strip()}")


def ensure_server_jar(cfg: FleetConfig, host: HostConfig, srv_info: dict[str, Any]) -> None:
    mc = cfg.mc_version
    url = srv_info["url"]
    sha1 = srv_info["sha1"]

    if not host.is_windows:
        dst = f"{host.resolved_fleet_root}/mc-cache/server/{mc}/server.jar"
        script = f"""
set -euo pipefail
DST={shlex.quote(dst)}
mkdir -p "$(dirname "$DST")"
NEED_DL=1
if [[ -f "$DST" ]]; then
    ACT="$(sha1sum "$DST" | awk '{{print $1}}')"
    if [[ "$ACT" == "{sha1}" ]]; then
        echo "server.jar {mc} cached (SHA-1 OK)"
        NEED_DL=0
    fi
fi
if [[ "$NEED_DL" -eq 1 ]]; then
    TMP="$DST.part.$$"
    curl -fsSL --retry 3 -o "$TMP" {shlex.quote(url)}
    ACT="$(sha1sum "$TMP" | awk '{{print $1}}')"
    if [[ "$ACT" != "{sha1}" ]]; then
        rm -f "$TMP"
        echo "server.jar SHA-1 mismatch ($ACT != {sha1})" >&2
        exit 1
    fi
    mv "$TMP" "$DST"
    echo "server.jar {mc} downloaded (SHA-1 OK)"
fi
"""
        res = run_linux(host, script, timeout=240)
        if not res.ok():
            raise RuntimeError(f"[{host.name}] server.jar sync failed: {res.stderr}\n{res.stdout}")
        log(f"[{host.name}] {res.stdout.strip()}")
    else:
        dst = f"{host.fleet_root}\\mc-cache\\server\\{mc}\\server.jar"
        ps = f"""
$ErrorActionPreference = 'Stop'
$dst = '{dst}'
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null
if (Test-Path $dst) {{
  $act = (Get-FileHash -Algorithm SHA1 -Path $dst).Hash.ToLowerInvariant()
  if ($act -eq '{sha1}') {{
    Write-Output "server.jar {mc} cached (SHA-1 OK)"
    exit 0
  }}
}}
$tmp = "$dst.part"
& curl.exe -fsSL --retry 3 -o $tmp '{url}'
$act = (Get-FileHash -Algorithm SHA1 -Path $tmp).Hash.ToLowerInvariant()
if ($act -ne '{sha1}') {{
  Remove-Item -Force -ErrorAction SilentlyContinue $tmp
  throw "server.jar SHA-1 mismatch ($act != {sha1})"
}}
Move-Item -Force $tmp $dst
Write-Output "server.jar {mc} downloaded (SHA-1 OK)"
"""
        res = run_windows_ps(host, ps, timeout=240)
        if not res.ok():
            raise RuntimeError(f"[{host.name}] Windows server.jar sync failed: {res.stderr}\n{res.stdout}")
        log(f"[{host.name}] {res.stdout.strip()}")


def sync_mc_client_cache(cfg: FleetConfig, host: HostConfig) -> None:
    """Sync minimal MC 26.4.1 client cache (meta + assets + OS-matched libraries) to remote host."""
    if host.transport == "local":
        prism = Path(host.resolved_prism_dir)
        meta = prism / f"meta/net.minecraft/{cfg.mc_version}.json"
        if not meta.exists():
            raise RuntimeError(f"[{host.name}] Local PrismLauncher meta missing: {meta}")
        log(f"[{host.name}] Using existing local PrismLauncher cache ({prism})")
        return

    local_host = cfg.controller_host
    local_prism = Path(local_host.resolved_prism_dir)
    manifest = build_minimal_prism_manifest(local_prism, cfg.mc_version, host.os_name, host.arch)
    copy_files: list[str] = manifest["local_copy_files"]
    remote_dls: list[dict[str, Any]] = manifest["remote_downloads"]
    log(
        f"[{host.name}] Minimal MC {cfg.mc_version} cache ({host.os_name}): "
        f"{len(copy_files)} local files to sync, {len(remote_dls)} OS-native files to download"
    )

    if not host.is_windows:
        assert host.ssh_host
        dst_prism = host.resolved_prism_dir
        run_linux(host, f"mkdir -p {shlex.quote(dst_prism)}")
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as flist:
            for rel in copy_files:
                flist.write(rel + "\n")
            flist_path = Path(flist.name)
        try:
            proc = subprocess.run(
                [
                    "rsync",
                    "-az",
                    "--files-from",
                    str(flist_path),
                    "-e",
                    "ssh " + " ".join(SSH_BASE_OPTS),
                    f"{local_prism}/",
                    f"{host.ssh_host}:{dst_prism}/",
                ],
                text=True,
                capture_output=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"[{host.name}] rsync MC cache failed: {proc.stderr}")
        finally:
            flist_path.unlink(missing_ok=True)
        if remote_dls:
            # Download any missing OS-specific jars on remote Linux host
            dl_json = json.dumps(remote_dls)
            script = f"""
python3 - {shlex.quote(dst_prism)} <<'PY'
import hashlib, json, sys, urllib.request
from pathlib import Path
root = Path(sys.argv[1])
items = json.loads({dl_json!r})
for it in items:
    dst = root / it["relpath"]
    if dst.exists() and it.get("sha1"):
        if hashlib.sha1(dst.read_bytes()).hexdigest() == it["sha1"]:
            continue
    dst.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(it["url"], dst)
    if it.get("sha1"):
        got = hashlib.sha1(dst.read_bytes()).hexdigest()
        if got != it["sha1"]:
            dst.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-1 mismatch for {{it['relpath']}}")
print(f"Downloaded {{len(items)}} missing cache files")
PY
"""
            res = run_linux(host, script, timeout=300)
            if not res.ok():
                raise RuntimeError(f"[{host.name}] MC cache download failed: {res.stderr}")
        log(f"[{host.name}] Minimal MC {cfg.mc_version} cache synced to {dst_prism}")
        return

    # Windows remote host: skip files already present, stream missing local files in one tar archive over scp,
    # then download Windows-native LWJGL/jtracy jars directly via curl.exe with SHA-1 verification!
    dst_prism = host.prism_dir
    check_ps = f"""
$ErrorActionPreference = 'Stop'
$root = '{dst_prism}'
New-Item -ItemType Directory -Force -Path $root | Out-Null
$existing = @()
if (Test-Path $root) {{
  $baseLen = $root.TrimEnd('\\').Length + 1
  $existing = @(Get-ChildItem -LiteralPath $root -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object {{ $_.FullName.Substring($baseLen).Replace('\\','/') }})
}}
Write-Output ($existing -join "`n")
"""
    chk = run_windows_ps(host, check_ps, timeout=120)
    if not chk.ok():
        raise RuntimeError(f"[{host.name}] Failed listing existing MC cache: {chk.stderr}")
    existing_set = {line.strip() for line in chk.stdout.splitlines() if line.strip()}
    missing_local = [rel for rel in copy_files if rel not in existing_set]
    missing_dls = [it for it in remote_dls if it["relpath"] not in existing_set]
    log(f"[{host.name}] Delta sync: {len(missing_local)} files from {local_host.name}, {len(missing_dls)} Windows native jars from Mojang")

    if missing_local:
        # Pack uncompressed tar locally (assets are mostly ogg/png/jar, already compressed -> super fast over gigabit LAN!)
        tmp_tar = Path(f"/tmp/marrow-fleet-mc-cache-{os.getpid()}.tar")
        try:
            with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as flist:
                for rel in missing_local:
                    flist.write(rel + "\n")
                flist_path = Path(flist.name)
            try:
                proc = subprocess.run(
                    ["tar", "-cf", str(tmp_tar), "-C", str(local_prism), "-T", str(flist_path)],
                    text=True,
                    capture_output=True,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"local tar creation failed: {proc.stderr}")
            finally:
                flist_path.unlink(missing_ok=True)
            remote_tar = f"{host.fleet_root}\\tmp\\mc-cache-sync.tar"
            log(f"[{host.name}] Transferring {round(tmp_tar.stat().st_size / (1024*1024), 1)} MiB MC cache tar over LAN...")
            push_file(host, tmp_tar, remote_tar)
            ext_ps = f"""
$ErrorActionPreference = 'Stop'
& tar.exe -xf '{remote_tar}' -C '{dst_prism}'
if ($LASTEXITCODE -ne 0) {{ throw "tar.exe extract failed ($LASTEXITCODE)" }}
Remove-Item -Force -ErrorAction SilentlyContinue '{remote_tar}'
"""
            res = run_windows_ps(host, ext_ps, timeout=300)
            if not res.ok():
                raise RuntimeError(f"[{host.name}] Windows MC cache extract failed: {res.stderr}\n{res.stdout}")
        finally:
            tmp_tar.unlink(missing_ok=True)

    if missing_dls:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as mf:
            json.dump(missing_dls, mf)
            mf_path = Path(mf.name)
        remote_mf = f"{host.fleet_root}\\tmp\\win-natives.json"
        try:
            push_file(host, mf_path, remote_mf)
            dl_ps = f"""
$ErrorActionPreference = 'Stop'
$items = Get-Content -Raw '{remote_mf}' | ConvertFrom-Json
$root = '{dst_prism}'
foreach ($it in $items) {{
  $dst = Join-Path $root ($it.relpath.Replace('/', '\\'))
  New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null
  & curl.exe -fsSL --retry 3 -o $dst $it.url
  if ($LASTEXITCODE -ne 0) {{ throw "curl failed for $($it.url)" }}
  if ($it.sha1) {{
    $act = (Get-FileHash -Algorithm SHA1 -Path $dst).Hash.ToLowerInvariant()
    if ($act -ne $it.sha1.ToLowerInvariant()) {{
      Remove-Item -Force -ErrorAction SilentlyContinue $dst
      throw "SHA-1 mismatch for $($it.relpath) ($act != $($it.sha1))"
    }}
  }}
}}
Remove-Item -Force -ErrorAction SilentlyContinue '{remote_mf}'
Write-Output "Downloaded $($items.Count) Windows native artifacts (SHA-1 OK)"
"""
            res = run_windows_ps(host, dl_ps, timeout=300)
            if not res.ok():
                raise RuntimeError(f"[{host.name}] Windows natives download failed: {res.stderr}\n{res.stdout}")
            log(f"[{host.name}] {res.stdout.strip()}")
        finally:
            mf_path.unlink(missing_ok=True)


def install_cleanup_schedule(cfg: FleetConfig, host: HostConfig) -> None:
    """Install daily automatic self-cleaning timer on Linux (systemd --user) or Windows (Scheduled Task)."""
    if not host.is_windows:
        root = host.resolved_fleet_root
        service_unit = f"""[Unit]
Description=Marrow Fleet Self-Cleaning Retention Maintenance

[Service]
Type=oneshot
ExecStart={root}/bin/fleet-cleanup.sh --root {root}
"""
        timer_unit = """[Unit]
Description=Daily Marrow Fleet Retention Cleanup

[Timer]
OnCalendar=daily
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
"""
        script = f"""
set -euo pipefail
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/marrow-fleet-cleanup.service" <<'EOF'
{service_unit}EOF
cat > "$HOME/.config/systemd/user/marrow-fleet-cleanup.timer" <<'EOF'
{timer_unit}EOF
systemctl --user daemon-reload
systemctl --user enable --now marrow-fleet-cleanup.timer
systemctl --user is-active marrow-fleet-cleanup.timer
"""
        res = run_linux(host, script, timeout=60)
        if not res.ok():
            raise RuntimeError(f"[{host.name}] systemd timer setup failed: {res.stderr}\n{res.stdout}")
        log(f"[{host.name}] systemd user timer marrow-fleet-cleanup.timer: {res.stdout.strip()}")
    else:
        root = host.fleet_root
        cleanup_ps1 = f"{root}\\bin\\fleet-cleanup.ps1"
        ps = f"""
$ErrorActionPreference = 'Stop'
$taskName = 'Marrow-Fleet-Cleanup'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"{cleanup_ps1}`" -FleetRoot `"{root}`" -Quiet"
$trigger = New-ScheduledTaskTrigger -Daily -At 4:15AM
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
$t = Get-ScheduledTask -TaskName $taskName
Write-Output "ScheduledTask $($t.TaskName): $($t.State)"
"""
        res = run_windows_ps(host, ps, timeout=60)
        if not res.ok():
            raise RuntimeError(f"[{host.name}] Windows ScheduledTask setup failed: {res.stderr}\n{res.stdout}")
        log(f"[{host.name}] {res.stdout.strip()}")


# ---------------------------------------------------------------------------
# Build & Artifact Sync (.clot per OS with content-hash cache)
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _resolve_build_mode(registry_build: bool, allow_input_write: bool) -> str:
    if allow_input_write and not registry_build:
        raise ValueError("--allow-input-write requires --registry-build")
    if not registry_build:
        return "default"
    return "registry-inputwrite" if allow_input_write else "registry"


def _build_mode_suffix(build_mode: str) -> str:
    if build_mode == "default":
        return ""
    if build_mode == "registry":
        return "-registry"
    if build_mode == "registry-inputwrite":
        return "-registry-inputwrite"
    raise ValueError(f"Unknown build mode: {build_mode!r}")


def _job_mod_build_mode(job: FleetJob) -> str:
    return _resolve_build_mode(bool(job.registry_build), bool(job.allow_input_write))


def _job_client_mod_build_mode(job: FleetJob) -> str:
    if job.client_allow_input_write:
        if not job.registry_build:
            raise ValueError("--client-allow-input-write requires --registry-build")
        if job.kind != "multiplayer" or not job.client_mod_source or job.client_mod_source == "none":
            raise ValueError(
                "--client-allow-input-write requires --kind multiplayer with a separate --client-mod <source-dir>"
            )
        return "registry-inputwrite"
    return _resolve_build_mode(bool(job.registry_build), bool(job.allow_input_write))


def ensure_linux_clot(
    cfg: FleetConfig,
    mod_path: Path,
    src_hash: str,
    target_cpu: str | None = None,
    runtime_id: str | None = None,
    registry_build: bool = False,
    allow_input_write: bool = False,
) -> Path:
    """Compile (or reuse cached) Linux x86_64 .clot on the local controller host, optionally targeting target_cpu, runtime_id, and strict registry build options."""
    build_mode = _resolve_build_mode(registry_build, allow_input_write)
    local_host = cfg.controller_host
    cache_dir = Path(local_host.resolved_fleet_root) / "cache" / "clots"
    cache_dir.mkdir(parents=True, exist_ok=True)

    if mod_path.is_file() and mod_path.suffix == ".clot":
        if registry_build:
            raise ValueError(f"--registry-build requires an unpacked mod source directory, not a prebuilt .clot file: {mod_path}")
        digest = _sha256_file(mod_path)
        cached = cache_dir / f"{mod_path.stem}-{digest[:16]}.clot"
        if cached.is_file() and cached.stat().st_size > 0 and _sha256_file(cached) == digest:
            return cached
        tmp = cached.with_name(f".{cached.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            shutil.copy2(mod_path, tmp)
            os.replace(tmp, cached)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        return cached
    if registry_build and not mod_path.is_dir():
        raise ValueError(f"--registry-build requires an unpacked mod source directory: {mod_path}")

    cpu_tag = target_cpu or "x86-64-v3"
    eff_rt = runtime_id or cfg.marrow_version
    mode_suffix = _build_mode_suffix(build_mode)
    cached = cache_dir / f"{mod_path.name}-{src_hash}-{eff_rt}-linux-{cpu_tag}{mode_suffix}.clot"
    if cached.exists() and cached.stat().st_size > 0:
        log(f"[build/linux-{cpu_tag}{mode_suffix}] cache hit: {cached.name}")
        return cached

    rt_dir = Path(local_host.runtime_dir_for(runtime_id))
    marrow_bin = rt_dir / "bin" / "marrow"
    marrow_sdk = rt_dir / "sdk"
    blood_dir = str(Path(local_host.resolved_blood_bin or "~/.blood/bin/blood").parent)

    env = os.environ.copy()
    env["PATH"] = f"{blood_dir}:{marrow_bin.parent}:{env.get('PATH', '')}"
    eff_blood = _runtime_blood_version(rt_dir, local_host.blood_toolchain)
    if eff_blood:
        env["BLOOD_TOOLCHAIN"] = eff_blood
    if target_cpu:
        env["BLOOD_CPU"] = target_cpu

    base_cc = env.get("BLOOD_CC") or ""
    if not base_cc:
        cb = Path.home() / ".local/bin/clang-blood"
        if cb.is_file():
            base_cc = str(cb)
        elif shutil.which("clang"):
            base_cc = shutil.which("clang") or ""

    tmp_root = Path(local_host.resolved_fleet_root) / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="marrow-fleet-build-", dir=tmp_root) as td:
        td_path = Path(td)
        if target_cpu and base_cc:
            cc_wrap = td_path / "clang-target.sh"
            cc_wrap.write_text(
                f"#!/bin/sh\nexec {shlex.quote(base_cc)} -march={shlex.quote(target_cpu)} \"$@\"\n",
                encoding="utf-8",
            )
            cc_wrap.chmod(0o755)
            env["BLOOD_CC"] = str(cc_wrap)
        elif base_cc:
            env["BLOOD_CC"] = base_cc

        staged = td_path / mod_path.name
        shutil.copytree(
            mod_path,
            staged,
            ignore=lambda _s, names: [n for n in names if n in {".git", "build", "target", ".marrow", "__pycache__"}],
        )
        tmp_clot = td_path / "out.clot"
        db_dir = td_path / "blood-db"
        cmd = [
            str(marrow_bin),
            "fuse",
            str(staged),
            "-o",
            str(tmp_clot),
            "--compile",
            "--mc",
            cfg.mc_version,
            "--sdk",
            str(marrow_sdk),
            "--db",
            str(db_dir),
            "--release",
        ]
        if registry_build:
            cmd += ["--no-export-content", "--sandbox", "--check-sides"]
            if allow_input_write:
                cmd.append("--allow-input-write")
        log(f"[build/linux-{cpu_tag}{mode_suffix}] compiling {mod_path.name} with marrow {eff_rt} + blood {eff_blood or cfg.blood_version}...")
        proc = subprocess.run(cmd, env=env, text=True, capture_output=True)
        if proc.returncode != 0 or not tmp_clot.exists():
            raise RuntimeError(f"Linux ({cpu_tag}{mode_suffix}) marrow fuse --compile failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
        tmp_dst = cached.with_name(f".{cached.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            shutil.copy2(tmp_clot, tmp_dst)
            os.replace(tmp_dst, cached)
        finally:
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)
        log(f"[build/linux-{cpu_tag}{mode_suffix}] built {cached.name} ({round(cached.stat().st_size / 1024, 1)} KiB)")
        return cached


def ensure_host_clot(
    cfg: FleetConfig,
    host: HostConfig,
    mod_path: Path,
    src_hash: str,
    linux_clot: Path | None,
    runtime_id: str | None = None,
    registry_build: bool = False,
    allow_input_write: bool = False,
) -> str:
    """Return remote path to OS-native compiled .clot on host."""
    build_mode = _resolve_build_mode(registry_build, allow_input_write)
    if not host.is_windows:
        assert linux_clot is not None
        if host.transport == "local":
            return str(linux_clot)
        digest = _sha256_file(linux_clot)
        remote_clot = f"{host.resolved_fleet_root}/cache/clots/{linux_clot.name}"
        chk = run_linux(
            host,
            f"test -s {shlex.quote(remote_clot)} && "
            f"[ \"$(sha256sum {shlex.quote(remote_clot)} | awk '{{print $1}}')\" = {shlex.quote(digest)} ]",
        )
        if chk.ok():
            log(f"[{host.name}] Linux .clot cache hit: {linux_clot.name}")
        else:
            log(f"[{host.name}] pushing {linux_clot.name}...")
            push_file(host, linux_clot, remote_clot)
        return remote_clot

    # Native Windows host
    eff_rt = runtime_id or cfg.marrow_version
    if mod_path.is_file() and mod_path.suffix == ".clot":
        if registry_build:
            raise ValueError(f"--registry-build requires an unpacked mod source directory, not a prebuilt .clot file: {mod_path}")
        digest = _sha256_file(mod_path)
        remote_name = f"{mod_path.stem}-{digest[:16]}.clot"
        remote_clot = f"{host.fleet_root}\\cache\\clots\\{remote_name}"
        chk = run_windows_ps(
            host,
            f"if ((Test-Path '{remote_clot}') -and ((Get-FileHash -Algorithm SHA256 -Path '{remote_clot}').Hash.ToLowerInvariant() -eq '{digest}')) {{ exit 0 }} else {{ exit 1 }}",
        )
        if chk.ok():
            log(f"[{host.name}] Windows .clot cache hit: {remote_name}")
        else:
            log(f"[{host.name}] pushing {remote_name}...")
            push_file(host, mod_path, remote_clot)
        return remote_clot
    if registry_build and not mod_path.is_dir():
        raise ValueError(f"--registry-build requires an unpacked mod source directory: {mod_path}")

    mode_suffix = _build_mode_suffix(build_mode)
    remote_name = f"{mod_path.name}-{src_hash}-{eff_rt}-win{mode_suffix}.clot"
    remote_clot = f"{host.fleet_root}\\cache\\clots\\{remote_name}"
    chk = run_windows_ps(host, f"if ((Test-Path '{remote_clot}') -and ((Get-Item '{remote_clot}').Length -gt 0)) {{ exit 0 }} else {{ exit 1 }}")
    if chk.ok():
        log(f"[{host.name}] Windows .clot cache hit: {remote_name}")
        return remote_clot

    remote_src = f"{host.fleet_root}\\cache\\src\\{mod_path.name}-{src_hash}"
    log(f"[{host.name}] syncing source & compiling Windows native .clot ({eff_rt}{mode_suffix})...")
    push_dir_tar(host, mod_path, remote_src)
    rt_flag = f"-MarrowRuntimeDirOverride '{host.runtime_dir_for(runtime_id)}' " if runtime_id else ""
    reg_flag = "-RegistryBuild " if registry_build else ""
    aiw_flag = "-AllowInputWrite " if allow_input_write else ""
    ps = (
        f"& '{host.fleet_root}\\bin\\fleet-host.ps1' compile "
        f"-FleetRoot '{host.fleet_root}' "
        f"{rt_flag}"
        f"{reg_flag}"
        f"{aiw_flag}"
        f"-SrcDir '{remote_src}' "
        f"-OutClot '{remote_clot}' "
        f"-McVersion '{cfg.mc_version}'"
    )
    res = run_windows_ps(host, ps, timeout=600)
    if not res.ok():
        raise RuntimeError(f"[{host.name}] Windows compile failed:\n{res.stdout}\n{res.stderr}")
    log(f"[{host.name}] compiled Windows .clot: {remote_clot}")
    return remote_clot


# ---------------------------------------------------------------------------
# Job Execution
# ---------------------------------------------------------------------------

def _split_probe_spec(spec: str) -> tuple[str, str]:
    """Split optional '/path/to/probe.jar=agentArgs' into (jar_path, '=agentArgs' or '')."""
    if "=" in spec:
        lhs, rhs = spec.split("=", 1)
        if Path(os.path.expanduser(lhs)).is_file():
            return lhs, f"={rhs}"
    return spec, ""


def _parse_mod_config_spec(spec: str | dict[str, Any], resolver: Any | None = None) -> tuple[str, str]:
    """Parse '/path/foo.bcfg[=dest.bcfg]' or {'src': ..., 'dest': ...} into (abs_src_path, safe_dest_rel)."""
    if isinstance(spec, dict):
        raw_src = str(spec.get("src") or spec.get("path") or "").strip()
        raw_dest = str(spec.get("dest") or spec.get("target") or "").strip()
    else:
        s = str(spec).strip()
        raw_src, raw_dest = s, ""
        if "=" in s:
            lhs, rhs = s.split("=", 1)
            raw_src, raw_dest = lhs.strip(), rhs.strip()
        elif ":" in s:
            lhs, rhs = s.rsplit(":", 1)
            cand = resolver(lhs.strip()) if resolver else str(Path(os.path.expanduser(lhs.strip())).resolve())
            if cand and Path(cand).is_file():
                raw_src, raw_dest = lhs.strip(), rhs.strip()
    if not raw_src:
        raise ValueError(f"Invalid --mod-config spec: {spec!r}")
    resolved_src = resolver(raw_src) if resolver else str(Path(os.path.expanduser(raw_src)).resolve())
    src_path = Path(resolved_src)
    if not src_path.is_file():
        raise FileNotFoundError(f"Mod config file not found: {src_path}")
    dest_rel = raw_dest or src_path.name
    dest_rel = dest_rel.replace("\\", "/").strip()
    if dest_rel.startswith("config/"):
        dest_rel = dest_rel[len("config/"):]
    parts = [p for p in dest_rel.split("/") if p]
    if not parts or dest_rel.startswith("/") or any(p in {".", ".."} for p in parts):
        raise ValueError(f"Unsafe --mod-config destination '{dest_rel}' (must be relative inside config/)")
    return str(src_path), "/".join(parts)


def _parse_client_spec(spec: str | dict[str, Any], resolver: Any | None = None) -> tuple[str, str]:
    """Parse 'PlayerA=/path/scenario.json' or {'name': 'PlayerA', 'scenario': '...'} into (username, abs_scenario)."""
    import re
    if isinstance(spec, dict):
        name = str(spec.get("name") or spec.get("username") or "").strip()
        raw_sc = str(spec.get("scenario") or "").strip()
    else:
        s = str(spec).strip()
        if "=" not in s:
            raise ValueError(f"Invalid --client spec '{spec}' (expected NAME=SCENARIO_PATH)")
        name, raw_sc = (p.strip() for p in s.split("=", 1))
    if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", name):
        raise ValueError(f"Invalid Minecraft client username '{name}' (expected 1-16 chars of A-Za-z0-9_)")
    if not raw_sc:
        raise ValueError(f"Missing scenario path for client '{name}'")
    resolved = resolver(raw_sc) if resolver else str(Path(os.path.expanduser(raw_sc)).resolve())
    sp = Path(resolved)
    if not sp.is_file():
        raise FileNotFoundError(f"Client scenario file not found for '{name}': {sp}")
    return name, str(sp)


def _build_restart_phases(
    *,
    restart: bool = False,
    restart_hard: bool = False,
    restart_cmds: list[str] | None = None,
    restart_expect_logs: list[str] | None = None,
    restart_forbid_logs: list[str] | None = None,
    restart_mod: str | None = None,
    raw_phases: list[dict[str, Any]] | None = None,
    resolver: Any | None = None,
) -> list[dict[str, Any]]:
    def _norm_mod(val: Any) -> str | None:
        if val is None:
            return None
        s = str(val).strip()
        if not s:
            return None
        if s.lower() == "none":
            return "none"
        return resolver(s) if resolver else str(Path(os.path.expanduser(s)).resolve())

    def _norm_stop_mode(val: Any, hard_flag: Any = False) -> str | None:
        if bool(hard_flag):
            return "kill"
        if val is None:
            return None
        s = str(val).strip().lower()
        if s not in ("clean", "kill"):
            raise ValueError(f"Invalid restart stop_mode '{val}' (expected 'clean' or 'kill')")
        return s

    phases: list[dict[str, Any]] = []
    if raw_phases:
        for ph in raw_phases:
            if not isinstance(ph, dict):
                raise ValueError(f"restart_phases entries must be objects, got {type(ph).__name__}")
            cmds = list(ph.get("cmds") or ph.get("server_cmds") or [])
            exps = list(ph.get("expect_logs") or [])
            forbs = list(ph.get("forbid_logs") or [])
            entry: dict[str, Any] = {
                "cmds": [str(x) for x in cmds],
                "expect_logs": [str(x) for x in exps],
                "forbid_logs": [str(x) for x in forbs],
            }
            pmod = _norm_mod(ph.get("mod"))
            if pmod is not None:
                entry["mod"] = pmod
            prev_sm = _norm_stop_mode(ph.get("prev_stop_mode") or ph.get("stop_mode"), ph.get("hard_stop"))
            if prev_sm is not None:
                entry["prev_stop_mode"] = prev_sm
            phases.append(entry)
    norm_rmod = _norm_mod(restart_mod)
    if restart or restart_hard or restart_cmds or restart_expect_logs or restart_forbid_logs or norm_rmod is not None:
        entry = {
            "cmds": [str(x) for x in (restart_cmds or [])],
            "expect_logs": [str(x) for x in (restart_expect_logs or [])],
            "forbid_logs": [str(x) for x in (restart_forbid_logs or [])],
        }
        if norm_rmod is not None:
            entry["mod"] = norm_rmod
        if restart_hard:
            entry["prev_stop_mode"] = "kill"
        phases.append(entry)
    return phases


def run_single_job(
    cfg: FleetConfig,
    job: FleetJob,
    batch_out_dir: Path,
    clot_by_host: dict[tuple[str, str, str, str], str],
    scenario_by_host: dict[tuple[str, str], str],
    jar_by_host: dict[tuple[str, str], str],
    config_by_host: dict[tuple[str, str], str] | None = None,
) -> JobOutcome:
    host = job.host
    local_job_dir = batch_out_dir / host.name / job.job_id
    local_job_dir.mkdir(parents=True, exist_ok=True)
    eff_rt = job.marrow_runtime or cfg.marrow_version
    mod_mode = _job_mod_build_mode(job)
    client_mod_mode = _job_client_mod_build_mode(job)
    remote_clot = clot_by_host.get((host.name, job.mod_source or "", eff_rt, mod_mode), "")
    remote_scenario = scenario_by_host.get((host.name, job.scenario or ""), "")
    remote_agent_jar = jar_by_host.get((host.name, job.agent_jar or ""), "")
    remote_bridge_jar = jar_by_host.get((host.name, job.bridge_jar or ""), "")
    remote_probe_jars: list[str] = []
    for pspec in job.probe_jars:
        if pspec:
            pjar, popts = _split_probe_spec(pspec)
            remote_probe_jars.append(jar_by_host[(host.name, pjar)] + popts)
    remote_bench_jars = [jar_by_host[(host.name, bj)] for bj in job.bench_jars if bj]
    remote_mod_configs = [
        f"{(config_by_host or {})[(host.name, src)]}={dest_rel}"
        for src, dest_rel in job.mod_configs
    ]
    eff_jvm_args = list(job.jvm_args)
    if host.blood_cpu and not any(a.startswith("-Dmarrow.isa.allow_legacy=") for a in eff_jvm_args):
        eff_jvm_args.insert(0, "-Dmarrow.isa.allow_legacy=true")

    if not host.is_windows:
        root = host.resolved_fleet_root
        cmd_parts = [f"{root}/bin/fleet-host.sh"]
        if job.marrow_runtime:
            cmd_parts += ["--runtime-dir", host.runtime_dir_for(job.marrow_runtime)]
        cmd_parts += [job.kind, "--run-id", job.job_id]
        if job.kind == "server":
            cmd_parts += [
                "--mc", cfg.mc_version,
                "--timeout", str(job.timeout_sec),
                "--xmx", job.server_xmx,
                "--level-type", job.level_type,
                "--cmd-delay", str(job.cmd_delay_sec),
                "--post-cmd-wait", str(job.post_cmd_wait_sec),
                "--stop-timeout", str(job.stop_timeout_sec),
            ]
            if job.level_seed is not None:
                cmd_parts += ["--level-seed", str(job.level_seed)]
            if remote_clot:
                cmd_parts += ["--clot", remote_clot]
            if job.client_mod_source == "none":
                cmd_parts.append("--no-client-clot")
            elif job.client_mod_source:
                remote_client_clot = clot_by_host.get((host.name, job.client_mod_source, eff_rt, client_mod_mode), "")
                if remote_client_clot:
                    cmd_parts += ["--client-clot", remote_client_clot]
            if remote_agent_jar:
                cmd_parts += ["--agent-jar", remote_agent_jar]
            if remote_bridge_jar:
                cmd_parts += ["--bridge-jar", remote_bridge_jar]
            for rpj in remote_probe_jars:
                cmd_parts += ["--probe-jar", rpj]
            for rmc in remote_mod_configs:
                cmd_parts += ["--mod-config", rmc]
            for ja in eff_jvm_args:
                cmd_parts += ["--jvm-arg", ja]
            if job.regex_logs:
                cmd_parts.append("--regex")
            if job.accept_eula:
                cmd_parts.append("--accept-eula")
            for pat in job.expect_logs:
                cmd_parts += ["--expect-log", pat]
            for pat in job.forbid_logs:
                cmd_parts += ["--forbid-log", pat]
            for sc in job.server_cmds:
                cmd_parts += ["--server-cmd", sc]
            for pat in job.stage1_expect_logs:
                cmd_parts += ["--stage1-expect-log", pat]
            for pat in job.stage1_forbid_logs:
                cmd_parts += ["--stage1-forbid-log", pat]
            if job.restart_phases:
                resolved_phases: list[dict[str, Any]] = []
                for ph in job.restart_phases:
                    rph: dict[str, Any] = {
                        "cmds": list(ph.get("cmds", [])),
                        "expect_logs": list(ph.get("expect_logs", [])),
                        "forbid_logs": list(ph.get("forbid_logs", [])),
                    }
                    pmod = ph.get("mod")
                    if pmod == "none":
                        rph["clot"] = ""
                    elif pmod:
                        rph["clot"] = clot_by_host[(host.name, pmod, eff_rt, mod_mode)]
                    if ph.get("prev_stop_mode"):
                        rph["prev_stop_mode"] = ph["prev_stop_mode"]
                    resolved_phases.append(rph)
                rp_b64 = base64.b64encode(json.dumps(resolved_phases).encode("utf-8")).decode("ascii")
                cmd_parts += ["--restart-phases-b64", rp_b64]
        elif job.kind == "client":
            cmd_parts += [
                "--mc", cfg.mc_version,
                "--scenario", remote_scenario,
                "--timeout", str(job.timeout_sec),
                "--render", job.render,
            ]
            if remote_clot:
                cmd_parts += ["--clot", remote_clot]
            if job.client_mod_source == "none":
                cmd_parts.append("--no-client-clot")
            elif job.client_mod_source:
                remote_client_clot = clot_by_host.get((host.name, job.client_mod_source, eff_rt, client_mod_mode), "")
                if remote_client_clot:
                    cmd_parts += ["--client-clot", remote_client_clot]
            if remote_agent_jar:
                cmd_parts += ["--agent-jar", remote_agent_jar]
            if remote_bridge_jar:
                cmd_parts += ["--bridge-jar", remote_bridge_jar]
            for rpj in remote_probe_jars:
                cmd_parts += ["--probe-jar", rpj]
            for rmc in remote_mod_configs:
                cmd_parts += ["--mod-config", rmc]
            for ja in eff_jvm_args:
                cmd_parts += ["--jvm-arg", ja]
            if job.regex_logs:
                cmd_parts.append("--regex")
            if job.sound_test:
                cmd_parts.append("--sound-test")
            if job.max_fps is not None:
                cmd_parts += ["--max-fps", str(job.max_fps)]
            if job.kind == "client" and job.pool == "gpu" and job.gpu_exclusive:
                cmd_parts.append("--gpu-exclusive")
            if job.accept_eula:
                cmd_parts.append("--accept-eula")
            for pat in job.expect_logs:
                cmd_parts += ["--expect-log", pat]
            for pat in job.forbid_logs:
                cmd_parts += ["--forbid-log", pat]
            for sh in job.expect_shots:
                cmd_parts += ["--expect-shot", sh]
        elif job.kind == "bench":
            cmd_parts += [
                "--mc", cfg.mc_version,
                "--timeout", str(job.timeout_sec),
                "--xmx", job.server_xmx,
            ]
            if remote_clot:
                cmd_parts += ["--clot", remote_clot]
            if job.client_mod_source == "none":
                cmd_parts.append("--no-client-clot")
            elif job.client_mod_source:
                remote_client_clot = clot_by_host.get((host.name, job.client_mod_source, eff_rt, client_mod_mode), "")
                if remote_client_clot:
                    cmd_parts += ["--client-clot", remote_client_clot]
            if remote_agent_jar:
                cmd_parts += ["--agent-jar", remote_agent_jar]
            if remote_bridge_jar:
                cmd_parts += ["--bridge-jar", remote_bridge_jar]
            for rpj in remote_probe_jars:
                cmd_parts += ["--probe-jar", rpj]
            for rbj in remote_bench_jars:
                cmd_parts += ["--bench-jar", rbj]
            if job.main_class:
                cmd_parts += ["--main-class", job.main_class]
            if not job.use_agent:
                cmd_parts.append("--no-agent")
            for ja in eff_jvm_args:
                cmd_parts += ["--jvm-arg", ja]
            for ba in job.bench_args:
                cmd_parts += ["--bench-arg", ba]
            if job.regex_logs:
                cmd_parts.append("--regex")
            if job.accept_eula:
                cmd_parts.append("--accept-eula")
            for pat in job.expect_logs:
                cmd_parts += ["--expect-log", pat]
            for pat in job.forbid_logs:
                cmd_parts += ["--forbid-log", pat]
        elif job.kind == "multiplayer":
            cmd_parts += [
                "--mc", cfg.mc_version,
                "--render", job.render,
                "--width", str(job.mp_width),
                "--height", str(job.mp_height),
                "--server-xmx", job.server_xmx,
                "--client-xmx", job.client_xmx,
                "--level-type", job.level_type,
                "--timeout", str(job.timeout_sec),
                "--stop-timeout", str(job.stop_timeout_sec),
                "--cmd-delay", str(job.cmd_delay_sec),
                "--post-cmd-wait", str(job.post_cmd_wait_sec),
            ]
            if job.level_seed is not None:
                cmd_parts += ["--level-seed", str(job.level_seed)]
            if remote_clot:
                cmd_parts += ["--clot", remote_clot]
            if job.client_mod_source == "none":
                cmd_parts.append("--no-client-clot")
            elif job.client_mod_source:
                remote_client_clot = clot_by_host.get((host.name, job.client_mod_source, eff_rt, client_mod_mode), "")
                if remote_client_clot:
                    cmd_parts += ["--client-clot", remote_client_clot]
            if remote_agent_jar:
                cmd_parts += ["--agent-jar", remote_agent_jar]
            if remote_bridge_jar:
                cmd_parts += ["--bridge-jar", remote_bridge_jar]
            for rpj in remote_probe_jars:
                cmd_parts += ["--probe-jar", rpj]
            for rmc in remote_mod_configs:
                cmd_parts += ["--mod-config", rmc]
            for ja in eff_jvm_args:
                cmd_parts += ["--jvm-arg", ja]
            if job.op_clients:
                cmd_parts.append("--op-clients")
            if job.sound_test:
                cmd_parts.append("--sound-test")
            if job.max_fps is not None:
                cmd_parts += ["--max-fps", str(job.max_fps)]
            if job.kind == "client" and job.pool == "gpu" and job.gpu_exclusive:
                cmd_parts.append("--gpu-exclusive")
            if not job.use_agent:
                cmd_parts.append("--vanilla-server")
            if job.server_bin:
                cmd_parts += ["--server-bin", job.server_bin]
            for sa in job.server_args:
                cmd_parts += ["--server-arg", sa]
            for se in job.server_env:
                cmd_parts += ["--server-env", se]
            if job.server_ready_pattern:
                cmd_parts += ["--server-ready-pattern", job.server_ready_pattern]
            if job.server_stop_mode and job.server_stop_mode != "stdin":
                cmd_parts += ["--server-stop-mode", job.server_stop_mode]
            if job.server_rcon_password:
                cmd_parts += ["--server-rcon-password", job.server_rcon_password]
            if job.external_server:
                cmd_parts += ["--external-server", job.external_server]
            if job.accept_eula:
                cmd_parts.append("--accept-eula")
            if job.regex_logs:
                cmd_parts.append("--regex")
            for cname, csc in job.mp_clients:
                cmd_parts += ["--client", f"{cname}={scenario_by_host[(host.name, csc)]}"]
            for sc in job.server_cmds:
                cmd_parts += ["--server-cmd", sc]
            for pat in job.expect_logs:
                cmd_parts += ["--expect-log", pat]
            for pat in job.forbid_logs:
                cmd_parts += ["--forbid-log", pat]
            for pat in job.server_expect_logs:
                cmd_parts += ["--server-expect-log", pat]
            for pat in job.server_forbid_logs:
                cmd_parts += ["--server-forbid-log", pat]
        elif job.kind == "multiplayer":
            lt = job.level_type.replace("'", "''")
            ps_args += [
                f"-McVersion '{cfg.mc_version}'",
                f"-RenderMode '{job.render}'",
                f"-MpWidth {job.mp_width}",
                f"-MpHeight {job.mp_height}",
                f"-ServerXmx '{job.server_xmx}'",
                f"-ClientXmx '{job.client_xmx}'",
                f"-LevelType '{lt}'",
                f"-TimeoutSec {job.timeout_sec}",
                f"-StopTimeoutSec {job.stop_timeout_sec}",
                f"-CmdDelaySec {job.cmd_delay_sec}",
                f"-PostCmdWaitSec {job.post_cmd_wait_sec}",
            ]
            if job.level_seed is not None:
                ls = str(job.level_seed).replace("'", "''")
                ps_args.append(f"-LevelSeed '{ls}'")
            if job.accept_eula:
                ps_args.append("-AcceptEula")
            if remote_clot:
                ps_args.append(f"-Clot '{remote_clot}'")
            if job.client_mod_source == "none":
                ps_args.append("-NoClientClot")
            elif job.client_mod_source:
                remote_client_clot = clot_by_host.get((host.name, job.client_mod_source, eff_rt, client_mod_mode), "")
                if remote_client_clot:
                    ps_args.append(f"-ClientClot '{remote_client_clot}'")
            if remote_agent_jar:
                ps_args.append(f"-AgentJar '{remote_agent_jar}'")
            if remote_bridge_jar:
                ps_args.append(f"-BridgeJar '{remote_bridge_jar}'")
            if remote_probe_jars:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in remote_probe_jars)
                ps_args.append(f"-ProbeJars @({arr})")
            if remote_mod_configs:
                arr = ",".join("'" + c.replace("'", "''") + "'" for c in remote_mod_configs)
                ps_args.append(f"-ModConfigs @({arr})")
            if eff_jvm_args:
                arr = ",".join("'" + a.replace("'", "''") + "'" for a in eff_jvm_args)
                ps_args.append(f"-JvmArgs @({arr})")
            if job.op_clients:
                ps_args.append("-OpClients")
            if job.sound_test:
                ps_args.append("-SoundTest")
            if job.max_fps is not None:
                ps_args.append(f"-MaxFps {job.max_fps}")
            if job.kind == "client" and job.pool == "gpu" and job.gpu_exclusive:
                ps_args.append("-GpuExclusive")
            if not job.use_agent:
                ps_args.append("-VanillaServer")
            if job.server_bin:
                sb = job.server_bin.replace("'", "''")
                ps_args.append(f"-ServerBin '{sb}'")
            if job.server_args:
                arr = ",".join("'" + a.replace("'", "''") + "'" for a in job.server_args)
                ps_args.append(f"-ServerArgs @({arr})")
            if job.server_env:
                arr = ",".join("'" + e.replace("'", "''") + "'" for e in job.server_env)
                ps_args.append(f"-ServerEnvs @({arr})")
            if job.server_ready_pattern:
                rp = job.server_ready_pattern.replace("'", "''")
                ps_args.append(f"-ServerReadyPattern '{rp}'")
            if job.server_stop_mode and job.server_stop_mode != "stdin":
                sm = job.server_stop_mode.replace("'", "''")
                ps_args.append(f"-ServerStopMode '{sm}'")
            if job.server_rcon_password:
                pw = job.server_rcon_password.replace("'", "''")
                ps_args.append(f"-ServerRconPassword '{pw}'")
            if job.external_server:
                es = job.external_server.replace("'", "''")
                ps_args.append(f"-ExternalServer '{es}'")
            if job.regex_logs:
                ps_args.append("-RegexLogs")
            if job.mp_clients:
                arr = ",".join(
                    "'" + f"{cname}={scenario_by_host[(host.name, csc)]}".replace("'", "''") + "'"
                    for cname, csc in job.mp_clients
                )
                ps_args.append(f"-MpClients @({arr})")
            if job.server_cmds:
                arr = ",".join("'" + c.replace("'", "''") + "'" for c in job.server_cmds)
                ps_args.append(f"-ServerCmds @({arr})")
            if job.expect_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.expect_logs)
                ps_args.append(f"-ExpectLogs @({arr})")
            if job.forbid_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.forbid_logs)
                ps_args.append(f"-ForbidLogs @({arr})")
            if job.server_expect_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.server_expect_logs)
                ps_args.append(f"-ServerExpectLogs @({arr})")
            if job.server_forbid_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.server_forbid_logs)
                ps_args.append(f"-ServerForbidLogs @({arr})")
        elif job.kind == "fuzz":
            cmd_parts += [
                "--clot", remote_clot,
                "--runs", str(job.fuzz_runs),
                "--steps", str(job.fuzz_steps),
                "--fault-rate", str(job.fuzz_fault_rate),
            ]
            if job.seed:
                cmd_parts += ["--seed", job.seed]
        cmd_str = "exec " + " ".join(shlex.quote(p) for p in cmd_parts)
        stage_mult = (1 + len(job.restart_phases)) if job.kind == "server" else (2 if job.kind == "multiplayer" else 1)
        outer_timeout = (job.timeout_sec + job.stop_timeout_sec) * stage_mult + int(cfg.defaults.get("queue_timeout_sec", 900)) + 60
        res = run_linux(host, cmd_str, timeout=outer_timeout)
        remote_out = f"{root}/runs/{job.job_id}"
        try:
            pull_dir(host, remote_out, local_job_dir)
        except Exception as pull_err:
            log(f"[{host.name}/{job.job_id}] warning: pull artifacts failed: {pull_err}")
    else:
        root = host.fleet_root
        ps_args = [f"& '{root}\\bin\\fleet-host.ps1'", job.kind, f"-FleetRoot '{root}'", f"-RunId '{job.job_id}'"]
        if job.marrow_runtime:
            ps_args.append(f"-MarrowRuntimeDirOverride '{host.runtime_dir_for(job.marrow_runtime)}'")
        if job.kind == "server":
            lt = job.level_type.replace("'", "''")
            ps_args += [
                f"-McVersion '{cfg.mc_version}'",
                f"-TimeoutSec {job.timeout_sec}",
                f"-ServerXmx '{job.server_xmx}'",
                f"-LevelType '{lt}'",
                f"-CmdDelaySec {job.cmd_delay_sec}",
                f"-PostCmdWaitSec {job.post_cmd_wait_sec}",
                f"-StopTimeoutSec {job.stop_timeout_sec}",
            ]
            if job.level_seed is not None:
                ls = str(job.level_seed).replace("'", "''")
                ps_args.append(f"-LevelSeed '{ls}'")
            if job.accept_eula:
                ps_args.append("-AcceptEula")
            if remote_clot:
                ps_args.append(f"-Clot '{remote_clot}'")
            if remote_agent_jar:
                ps_args.append(f"-AgentJar '{remote_agent_jar}'")
            if remote_bridge_jar:
                ps_args.append(f"-BridgeJar '{remote_bridge_jar}'")
            if remote_probe_jars:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in remote_probe_jars)
                ps_args.append(f"-ProbeJars @({arr})")
            if remote_mod_configs:
                arr = ",".join("'" + c.replace("'", "''") + "'" for c in remote_mod_configs)
                ps_args.append(f"-ModConfigs @({arr})")
            if eff_jvm_args:
                arr = ",".join("'" + a.replace("'", "''") + "'" for a in eff_jvm_args)
                ps_args.append(f"-JvmArgs @({arr})")
            if job.regex_logs:
                ps_args.append("-RegexLogs")
            if job.expect_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.expect_logs)
                ps_args.append(f"-ExpectLogs @({arr})")
            if job.forbid_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.forbid_logs)
                ps_args.append(f"-ForbidLogs @({arr})")
            if job.server_cmds:
                arr = ",".join("'" + c.replace("'", "''") + "'" for c in job.server_cmds)
                ps_args.append(f"-ServerCmds @({arr})")
            if job.stage1_expect_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.stage1_expect_logs)
                ps_args.append(f"-Stage1ExpectLogs @({arr})")
            if job.stage1_forbid_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.stage1_forbid_logs)
                ps_args.append(f"-Stage1ForbidLogs @({arr})")
            if job.restart_phases:
                resolved_phases = []
                for ph in job.restart_phases:
                    rph = {
                        "cmds": list(ph.get("cmds", [])),
                        "expect_logs": list(ph.get("expect_logs", [])),
                        "forbid_logs": list(ph.get("forbid_logs", [])),
                    }
                    pmod = ph.get("mod")
                    if pmod == "none":
                        rph["clot"] = ""
                    elif pmod:
                        rph["clot"] = clot_by_host[(host.name, pmod, eff_rt, mod_mode)]
                    if ph.get("prev_stop_mode"):
                        rph["prev_stop_mode"] = ph["prev_stop_mode"]
                    resolved_phases.append(rph)
                rp_b64 = base64.b64encode(json.dumps(resolved_phases).encode("utf-8")).decode("ascii")
                ps_args.append(f"-RestartPhasesB64 '{rp_b64}'")
        elif job.kind == "client":
            ps_args += [
                f"-McVersion '{cfg.mc_version}'",
                f"-Scenario '{remote_scenario}'",
                f"-TimeoutSec {job.timeout_sec}",
                f"-RenderMode '{job.render}'",
            ]
            if remote_clot:
                ps_args.append(f"-Clot '{remote_clot}'")
            if remote_agent_jar:
                ps_args.append(f"-AgentJar '{remote_agent_jar}'")
            if remote_bridge_jar:
                ps_args.append(f"-BridgeJar '{remote_bridge_jar}'")
            if remote_probe_jars:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in remote_probe_jars)
                ps_args.append(f"-ProbeJars @({arr})")
            if remote_mod_configs:
                arr = ",".join("'" + c.replace("'", "''") + "'" for c in remote_mod_configs)
                ps_args.append(f"-ModConfigs @({arr})")
            if eff_jvm_args:
                arr = ",".join("'" + a.replace("'", "''") + "'" for a in eff_jvm_args)
                ps_args.append(f"-JvmArgs @({arr})")
            if job.regex_logs:
                ps_args.append("-RegexLogs")
            if job.sound_test:
                ps_args.append("-SoundTest")
            if job.max_fps is not None:
                ps_args.append(f"-MaxFps {job.max_fps}")
            if job.kind == "client" and job.pool == "gpu" and job.gpu_exclusive:
                ps_args.append("-GpuExclusive")
            if job.expect_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.expect_logs)
                ps_args.append(f"-ExpectLogs @({arr})")
            if job.forbid_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.forbid_logs)
                ps_args.append(f"-ForbidLogs @({arr})")
            if job.expect_shots:
                arr = ",".join("'" + s.replace("'", "''") + "'" for s in job.expect_shots)
                ps_args.append(f"-ExpectShots @({arr})")
        elif job.kind == "bench":
            ps_args += [
                f"-McVersion '{cfg.mc_version}'",
                f"-TimeoutSec {job.timeout_sec}",
                f"-ServerXmx '{job.server_xmx}'",
            ]
            if remote_clot:
                ps_args.append(f"-Clot '{remote_clot}'")
            if remote_agent_jar:
                ps_args.append(f"-AgentJar '{remote_agent_jar}'")
            if remote_bridge_jar:
                ps_args.append(f"-BridgeJar '{remote_bridge_jar}'")
            if remote_probe_jars:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in remote_probe_jars)
                ps_args.append(f"-ProbeJars @({arr})")
            if remote_bench_jars:
                arr = ",".join("'" + j.replace("'", "''") + "'" for j in remote_bench_jars)
                ps_args.append(f"-BenchJars @({arr})")
            if job.main_class:
                ps_args.append(f"-MainClass '{job.main_class}'")
            if not job.use_agent:
                ps_args.append("-NoAgent")
            if eff_jvm_args:
                arr = ",".join("'" + a.replace("'", "''") + "'" for a in eff_jvm_args)
                ps_args.append(f"-JvmArgs @({arr})")
            if job.bench_args:
                arr = ",".join("'" + a.replace("'", "''") + "'" for a in job.bench_args)
                ps_args.append(f"-BenchArgs @({arr})")
            if job.regex_logs:
                ps_args.append("-RegexLogs")
            if job.expect_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.expect_logs)
                ps_args.append(f"-ExpectLogs @({arr})")
            if job.forbid_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.forbid_logs)
                ps_args.append(f"-ForbidLogs @({arr})")
        elif job.kind == "multiplayer":
            lt = job.level_type.replace("'", "''")
            ps_args += [
                f"-McVersion '{cfg.mc_version}'",
                f"-RenderMode '{job.render}'",
                f"-MpWidth {job.mp_width}",
                f"-MpHeight {job.mp_height}",
                f"-ServerXmx '{job.server_xmx}'",
                f"-ClientXmx '{job.client_xmx}'",
                f"-LevelType '{lt}'",
                f"-TimeoutSec {job.timeout_sec}",
                f"-StopTimeoutSec {job.stop_timeout_sec}",
                f"-CmdDelaySec {job.cmd_delay_sec}",
                f"-PostCmdWaitSec {job.post_cmd_wait_sec}",
            ]
            if job.level_seed is not None:
                ls = str(job.level_seed).replace("'", "''")
                ps_args.append(f"-LevelSeed '{ls}'")
            if job.accept_eula:
                ps_args.append("-AcceptEula")
            if remote_clot:
                ps_args.append(f"-Clot '{remote_clot}'")
            if job.client_mod_source == "none":
                ps_args.append("-NoClientClot")
            elif job.client_mod_source:
                remote_client_clot = clot_by_host.get((host.name, job.client_mod_source, eff_rt, client_mod_mode), "")
                if remote_client_clot:
                    ps_args.append(f"-ClientClot '{remote_client_clot}'")
            if remote_agent_jar:
                ps_args.append(f"-AgentJar '{remote_agent_jar}'")
            if remote_bridge_jar:
                ps_args.append(f"-BridgeJar '{remote_bridge_jar}'")
            if remote_probe_jars:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in remote_probe_jars)
                ps_args.append(f"-ProbeJars @({arr})")
            if remote_mod_configs:
                arr = ",".join("'" + c.replace("'", "''") + "'" for c in remote_mod_configs)
                ps_args.append(f"-ModConfigs @({arr})")
            if eff_jvm_args:
                arr = ",".join("'" + a.replace("'", "''") + "'" for a in eff_jvm_args)
                ps_args.append(f"-JvmArgs @({arr})")
            if job.op_clients:
                ps_args.append("-OpClients")
            if job.sound_test:
                ps_args.append("-SoundTest")
            if job.max_fps is not None:
                ps_args.append(f"-MaxFps {job.max_fps}")
            if job.kind == "client" and job.pool == "gpu" and job.gpu_exclusive:
                ps_args.append("-GpuExclusive")
            if not job.use_agent:
                ps_args.append("-VanillaServer")
            if job.server_bin:
                sb = job.server_bin.replace("'", "''")
                ps_args.append(f"-ServerBin '{sb}'")
            if job.server_args:
                arr = ",".join("'" + a.replace("'", "''") + "'" for a in job.server_args)
                ps_args.append(f"-ServerArgs @({arr})")
            if job.server_env:
                arr = ",".join("'" + e.replace("'", "''") + "'" for e in job.server_env)
                ps_args.append(f"-ServerEnvs @({arr})")
            if job.server_ready_pattern:
                rp = job.server_ready_pattern.replace("'", "''")
                ps_args.append(f"-ServerReadyPattern '{rp}'")
            if job.server_stop_mode and job.server_stop_mode != "stdin":
                sm = job.server_stop_mode.replace("'", "''")
                ps_args.append(f"-ServerStopMode '{sm}'")
            if job.server_rcon_password:
                pw = job.server_rcon_password.replace("'", "''")
                ps_args.append(f"-ServerRconPassword '{pw}'")
            if job.external_server:
                es = job.external_server.replace("'", "''")
                ps_args.append(f"-ExternalServer '{es}'")
            if job.regex_logs:
                ps_args.append("-RegexLogs")
            if job.mp_clients:
                arr = ",".join(
                    "'" + f"{cname}={scenario_by_host[(host.name, csc)]}".replace("'", "''") + "'"
                    for cname, csc in job.mp_clients
                )
                ps_args.append(f"-MpClients @({arr})")
            if job.server_cmds:
                arr = ",".join("'" + c.replace("'", "''") + "'" for c in job.server_cmds)
                ps_args.append(f"-ServerCmds @({arr})")
            if job.expect_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.expect_logs)
                ps_args.append(f"-ExpectLogs @({arr})")
            if job.forbid_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.forbid_logs)
                ps_args.append(f"-ForbidLogs @({arr})")
            if job.server_expect_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.server_expect_logs)
                ps_args.append(f"-ServerExpectLogs @({arr})")
            if job.server_forbid_logs:
                arr = ",".join("'" + p.replace("'", "''") + "'" for p in job.server_forbid_logs)
                ps_args.append(f"-ServerForbidLogs @({arr})")
        elif job.kind == "fuzz":
            ps_args += [
                f"-Clot '{remote_clot}'",
                f"-FuzzRuns {job.fuzz_runs}",
                f"-FuzzSteps {job.fuzz_steps}",
                f"-FuzzFaultRate {job.fuzz_fault_rate}",
            ]
            if job.seed:
                ps_args.append(f"-Seed '{job.seed}'")

        stage_mult = (1 + len(job.restart_phases)) if job.kind == "server" else (2 if job.kind == "multiplayer" else 1)
        outer_timeout = (job.timeout_sec + job.stop_timeout_sec) * stage_mult + int(cfg.defaults.get("queue_timeout_sec", 900)) + 60
        res = run_windows_ps(host, " ".join(ps_args), timeout=outer_timeout)
        remote_out = f"{root}\\runs\\{job.job_id}"
        try:
            pull_dir(host, remote_out, local_job_dir)
        except Exception as pull_err:
            log(f"[{host.name}/{job.job_id}] warning: pull artifacts failed: {pull_err}")

    parsed: dict[str, Any]
    try:
        parsed = _extract_last_json(res.stdout)
    except ValueError:
        parsed = {
            "ok": False,
            "kind": job.kind,
            "host": host.name,
            "run_id": job.job_id,
            "errors": [f"unparseable host output (rc={res.returncode})", (res.stderr or res.stdout)[-400:]],
        }
    return JobOutcome(
        job=job,
        ok=bool(parsed.get("ok", False)) and res.returncode == 0,
        elapsed_sec=0.0,
        queue_wait_sec=0.0,
        result=parsed,
        local_out_dir=str(local_job_dir),
        error=None if parsed.get("ok") else "; ".join(parsed.get("errors", [])) or f"exit {res.returncode}",
    )


def prepare_artifacts_for_jobs(
    cfg: FleetConfig,
    jobs: list[FleetJob],
) -> tuple[
    dict[tuple[str, str, str, str], str],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
]:
    """Build/cache .clot artifacts (keyed by runtime and build mode) and push scenarios, JARs, and mod configs once per unique (host, path)."""
    clot_by_host: dict[tuple[str, str, str, str], str] = {}
    scenario_by_host: dict[tuple[str, str], str] = {}
    jar_by_host: dict[tuple[str, str], str] = {}
    config_by_host: dict[tuple[str, str], str] = {}

    unique_mod_rts_set: set[tuple[str, str, str]] = set()
    for j in jobs:
        eff_rt = j.marrow_runtime or cfg.marrow_version
        mod_mode = _job_mod_build_mode(j)
        client_mod_mode = _job_client_mod_build_mode(j)
        if j.mod_source:
            unique_mod_rts_set.add((j.mod_source, eff_rt, mod_mode))
        if j.client_mod_source and j.client_mod_source != "none":
            unique_mod_rts_set.add((j.client_mod_source, eff_rt, client_mod_mode))
        for ph in j.restart_phases:
            pmod = ph.get("mod")
            if pmod and pmod != "none":
                unique_mod_rts_set.add((pmod, eff_rt, mod_mode))
    unique_mod_rts = sorted(unique_mod_rts_set)
    linux_clots: dict[tuple[str, str, str, str | None], Path] = {}
    mod_hashes: dict[tuple[str, str], str] = {}

    linux_cpus_by_mod_rt: dict[tuple[str, str, str], set[str | None]] = {}
    for j in jobs:
        if not j.host.is_windows:
            eff_rt = j.marrow_runtime or cfg.marrow_version
            mod_mode = _job_mod_build_mode(j)
            client_mod_mode = _job_client_mod_build_mode(j)
            if j.mod_source:
                linux_cpus_by_mod_rt.setdefault((j.mod_source, eff_rt, mod_mode), set()).add(j.host.blood_cpu)
            if j.client_mod_source and j.client_mod_source != "none":
                linux_cpus_by_mod_rt.setdefault((j.client_mod_source, eff_rt, client_mod_mode), set()).add(j.host.blood_cpu)
            for ph in j.restart_phases:
                pmod = ph.get("mod")
                if pmod and pmod != "none":
                    linux_cpus_by_mod_rt.setdefault((pmod, eff_rt, mod_mode), set()).add(j.host.blood_cpu)

    for mod_str, eff_rt, bmode in unique_mod_rts:
        mp = Path(mod_str).resolve()
        if not mp.exists():
            raise FileNotFoundError(f"Mod path not found: {mp}")
        is_reg = bmode != "default"
        is_aiw = bmode == "registry-inputwrite"
        if is_reg and (not mp.is_dir() or mp.suffix == ".clot"):
            raise ValueError(f"--registry-build requires an unpacked mod source directory, not a prebuilt .clot file: {mp}")
        if (mod_str, eff_rt) not in mod_hashes:
            mod_hashes[(mod_str, eff_rt)] = compute_source_hash(mp, eff_rt, cfg.blood_version)
        sh = mod_hashes[(mod_str, eff_rt)]
        rt_arg = None if eff_rt == cfg.marrow_version else eff_rt
        for cpu in sorted(linux_cpus_by_mod_rt.get((mod_str, eff_rt, bmode), set()), key=lambda x: x or ""):
            linux_clots[(mod_str, eff_rt, bmode, cpu)] = ensure_linux_clot(
                cfg, mp, sh, target_cpu=cpu, runtime_id=rt_arg, registry_build=is_reg, allow_input_write=is_aiw
            )

    # Distribute clots, scenarios, and JARs in parallel per host
    hosts_map = {j.host.name: j.host for j in jobs}
    host_mods: dict[str, set[tuple[str, str, str]]] = {h: set() for h in hosts_map}
    host_scenarios: dict[str, set[str]] = {h: set() for h in hosts_map}
    host_jars: dict[str, set[str]] = {h: set() for h in hosts_map}
    host_configs: dict[str, set[str]] = {h: set() for h in hosts_map}
    for j in jobs:
        eff_rt = j.marrow_runtime or cfg.marrow_version
        mod_mode = _job_mod_build_mode(j)
        client_mod_mode = _job_client_mod_build_mode(j)
        if j.mod_source:
            host_mods[j.host.name].add((j.mod_source, eff_rt, mod_mode))
        if j.client_mod_source and j.client_mod_source != "none":
            host_mods[j.host.name].add((j.client_mod_source, eff_rt, client_mod_mode))
        for ph in j.restart_phases:
            pmod = ph.get("mod")
            if pmod and pmod != "none":
                host_mods[j.host.name].add((pmod, eff_rt, mod_mode))
        if j.scenario:
            host_scenarios[j.host.name].add(j.scenario)
        for _cname, csc in j.mp_clients:
            host_scenarios[j.host.name].add(csc)
        if j.agent_jar:
            host_jars[j.host.name].add(j.agent_jar)
        if j.bridge_jar:
            host_jars[j.host.name].add(j.bridge_jar)
        for pspec in j.probe_jars:
            if pspec:
                pjar, _ = _split_probe_spec(pspec)
                host_jars[j.host.name].add(pjar)
        for bj in j.bench_jars:
            if bj:
                host_jars[j.host.name].add(bj)
        for csrc, _cdest in j.mod_configs:
            host_configs[j.host.name].add(csrc)

    def sync_host(hname: str) -> None:
        host = hosts_map[hname]
        for mod_str, eff_rt, bmode in sorted(host_mods[hname]):
            mp = Path(mod_str).resolve()
            rt_arg = None if eff_rt == cfg.marrow_version else eff_rt
            is_reg = bmode != "default"
            is_aiw = bmode == "registry-inputwrite"
            remote_clot = ensure_host_clot(
                cfg,
                host,
                mp,
                mod_hashes[(mod_str, eff_rt)],
                linux_clots.get((mod_str, eff_rt, bmode, host.blood_cpu)),
                runtime_id=rt_arg,
                registry_build=is_reg,
                allow_input_write=is_aiw,
            )
            clot_by_host[(hname, mod_str, eff_rt, bmode)] = remote_clot
        for sc_str in sorted(host_scenarios[hname]):
            sp = Path(sc_str).resolve()
            if not sp.exists():
                raise FileNotFoundError(f"Scenario file not found: {sp}")
            sc_hash = hashlib.sha256(sp.read_bytes()).hexdigest()[:12]
            if not host.is_windows:
                if host.transport == "local":
                    scenario_by_host[(hname, sc_str)] = str(sp)
                else:
                    dst = f"{host.resolved_fleet_root}/cache/scenarios/{sp.stem}-{sc_hash}{sp.suffix}"
                    push_file(host, sp, dst)
                    scenario_by_host[(hname, sc_str)] = dst
            else:
                dst = f"{host.fleet_root}\\cache\\scenarios\\{sp.stem}-{sc_hash}{sp.suffix}"
                push_file(host, sp, dst)
                scenario_by_host[(hname, sc_str)] = dst
        for jar_str in sorted(host_jars[hname]):
            jp = Path(jar_str).resolve()
            if not jp.is_file():
                raise FileNotFoundError(f"JAR file not found: {jp}")
            jhash = hashlib.sha256(jp.read_bytes()).hexdigest()[:16]
            cached_name = f"{jp.stem}-{jhash}{jp.suffix}"
            if not host.is_windows:
                if host.transport == "local":
                    jar_by_host[(hname, jar_str)] = str(jp)
                else:
                    dst = f"{host.resolved_fleet_root}/cache/jars/{cached_name}"
                    chk = run_linux(host, f"test -s {shlex.quote(dst)}")
                    if not chk.ok():
                        log(f"[{host.name}] pushing JAR {cached_name}...")
                        push_file(host, jp, dst)
                    jar_by_host[(hname, jar_str)] = dst
            else:
                dst = f"{host.fleet_root}\\cache\\jars\\{cached_name}"
                chk = run_windows_ps(host, f"if ((Test-Path '{dst}') -and ((Get-Item '{dst}').Length -gt 0)) {{ exit 0 }} else {{ exit 1 }}")
                if not chk.ok():
                    log(f"[{host.name}] pushing JAR {cached_name}...")
                    push_file(host, jp, dst)
                jar_by_host[(hname, jar_str)] = dst
        for cfg_str in sorted(host_configs[hname]):
            cp = Path(cfg_str).resolve()
            if not cp.is_file():
                raise FileNotFoundError(f"Mod config file not found: {cp}")
            chash = hashlib.sha256(cp.read_bytes()).hexdigest()[:16]
            cached_name = f"{cp.stem}-{chash}{cp.suffix}"
            if not host.is_windows:
                if host.transport == "local":
                    config_by_host[(hname, cfg_str)] = str(cp)
                else:
                    dst = f"{host.resolved_fleet_root}/cache/configs/{cached_name}"
                    chk = run_linux(host, f"test -s {shlex.quote(dst)}")
                    if not chk.ok():
                        push_file(host, cp, dst)
                    config_by_host[(hname, cfg_str)] = dst
            else:
                dst = f"{host.fleet_root}\\cache\\configs\\{cached_name}"
                chk = run_windows_ps(host, f"if ((Test-Path '{dst}') -and ((Get-Item '{dst}').Length -gt 0)) {{ exit 0 }} else {{ exit 1 }}")
                if not chk.ok():
                    push_file(host, cp, dst)
                config_by_host[(hname, cfg_str)] = dst

    with ThreadPoolExecutor(max_workers=max(1, len(hosts_map))) as ex:
        futs = [ex.submit(sync_host, hn) for hn in hosts_map]
        for f in futs:
            f.result()

    return clot_by_host, scenario_by_host, jar_by_host, config_by_host


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------

def cmd_bootstrap(cfg: FleetConfig, args: argparse.Namespace) -> int:
    hosts = cfg.select_hosts(args.hosts)
    log(f"==> Bootstrapping marrow-fleet (marrow {cfg.marrow_version}, blood {cfg.blood_version}, MC {cfg.mc_version}) on: {', '.join(h.name for h in hosts)}")
    srv_info = resolve_server_jar_info(cfg.mc_version)

    def setup_one(host: HostConfig) -> None:
        # Install runtimes & caches BEFORE updating host.env/host.json so concurrent
        # fleet jobs never see a half-installed runtime during a live version bump.
        if not host.is_windows:
            install_linux_marrow_runtime(cfg, host)
        else:
            install_windows_runtimes(cfg, host)
        ensure_server_jar(cfg, host, srv_info)
        if not args.skip_mc_cache:
            sync_mc_client_cache(cfg, host)
        log(f"[{host.name}] Deploying host scripts & configs...")
        deploy_host_scripts(cfg, host)
        if not args.skip_timers:
            install_cleanup_schedule(cfg, host)

    errors = []
    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        futs = {ex.submit(setup_one, h): h for h in hosts}
        for fut, host in futs.items():
            try:
                fut.result()
            except Exception as exc:
                errors.append((host.name, str(exc)))
                log(f"[{host.name}] ERROR: {exc}")

    if errors:
        log("\nBootstrap finished with errors:")
        for hn, err in errors:
            log(f"  - {hn}: {err}")
        return 1
    log("\n==> Bootstrap complete. Running doctor check...")
    return cmd_doctor(cfg, args)


def cmd_doctor(cfg: FleetConfig, args: argparse.Namespace) -> int:
    hosts = cfg.select_hosts(args.hosts)

    def check_one(host: HostConfig) -> tuple[str, dict[str, Any]]:
        if not host.is_windows:
            res = run_linux(host, f"{shlex.quote(host.resolved_fleet_root)}/bin/fleet-host.sh doctor", timeout=30)
        else:
            res = run_windows_ps(host, f"& '{host.fleet_root}\\bin\\fleet-host.ps1' doctor -FleetRoot '{host.fleet_root}'", timeout=30)
        if not res.ok():
            return host.name, {"ok": False, "error": (res.stderr or res.stdout).strip()}
        return host.name, _extract_last_json(res.stdout)

    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        for hn, data in ex.map(check_one, hosts):
            results[hn] = data

    if getattr(args, "json", False):
        print(json.dumps(results, indent=2))
    else:
        print(f"\n{'HOST':<6} {'OS':<8} {'STATUS':<6} {'MARROW':<16} {'JAVA':<10} {'SRV':<4} {'CLI':<4} {'FREE':<9} LABEL")
        print("-" * 100)
        for h in hosts:
            d = results[h.name]
            ok = "OK" if d.get("ok") else "FAIL"
            mver = (d.get("marrow_bin") or {}).get("version") or "MISSING"
            j_ok = "OK" if (d.get("java") or {}).get("exists") else "MISS"
            s_ok = "OK" if (d.get("server_jar") or {}).get("exists") else "MISS"
            c_ok = "OK" if (d.get("prism_meta") or {}).get("exists") else "MISS"
            free = f"{d.get('disk_free_gb', '?')} GiB"
            print(f"{h.name:<6} {h.os_name:<8} {ok:<6} {mver[:16]:<16} {j_ok:<10} {s_ok:<4} {c_ok:<4} {free:<9} {h.label}")
            if not d.get("ok") and d.get("error"):
                print(f"       error: {d['error']}")
            if h.is_windows and not (d.get("clang") or {}).get("exists"):
                print(f"       note: clang.exe not found yet on Windows host '{h.name}' (needed only when compiling Blood mods on Windows)")
    return 0 if all(results[h.name].get("ok") for h in hosts) else 1


def cmd_status(cfg: FleetConfig, args: argparse.Namespace) -> int:
    hosts = cfg.select_hosts(args.hosts)

    def poll_one(host: HostConfig) -> tuple[str, dict[str, Any]]:
        if not host.is_windows:
            res = run_linux(host, f"{shlex.quote(host.resolved_fleet_root)}/bin/fleet-host.sh status", timeout=30)
        else:
            res = run_windows_ps(host, f"& '{host.fleet_root}\\bin\\fleet-host.ps1' status -FleetRoot '{host.fleet_root}'", timeout=30)
        if not res.ok():
            return host.name, {"error": (res.stderr or res.stdout).strip()}
        return host.name, _extract_last_json(res.stdout)

    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        for hn, data in ex.map(poll_one, hosts):
            results[hn] = data

    if getattr(args, "json", False):
        print(json.dumps(results, indent=2))
        return 0

    print(f"\n{'HOST':<6} {'ACTIVE SLOTS':<18} {'RUNS':<6} {'RUNS MB':<10} {'CACHE MB':<10} {'MC MB':<10} {'DISK FREE':<10} ROOT")
    print("-" * 105)
    for h in hosts:
        d = results[h.name]
        if "error" in d:
            print(f"{h.name:<6} ERROR: {d['error']}")
            continue
        active = d.get("active_slots", [])
        active_str = ",".join(s["slot"] for s in active) if active else "idle"
        print(
            f"{h.name:<6} {active_str[:18]:<18} {d.get('run_count', 0):<6} "
            f"{d.get('runs_mb', 0):<10} {d.get('cache_mb', 0):<10} "
            f"{d.get('mc_cache_mb', 0):<10} {str(d.get('disk_free_gb', '?')) + ' GiB':<10} {d.get('fleet_root', '')}"
        )
    return 0


def cmd_build_runtime(cfg: FleetConfig, args: argparse.Namespace) -> int:
    hosts = cfg.select_hosts(args.hosts)
    rt_id = build_and_install_runtime(
        cfg,
        hosts,
        ref=args.ref,
        repo=args.repo,
        force=args.force,
    )
    print(f"\n==> Marrow runtime ready on {', '.join(h.name for h in hosts)}: {rt_id}")
    print(f"    Use with: marrow-fleet run --marrow-runtime {rt_id} ...")
    return 0


def cmd_install_runtime(cfg: FleetConfig, args: argparse.Namespace) -> int:
    import re
    ver = args.version.strip().lstrip("v")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}(?:-[A-Za-z0-9._-]+)?", ver):
        raise ValueError(f"Invalid Marrow release version '{args.version}' (expected semver like 0.3.25)")
    hosts = cfg.select_hosts(args.hosts)

    def _inst_one(host: HostConfig) -> None:
        if host.is_windows:
            install_windows_runtimes(cfg, host, version=ver)
        else:
            install_linux_marrow_runtime(cfg, host, version=ver)

    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        futs = [ex.submit(_inst_one, h) for h in hosts]
        for f in futs:
            f.result()

    print(f"\n==> Marrow release {ver} installed side-by-side on {', '.join(h.name for h in hosts)} (default remains {cfg.marrow_version})")
    print(f"    Use with: marrow-fleet run --marrow-runtime {ver} ...")
    return 0


def cmd_runtimes(cfg: FleetConfig, args: argparse.Namespace) -> int:
    hosts = cfg.select_hosts(args.hosts)
    data = list_host_runtimes(cfg, hosts)
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2))
        return 0
    print(f"\n{'HOST':<6} {'RUNTIME ID':<22} {'READY':<6} {'COMMIT':<12} BUILT AT")
    print("-" * 75)
    for h in hosts:
        for item in data.get(h.name, []):
            pin = " (default)" if item["id"] == cfg.marrow_version else ""
            print(
                f"{h.name:<6} {(item['id'] + pin):<22} {'OK' if item['ready'] else 'MISS':<6} "
                f"{(item.get('commit') or '-'):<12} {item.get('built_at') or '-'}"
            )
    return 0


def cmd_maintain(cfg: FleetConfig, args: argparse.Namespace) -> int:
    hosts = cfg.select_hosts(args.hosts)

    def maintain_one(host: HostConfig) -> tuple[str, dict[str, Any]]:
        if args.sync_scripts:
            deploy_host_scripts(cfg, host)
        if args.install_timers:
            install_cleanup_schedule(cfg, host)
        if not host.is_windows:
            extra = "--dry-run" if args.dry_run else ""
            res = run_linux(host, f"{shlex.quote(host.resolved_fleet_root)}/bin/fleet-host.sh prune --json {extra}", timeout=120)
        else:
            extra = "-DryRun" if args.dry_run else ""
            res = run_windows_ps(host, f"& '{host.fleet_root}\\bin\\fleet-host.ps1' prune -FleetRoot '{host.fleet_root}' {extra}", timeout=120)
        if not res.ok():
            return host.name, {"ok": False, "error": (res.stderr or res.stdout).strip()}
        return host.name, _extract_last_json(res.stdout)

    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        for hn, data in ex.map(maintain_one, hosts):
            results[hn] = data

    for h in hosts:
        d = results[h.name]
        if d.get("ok"):
            rt_part = f" runtimes={d.get('removed_runtimes', 0)}" if "removed_runtimes" in d else ""
            print(
                f"[{h.name}] pruned runs={d['removed_runs']} tmp={d['removed_tmp']} cache={d['removed_cache']}{rt_part} "
                f"freed={d['freed_mb']}MiB remaining_runs={d['remaining_runs']} ({d['runs_mb']}MiB)"
            )
        else:
            print(f"[{h.name}] ERROR: {d.get('error')}")
    return 0 if all(results[h.name].get("ok") for h in hosts) else 1


def _make_batch_id(out_root: Path) -> str:
    """Return a collision-proof UTC batch ID even for concurrent CLI runs in the same second."""
    base = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    while True:
        cand = f"{base}-{secrets.token_hex(3)}"
        if not (out_root / cand).exists():
            return cand


def _make_job_id(prefix: str, ts_short: str, suffix: str = "", *, seen: set[str] | None = None) -> str:
    """Return a collision-proof job/run ID with a per-job CSPRNG suffix."""
    while True:
        cand = f"{prefix}-{ts_short}-{secrets.token_hex(4)}{suffix}"
        if seen is None or cand not in seen:
            if seen is not None:
                seen.add(cand)
            return cand


def _run_job_batch(
    cfg: FleetConfig,
    jobs: list[FleetJob],
    *,
    schedule: str,
    max_concurrency: int | None,
    host_cpu_override: int | None,
    host_gpu_override: int | None,
    out_root: Path,
) -> int:
    batch_id = _make_batch_id(out_root)
    batch_dir = out_root / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)

    log(f"==> Preparing artifacts for {len(jobs)} job(s) across {sorted({j.host.name for j in jobs})} (schedule={schedule})...")
    clot_by_host, scenario_by_host, jar_by_host, config_by_host = prepare_artifacts_for_jobs(cfg, jobs)

    def on_start(job: FleetJob, q_wait: float) -> None:
        q_note = f" (queued {q_wait}s)" if q_wait >= 0.5 else ""
        log(f"[start] {job.host.name}/{job.job_id} kind={job.kind} pool={job.pool} render={job.render}{q_note}")

    def on_done(out: JobOutcome) -> None:
        status = "PASS" if out.ok else "FAIL"
        extra = ""
        if out.job.kind == "client":
            shots = out.result.get("screenshots", [])
            extra = f" shots={len(shots)}"
        elif out.job.kind == "server":
            extra = f" ready={out.result.get('ready_sec', '?')}s port={out.result.get('port', '?')}"
        elif out.job.kind == "multiplayer":
            cl = out.result.get("clients", {})
            extra = f" clients={len(cl)} port={out.result.get('port', '?')}"
        elif out.job.kind == "bench":
            extra = f" ms={out.result.get('elapsed_ms', '?')} rc={out.result.get('exit_code', '?')}"
        err = f" err={out.error}" if out.error else ""
        log(f"[{status}]  {out.job.host.name}/{out.job.job_id} ({out.elapsed_sec}s, wait={out.queue_wait_sec}s){extra}{err}")

    outcomes = execute_jobs(
        jobs,
        lambda j: run_single_job(cfg, j, batch_dir, clot_by_host, scenario_by_host, jar_by_host, config_by_host),
        schedule=schedule,
        max_concurrency=max_concurrency,
        host_cpu_override=host_cpu_override,
        host_gpu_override=host_gpu_override,
        on_start=on_start,
        on_done=on_done,
    )

    summary = {
        "batch_id": batch_id,
        "schedule": schedule,
        "total": len(outcomes),
        "passed": sum(1 for o in outcomes if o.ok),
        "failed": sum(1 for o in outcomes if not o.ok),
        "results": [
            {
                "job_id": o.job.job_id,
                "host": o.job.host.name,
                "os": o.job.host.os_name,
                "kind": o.job.kind,
                "pool": o.job.pool,
                "round": o.job.round_index,
                "marrow_runtime": o.job.marrow_runtime or cfg.marrow_version,
                "render": o.job.render,
                "ok": o.ok,
                "elapsed_sec": o.elapsed_sec,
                "queue_wait_sec": o.queue_wait_sec,
                "local_out_dir": o.local_out_dir,
                "error": o.error,
                "host_result": o.result,
            }
            for o in outcomes
        ],
    }
    (batch_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print(f"\n==> Batch {batch_id}: {summary['passed']}/{summary['total']} passed | Artifacts: {batch_dir}")
    print(f"{'HOST':<6} {'JOB ID':<42} {'KIND':<11} {'STATUS':<6} {'TIME':<8} {'WAIT':<8} DETAILS")
    print("-" * 116)
    for o in outcomes:
        st = "PASS" if o.ok else "FAIL"
        det = o.error or (
            f"shots={o.result.get('screenshots', [])}" if o.job.kind == "client"
            else f"ready={o.result.get('ready_sec')}s port={o.result.get('port')}" if o.job.kind == "server"
            else f"clients={list(o.result.get('clients', {}).keys())} port={o.result.get('port')}" if o.job.kind == "multiplayer"
            else f"ms={o.result.get('elapsed_ms')} rc={o.result.get('exit_code')}" if o.job.kind == "bench"
            else f"rc={o.result.get('exit_code')}"
        )
        print(f"{o.job.host.name:<6} {o.job.job_id:<42} {o.job.kind:<11} {st:<6} {str(o.elapsed_sec)+'s':<8} {str(o.queue_wait_sec)+'s':<8} {det}")
    return 0 if summary["failed"] == 0 else 1


def _expand_rounds(jobs: list[FleetJob], rounds: int, interleave: str) -> list[FleetJob]:
    """Expand jobs across N rounds with ABBA (alternating reverse) or ABC ordering per host."""
    if rounds <= 1:
        return jobs
    from dataclasses import replace

    # Group base jobs per host in their original arm order so each host interleaves its arms cleanly.
    hosts_order: list[str] = []
    by_host: dict[str, list[FleetJob]] = {}
    for j in jobs:
        if j.host.name not in by_host:
            hosts_order.append(j.host.name)
            by_host[j.host.name] = []
        by_host[j.host.name].append(j)

    expanded: list[FleetJob] = []
    for r in range(1, rounds + 1):
        rev = (interleave == "abba") and (r % 2 == 0)
        for hname in hosts_order:
            seq = list(reversed(by_host[hname])) if rev else list(by_host[hname])
            for j in seq:
                expanded.append(replace(j, job_id=f"{j.job_id}-r{r}", round_index=r))
    return expanded


def _require_mojang_eula(accepted: bool, context: str) -> None:
    if not accepted:
        raise ValueError(
            f"{context} launches a Minecraft dedicated server and requires accepting Mojang's Minecraft EULA "
            "(https://aka.ms/MinecraftEULA).\n"
            "Pass --accept-mojang-eula, set MARROW_FLEET_ACCEPT_EULA=1, or set "
            "\"accept_mojang_eula\": true in fleet.json."
        )


def _default_smoke_scenario() -> str:
    for cand in (
        REPO_ROOT / "examples/scenarios/render-smoke.json.txt",
        FLEET_DIR / "scenarios/render-smoke.json.txt",
    ):
        if cand.is_file():
            return str(cand)
    return str(REPO_ROOT / "examples/scenarios/render-smoke.json.txt")


def cmd_init(args: argparse.Namespace) -> int:
    """Auto-detect local environment and generate a single-host fleet.json."""
    import platform
    import socket

    out_path = Path(os.path.expanduser(args.output)).resolve()
    if out_path.exists() and not args.force and not args.dry_run:
        raise FileExistsError(f"{out_path} already exists (pass --force to overwrite)")

    is_win = platform.system().lower().startswith("win")
    host_name = args.host_name or "local"
    hostname = socket.gethostname()
    cpu_count = os.cpu_count() or 4
    max_cpu = max(1, min(4, cpu_count // 2))

    # Detect Java 25
    java_bin = shutil.which("java") or ("java.exe" if is_win else "/usr/bin/java")
    if not is_win:
        for cand in sorted(Path.home().glob(".jdks/jdk-25*/bin/java"), reverse=True):
            if cand.is_file():
                java_bin = str(cand).replace(str(Path.home()), "~")
                break

    # Detect Blood
    blood_cand = Path.home() / ".blood/bin" / ("blood.exe" if is_win else "blood")
    blood_bin: str | None = (
        str(blood_cand).replace(str(Path.home()), "~")
        if blood_cand.is_file()
        else shutil.which("blood")
    )

    # Detect PrismLauncher
    prism_candidates = (
        [
            Path(os.environ.get("APPDATA", "")) / "PrismLauncher",
            Path.home() / "AppData/Roaming/PrismLauncher",
        ]
        if is_win
        else [
            Path.home() / ".var/app/org.prismlauncher.PrismLauncher/data/PrismLauncher",
            Path.home() / ".local/share/PrismLauncher",
        ]
    )
    prism_dir = str(prism_candidates[0]).replace(str(Path.home()), "~") if not is_win else str(prism_candidates[0])
    for cand in prism_candidates:
        if (cand / "meta").is_dir():
            prism_dir = str(cand).replace(str(Path.home()), "~") if not is_win else str(cand)
            break

    marrow_ver = args.marrow_version
    blood_ver = args.blood_version
    mc_ver = args.mc_version
    fleet_root = (
        str(Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "marrow-fleet")
        if is_win
        else "~/.local/share/marrow-fleet"
    )
    marrow_rt = (
        f"{fleet_root}\\runtime\\{marrow_ver}"
        if is_win
        else f"~/.local/share/marrow/runtimes/{marrow_ver}"
    )

    doc = {
        "schema_version": 1,
        "accept_mojang_eula": bool(args.accept_mojang_eula),
        "marrow_version": marrow_ver,
        "blood_version": blood_ver,
        "mc_version": mc_ver,
        "retention": {
            "retention_days": 7,
            "max_runs": 50,
            "max_runs_gb": 10,
            "tmp_max_age_hours": 4,
            "cache_retention_days": 14,
            "max_cache_gb": 5,
            "runtime_retention_days": 14,
            "max_custom_runtimes": 5,
            "log_max_bytes": 5242880,
        },
        "defaults": {
            "schedule": "parallel",
            "timeout_sec": 180,
            "queue_timeout_sec": 900,
            "render": "auto",
            "server_xmx": "2G",
            "fuzz_runs": 40,
            "fuzz_steps": 40,
            "fuzz_fault_rate": 0.1,
        },
        "hosts": {
            host_name: {
                "label": f"{hostname} ({platform.system()} {platform.machine()})",
                "ip": "127.0.0.1",
                "os": "windows" if is_win else "linux",
                "arch": "x86_64",
                "transport": "local",
                "ssh_host": None,
                "fleet_root": fleet_root,
                "marrow_runtime_dir": marrow_rt,
                "prism_dir": prism_dir,
                "java_bin": java_bin,
                "blood_bin": blood_bin,
                "blood_toolchain": blood_ver if blood_bin else None,
                "can_compile": bool(blood_bin),
                "max_parallel_cpu": max_cpu,
                "max_parallel_gpu": 1,
                "default_vk_icd": None if is_win else "radeon,intel,nvidia,lvp",
                "gpu_vk_icd": None if is_win else "nvidia,radeon,intel",
                "default_render": "headless",
                "max_runs_gb": 10,
                "enabled": True,
            }
        },
    }
    rendered = json.dumps(doc, indent=2) + "\n"
    if args.dry_run:
        print(rendered)
        return 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")
    print(f"Wrote {out_path}")
    if not args.accept_mojang_eula:
        print(
            "Note: accept_mojang_eula is false. Before running server/multiplayer tests, review "
            "https://aka.ms/MinecraftEULA and either set \"accept_mojang_eula\": true or pass --accept-mojang-eula."
        )
    print(f"Next steps:\n  marrow-fleet --config {out_path} bootstrap\n  marrow-fleet --config {out_path} doctor")
    return 0


def _parse_max_fps(raw: Any, context: str = "--max-fps") -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{context} must be an integer in 10..=260 or 'unlimited', got boolean {raw!r}")
    if isinstance(raw, str):
        s = raw.strip().lower()
        if not s:
            return None
        if s == "unlimited":
            return 260
        try:
            val = int(s)
        except ValueError as exc:
            raise ValueError(f"{context} must be an integer in 10..=260 or 'unlimited', got {raw!r}") from exc
    elif isinstance(raw, int):
        val = raw
    else:
        raise ValueError(f"{context} must be an integer in 10..=260 or 'unlimited', got {raw!r}")
    if val < 10 or val > 260:
        raise ValueError(f"{context} must be in 10..=260 (260 = unlimited), got {val}")
    return val


def _scenario_max_fps(scenario_path: str | None) -> int | None:
    if not scenario_path:
        return None
    try:
        obj = json.loads(Path(scenario_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    opts = obj.get("options") if isinstance(obj, dict) else None
    if not isinstance(opts, dict):
        return None
    val = opts.get("maxFps")
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


def _compute_gpu_exclusive(
    *,
    kind: str,
    render: str,
    max_fps: int | None,
    scenario: str | None,
    probe_jars: list[str],
    rounds: int,
    force_exclusive: bool,
) -> bool:
    if force_exclusive:
        return True
    if kind != "client":
        return True
    if render != "headless":
        return True
    if probe_jars or rounds > 1:
        return True
    eff_fps = max_fps if max_fps is not None else _scenario_max_fps(scenario)
    if eff_fps is None or eff_fps > 120:
        return True
    return False


def _validate_external_server(raw: Any, context: str = "--external-server") -> str | None:
    if raw is None or raw == "":
        return None
    s = str(raw).strip()
    if not s or any(ch.isspace() for ch in s):
        raise ValueError(f"{context} must be host:port, got {raw!r}")
    if s.startswith("["):
        end = s.find("]")
        if end <= 1 or end + 1 >= len(s) or s[end + 1] != ":":
            raise ValueError(f"{context} IPv6 address must be [host]:port, got {raw!r}")
        host, port_s = s[1:end], s[end + 2:]
    else:
        if ":" not in s:
            raise ValueError(f"{context} must be host:port, got {raw!r}")
        host, port_s = s.rsplit(":", 1)
    if not host:
        raise ValueError(f"{context} host cannot be empty: {raw!r}")
    try:
        port = int(port_s)
    except ValueError as exc:
        raise ValueError(f"{context} port must be an integer 1..65535, got {raw!r}") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{context} port must be in 1..65535, got {port}")
    return s


def cmd_run(cfg: FleetConfig, args: argparse.Namespace) -> int:
    hosts = cfg.select_hosts(args.hosts)
    eula_ok = bool(cfg.accept_mojang_eula or getattr(args, "accept_mojang_eula", False))
    runtime_id = args.marrow_runtime
    if args.marrow_ref or args.marrow_repo:
        runtime_id = build_and_install_runtime(
            cfg,
            hosts,
            ref=args.marrow_ref,
            repo=args.marrow_repo,
            force=False,
        )
    kinds = [
        ("bench" if k.strip() == "java" else "multiplayer" if k.strip() == "mp" else k.strip())
        for k in args.kind.split(",")
        if k.strip()
    ]
    if "all" in kinds:
        kinds = ["server", "client", "fuzz"]

    if args.allow_input_write and not args.registry_build:
        raise ValueError("--allow-input-write requires --registry-build")
    if args.client_allow_input_write:
        if not args.registry_build:
            raise ValueError("--client-allow-input-write requires --registry-build")
        if "multiplayer" not in kinds or not args.client_mod or args.client_mod.strip().lower() == "none":
            raise ValueError(
                "--client-allow-input-write requires --kind multiplayer with a separate --client-mod <source-dir>"
            )

    if args.sound_test and not ({"client", "multiplayer"} & set(kinds)):
        raise ValueError("--sound-test requires --kind client or --kind multiplayer")
    parsed_max_fps = _parse_max_fps(args.max_fps, "--max-fps")
    if parsed_max_fps is not None and not ({"client", "multiplayer"} & set(kinds)):
        raise ValueError("--max-fps requires --kind client or --kind multiplayer")
    has_custom_server_opts = bool(
        args.server_bin
        or args.server_arg
        or args.server_env
        or args.server_ready_pattern
        or (args.server_stop_mode and args.server_stop_mode != "stdin")
        or args.server_rcon_password
    )
    if has_custom_server_opts and "multiplayer" not in kinds:
        raise ValueError("--server-bin / --server-arg / --server-env / --server-ready-pattern / --server-stop-mode / --server-rcon-password require --kind multiplayer")
    parsed_external_server = _validate_external_server(args.external_server, "--external-server")
    if parsed_external_server and "multiplayer" not in kinds:
        raise ValueError("--external-server requires --kind multiplayer")
    if parsed_external_server and (
        has_custom_server_opts
        or args.vanilla_server
        or args.no_agent
        or args.op_clients
        or (args.server_cmd or [])
        or (args.server_expect_log or [])
        or (args.server_forbid_log or [])
    ):
        raise ValueError("--external-server cannot be combined with local server options (--server-bin, --vanilla-server, --server-cmd, --op-clients, --server-expect-log, --server-forbid-log)")
    if args.server_arg and not args.server_bin:
        raise ValueError("--server-arg requires --server-bin")
    for se in (args.server_env or []):
        if "=" not in se:
            raise ValueError(f"invalid --server-env (expected KEY=VAL): {se!r}")

    scenarios = args.scenario or [_default_smoke_scenario()]
    mods: list[str | None] = args.mod if args.mod else [None]
    parsed_mod_configs = [_parse_mod_config_spec(mc) for mc in (args.mod_config or [])]
    parsed_mp_clients = [_parse_client_spec(c) for c in (args.client or [])]
    jobs: list[FleetJob] = []
    seen_job_ids: set[str] = set()
    ts_short = time.strftime("%H%M%S", time.gmtime())

    for mod_src in mods:
        mod_tag = Path(mod_src).stem if mod_src else "vanilla"
        for host in hosts:
            for kind in kinds:
                if kind == "client":
                    for sc in scenarios:
                        sc_tag = Path(sc).stem.split(".")[0]
                        eff_render = host.default_render if args.render == "auto" else args.render
                        pool = "cpu" if eff_render == "software" else "gpu"
                        for idx in range(1, args.instances + 1):
                            suf = f"-i{idx}" if args.instances > 1 else ""
                            jobs.append(
                                FleetJob(
                                    job_id=_make_job_id(f"{mod_tag}-{sc_tag}", ts_short, suf, seen=seen_job_ids),
                                    host=host,
                                    kind="client",
                                    pool=pool,
                                    mod_source=mod_src,
                                    registry_build=bool(args.registry_build),
                                    allow_input_write=bool(args.allow_input_write),
                                    sound_test=bool(args.sound_test),
                                    max_fps=parsed_max_fps,
                                    gpu_exclusive=_compute_gpu_exclusive(
                                        kind="client",
                                        render=eff_render,
                                        max_fps=parsed_max_fps,
                                        scenario=sc,
                                        probe_jars=args.probe_jar or [],
                                        rounds=args.rounds,
                                        force_exclusive=bool(args.gpu_exclusive),
                                    ),
                                    scenario=sc,
                                    render=eff_render,
                                    timeout_sec=args.timeout,
                                    expect_logs=args.expect_log or [],
                                    forbid_logs=args.forbid_log or [],
                                    expect_shots=args.expect_shot or [],
                                    regex_logs=args.regex,
                                    jvm_args=args.jvm_arg or [],
                                    agent_jar=args.agent_jar,
                                    bridge_jar=args.bridge_jar,
                                    probe_jars=args.probe_jar or [],
                                    mod_configs=parsed_mod_configs,
                                    marrow_runtime=runtime_id,
                                    instance_index=idx,
                                )
                            )
                elif kind == "server":
                    _require_mojang_eula(eula_ok, "--kind server")
                    r_phases = _build_restart_phases(
                        restart=bool(args.restart),
                        restart_hard=bool(args.restart_hard),
                        restart_cmds=args.restart_cmd,
                        restart_expect_logs=args.restart_expect_log,
                        restart_forbid_logs=args.restart_forbid_log,
                        restart_mod=args.restart_mod,
                    )
                    for idx in range(1, args.instances + 1):
                        suf = f"-i{idx}" if args.instances > 1 else ""
                        jobs.append(
                            FleetJob(
                                job_id=_make_job_id(f"{mod_tag}-srv", ts_short, suf, seen=seen_job_ids),
                                host=host,
                                kind="server",
                                pool="cpu",
                                mod_source=mod_src,
                                registry_build=bool(args.registry_build),
                                allow_input_write=bool(args.allow_input_write),
                                timeout_sec=args.timeout,
                                expect_logs=args.expect_log or [],
                                forbid_logs=args.forbid_log or [],
                                regex_logs=args.regex,
                                server_cmds=args.server_cmd or [],
                                stage1_expect_logs=args.stage1_expect_log or [],
                                stage1_forbid_logs=args.stage1_forbid_log or [],
                                restart_phases=r_phases,
                                server_xmx=args.server_xmx,
                                level_type=args.level_type,
                                level_seed=args.level_seed,
                                jvm_args=args.jvm_arg or [],
                                cmd_delay_sec=args.cmd_delay,
                                post_cmd_wait_sec=args.post_cmd_wait,
                                stop_timeout_sec=args.stop_timeout,
                                agent_jar=args.agent_jar,
                                bridge_jar=args.bridge_jar,
                                probe_jars=args.probe_jar or [],
                                mod_configs=parsed_mod_configs,
                                marrow_runtime=runtime_id,
                                accept_eula=eula_ok,
                                instance_index=idx,
                            )
                        )
                elif kind == "bench":
                    bench_jars = args.bench_jar or []
                    if not args.main_class and not bench_jars:
                        raise ValueError("bench/java mode requires --main-class <fqcn> or --bench-jar <jar>")
                    btag = (args.main_class.rsplit(".", 1)[-1] if args.main_class else Path(bench_jars[0]).stem)
                    for idx in range(1, args.instances + 1):
                        suf = f"-i{idx}" if args.instances > 1 else ""
                        jobs.append(
                            FleetJob(
                                job_id=_make_job_id(f"{btag}-bench", ts_short, suf, seen=seen_job_ids),
                                host=host,
                                kind="bench",
                                pool="cpu",
                                mod_source=mod_src,
                                registry_build=bool(args.registry_build),
                                allow_input_write=bool(args.allow_input_write),
                                timeout_sec=args.timeout,
                                expect_logs=args.expect_log or [],
                                forbid_logs=args.forbid_log or [],
                                regex_logs=args.regex,
                                server_xmx=args.server_xmx,
                                jvm_args=args.jvm_arg or [],
                                agent_jar=args.agent_jar,
                                bridge_jar=args.bridge_jar,
                                probe_jars=args.probe_jar or [],
                                mod_configs=parsed_mod_configs,
                                marrow_runtime=runtime_id,
                                bench_jars=bench_jars,
                                main_class=args.main_class,
                                bench_args=args.bench_arg or [],
                                use_agent=not args.no_agent,
                                instance_index=idx,
                            )
                        )
                elif kind == "multiplayer":
                    _require_mojang_eula(eula_ok, "--kind multiplayer")
                    if not parsed_mp_clients:
                        raise ValueError("multiplayer mode requires at least one --client NAME=SCENARIO")
                    mp_use_agent = not (args.vanilla_server or args.no_agent)
                    if not mp_use_agent and mod_src:
                        raise ValueError("--vanilla-server/--no-agent in multiplayer mode cannot be combined with --mod")
                    if parsed_external_server and mod_src:
                        raise ValueError("--external-server in multiplayer mode cannot be combined with server --mod; use --client-mod for client mods")
                    eff_server_bin: str | None = None
                    if args.server_bin:
                        if mod_src:
                            raise ValueError("--server-bin in multiplayer mode cannot be combined with server --mod; use --client-mod for client mods")
                        if host.transport == "local":
                            sb_path = Path(os.path.expanduser(args.server_bin)).resolve()
                            if not sb_path.is_file():
                                raise FileNotFoundError(f"missing --server-bin: {sb_path}")
                            eff_server_bin = str(sb_path)
                        else:
                            eff_server_bin = args.server_bin
                    raw_cmod = args.client_mod
                    client_mod_src: str | None = None
                    if raw_cmod is not None:
                        client_mod_src = "none" if raw_cmod.strip().lower() == "none" else str(Path(os.path.expanduser(raw_cmod)).resolve())
                    eff_render = host.default_render if args.render == "auto" else args.render
                    pool = "cpu" if eff_render == "software" else "gpu"
                    for idx in range(1, args.instances + 1):
                        suf = f"-i{idx}" if args.instances > 1 else ""
                        jobs.append(
                            FleetJob(
                                job_id=_make_job_id(f"{mod_tag}-mp", ts_short, suf, seen=seen_job_ids),
                                host=host,
                                kind="multiplayer",
                                pool=pool,
                                mod_source=mod_src,
                                client_mod_source=client_mod_src,
                                registry_build=bool(args.registry_build),
                                allow_input_write=bool(args.allow_input_write),
                                client_allow_input_write=bool(args.client_allow_input_write),
                                sound_test=bool(args.sound_test),
                                max_fps=parsed_max_fps,
                                gpu_exclusive=True,
                                render=eff_render,
                                timeout_sec=args.timeout,
                                expect_logs=args.expect_log or [],
                                forbid_logs=args.forbid_log or [],
                                regex_logs=args.regex,
                                server_cmds=args.server_cmd or [],
                                server_xmx=args.server_xmx,
                                client_xmx=args.client_xmx,
                                mp_clients=parsed_mp_clients,
                                mp_width=args.mp_width,
                                mp_height=args.mp_height,
                                op_clients=bool(args.op_clients),
                                server_expect_logs=args.server_expect_log or [],
                                server_forbid_logs=args.server_forbid_log or [],
                                server_bin=eff_server_bin,
                                server_args=list(args.server_arg or []),
                                server_env=list(args.server_env or []),
                                server_ready_pattern=args.server_ready_pattern,
                                server_stop_mode=args.server_stop_mode or "stdin",
                                server_rcon_password=args.server_rcon_password,
                                external_server=parsed_external_server,
                                level_type=args.level_type,
                                level_seed=args.level_seed,
                                jvm_args=args.jvm_arg or [],
                                cmd_delay_sec=args.cmd_delay,
                                post_cmd_wait_sec=args.post_cmd_wait,
                                stop_timeout_sec=args.stop_timeout,
                                agent_jar=args.agent_jar,
                                bridge_jar=args.bridge_jar,
                                probe_jars=args.probe_jar or [],
                                mod_configs=parsed_mod_configs,
                                marrow_runtime=runtime_id,
                                use_agent=mp_use_agent,
                                accept_eula=eula_ok,
                                instance_index=idx,
                            )
                        )
                elif kind == "fuzz":
                    if not mod_src:
                        raise ValueError("fuzz mode requires --mod <dir-or-clot>")
                    for idx in range(1, args.instances + 1):
                        suf = f"-i{idx}" if args.instances > 1 else ""
                        seed = str(int(args.seed) + idx - 1) if args.seed and args.seed.isdigit() else args.seed
                        jobs.append(
                            FleetJob(
                                job_id=_make_job_id(f"{mod_tag}-fuzz", ts_short, suf, seen=seen_job_ids),
                                host=host,
                                kind="fuzz",
                                pool="cpu",
                                mod_source=mod_src,
                                registry_build=bool(args.registry_build),
                                allow_input_write=bool(args.allow_input_write),
                                timeout_sec=args.timeout,
                                fuzz_runs=args.fuzz_runs,
                                fuzz_steps=args.fuzz_steps,
                                fuzz_fault_rate=args.fuzz_fault_rate,
                                seed=seed,
                                marrow_runtime=runtime_id,
                                instance_index=idx,
                            )
                        )
                else:
                    raise ValueError(f"Unknown test kind: {kind}")

    jobs = _expand_rounds(jobs, args.rounds, args.interleave)
    host_par = args.host_parallel
    if args.rounds > 1 and host_par is None:
        # Interleaved multi-round benchmarks default to 1 concurrent CPU job per host
        # so fresh-JVM A/B arms run in strict interleaved order per host while all hosts run in parallel.
        host_par = 1

    return _run_job_batch(
        cfg,
        jobs,
        schedule=args.schedule,
        max_concurrency=args.max_concurrency,
        host_cpu_override=host_par,
        host_gpu_override=args.gpu_parallel,
        out_root=Path(args.out_dir),
    )


def cmd_matrix(cfg: FleetConfig, args: argparse.Namespace) -> int:
    mpath = Path(args.matrix_file).resolve()
    data = json.loads(mpath.read_text(encoding="utf-8"))
    base_dir = mpath.parent
    ts_short = time.strftime("%H%M%S", time.gmtime())
    eula_ok = bool(cfg.accept_mojang_eula or getattr(args, "accept_mojang_eula", False) or data.get("accept_mojang_eula", False))

    schedule = args.schedule or data.get("schedule", cfg.defaults.get("schedule", "parallel"))
    max_conc = args.max_concurrency if args.max_concurrency is not None else data.get("max_concurrency")
    rounds = args.rounds if args.rounds is not None else int(data.get("rounds", 1))
    interleave = args.interleave or str(data.get("interleave", "abba"))

    def resolve_rel(p: str | None) -> str | None:
        if not p:
            return None
        pp = Path(os.path.expanduser(p))
        if pp.is_absolute():
            return str(pp)
        if (base_dir / pp).exists():
            return str((base_dir / pp).resolve())
        return str((Path.cwd() / pp).resolve())

    jobs: list[FleetJob] = []
    seen_job_ids: set[str] = set()
    built_refs: dict[tuple[str | None, str | None, tuple[str, ...]], str] = {}
    for i, entry in enumerate(data.get("jobs", []), start=1):
        entry_hosts = cfg.select_hosts(",".join(entry["hosts"]) if isinstance(entry.get("hosts"), list) else entry.get("hosts"))
        raw_kind = entry["kind"]
        kind = "bench" if raw_kind == "java" else ("multiplayer" if raw_kind == "mp" else raw_kind)
        if kind in {"server", "multiplayer"}:
            _require_mojang_eula(eula_ok, f"matrix job '{entry.get('name') or i}' ({kind})")
        mod_src = resolve_rel(entry.get("mod"))
        raw_entry_cmod = entry.get("client_mod")
        client_mod_src = (
            "none"
            if isinstance(raw_entry_cmod, str) and raw_entry_cmod.strip().lower() == "none"
            else resolve_rel(raw_entry_cmod)
        )
        scenario = resolve_rel(entry.get("scenario"))
        agent_jar = resolve_rel(entry.get("agent_jar"))
        bridge_jar = resolve_rel(entry.get("bridge_jar"))
        entry_rt = entry.get("marrow_runtime")
        entry_ref = entry.get("marrow_ref")
        entry_repo = resolve_rel(entry["marrow_repo"]) if entry.get("marrow_repo") and not str(entry["marrow_repo"]).startswith(("http://", "https://", "git@")) else entry.get("marrow_repo")
        if entry_ref or entry_repo:
            rk = (entry_ref, entry_repo, tuple(sorted(h.name for h in entry_hosts)))
            if rk not in built_refs:
                built_refs[rk] = build_and_install_runtime(cfg, entry_hosts, ref=entry_ref, repo=entry_repo, force=False)
            entry_rt = built_refs[rk]
        raw_pj = entry.get("probe_jars") or ([entry["probe_jar"]] if entry.get("probe_jar") else [])
        probe_jars: list[str] = []
        for pspec in raw_pj:
            if pspec:
                pjar, popts = _split_probe_spec(str(pspec))
                resolved = resolve_rel(pjar)
                if resolved:
                    probe_jars.append(resolved + popts)
        raw_bj = entry.get("bench_jars") or ([entry["bench_jar"]] if entry.get("bench_jar") else [])
        bench_jars = [resolve_rel(b) for b in raw_bj if b]
        raw_mc = entry.get("mod_configs") or ([entry["mod_config"]] if entry.get("mod_config") else [])
        entry_mod_configs = [_parse_mod_config_spec(mc, resolver=resolve_rel) for mc in raw_mc if mc]
        raw_clients = entry.get("clients") or []
        entry_mp_clients = [_parse_client_spec(c, resolver=resolve_rel) for c in raw_clients]
        eff_use_agent = bool(entry.get("use_agent", True)) and not bool(entry.get("vanilla_server", False))
        entry_server_bin = resolve_rel(entry.get("server_bin")) if entry.get("server_bin") else None
        entry_server_args = [str(a) for a in (entry.get("server_args") or [])]
        raw_senv = entry.get("server_env")
        if isinstance(raw_senv, dict):
            entry_server_env = [f"{k}={v}" for k, v in raw_senv.items()]
        elif isinstance(raw_senv, list):
            entry_server_env = [str(e) for e in raw_senv]
        else:
            entry_server_env = []
        for se in entry_server_env:
            if "=" not in se:
                raise ValueError(f"matrix job '{entry.get('name') or i}': invalid server_env entry (expected KEY=VAL): {se!r}")
        entry_server_ready_pattern = entry.get("server_ready_pattern")
        entry_server_stop_mode = str(entry.get("server_stop_mode", "stdin"))
        if entry_server_stop_mode not in {"stdin", "sigterm"}:
            raise ValueError(f"matrix job '{entry.get('name') or i}': server_stop_mode must be 'stdin' or 'sigterm', got {entry_server_stop_mode!r}")
        entry_server_rcon_password = entry.get("server_rcon_password")
        entry_external_server = _validate_external_server(entry.get("external_server"), f"matrix job '{entry.get('name') or i}' external_server")
        if entry_external_server and kind != "multiplayer":
            raise ValueError(f"matrix job '{entry.get('name') or i}': external_server requires kind='multiplayer'")
        if entry_external_server and (
            mod_src
            or entry_server_bin
            or entry_server_args
            or entry_server_env
            or entry_server_ready_pattern
            or entry_server_stop_mode != "stdin"
            or entry_server_rcon_password
            or bool(entry.get("vanilla_server", False))
            or bool(entry.get("op_clients", False))
            or bool(entry.get("server_cmds"))
            or bool(entry.get("server_expect_logs"))
            or bool(entry.get("server_forbid_logs"))
        ):
            raise ValueError(f"matrix job '{entry.get('name') or i}': external_server cannot be combined with local server options or server mod (use client_mod)")
        if (entry_server_bin or entry_server_args or entry_server_env or entry_server_ready_pattern or entry_server_stop_mode != "stdin" or entry_server_rcon_password) and kind != "multiplayer":
            raise ValueError(f"matrix job '{entry.get('name') or i}': server_bin/server_args/server_env/server_ready_pattern/server_stop_mode/server_rcon_password require kind='multiplayer'")
        if entry_server_args and not entry_server_bin:
            raise ValueError(f"matrix job '{entry.get('name') or i}': server_args requires server_bin")
        if entry_server_bin and mod_src:
            raise ValueError(f"matrix job '{entry.get('name') or i}': server_bin cannot be combined with server mod; use client_mod")
        if kind == "multiplayer" and not eff_use_agent and mod_src:
            raise ValueError(f"matrix job '{entry.get('name') or i}': vanilla_server/use_agent=false in multiplayer mode cannot be combined with mod")
        render = entry.get("render", cfg.defaults.get("render", "auto"))
        instances = int(entry.get("instances", 1))
        entry_registry_build = bool(entry.get("registry_build", data.get("registry_build", False)))
        entry_allow_input_write = bool(entry.get("allow_input_write", data.get("allow_input_write", False)))
        entry_client_allow_input_write = bool(entry.get("client_allow_input_write", data.get("client_allow_input_write", False)))
        entry_sound_test = bool(entry.get("sound_test", data.get("sound_test", False)))
        entry_force_gpu_exclusive = bool(entry.get("gpu_exclusive", data.get("gpu_exclusive", False)))
        raw_max_fps = entry.get("max_fps") if "max_fps" in entry else data.get("max_fps")
        entry_max_fps = _parse_max_fps(raw_max_fps, f"matrix job '{entry.get('name') or i}' max_fps")
        if entry_sound_test and kind not in {"client", "multiplayer"}:
            raise ValueError(f"matrix job '{entry.get('name') or i}': sound_test is only supported for client and multiplayer jobs")
        if entry_max_fps is not None and kind not in {"client", "multiplayer"}:
            raise ValueError(f"matrix job '{entry.get('name') or i}': max_fps is only supported for client and multiplayer jobs")
        if entry_allow_input_write and not entry_registry_build:
            raise ValueError(f"matrix job '{entry.get('name') or i}': allow_input_write requires registry_build=true")
        if entry_client_allow_input_write:
            if not entry_registry_build:
                raise ValueError(f"matrix job '{entry.get('name') or i}': client_allow_input_write requires registry_build=true")
            if kind != "multiplayer" or not client_mod_src or client_mod_src == "none":
                raise ValueError(
                    f"matrix job '{entry.get('name') or i}': client_allow_input_write requires kind='multiplayer' with a separate client_mod source directory"
                )
        name = entry.get("name") or f"job{i}-{kind}"
        for host in entry_hosts:
            eff_render = host.default_render if render == "auto" else render
            eff_pool = entry.get("pool") or ("gpu" if kind in {"client", "multiplayer"} and eff_render != "software" else "cpu")
            for idx in range(1, instances + 1):
                suf = f"-i{idx}" if instances > 1 else ""
                jobs.append(
                    FleetJob(
                        job_id=_make_job_id(name, ts_short, suf, seen=seen_job_ids),
                        host=host,
                        kind=kind,
                        pool=eff_pool,
                        mod_source=mod_src,
                        client_mod_source=client_mod_src,
                        registry_build=entry_registry_build,
                        allow_input_write=entry_allow_input_write,
                        client_allow_input_write=entry_client_allow_input_write,
                        sound_test=entry_sound_test,
                        max_fps=entry_max_fps,
                        gpu_exclusive=_compute_gpu_exclusive(
                            kind=kind,
                            render=eff_render,
                            max_fps=entry_max_fps,
                            scenario=scenario,
                            probe_jars=probe_jars,
                            rounds=rounds,
                            force_exclusive=entry_force_gpu_exclusive,
                        ),
                        scenario=scenario,
                        render=eff_render,
                        timeout_sec=int(entry.get("timeout_sec", cfg.defaults.get("timeout_sec", 180))),
                        expect_logs=list(entry.get("expect_logs", [])),
                        forbid_logs=list(entry.get("forbid_logs", [])),
                        expect_shots=list(entry.get("expect_shots", [])),
                        regex_logs=bool(entry.get("regex_logs", False)),
                        server_cmds=list(entry.get("server_cmds", [])),
                        stage1_expect_logs=list(entry.get("stage1_expect_logs", [])),
                        stage1_forbid_logs=list(entry.get("stage1_forbid_logs", [])),
                        restart_phases=_build_restart_phases(
                            restart=bool(entry.get("restart", False)),
                            restart_hard=bool(entry.get("restart_hard", False)),
                            restart_cmds=list(entry.get("restart_cmds", [])),
                            restart_expect_logs=list(entry.get("restart_expect_logs", [])),
                            restart_forbid_logs=list(entry.get("restart_forbid_logs", [])),
                            restart_mod=entry.get("restart_mod"),
                            raw_phases=entry.get("restart_phases"),
                            resolver=resolve_rel,
                        ),
                        server_xmx=str(entry.get("server_xmx", entry.get("xmx", cfg.defaults.get("server_xmx", "2G")))),
                        client_xmx=str(entry.get("client_xmx", "1536M")),
                        mp_clients=entry_mp_clients,
                        mp_width=int(entry.get("width", 640)),
                        mp_height=int(entry.get("height", 360)),
                        op_clients=bool(entry.get("op_clients", False)),
                        server_expect_logs=list(entry.get("server_expect_logs", [])),
                        server_forbid_logs=list(entry.get("server_forbid_logs", [])),
                        server_bin=entry_server_bin,
                        server_args=entry_server_args,
                        server_env=entry_server_env,
                        server_ready_pattern=str(entry_server_ready_pattern) if entry_server_ready_pattern else None,
                        server_stop_mode=entry_server_stop_mode,
                        server_rcon_password=str(entry_server_rcon_password) if entry_server_rcon_password else None,
                        external_server=entry_external_server,
                        level_type=str(entry.get("level_type", "flat")),
                        level_seed=str(entry["level_seed"]) if entry.get("level_seed") is not None else None,
                        jvm_args=list(entry.get("jvm_args", [])),
                        cmd_delay_sec=float(entry.get("cmd_delay_sec", 1.0)),
                        post_cmd_wait_sec=float(entry.get("post_cmd_wait_sec", 1.0)),
                        stop_timeout_sec=int(entry.get("stop_timeout_sec", 60)),
                        agent_jar=agent_jar,
                        bridge_jar=bridge_jar,
                        probe_jars=probe_jars,
                        mod_configs=entry_mod_configs,
                        marrow_runtime=entry_rt,
                        bench_jars=[b for b in bench_jars if b],
                        main_class=entry.get("main_class"),
                        bench_args=list(entry.get("bench_args", [])),
                        use_agent=eff_use_agent,
                        accept_eula=eula_ok,
                        fuzz_runs=int(entry.get("fuzz_runs", cfg.defaults.get("fuzz_runs", 40))),
                        fuzz_steps=int(entry.get("fuzz_steps", cfg.defaults.get("fuzz_steps", 40))),
                        fuzz_fault_rate=float(entry.get("fuzz_fault_rate", cfg.defaults.get("fuzz_fault_rate", 0.1))),
                        seed=str(entry["seed"]) if entry.get("seed") is not None else None,
                        instance_index=idx,
                    )
                )

    jobs = _expand_rounds(jobs, rounds, interleave)
    host_par = args.host_parallel
    if host_par is None and data.get("host_parallel") is not None:
        host_par = int(data["host_parallel"])
    if rounds > 1 and host_par is None:
        host_par = 1

    return _run_job_batch(
        cfg,
        jobs,
        schedule=schedule,
        max_concurrency=max_conc,
        host_cpu_override=host_par,
        host_gpu_override=args.gpu_parallel,
        out_root=Path(args.out_dir),
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="marrow-fleet",
        description="Multi-host Blood/Marrow Minecraft mod test orchestrator (Linux & Windows).",
    )
    p.add_argument("--config", default=None, help="Path to fleet.json (default: MARROW_FLEET_CONFIG, ./fleet.json, or ~/.config/marrow-fleet/fleet.json)")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="Auto-detect local environment and generate a single-host fleet.json")
    pi.add_argument("--output", "-o", default="fleet.json", help="Output path for fleet.json (default: ./fleet.json)")
    pi.add_argument("--host-name", default="local", help="Host key name in fleet.json (default: local)")
    pi.add_argument("--marrow-version", default="0.3.25", help="Marrow release version (default: 0.3.25)")
    pi.add_argument("--blood-version", default="0.0.26", help="Blood toolchain version (default: 0.0.26)")
    pi.add_argument("--mc-version", default="26.4.1", help="Minecraft version (default: 26.4.1)")
    pi.add_argument("--accept-mojang-eula", action="store_true", help="Record acceptance of https://aka.ms/MinecraftEULA in fleet.json")
    pi.add_argument("--force", action="store_true", help="Overwrite existing fleet.json")
    pi.add_argument("--dry-run", action="store_true", help="Print generated fleet.json to stdout without writing")

    pb = sub.add_parser("bootstrap", help="Provision Marrow/Blood runtimes, MC 26.4.1 caches, and cleanup timers")
    pb.add_argument("--hosts", default="all", help="Comma-separated host names from fleet.json (or 'all')")
    pb.add_argument("--skip-mc-cache", action="store_true", help="Skip syncing minimal MC 26.4.1 client cache")
    pb.add_argument("--skip-timers", action="store_true", help="Skip installing daily self-cleaning timers")

    pd = sub.add_parser("doctor", help="Check runtime, Java, server.jar, and client cache health on all hosts")
    pd.add_argument("--hosts", default="all")
    pd.add_argument("--json", action="store_true")

    ps = sub.add_parser("status", help="Show active test slots, run counts, and disk usage across hosts")
    ps.add_argument("--hosts", default="all")
    ps.add_argument("--json", action="store_true")

    pbr = sub.add_parser("build-runtime", help="Build & install a commit-keyed Marrow runtime (git-<sha> / local-<hash>) across hosts")
    pbr.add_argument("--ref", default=None, help="Git ref/branch/commit SHA to build (default: main for remote repo, HEAD for local --repo)")
    pbr.add_argument("--repo", default=None, help="Git URL or local Marrow checkout directory (default: https://github.com/MarrowMC/marrow.git)")
    pbr.add_argument("--hosts", default="all", help="Comma-separated hosts (default: all)")
    pbr.add_argument("--force", action="store_true", help="Rebuild even if runtime already exists on host")

    pir = sub.add_parser("install-runtime", help="Install an official Marrow release version side-by-side without changing the fleet default")
    pir.add_argument("--version", required=True, help="Official Marrow release version (e.g. 0.3.25 or v0.3.25)")
    pir.add_argument("--hosts", default="all", help="Comma-separated hosts (default: all)")

    prt = sub.add_parser("runtimes", help="List installed Marrow runtimes across hosts")
    prt.add_argument("--hosts", default="all")
    prt.add_argument("--json", action="store_true")

    pm = sub.add_parser("maintain", help="Run self-cleaning retention pruning (and optionally refresh timers/scripts)")
    pm.add_argument("--hosts", default="all")
    pm.add_argument("--dry-run", action="store_true")
    pm.add_argument("--install-timers", action="store_true")
    pm.add_argument("--sync-scripts", action="store_true")

    pr = sub.add_parser("run", help="Run server, client/rendering, bench/java, and/or fuzz tests across hosts")
    pr.add_argument("--mod", action="append", help="Mod directory or prebuilt .clot (repeatable; omit for vanilla+Marrow)")
    pr.add_argument("--client-mod", default=None, help="Multiplayer mode: separate mod directory or prebuilt .clot for clients (or 'none' for vanilla clients; default inherits --mod)")
    pr.add_argument("--registry-build", action="store_true", help="Compile source directories in strict registry mode (marrow fuse --compile --release --no-export-content --sandbox --check-sides) with a distinct cache key; rejects prebuilt .clot inputs")
    pr.add_argument("--allow-input-write", action="store_true", help="With --registry-build: pass --allow-input-write (permits reviewed .InputWrite/.MenuWrite) with a distinct -registry-inputwrite cache key")
    pr.add_argument("--client-allow-input-write", action="store_true", help="Multiplayer mode with --registry-build: pass --allow-input-write ONLY for --client-mod, leaving server --mod at strict default denial")
    pr.add_argument("--hosts", default="all", help="Comma-separated host names from fleet.json (or 'all')")
    pr.add_argument("--kind", default="server,client", help="Comma-separated: server,client,multiplayer(mp),bench(java),fuzz,all")
    pr.add_argument("--scenario", action="append", help="Scenario JSON/.json.txt path for client tests (repeatable)")
    pr.add_argument("--client", action="append", help="Multiplayer mode: client participant NAME=SCENARIO_PATH (repeatable, e.g. --client PlayerA=a.json --client PlayerB=b.json)")
    pr.add_argument("--client-xmx", default="1536M", help="Multiplayer mode: per-client JVM -Xmx heap size (default: 1536M)")
    pr.add_argument("--mp-width", type=int, default=640, help="Multiplayer mode: client framebuffer width (default: 640)")
    pr.add_argument("--mp-height", type=int, default=360, help="Multiplayer mode: client framebuffer height (default: 360)")
    pr.add_argument("--op-clients", action="store_true", help="Multiplayer mode: grant operator permissions to all clients on join")
    pr.add_argument("--vanilla-server", action="store_true", help="Multiplayer mode: launch dedicated server without Marrow's -javaagent (true vanilla server, no MPS1 pack-sync offer; incompatible with --mod)")
    pr.add_argument("--server-bin", default=None, help="Multiplayer mode: launch a custom native/external server binary instead of Java server.jar (incompatible with server --mod; clients still support --client-mod)")
    pr.add_argument("--server-arg", action="append", help="Multiplayer mode with --server-bin: argument forwarded to --server-bin (repeatable; supports {port}, {rcon_port}, {rcon_password}, {work_dir}, {world_dir}, {out_dir})")
    pr.add_argument("--server-env", action="append", help="Multiplayer mode: extra KEY=VAL environment variable for the server process (repeatable; supports same placeholders)")
    pr.add_argument("--server-ready-pattern", default=None, help="Multiplayer mode: regex matched against server stdout to detect readiness (default: 'Done \\(')")
    pr.add_argument("--server-stop-mode", choices=["stdin", "sigterm"], default="stdin", help="Multiplayer mode: clean shutdown mechanism ('stdin' writes 'stop', 'sigterm' sends SIGTERM; default: stdin)")
    pr.add_argument("--server-rcon-password", default=None, help="Multiplayer mode: explicit Source RCON password (enables RCON for server_cmd when paired with {rcon_port}; auto-generated if {rcon_port} is used without an explicit password)")
    pr.add_argument("--external-server", default=None, help="Multiplayer mode: connect clients directly to an already-running external server at host:port (skips local server launch/stop; e.g. 127.0.0.1:<ligament_join_port>)")
    pr.add_argument("--server-expect-log", action="append", help="Multiplayer mode: log pattern required specifically in dedicated server logs (repeatable)")
    pr.add_argument("--server-forbid-log", action="append", help="Multiplayer mode: log pattern forbidden specifically in dedicated server logs (repeatable)")
    pr.add_argument("--render", choices=["auto", "headless", "gpu", "software"], default="auto")
    pr.add_argument("--sound-test", action="store_true", help="Client/multiplayer mode: opt-in disposable sound test options (soundCategory_master=1.0, music/record=0.0, showSubtitles=true) using null audio (multiplayer) or ephemeral wave capture discarded on exit (client); default silent options unchanged")
    pr.add_argument("--max-fps", default=None, help="Client/multiplayer mode: override Minecraft maxFps (integer 10..=260, or 'unlimited' for 260); overrides scenario options.maxFps when specified, otherwise inherits scenario/runtime default (multiplayer defaults to 45)")
    pr.add_argument("--gpu-exclusive", action="store_true", help="GPU client mode: force exclusive GPU slot acquisition (locks all GPU slots on host even when --render headless and --max-fps <= 120)")
    pr.add_argument("--instances", type=int, default=1, help="Instances per host/job (runs parallel or queued)")
    pr.add_argument("--rounds", type=int, default=1, help="Repeat job sequence N rounds per host (default: 1)")
    pr.add_argument("--interleave", choices=["abba", "abc"], default="abba", help="Multi-round ordering per host (default: abba)")
    pr.add_argument("--schedule", choices=["parallel", "queue"], default="parallel")
    pr.add_argument("--max-concurrency", type=int, default=None, help="Global max concurrent jobs across fleet")
    pr.add_argument("--host-parallel", type=int, default=None, help="Override per-host CPU slot concurrency")
    pr.add_argument("--gpu-parallel", type=int, default=None, help="Override per-host GPU slot concurrency")
    pr.add_argument("--timeout", type=int, default=180, help="Per-job timeout in seconds")
    pr.add_argument("--server-xmx", "--xmx", dest="server_xmx", default="2G", help="JVM -Xmx heap size (default: 2G)")
    pr.add_argument("--agent-jar", default=None, help="Override marrow-agent-core.jar (SHA-256 cached; runtime/<ver>/lib untouched)")
    pr.add_argument("--bridge-jar", default=None, help="Override marrow-bridge-core.jar (SHA-256 cached; runtime/<ver>/lib untouched)")
    pr.add_argument("--probe-jar", action="append", help="Attach extra -javaagent JAR (e.g. BenchProbeAgent, optional =opts; repeatable, SHA-256 cached)")
    pr.add_argument("--mod-config", action="append", help="Stage a mod config file into disposable <gameDir>/config/<name> as a regular file before launch (format: /path/foo.bcfg[=dest.bcfg]; repeatable)")
    pr.add_argument("--marrow-runtime", default=None, help="Use an already-installed Marrow runtime ID (e.g. git-2988e34415 or 0.3.22)")
    pr.add_argument("--marrow-ref", default=None, help="Build (or reuse cached) Marrow runtime from git ref/SHA (e.g. main, 2988e34415)")
    pr.add_argument("--marrow-repo", default=None, help="Git URL or local Marrow checkout for --marrow-ref (default: MarrowMC/marrow)")
    pr.add_argument("--bench-jar", action="append", help="Custom Java harness/bench JAR for --kind bench|java (repeatable)")
    pr.add_argument("--main-class", default=None, help="Main class FQCN for --kind bench|java")
    pr.add_argument("--bench-arg", action="append", help="Argument forwarded to bench main(String[]) (repeatable)")
    pr.add_argument("--no-agent", action="store_true", help="Omit -javaagent in --kind bench|java (vanilla baseline arm) or on the dedicated server in --kind multiplayer (alias for --vanilla-server)")
    pr.add_argument("--level-type", default="flat", help="Server level-type: flat|default|normal|large_biomes|amplified|<ns:id>")
    pr.add_argument("--level-seed", default=None, help="Optional fixed level-seed for server jobs")
    pr.add_argument("--jvm-arg", action="append", help="Extra JVM argument passed to server, client, and bench JVMs (repeatable)")
    pr.add_argument("--cmd-delay", type=float, default=1.0, help="Seconds to wait after each --server-cmd (default: 1.0)")
    pr.add_argument("--post-cmd-wait", type=float, default=1.0, help="Seconds to wait after final --server-cmd before stop (default: 1.0)")
    pr.add_argument("--stop-timeout", type=int, default=60, help="Seconds to wait for clean server shutdown after stop (default: 60)")
    pr.add_argument("--regex", action="store_true", help="Treat --expect-log/--forbid-log as regexes (default: literal substring; re:<pat> always works)")
    pr.add_argument("--expect-log", action="append")
    pr.add_argument("--forbid-log", action="append")
    pr.add_argument("--expect-shot", action="append")
    pr.add_argument("--server-cmd", action="append")
    pr.add_argument("--stage1-expect-log", action="append", help="Server mode: log pattern required specifically in stage 1 logs (repeatable)")
    pr.add_argument("--stage1-forbid-log", action="append", help="Server mode: log pattern forbidden specifically in stage 1 logs (repeatable)")
    pr.add_argument("--restart", action="store_true", help="Server mode: launch a second fresh JVM on the same ephemeral world after stage 1 cleanly stops")
    pr.add_argument("--restart-hard", action="store_true", help="Server mode: abruptly kill stage 1 without 'stop' before booting stage 2 on the same ephemeral world (implies --restart)")
    pr.add_argument("--restart-mod", default=None, help="Server mode: separate mod directory or prebuilt .clot for stage 2 restarted JVM (or 'none' for vanilla stage 2; implies --restart; default inherits --mod)")
    pr.add_argument("--restart-cmd", action="append", help="Server mode: command sent to the restarted second JVM on the same ephemeral world (repeatable; implies --restart)")
    pr.add_argument("--restart-expect-log", action="append", help="Server mode: log pattern required specifically in stage 2 (restarted JVM) logs (repeatable; implies --restart)")
    pr.add_argument("--restart-forbid-log", action="append", help="Server mode: log pattern forbidden specifically in stage 2 (restarted JVM) logs (repeatable; implies --restart)")
    pr.add_argument("--fuzz-runs", type=int, default=40)
    pr.add_argument("--fuzz-steps", type=int, default=40)
    pr.add_argument("--fuzz-fault-rate", type=float, default=0.1)
    pr.add_argument("--seed", default=None)
    pr.add_argument("--accept-mojang-eula", action="store_true", help="Confirm acceptance of Mojang's Minecraft EULA (https://aka.ms/MinecraftEULA) for server/multiplayer runs")
    pr.add_argument("--out-dir", default="build/fleet")

    px = sub.add_parser("matrix", help="Run a multi-job JSON matrix across hosts in parallel or queued mode")
    px.add_argument("matrix_file", help="Path to matrix JSON file")
    px.add_argument("--schedule", choices=["parallel", "queue"], default=None)
    px.add_argument("--rounds", type=int, default=None, help="Override matrix rounds count")
    px.add_argument("--interleave", choices=["abba", "abc"], default=None, help="Override matrix multi-round ordering")
    px.add_argument("--max-concurrency", type=int, default=None)
    px.add_argument("--host-parallel", type=int, default=None)
    px.add_argument("--gpu-parallel", type=int, default=None)
    px.add_argument("--accept-mojang-eula", action="store_true", help="Confirm acceptance of Mojang's Minecraft EULA (https://aka.ms/MinecraftEULA) for server/multiplayer jobs")
    px.add_argument("--out-dir", default="build/fleet")
    return p


def _normalize_dash_values(argv: list[str]) -> list[str]:
    """Allow --jvm-arg -Dfoo=bar and --bench-arg --parity without requiring '='."""
    value_flags = {
        "--jvm-arg",
        "--bench-arg",
        "--expect-log",
        "--forbid-log",
        "--server-cmd",
        "--stage1-expect-log",
        "--stage1-forbid-log",
        "--restart-cmd",
        "--restart-expect-log",
        "--restart-forbid-log",
        "--server-expect-log",
        "--server-forbid-log",
        "--server-arg",
        "--server-env",
        "--server-ready-pattern",
        "--server-rcon-password",
        "--level-seed",
    }
    out: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in value_flags and i + 1 < len(argv) and argv[i + 1].startswith("-"):
            out.append(f"{tok}={argv[i + 1]}")
            i += 2
        else:
            out.append(tok)
            i += 1
    return out


def main(argv: list[str] | None = None) -> int:
    def _on_term(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _on_term)
    parser = build_parser()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    args = parser.parse_args(_normalize_dash_values(raw_argv))
    if args.cmd == "init":
        return cmd_init(args)
    cfg = load_config(args.config)
    if args.cmd == "bootstrap":
        return cmd_bootstrap(cfg, args)
    if args.cmd == "doctor":
        return cmd_doctor(cfg, args)
    if args.cmd == "status":
        return cmd_status(cfg, args)
    if args.cmd == "maintain":
        return cmd_maintain(cfg, args)
    if args.cmd == "build-runtime":
        return cmd_build_runtime(cfg, args)
    if args.cmd == "install-runtime":
        return cmd_install_runtime(cfg, args)
    if args.cmd == "runtimes":
        return cmd_runtimes(cfg, args)
    if args.cmd == "run":
        return cmd_run(cfg, args)
    if args.cmd == "matrix":
        return cmd_matrix(cfg, args)
    parser.error(f"Unhandled command: {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
