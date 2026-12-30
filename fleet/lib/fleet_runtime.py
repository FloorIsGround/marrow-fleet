"""Commit-keyed Marrow runtime builder & distributor across Linux and Windows fleet hosts."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fleet_config import FleetConfig, HostConfig
from fleet_ssh import push_file, run_linux, run_windows_ps

DEFAULT_MARROW_REPO = "https://github.com/MarrowMC/marrow.git"
_LOG_LOCK = threading.Lock()


def _log(msg: str) -> None:
    with _LOG_LOCK:
        print(msg, flush=True)


def _build_local_mc264_cp(prism_root: Path, mc_version: str) -> dict[str, str]:
    """Assemble MARROW_MC264_CP, MARROW_MC264_JAR, MARROW_LWJGL_JAR, MARROW_LWJGL_SDL_JAR from local PrismLauncher."""
    meta_path = prism_root / f"meta/net.minecraft/{mc_version}.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"Missing PrismLauncher meta on controller host: {meta_path}")
    mc_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    docs = [mc_meta]
    for req in mc_meta.get("requires", []):
        if req.get("uid") == "org.lwjgl3":
            lv = req.get("suggests") or req.get("equals")
            if lv:
                lp = prism_root / f"meta/org.lwjgl3/{lv}.json"
                if lp.is_file():
                    docs.append(json.loads(lp.read_text(encoding="utf-8")))

    def maven_rel(coord: str) -> str:
        parts = coord.split(":")
        g, a, v = parts[0].replace(".", "/"), parts[1], parts[2]
        if len(parts) > 3:
            return f"libraries/{g}/{a}/{v}/{a}-{v}-{parts[3]}.jar"
        return f"libraries/{g}/{a}/{v}/{a}-{v}.jar"

    jars: list[str] = []
    seen: set[str] = set()
    client_jar = ""
    lwjgl_jar = ""
    lwjgl_sdl_jar = ""

    def add_jar(p: Path) -> None:
        s = str(p)
        if p.is_file() and s not in seen:
            seen.add(s)
            jars.append(s)

    mj = mc_meta.get("mainJar", {})
    if mj.get("name"):
        cp_main = prism_root / maven_rel(mj["name"])
        add_jar(cp_main)
        client_jar = str(cp_main)

    for doc in docs:
        for lib in doc.get("libraries", []):
            name = lib.get("name", "")
            if "natives-" in name.lower():
                continue
            art = lib.get("downloads", {}).get("artifact")
            if not art:
                continue
            rel = f"libraries/{art['path']}" if art.get("path") else maven_rel(name)
            if "natives-" in rel.lower():
                continue
            p = prism_root / rel
            add_jar(p)
            bn = p.name.lower()
            if bn.startswith("lwjgl-3.") and "sdl" not in bn and "vulkan" not in bn and "openal" not in bn:
                lwjgl_jar = str(p)
            elif bn.startswith("lwjgl-sdl-"):
                lwjgl_sdl_jar = str(p)

    return {
        "MARROW_MC264_JAR": client_jar,
        "MARROW_MC264_CP": ":".join(jars),
        "MARROW_LWJGL_JAR": lwjgl_jar,
        "MARROW_LWJGL_SDL_JAR": lwjgl_sdl_jar,
    }


def resolve_marrow_ref(
    cfg: FleetConfig,
    *,
    ref: str | None = None,
    repo: str | None = None,
) -> dict[str, Any]:
    """Resolve a git ref or local Marrow repo into a canonical runtime_id and source spec."""
    local_host = cfg.controller_host
    repo_spec = repo or DEFAULT_MARROW_REPO
    is_local_dir = Path(os.path.expanduser(repo_spec)).is_dir()

    if is_local_dir:
        repo_path = Path(os.path.expanduser(repo_spec)).resolve()
        if ref:
            sha = subprocess.check_output(
                ["git", "-C", str(repo_path), "rev-parse", f"{ref}^{{commit}}"],
                text=True,
            ).strip()
            return {
                "runtime_id": f"git-{sha[:10]}",
                "commit": sha,
                "repo": str(repo_path),
                "is_local_dir": True,
                "use_worktree_files": False,
            }
        sha = subprocess.check_output(
            ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
            text=True,
        ).strip()
        status = subprocess.check_output(
            ["git", "-C", str(repo_path), "status", "--porcelain"],
            text=True,
        ).strip()
        if not status:
            return {
                "runtime_id": f"git-{sha[:10]}",
                "commit": sha,
                "repo": str(repo_path),
                "is_local_dir": True,
                "use_worktree_files": False,
            }
        # Dirty local checkout: hash git diff + untracked status for deterministic local-<sha>-<hash>
        diff_bytes = subprocess.check_output(
            ["git", "-C", str(repo_path), "diff", "HEAD"],
        )
        dirty_h = hashlib.sha256(diff_bytes + status.encode("utf-8")).hexdigest()[:8]
        return {
            "runtime_id": f"local-{sha[:8]}-{dirty_h}",
            "commit": sha,
            "repo": str(repo_path),
            "is_local_dir": True,
            "use_worktree_files": True,
        }

    # Remote git repo: maintain a reusable bare mirror on the controller host so repeated fetches take ~1s.
    want_ref = ref or "main"
    mirror_dir = Path(local_host.resolved_fleet_root) / "cache" / "marrow-git"
    mirror_dir.parent.mkdir(parents=True, exist_ok=True)
    if not (mirror_dir / "HEAD").is_file():
        _log(f"[runtime] cloning Marrow mirror cache from {repo_spec}...")
        p = subprocess.run(
            ["git", "clone", "--bare", "--filter=blob:none", repo_spec, str(mirror_dir)],
            text=True,
            capture_output=True,
        )
        if p.returncode != 0:
            raise RuntimeError(f"git clone --bare {repo_spec} failed:\n{p.stderr}")
    else:
        p = subprocess.run(
            ["git", "-C", str(mirror_dir), "fetch", "--prune", "--tags", "origin", "+refs/heads/*:refs/heads/*"],
            text=True,
            capture_output=True,
        )
        if p.returncode != 0:
            raise RuntimeError(f"git fetch mirror failed:\n{p.stderr}")

    # Resolve ref (branch, tag, or commit SHA); if specific SHA isn't fetched yet, fetch it explicitly.
    rev = subprocess.run(
        ["git", "-C", str(mirror_dir), "rev-parse", "--verify", f"{want_ref}^{{commit}}"],
        text=True,
        capture_output=True,
    )
    if rev.returncode != 0:
        f2 = subprocess.run(
            ["git", "-C", str(mirror_dir), "fetch", "origin", want_ref],
            text=True,
            capture_output=True,
        )
        if f2.returncode != 0:
            raise RuntimeError(f"Could not fetch ref '{want_ref}' from {repo_spec}:\n{f2.stderr}")
        rev = subprocess.run(
            ["git", "-C", str(mirror_dir), "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
            text=True,
            capture_output=True,
        )
        if rev.returncode != 0:
            raise RuntimeError(f"Could not resolve commit for ref '{want_ref}'")
    sha = rev.stdout.strip()
    return {
        "runtime_id": f"git-{sha[:10]}",
        "commit": sha,
        "repo": repo_spec,
        "mirror_dir": str(mirror_dir),
        "is_local_dir": False,
        "use_worktree_files": False,
    }


def _host_has_runtime(host: HostConfig, runtime_id: str) -> bool:
    rt_dir = host.runtime_dir_for(runtime_id)
    if not host.is_windows:
        chk = run_linux(
            host,
            f"test -x {shlex.quote(rt_dir + '/bin/marrow')} "
            f"&& test -f {shlex.quote(rt_dir + '/lib/libmarrow.so')} "
            f"&& test -f {shlex.quote(rt_dir + '/lib/marrow-agent-core.jar')} "
            f"&& test -f {shlex.quote(rt_dir + '/lib/marrow-bridge-core.jar')} "
            f"&& test -d {shlex.quote(rt_dir + '/sdk')} "
            f"&& {shlex.quote(rt_dir + '/bin/marrow')} --version >/dev/null 2>&1",
            timeout=20,
        )
        return chk.ok()
    ps = (
        f"$r = '{rt_dir}'; "
        f"if ((Test-Path \"$r\\bin\\marrow.exe\") -and (Test-Path \"$r\\lib\\marrow.dll\") "
        f"-and (Test-Path \"$r\\lib\\marrow-agent-core.jar\") -and (Test-Path \"$r\\lib\\marrow-bridge-core.jar\") "
        f"-and (Test-Path \"$r\\sdk\\workspace.blood\")) {{ "
        f"$ErrorActionPreference='Continue'; & \"$r\\bin\\marrow.exe\" --version *> $null; exit $LASTEXITCODE }} else {{ exit 1 }}"
    )
    return run_windows_ps(host, ps, timeout=20).ok()


def _export_source_tree(spec: dict[str, Any], dst_dir: Path) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    if spec.get("use_worktree_files"):
        src_root = Path(spec["repo"])
        for fname in ("workspace.blood", "LICENSE"):
            fp = src_root / fname
            if fp.is_file():
                shutil.copy2(fp, dst_dir / fname)
        for dname in ("packages", "kits", "examples", "cli", "host"):
            dp = src_root / dname
            if dp.is_dir():
                shutil.copytree(
                    dp,
                    dst_dir / dname,
                    ignore=lambda _s, names: [n for n in names if n in {"build", ".git", ".marrow", "__pycache__"}],
                )
        return

    git_repo = spec["repo"] if spec.get("is_local_dir") else spec["mirror_dir"]
    sha = spec["commit"]
    archive = subprocess.Popen(
        ["git", "-C", git_repo, "archive", "--format=tar", sha],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    extract = subprocess.Popen(
        ["tar", "-xf", "-", "-C", str(dst_dir)],
        stdin=archive.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert archive.stdout is not None
    archive.stdout.close()
    _out, ext_err = extract.communicate()
    _, arc_err = archive.communicate()
    if archive.returncode != 0 or extract.returncode != 0:
        raise RuntimeError(
            f"git archive export failed (git={archive.returncode}, tar={extract.returncode}):\n"
            f"{arc_err.decode(errors='replace')}\n{ext_err.decode(errors='replace')}"
        )


def _stage_sdk_tarball(src_dir: Path, tar_path: Path) -> None:
    """Create SDK + source tarball matching Marrow release.yml (workspace.blood, LICENSE, packages, kits, examples, cli, host minus build/)."""
    with tarfile.open(tar_path, "w:gz") as tf:
        for fname in ("workspace.blood", "LICENSE"):
            fp = src_dir / fname
            if fp.is_file():
                tf.add(fp, arcname=fname)
        for dname in ("packages", "kits", "examples", "cli", "host"):
            dp = src_dir / dname
            if not dp.is_dir():
                continue
            for root, dirs, files in os.walk(dp):
                dirs[:] = sorted(d for d in dirs if d not in {"build", ".git", ".marrow", "__pycache__"})
                rel_root = Path(root).relative_to(src_dir)
                for fn in sorted(files):
                    fp = Path(root) / fn
                    tf.add(fp, arcname=str(rel_root / fn))


def _build_host_jars_local(cfg: FleetConfig, src_dir: Path) -> tuple[Path, Path]:
    local_host = cfg.controller_host
    java_bin = Path(local_host.resolved_java_bin)
    jdk_home = java_bin.parent.parent
    prism_root = Path(local_host.resolved_prism_dir)
    mc_env = _build_local_mc264_cp(prism_root, cfg.mc_version)
    blood_bin = Path(local_host.resolved_blood_bin or "~/.blood/bin/blood")

    env = os.environ.copy()
    env["MARROW_JDK25_HOME"] = str(jdk_home)
    env["MARROW_BLOOD"] = str(blood_bin)
    env["BLOOD_TOOLCHAIN"] = cfg.blood_version
    if not env.get("BLOOD_CC"):
        cb = Path.home() / ".local/bin/clang-blood"
        if cb.is_file():
            env["BLOOD_CC"] = str(cb)
        elif shutil.which("clang"):
            env["BLOOD_CC"] = shutil.which("clang") or ""
    env["PATH"] = f"{jdk_home / 'bin'}:{blood_bin.parent}:{env.get('PATH', '')}"
    env.update(mc_env)

    _log("[runtime/host-jars] building marrow-agent-core.jar + marrow-bridge-core.jar on controller host...")
    proc = subprocess.run(
        ["bash", "host/src/build-core.sh"],
        cwd=src_dir,
        env=env,
        text=True,
        capture_output=True,
        timeout=600,
    )
    agent_jar = src_dir / "host" / "build" / "marrow-agent-core.jar"
    bridge_jar = src_dir / "host" / "build" / "marrow-bridge-core.jar"
    if proc.returncode != 0 or not agent_jar.is_file() or not bridge_jar.is_file():
        tail = "\n".join((proc.stdout + "\n" + proc.stderr).splitlines()[-40:])
        raise RuntimeError(f"host/src/build-core.sh failed (rc={proc.returncode}):\n{tail}")

    st = subprocess.run(
        [str(java_bin), "--enable-native-access=ALL-UNNAMED", "-jar", str(agent_jar), "--self-test"],
        text=True,
        capture_output=True,
        timeout=60,
    )
    if st.returncode != 0:
        raise RuntimeError(f"marrow-agent-core.jar --self-test failed:\n{st.stdout}\n{st.stderr}")
    _log(f"[runtime/host-jars] built & verified ({round(agent_jar.stat().st_size / 1024, 1)} KiB agent, {round(bridge_jar.stat().st_size / 1024, 1)} KiB bridge)")
    return agent_jar, bridge_jar


def _build_linux_native(cfg: FleetConfig, src_dir: Path, out_dir: Path, target_cpu: str | None) -> tuple[Path, Path]:
    local_host = cfg.controller_host
    blood_bin = Path(local_host.resolved_blood_bin or "~/.blood/bin/blood")
    base_cc = Path.home() / ".local/bin/clang-blood"
    base_cc_str = str(base_cc) if base_cc.is_file() else (shutil.which("clang") or "clang")
    cpu_label = target_cpu or "x86-64-v3"

    (out_dir / "bin").mkdir(parents=True, exist_ok=True)
    (out_dir / "lib").mkdir(parents=True, exist_ok=True)

    tmp_root = Path(local_host.resolved_fleet_root) / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"marrow-nat-{cpu_label}-", dir=tmp_root) as td:
        td_path = Path(td)
        bcache = td_path / "blood-cache"
        bcache.mkdir(mode=0o700)
        db_dir = td_path / "blood-db"

        env = os.environ.copy()
        env["PATH"] = f"{blood_bin.parent}:{env.get('PATH', '')}"
        env["BLOOD_TOOLCHAIN"] = cfg.blood_version
        env["BLOOD_CACHE_DIR"] = str(bcache)
        env["NO_COLOR"] = "1"

        if target_cpu:
            env["BLOOD_CPU"] = target_cpu
            cc_wrap = td_path / "clang-target.sh"
            cc_wrap.write_text(
                f"#!/bin/sh\nexec {shlex.quote(base_cc_str)} -march={shlex.quote(target_cpu)} \"$@\"\n",
                encoding="utf-8",
            )
            cc_wrap.chmod(0o755)
            env["BLOOD_CC"] = str(cc_wrap)
        else:
            env["BLOOD_CC"] = base_cc_str

        bin_out = out_dir / "bin" / "marrow"
        lib_out = out_dir / "lib" / "libmarrow.so"
        for label, cmd in [
            ("cli.main", [str(blood_bin), "--no-color", "--db", str(db_dir), "build", "cli.main", "--opt=2", "-o", str(bin_out)]),
            ("runtime", [str(blood_bin), "--no-color", "--db", str(db_dir), "build", "runtime", "--cdylib", "--opt=2", "-o", str(lib_out)]),
        ]:
            _log(f"[runtime/linux-{cpu_label}] building {label}...")
            p = subprocess.run(cmd, cwd=src_dir, env=env, text=True, capture_output=True, timeout=600)
            if p.returncode != 0:
                tail = "\n".join((p.stdout + "\n" + p.stderr).splitlines()[-40:])
                raise RuntimeError(f"Linux ({cpu_label}) {label} build failed:\n{tail}")

        bin_out.chmod(0o755)
        _log(f"[runtime/linux-{cpu_label}] built marrow + libmarrow.so")
        return bin_out, lib_out


def _install_linux_host_runtime(
    host: HostConfig,
    runtime_id: str,
    meta: dict[str, Any],
    bin_path: Path,
    lib_path: Path,
    agent_jar: Path,
    bridge_jar: Path,
    sdk_tar: Path,
) -> None:
    rt_dir = host.runtime_dir_for(runtime_id)
    meta_json = json.dumps(meta, indent=2) + "\n"
    if host.transport == "local":
        rt = Path(rt_dir)
        tmp_rt = rt.parent / f".{runtime_id}.staging.{os.getpid()}"
        if tmp_rt.exists():
            shutil.rmtree(tmp_rt)
        (tmp_rt / "bin").mkdir(parents=True)
        (tmp_rt / "lib").mkdir(parents=True)
        (tmp_rt / "sdk").mkdir(parents=True)
        shutil.copy2(bin_path, tmp_rt / "bin" / "marrow")
        (tmp_rt / "bin" / "marrow").chmod(0o755)
        shutil.copy2(lib_path, tmp_rt / "lib" / "libmarrow.so")
        shutil.copy2(agent_jar, tmp_rt / "lib" / "marrow-agent-core.jar")
        shutil.copy2(bridge_jar, tmp_rt / "lib" / "marrow-bridge-core.jar")
        with tarfile.open(sdk_tar, "r:gz") as tf:
            tf.extractall(tmp_rt / "sdk")
        (tmp_rt / "fleet-runtime.json").write_text(meta_json, encoding="utf-8")
        if rt.exists():
            shutil.rmtree(rt)
        tmp_rt.rename(rt)
        ver = subprocess.check_output([str(rt / "bin" / "marrow"), "--version"], text=True).strip()
        _log(f"[{host.name}] installed {runtime_id} ({ver}) at {rt_dir}")
        return

    # Remote Linux host
    tmp_remote = f"{host.resolved_fleet_root}/tmp/rt-stage-{runtime_id}-{os.getpid()}"
    push_file(host, bin_path, f"{tmp_remote}/bin/marrow", executable=True)
    push_file(host, lib_path, f"{tmp_remote}/lib/libmarrow.so", executable=True)
    push_file(host, agent_jar, f"{tmp_remote}/lib/marrow-agent-core.jar")
    push_file(host, bridge_jar, f"{tmp_remote}/lib/marrow-bridge-core.jar")
    push_file(host, sdk_tar, f"{tmp_remote}/sdk.tar.gz")
    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as mf:
        mf.write(meta_json)
        mf_path = Path(mf.name)
    try:
        push_file(host, mf_path, f"{tmp_remote}/fleet-runtime.json")
    finally:
        mf_path.unlink(missing_ok=True)

    install_sh = f"""
