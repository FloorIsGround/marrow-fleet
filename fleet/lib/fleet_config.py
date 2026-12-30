"""Configuration loader and host models for marrow-fleet."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


FLEET_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = FLEET_DIR.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "fleet.json"


def resolve_default_config_path() -> Path:
    """Resolve fleet.json from MARROW_FLEET_CONFIG, CWD, XDG config, or repo root."""
    env_cfg = os.environ.get("MARROW_FLEET_CONFIG")
    if env_cfg:
        return Path(os.path.expanduser(env_cfg))
    candidates = [
        Path.cwd() / "fleet.json",
        Path.home() / ".config/marrow-fleet/fleet.json",
        REPO_ROOT / "fleet.json",
        FLEET_DIR / "fleet.json",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return DEFAULT_CONFIG_PATH


@dataclass(frozen=True)
class RetentionPolicy:
    retention_days: int = 7
    max_runs: int = 50
    max_runs_gb: int = 10
    tmp_max_age_hours: int = 4
    cache_retention_days: int = 14
    max_cache_gb: int = 5
    runtime_retention_days: int = 14
    max_custom_runtimes: int = 5
    log_max_bytes: int = 5 * 1024 * 1024


@dataclass(frozen=True)
class HostConfig:
    name: str
    label: str
    ip: str
    os_name: str  # "linux" | "windows"
    arch: str
    transport: str  # "local" | "ssh"
    ssh_host: str | None
    fleet_root: str
    marrow_runtime_dir: str
    prism_dir: str
    java_bin: str
    blood_bin: str | None
    blood_toolchain: str | None
    blood_cpu: str | None
    can_compile: bool
    max_parallel_cpu: int
    max_parallel_gpu: int
    default_vk_icd: str | None
    gpu_vk_icd: str | None
    default_render: str
    max_runs_gb: int
    enabled: bool = True

    def expanded_local(self, raw: str) -> str:
        if self.transport == "local" and self.os_name == "linux":
            return os.path.expanduser(raw)
        return raw

    @property
    def resolved_fleet_root(self) -> str:
        return self.expanded_local(self.fleet_root)

    @property
    def resolved_marrow_runtime_dir(self) -> str:
        return self.expanded_local(self.marrow_runtime_dir)

    @property
    def resolved_prism_dir(self) -> str:
        return self.expanded_local(self.prism_dir)

    @property
    def resolved_java_bin(self) -> str:
        return self.expanded_local(self.java_bin)

    @property
    def resolved_blood_bin(self) -> str | None:
        return self.expanded_local(self.blood_bin) if self.blood_bin else None

    @property
    def is_windows(self) -> bool:
        return self.os_name == "windows"

    @property
    def runtimes_parent_dir(self) -> str:
        rt = self.resolved_marrow_runtime_dir
        if self.is_windows:
            return rt.rsplit("\\", 1)[0]
        return os.path.dirname(rt.rstrip("/"))

    def runtime_dir_for(self, runtime_id: str | None) -> str:
        if not runtime_id:
            return self.resolved_marrow_runtime_dir
        if self.is_windows:
            return f"{self.runtimes_parent_dir}\\{runtime_id}"
        return f"{self.runtimes_parent_dir}/{runtime_id}"


@dataclass(frozen=True)
class FleetConfig:
    marrow_version: str
    blood_version: str
    mc_version: str
    retention: RetentionPolicy
    defaults: dict[str, Any]
    hosts: dict[str, HostConfig] = field(default_factory=dict)
    config_path: Path = DEFAULT_CONFIG_PATH
    accept_mojang_eula: bool = False

    @property
    def controller_host(self) -> HostConfig:
        """Return the local controller host used for builds, git mirrors, and MC cache seeding."""
        for h in self.hosts.values():
            if h.transport == "local" and h.enabled:
                return h
        for h in self.hosts.values():
            if h.transport == "local":
                return h
        raise RuntimeError(
            f"No host with transport='local' defined in {self.config_path}. "
            "Run 'marrow-fleet init' or add a local host entry in fleet.json."
        )

    def select_hosts(self, spec: str | None) -> list[HostConfig]:
        if not spec or spec.strip().lower() == "all":
            return [h for h in self.hosts.values() if h.enabled]
        chosen: list[HostConfig] = []
        seen: set[str] = set()
        for raw in spec.split(","):
            key = raw.strip().lstrip(".")
            if not key:
                continue
            if key not in self.hosts:
                # Allow matching by ssh_host or IP
                matched = next(
                    (
                        h
                        for h in self.hosts.values()
                        if h.ssh_host == key or h.ip == key or h.ip.endswith(f".{key}")
                    ),
                    None,
                )
                if matched is None:
                    valid = ", ".join(self.hosts.keys())
                    raise ValueError(f"Unknown host '{raw}'. Available: {valid}")
                key = matched.name
            if key not in seen:
                seen.add(key)
                chosen.append(self.hosts[key])
        if not chosen:
            raise ValueError("No hosts selected")
        return chosen


def load_config(path: str | Path | None = None) -> FleetConfig:
    cfg_path = Path(os.path.expanduser(str(path))) if path else resolve_default_config_path()
    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"Fleet config not found: {cfg_path}\n"
            "Create one with 'marrow-fleet init' (or copy fleet.example.json to fleet.json "
            "or pass --config /path/to/fleet.json)."
        )
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    ret_raw = data.get("retention", {})
    retention = RetentionPolicy(
        retention_days=int(ret_raw.get("retention_days", 7)),
        max_runs=int(ret_raw.get("max_runs", 50)),
        max_runs_gb=int(ret_raw.get("max_runs_gb", 10)),
        tmp_max_age_hours=int(ret_raw.get("tmp_max_age_hours", 4)),
        cache_retention_days=int(ret_raw.get("cache_retention_days", 14)),
        max_cache_gb=int(ret_raw.get("max_cache_gb", 5)),
        runtime_retention_days=int(ret_raw.get("runtime_retention_days", 14)),
        max_custom_runtimes=int(ret_raw.get("max_custom_runtimes", 5)),
        log_max_bytes=int(ret_raw.get("log_max_bytes", 5 * 1024 * 1024)),
    )
    hosts: dict[str, HostConfig] = {}
    for name, h in data.get("hosts", {}).items():
        hosts[name] = HostConfig(
            name=name,
            label=h.get("label", name),
            ip=h.get("ip", "127.0.0.1" if h.get("transport") == "local" else ""),
            os_name=h["os"],
            arch=h.get("arch", "x86_64"),
            transport=h["transport"],
            ssh_host=h.get("ssh_host"),
            fleet_root=h["fleet_root"],
            marrow_runtime_dir=h["marrow_runtime_dir"],
            prism_dir=h["prism_dir"],
            java_bin=h["java_bin"],
            blood_bin=h.get("blood_bin"),
            blood_toolchain=h.get("blood_toolchain"),
            blood_cpu=h.get("blood_cpu"),
            can_compile=bool(h.get("can_compile", False)),
            max_parallel_cpu=int(h.get("max_parallel_cpu", 2)),
            max_parallel_gpu=int(h.get("max_parallel_gpu", 1)),
            default_vk_icd=h.get("default_vk_icd"),
            gpu_vk_icd=h.get("gpu_vk_icd"),
            default_render=h.get("default_render", "headless"),
            max_runs_gb=int(h.get("max_runs_gb", retention.max_runs_gb)),
            enabled=bool(h.get("enabled", True)),
        )
    env_eula = os.environ.get("MARROW_FLEET_ACCEPT_EULA", "").strip().lower() in {"1", "true", "yes"}
    return FleetConfig(
        marrow_version=data["marrow_version"],
        blood_version=data["blood_version"],
        mc_version=data["mc_version"],
        retention=retention,
        defaults=data.get("defaults", {}),
        hosts=hosts,
        config_path=cfg_path,
        accept_mojang_eula=bool(data.get("accept_mojang_eula", False)) or env_eula,
    )
