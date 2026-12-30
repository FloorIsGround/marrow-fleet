"""Minecraft 26.4.1 minimal client & server cache planner (Linux + Windows natives)."""

from __future__ import annotations

import hashlib
import json
import urllib.request
from pathlib import Path
from typing import Any


MOJANG_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def resolve_server_jar_info(mc_version: str) -> dict[str, Any]:
    """Resolve Mojang official server.jar URL and SHA-1 for mc_version."""
    with urllib.request.urlopen(MOJANG_MANIFEST_URL, timeout=20) as resp:
        manifest = json.loads(resp.read().decode("utf-8"))
    ver_entry = next((v for v in manifest.get("versions", []) if v.get("id") == mc_version), None)
    if not ver_entry:
        raise RuntimeError(f"Minecraft version {mc_version} not found in Mojang manifest")
    ver_url = ver_entry["url"]
    if not ver_url.startswith("https://piston-meta.mojang.com/"):
        raise RuntimeError(f"Unexpected version URL: {ver_url}")
    with urllib.request.urlopen(ver_url, timeout=20) as resp:
        ver_meta = json.loads(resp.read().decode("utf-8"))
    server = ver_meta["downloads"]["server"]
    url = server["url"]
    if not url.startswith("https://piston-data.mojang.com/"):
        raise RuntimeError(f"Unexpected server.jar URL: {url}")
    return {"url": url, "sha1": server["sha1"], "size": server.get("size", 0)}


def _maven_to_relpath(coord: str, classifier: str | None = None) -> str:
    """Convert Maven group:artifact:version[:classifier] to Prism libraries/ relative path."""
    parts = coord.split(":")
    group = parts[0].replace(".", "/")
    artifact = parts[1]
    version = parts[2]
    cls = classifier or (parts[3] if len(parts) > 3 else None)
    if cls:
        return f"libraries/{group}/{artifact}/{version}/{artifact}-{version}-{cls}.jar"
    return f"libraries/{group}/{artifact}/{version}/{artifact}-{version}.jar"


def _rule_matches_os(rules: list[dict[str, Any]] | None, target_os: str, target_arch: str = "x86_64") -> bool:
    """Evaluate PrismLauncher/Mojang library OS rules for target_os ('linux'|'windows')."""
    if not rules:
        return True
    os_name_map = {"linux": "linux", "windows": "windows", "macos": "osx"}
    want_os = os_name_map[target_os]
    allowed = False
    for rule in rules:
        action = rule.get("action", "allow")
        os_cond = rule.get("os")
        matched = True
        if os_cond:
            cond_name = os_cond.get("name")
            if cond_name:
                # Prism uses names like "windows", "windows-arm64", "linux", "linux-arm64"
                if target_arch == "x86_64":
                    matched = cond_name == want_os
                else:
                    matched = cond_name == f"{want_os}-{target_arch}"
            cond_arch = os_cond.get("arch")
            if matched and cond_arch:
                matched = cond_arch in ("x86_64", "amd64") if target_arch == "x86_64" else cond_arch == target_arch
        if matched:
            allowed = action == "allow"
    return allowed