set -euo pipefail
STG={shlex.quote(tmp_remote)}
DST={shlex.quote(rt_dir)}
trap 'rm -rf "$STG"' EXIT
mkdir -p "$STG/sdk" "$(dirname "$DST")"
tar -xzf "$STG/sdk.tar.gz" -C "$STG/sdk"
rm -f "$STG/sdk.tar.gz"
rm -rf "$DST"
mv "$STG" "$DST"
"$DST/bin/marrow" --version
"""
    res = run_linux(host, install_sh, timeout=180)
    if not res.ok():
        raise RuntimeError(f"[{host.name}] installing {runtime_id} failed:\n{res.stdout}\n{res.stderr}")
    _log(f"[{host.name}] installed {runtime_id} ({res.stdout.strip()}) at {rt_dir}")


def _build_and_install_windows_runtime(
    cfg: FleetConfig,
    host: HostConfig,
    runtime_id: str,
    meta: dict[str, Any],
    agent_jar: Path,
    bridge_jar: Path,
    sdk_tar: Path,
) -> None:
    rt_dir = host.runtime_dir_for(runtime_id)
    tmp_remote = f"{host.fleet_root}\\tmp\\rt-build-{runtime_id}-{os.getpid()}"
    _log(f"[{host.name}] pushing source/SDK + host JARs & compiling Windows native {runtime_id}...")
    push_file(host, sdk_tar, f"{tmp_remote}\\sdk.tar.gz")
    push_file(host, agent_jar, f"{tmp_remote}\\marrow-agent-core.jar")
    push_file(host, bridge_jar, f"{tmp_remote}\\marrow-bridge-core.jar")
    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as mf:
        mf.write(json.dumps(meta, indent=2) + "\n")
        mf_path = Path(mf.name)
    try:
        push_file(host, mf_path, f"{tmp_remote}\\fleet-runtime.json")
    finally:
        mf_path.unlink(missing_ok=True)

    blood_exe = host.blood_bin or f"{host.fleet_root}\\blood\\{cfg.blood_version}\\bin\\blood.exe"
    ps = f"""