def build_minimal_prism_manifest(
    local_prism_root: Path,
    mc_version: str,
    target_os: str,
    target_arch: str = "x86_64",
) -> dict[str, Any]:
    """Compute minimal PrismLauncher file list for mc_version + target_os.

    Returns:
      {
        "meta_files": [...],         # relative paths under prism_root
        "local_copy_files": [...],   # files already present in local_prism_root
        "remote_downloads": [        # OS-specific files to fetch on target host
          {"relpath": ..., "url": ..., "sha1": ..., "size": ...}
        ]
      }
    """
    mc_meta_rel = f"meta/net.minecraft/{mc_version}.json"
    mc_meta_path = local_prism_root / mc_meta_rel
    if not mc_meta_path.exists():
        raise FileNotFoundError(f"Missing PrismLauncher meta: {mc_meta_path}")
    mc_meta = json.loads(mc_meta_path.read_text(encoding="utf-8"))

    # Resolve required LWJGL version from requires[]
    lwjgl_ver = None
    for req in mc_meta.get("requires", []):
        if req.get("uid") == "org.lwjgl3":
            lwjgl_ver = req.get("suggests") or req.get("equals")
            break
    if not lwjgl_ver:
        raise RuntimeError(f"Could not resolve org.lwjgl3 version in {mc_meta_path}")
    lwjgl_meta_rel = f"meta/org.lwjgl3/{lwjgl_ver}.json"
    lwjgl_meta_path = local_prism_root / lwjgl_meta_rel
    if not lwjgl_meta_path.exists():
        raise FileNotFoundError(f"Missing PrismLauncher LWJGL meta: {lwjgl_meta_path}")
    lwjgl_meta = json.loads(lwjgl_meta_path.read_text(encoding="utf-8"))

    local_copy: list[str] = [mc_meta_rel, lwjgl_meta_rel]
    remote_downloads: list[dict[str, Any]] = []
    seen: set[str] = set(local_copy)

    def register_artifact(rel: str, url: str | None, sha1: str | None, size: int = 0) -> None:
        if rel in seen:
            return
        seen.add(rel)
        if (local_prism_root / rel).exists():
            local_copy.append(rel)
        elif url:
            remote_downloads.append({"relpath": rel, "url": url, "sha1": sha1 or "", "size": size})

    # 1. Main Minecraft client jar
    main_jar = mc_meta.get("mainJar", {})
    main_art = main_jar.get("downloads", {}).get("artifact", {})
    if main_jar.get("name"):
        rel = _maven_to_relpath(main_jar["name"])
        register_artifact(rel, main_art.get("url"), main_art.get("sha1"), main_art.get("size", 0))

    # 2. Asset index + all referenced asset objects
    asset_idx = mc_meta.get("assetIndex", {})
    idx_id = asset_idx.get("id")
    if idx_id:
        idx_rel = f"assets/indexes/{idx_id}.json"
        register_artifact(idx_rel, asset_idx.get("url"), asset_idx.get("sha1"), asset_idx.get("size", 0))
        idx_path = local_prism_root / idx_rel
        if idx_path.exists():
            idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
            for obj in idx_data.get("objects", {}).values():
                h = obj["hash"]
                obj_rel = f"assets/objects/{h[:2]}/{h}"
                register_artifact(
                    obj_rel,
                    f"https://resources.download.minecraft.net/{h[:2]}/{h}",
                    h,
                    obj.get("size", 0),
                )

    # 3. MC + LWJGL libraries filtered for target_os
    for meta_doc in (mc_meta, lwjgl_meta):
        for lib in meta_doc.get("libraries", []):
            if not _rule_matches_os(lib.get("rules"), target_os, target_arch):
                continue
            name = lib.get("name", "")
            # Skip arm64/x86-32 native artifacts when targeting x86_64
            low = name.lower()
            if target_arch == "x86_64" and ("arm64" in low or "aarch64" in low or "windows-x86" in low):
                continue
            downloads = lib.get("downloads", {})
            art = downloads.get("artifact")
            if art:
                rel = f"libraries/{art['path']}" if art.get("path") else _maven_to_relpath(name)
                register_artifact(rel, art.get("url"), art.get("sha1"), art.get("size", 0))
            natives = lib.get("natives", {})
            classifiers = downloads.get("classifiers", {})
            if natives and target_os in natives:
                cls_key = natives[target_os].replace("${arch}", "64")
                cls_art = classifiers.get(cls_key)
                if cls_art:
                    rel = f"libraries/{cls_art['path']}" if cls_art.get("path") else _maven_to_relpath(name, cls_key)
                    register_artifact(rel, cls_art.get("url"), cls_art.get("sha1"), cls_art.get("size", 0))

    return {
        "mc_version": mc_version,
        "lwjgl_version": lwjgl_ver,
        "target_os": target_os,
        "local_copy_files": local_copy,
        "remote_downloads": remote_downloads,
    }