$ErrorActionPreference = 'Stop'
$stg = '{tmp_remote}'
$dst = '{rt_dir}'
$bloodExe = '{blood_exe}'
$llvmBin = '{host.fleet_root}\\tools\\llvm\\bin'
$clangExe = Join-Path $llvmBin 'clang.exe'
if (-not (Test-Path $clangExe)) {{
  $c = Get-Command clang.exe -ErrorAction SilentlyContinue
  if ($c) {{ $clangExe = $c.Source; $llvmBin = Split-Path -Parent $clangExe }}
}}
if (-not (Test-Path $bloodExe)) {{ throw "Missing blood.exe at $bloodExe" }}
if (-not (Test-Path $clangExe)) {{ throw "Missing clang.exe at $clangExe" }}

try {{
  $rtStage = Join-Path $stg 'rt'
  $sdkDir = Join-Path $rtStage 'sdk'
  $binDir = Join-Path $rtStage 'bin'
  $libDir = Join-Path $rtStage 'lib'
  New-Item -ItemType Directory -Force -Path $sdkDir, $binDir, $libDir | Out-Null
  & tar.exe -xzf (Join-Path $stg 'sdk.tar.gz') -C $sdkDir
  if ($LASTEXITCODE -ne 0) {{ throw "tar.exe extract failed ($LASTEXITCODE)" }}

  $env:PATH = "$(Split-Path -Parent $bloodExe);$llvmBin;$env:PATH"
  $env:BLOOD_CC = $clangExe
  $env:NO_COLOR = '1'
  $dbDir = Join-Path $stg 'blood-db'
  $bcache = Join-Path $stg 'blood-cache'
  New-Item -ItemType Directory -Force -Path $bcache | Out-Null
  $env:BLOOD_CACHE_DIR = $bcache

  Push-Location $sdkDir
  try {{
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $bloodExe --no-color --db $dbDir build cli.main --opt=2 -o (Join-Path $binDir 'marrow.exe') 2>&1 | Tee-Object -Variable cliOut | Out-Null
    $rc1 = $LASTEXITCODE
    if ($rc1 -ne 0) {{ throw ("Windows cli.main build failed (rc=$rc1):`n" + (($cliOut | Select-Object -Last 30) -join "`n")) }}
    & $bloodExe --no-color --db $dbDir build runtime --cdylib --opt=2 -o (Join-Path $libDir 'marrow.dll') 2>&1 | Tee-Object -Variable rtOut | Out-Null
    $rc2 = $LASTEXITCODE
    if ($rc2 -ne 0) {{ throw ("Windows runtime build failed (rc=$rc2):`n" + (($rtOut | Select-Object -Last 30) -join "`n")) }}
    $ErrorActionPreference = $prev
  }} finally {{
    Pop-Location
  }}

  Copy-Item -Force (Join-Path $stg 'marrow-agent-core.jar') (Join-Path $libDir 'marrow-agent-core.jar')
  Copy-Item -Force (Join-Path $stg 'marrow-bridge-core.jar') (Join-Path $libDir 'marrow-bridge-core.jar')
  Copy-Item -Force (Join-Path $stg 'fleet-runtime.json') (Join-Path $rtStage 'fleet-runtime.json')

  New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null
  if (Test-Path $dst) {{ Remove-Item -Recurse -Force $dst }}
  Move-Item -Force $rtStage $dst
  $ver = (& (Join-Path $dst 'bin\\marrow.exe') --version 2>&1 | Select-Object -First 1)
  Write-Output "$ver"
}} finally {{
  Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $stg
}}
"""
    res = run_windows_ps(host, ps, timeout=600)
    if not res.ok():
        raise RuntimeError(f"[{host.name}] Windows runtime build failed:\n{res.stdout}\n{res.stderr}")
    ver_line = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else runtime_id
    _log(f"[{host.name}] installed {runtime_id} ({ver_line}) at {rt_dir}")


def build_and_install_runtime(
    cfg: FleetConfig,
    hosts: list[HostConfig],
    *,
    ref: str | None = None,
    repo: str | None = None,
    force: bool = False,
) -> str:
    """Resolve ref/repo, build commit-keyed Marrow runtime, and install side-by-side on hosts."""
    spec = resolve_marrow_ref(cfg, ref=ref, repo=repo)
    runtime_id: str = spec["runtime_id"]
    _log(f"==> Resolving Marrow runtime '{runtime_id}' (commit {spec['commit'][:12]} from {spec['repo']})")

    need_hosts: list[HostConfig] = []
    if force:
        need_hosts = list(hosts)
    else:
        with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as ex:
            checks = list(ex.map(lambda h: (h, _host_has_runtime(h, runtime_id)), hosts))
        for h, present in checks:
            if present:
                _log(f"[{h.name}] runtime {runtime_id} already installed (cache hit)")
            else:
                need_hosts.append(h)

    if not need_hosts:
        return runtime_id

    meta = {
        "runtime_id": runtime_id,
        "commit": spec["commit"],
        "repo": spec["repo"],
        "blood_version": cfg.blood_version,
        "mc_version": cfg.mc_version,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    tmp_root = Path(cfg.controller_host.resolved_fleet_root) / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"marrow-rt-{runtime_id}-", dir=tmp_root) as td:
        td_path = Path(td)
        src_dir = td_path / "src"
        _export_source_tree(spec, src_dir)

        sdk_tar = td_path / f"marrow-sdk-{runtime_id}.tar.gz"
        _stage_sdk_tarball(src_dir, sdk_tar)
        agent_jar, bridge_jar = _build_host_jars_local(cfg, src_dir)

        # Determine which native builds are needed and run Linux + Windows builds in parallel!
        linux_hosts_by_cpu: dict[str | None, list[HostConfig]] = {}
        win_hosts: list[HostConfig] = []
        for h in need_hosts:
            if h.is_windows:
                win_hosts.append(h)
            else:
                linux_hosts_by_cpu.setdefault(h.blood_cpu, []).append(h)

        def build_and_push_all_linux() -> None:
            # Run local Linux Blood builds sequentially so each gets full CPU/L3 bandwidth
            # while remote Windows hosts compile concurrently on their own hardware.
            for cpu, grp in sorted(linux_hosts_by_cpu.items(), key=lambda kv: kv[0] or ""):
                out_dir = td_path / f"linux-{cpu or 'v3'}"
                bin_p, lib_p = _build_linux_native(cfg, src_dir, out_dir, cpu)
                for h in grp:
                    _install_linux_host_runtime(h, runtime_id, meta, bin_p, lib_p, agent_jar, bridge_jar, sdk_tar)

        tasks = []
        with ThreadPoolExecutor(max_workers=max(1, (1 if linux_hosts_by_cpu else 0) + len(win_hosts))) as ex:
            if linux_hosts_by_cpu:
                tasks.append(ex.submit(build_and_push_all_linux))
            for wh in win_hosts:
                tasks.append(ex.submit(_build_and_install_windows_runtime, cfg, wh, runtime_id, meta, agent_jar, bridge_jar, sdk_tar))
            for t in tasks:
                t.result()

    return runtime_id


def list_host_runtimes(cfg: FleetConfig, hosts: list[HostConfig]) -> dict[str, list[dict[str, Any]]]:
    """List installed Marrow runtimes (pinned release + git-*/local-*) on each host."""
    def poll_one(host: HostConfig) -> tuple[str, list[dict[str, Any]]]:
        parent = host.runtimes_parent_dir
        if not host.is_windows:
            script = (
                f"python3 - {shlex.quote(parent)} <<'PY'\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "root = Path(sys.argv[1])\n"
                "items = []\n"
                "if root.is_dir():\n"
                "    for d in sorted(root.iterdir()):\n"
                "        if not d.is_dir() or d.name.startswith('.'):\n"
                "            continue\n"
                "        ok = (d / 'bin/marrow').is_file() and (d / 'lib/libmarrow.so').is_file() and (d / 'lib/marrow-agent-core.jar').is_file()\n"
                "        meta = {}\n"
                "        mp = d / 'fleet-runtime.json'\n"
                "        if mp.is_file():\n"
                "            try:\n"
                "                meta = json.loads(mp.read_text(encoding='utf-8'))\n"
                "            except Exception:\n"
                "                pass\n"
                "        items.append({'id': d.name, 'ready': ok, 'commit': (meta.get('commit') or '')[:10] or None, 'built_at': meta.get('built_at')})\n"
                "print(json.dumps(items))\n"
                "PY\n"
            )
            res = run_linux(host, script, timeout=20)
            if not res.ok():
                return host.name, []
            return host.name, json.loads(res.stdout.strip().splitlines()[-1])

        ps = f"""
$root = '{parent}'
$items = @()
if (Test-Path $root) {{
  foreach ($d in @(Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue | Sort-Object Name)) {{
    $ok = (Test-Path (Join-Path $d.FullName 'bin\\marrow.exe')) -and (Test-Path (Join-Path $d.FullName 'lib\\marrow.dll')) -and (Test-Path (Join-Path $d.FullName 'lib\\marrow-agent-core.jar'))
    $meta = $null
    $mp = Join-Path $d.FullName 'fleet-runtime.json'
    if (Test-Path $mp) {{ try {{ $meta = Get-Content -Raw $mp | ConvertFrom-Json }} catch {{}} }}
    $items += [ordered]@{{
      id = $d.Name
      ready = $ok
      commit = $(if ($meta -and $meta.commit) {{ $meta.commit.Substring(0, [Math]::Min(10, $meta.commit.Length)) }} else {{ $null }})
      built_at = $(if ($meta) {{ $meta.built_at }} else {{ $null }})
    }}
  }}
}}
Write-Output (ConvertTo-Json -InputObject @($items) -Compress)
"""
        res = run_windows_ps(host, ps, timeout=20)
        if not res.ok():
            return host.name, []
        return host.name, json.loads(res.stdout.strip().splitlines()[-1])

    out: dict[str, list[dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as ex:
        for hn, lst in ex.map(poll_one, hosts):
            out[hn] = lst
    return out
