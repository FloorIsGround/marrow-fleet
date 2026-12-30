#!/usr/bin/env python3
"""Record 60 fps in-game showcase videos + review contact sheets from Marrow mc-driver.

Uses a process-local Vulkan explicit layer (vulkan-frame-tap.cpp) to copy presented
BGRA8 swapchain frames strictly between paired scenario cues (take_01_in.png /
take_01_out.png, take_02_in.png / take_02_out.png, ...), aligns monotonic frame
timestamps to the OpenAL WAV track, verifies zero black frames and audible sound,
and emits an H.264/AAC MP4 plus review stills and a contact sheet.

Requires Linux with Vulkan headers, a C++17 compiler, FFmpeg (libx264rgb, libx264,
aac), ffprobe, and an existing local Marrow + Minecraft 26.4.1 (PrismLauncher) install.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import os
import re
import shutil
import signal
import struct
import subprocess as sp
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from typing import Any

CAPTURE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CAPTURE_DIR.parent
LAYER_NAME = "VK_LAYER_MARROW_capture"
FFMPEG_BASE = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]


def _terminate(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)


def _check_prereqs(cxx: str, require_audio: bool) -> None:
    for prog in ("ffmpeg", "ffprobe", cxx):
        if shutil.which(prog) is None:
            raise RuntimeError(f"Required tool not found on PATH: {prog}")
    enc = sp.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)
    needed = ["libx264rgb", "libx264"] + (["aac"] if require_audio else [])
    for codec in needed:
        if not re.search(rf"^\s*[A-Z.]+\s+{re.escape(codec)}\b", enc, re.M):
            raise RuntimeError(f"FFmpeg is missing required encoder: {codec}")


def _resolve_runtime_paths(args: argparse.Namespace) -> dict[str, Path]:
    """Resolve marrow, libmarrow.so, marrow-agent-core.jar, java, and Prism dir."""
    fleet_host: dict[str, Any] = {}
    cfg_candidates = []
    if args.config:
        cfg_candidates.append(Path(os.path.expanduser(args.config)))
    elif os.environ.get("MARROW_FLEET_CONFIG"):
        cfg_candidates.append(Path(os.path.expanduser(os.environ["MARROW_FLEET_CONFIG"])))
    else:
        cfg_candidates.extend([
            Path.cwd() / "fleet.json",
            Path.home() / ".config/marrow-fleet/fleet.json",
            REPO_ROOT / "fleet.json",
        ])
    for cand in cfg_candidates:
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                hosts = data.get("hosts", {})
                fleet_host = next((h for h in hosts.values() if h.get("transport") == "local"), {})
                break
            except Exception:
                pass

    rt_raw = (
        args.runtime_dir
        or os.environ.get("MARROW_RUNTIME_DIR")
        or fleet_host.get("marrow_runtime_dir")
        or "~/.local/share/marrow"
    )
    rt_dir = Path(os.path.expanduser(rt_raw)).resolve()

    marrow_bin = Path(os.path.expanduser(args.marrow_bin)) if args.marrow_bin else (
        rt_dir / "bin/marrow" if (rt_dir / "bin/marrow").is_file() else Path(shutil.which("marrow") or "marrow")
    )
    dll = Path(os.path.expanduser(args.dll)) if args.dll else (
        Path(os.path.expanduser(os.environ["MARROW_LIB"])) if os.environ.get("MARROW_LIB") else rt_dir / "lib/libmarrow.so"
    )
    agent_jar = Path(os.path.expanduser(args.agent_jar)) if args.agent_jar else (
        Path(os.path.expanduser(os.environ["AGENT_JAR"])) if os.environ.get("AGENT_JAR") else rt_dir / "lib/marrow-agent-core.jar"
    )

    if args.java:
        java_bin = Path(os.path.expanduser(args.java))
    elif os.environ.get("JAVA_HOME"):
        java_bin = Path(os.path.expanduser(os.environ["JAVA_HOME"])) / "bin/java"
    elif fleet_host.get("java_bin"):
        java_bin = Path(os.path.expanduser(fleet_host["java_bin"]))
    else:
        java_bin = Path(shutil.which("java") or "java")

    if args.prism:
        prism_dir = Path(os.path.expanduser(args.prism))
    elif os.environ.get("PRISM_DIR") or os.environ.get("PRISM"):
        prism_dir = Path(os.path.expanduser(os.environ.get("PRISM_DIR") or os.environ["PRISM"]))
    elif fleet_host.get("prism_dir"):
        prism_dir = Path(os.path.expanduser(fleet_host["prism_dir"]))
    else:
        prism_dir = Path.home() / ".local/share/PrismLauncher"
        flatpak = Path.home() / ".var/app/org.prismlauncher.PrismLauncher/data/PrismLauncher"
        if (flatpak / "meta").is_dir():
            prism_dir = flatpak

    paths = {
        "marrow": marrow_bin.resolve() if marrow_bin.exists() else marrow_bin,
        "dll": dll.resolve(),
        "agent_jar": agent_jar.resolve(),
        "java": java_bin.resolve() if java_bin.exists() else java_bin,
        "prism": prism_dir.resolve(),
    }
    for label, p in paths.items():
        if not p.exists():
            raise FileNotFoundError(
                f"Missing required {label} path: {p}\n"
                "Pass --runtime-dir / --java / --prism / --dll / --agent-jar or configure fleet.json."
            )
    return paths


def build_layer(layer_dir: Path, cxx: str) -> None:
    lib = layer_dir / "camera.so"
    sp.run(
        [cxx, "-std=c++17", "-O2", "-shared", "-fPIC", "-pthread",
         str(CAPTURE_DIR / "vulkan-frame-tap.cpp"), "-o", str(lib)],
        check=True,
    )
    layer = {
        "name": LAYER_NAME,
        "type": "GLOBAL",
        "library_path": str(lib),
        "api_version": "1.3.0",
        "implementation_version": "1",
        "description": "Marrow process-local gameplay capture layer",
    }
    (layer_dir / "camera.json").write_text(
        json.dumps({"file_format_version": "1.2.0", "layer": layer}, indent=2) + "\n",
        encoding="utf-8",
    )


@contextmanager
def spool_frames(work: Path, width: int, height: int):
    pipe = work / "picture.raw"
    os.mkfifo(pipe)
    command = FFMPEG_BASE + [
        "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{width}x{height}",
        "-framerate", "120", "-i", "pipe:0",
        "-c:v", "libx264rgb", "-crf", "0", "-preset", "ultrafast",
        "-threads", str(min(8, os.cpu_count() or 4)),
        "-pix_fmt", "bgr0", str(work / "source.mkv"),
    ]
    reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(reader, "rb", buffering=0) as src, pipe.open("wb", buffering=0) as keep:
        os.set_blocking(reader, True)
        with sp.Popen(command, stdin=src) as encoder:
            src.close()
            try:
                yield
            finally:
                keep.close()
        if encoder.returncode:
            raise RuntimeError("Lossless capture encoding failed")


def capture(
    scenario: Path,
    proof: Path,
    work: Path,
    layer_dir: Path,
    paths: dict[str, Path],
    clot: Path | None,
    *,
    mc_version: str,
    width: int,
    height: int,
    render_mode: str,
    timeout_sec: int,
    take_timeout_sec: int,
    capture_audio: bool,
) -> tuple[list[tuple[float, float, list[tuple[float, int]]]], Path | None]:
    doc = json.loads(scenario.read_text(encoding="utf-8"))
    all_steps = list(doc.get("preamble", [])) + list(doc.get("steps", []))
    cues = [
        a["save"]
        for a in all_steps
        if isinstance(a, dict) and a.get("type") == "screenshot" and str(a.get("save", "")).startswith("take_")
    ]
    expected_cues = [
        f"take_{i + 1:02}_{edge}.png"
        for i in range(len(cues) // 2)
        for edge in ("in", "out")
    ]
    if not cues or cues != expected_cues:
        raise ValueError(
            "Scenario must contain paired screenshot cues: take_01_in.png, take_01_out.png, ... "
            f"(found: {cues})"
        )

    wav = (proof / "openal.wav") if capture_audio else None
    env = dict(
        os.environ,
        TMPDIR=str(work),
        VK_LAYER_PATH=str(layer_dir),
        VK_INSTANCE_LAYERS=LAYER_NAME,
        MARROW_CAPTURE_DIR=str(work),
    )
    if render_mode == "headless":
        env.setdefault("SDL_VIDEO_DRIVER", "offscreen")

    command = [
        str(paths["marrow"]), "mc-driver",
        "--mc", mc_version,
        "--headless" if render_mode == "headless" else "--no-headless",
        "--require-runtime",
        "--java", str(paths["java"]),
        "--prism", str(paths["prism"]),
        "--agent-jar", str(paths["agent_jar"]),
        "--dll", str(paths["dll"]),
        "--scenario", str(scenario),
        "--strict-input", "--strict-logs", "--fail-fast",
        "--width", str(width), "--height", str(height),
        "--timeout-sec", str(timeout_sec),
        "--out-dir", str(proof),
    ]
    if clot is not None:
        command += ["--clot", str(clot)]
    if wav is not None:
        command += ["--audio-wav", str(wav)]

    print(f"Starting Minecraft {mc_version} at {width}x{height} ({render_mode}). Proof: {proof}")
    with (proof / "driver.log").open("w", encoding="utf-8") as log:
        game = sp.Popen(command, stdout=log, stderr=sp.STDOUT, start_new_session=True, env=env)

    takes: list[tuple[float, float, list[tuple[float, int]]]] = []
    marker = work / "take"
    deadline = time.monotonic() + timeout_sec + 90
    try:
        for start_cue, end_cue in zip(cues[::2], cues[1::2]):
            while not (proof / start_cue).exists() and game.poll() is None:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"Timed out waiting for cue {start_cue}")
                time.sleep(0.005)
            if game.poll() is not None:
                break
            cam_log = work / "camera.log"
            if not cam_log.exists() or f"enabled 1 {width}x{height} format=44" not in cam_log.read_text(errors="replace"):
                raise RuntimeError(
                    f"Game capture requires a readable BGRA8 Vulkan swapchain at {width}x{height} "
                    f"(check {cam_log})"
                )
            samples: list[tuple[float, int]] = []
            t0 = time.monotonic()
            marker.touch()
            while not (proof / end_cue).exists() and game.poll() is None:
                now = time.monotonic()
                if now > deadline or now - t0 > take_timeout_sec:
                    raise TimeoutError(f"Timed out waiting for cue {end_cue}")
                if wav is not None and wav.exists():
                    samples.append((now, wav.stat().st_size))
                time.sleep(0.008)
            marker.unlink(missing_ok=True)
            t1 = time.monotonic()
            if not (proof / end_cue).exists():
                break
            takes.append((t0, t1, samples))
            print(f"  Take {len(takes):2d}   {t1 - t0:.2f}s")
        code = game.wait(timeout=max(1, deadline - time.monotonic()))
    finally:
        marker.unlink(missing_ok=True)
        if game.poll() is None:
            os.killpg(game.pid, signal.SIGTERM)
            try:
                game.wait(timeout=8)
            except sp.TimeoutExpired:
                os.killpg(game.pid, signal.SIGKILL)
                game.wait()
        for fname in ("camera.log", "frames.txt"):
            if (work / fname).exists():
                shutil.copyfile(work / fname, proof / fname)
        if (proof / "driver.log").exists():
            print((proof / "driver.log").read_text(errors="replace")[-1200:].strip())

    report_path = proof / "report.json"
    report_ok = report_path.is_file() and json.loads(report_path.read_text(encoding="utf-8")).get("ok", False)
    if code or len(takes) * 2 != len(cues) or not report_ok:
        raise RuntimeError(f"Scenario or capture failed (rc={code}, takes={len(takes)}/{len(cues)//2}); see {proof}")
    if "Error" in (proof / "camera.log").read_text(errors="replace"):
        raise RuntimeError(f"Vulkan frame readback error; see {proof / 'camera.log'}")
    (proof / "audio_times.json").write_text(json.dumps(takes), encoding="utf-8")
    return takes, wav


def sample_times(times: list[float], start: float, stop: float, fps: int) -> tuple[list[int], int, float]:
    lo = bisect.bisect_left(times, start + 0.010)
    hi = bisect.bisect_left(times, stop - 0.045)
    if hi - lo < 2:
        raise RuntimeError("Take had no usable frames")
    first = times[lo]
    count = int((times[hi - 1] - first) * fps) + 1
    if hi - lo < count:
        raise RuntimeError(f"Only {hi - lo} source frames captured for a {count}-frame take at {fps} fps")
    indices: list[int] = []
    errors: list[float] = []
    left = lo
    for j in range(count):
        target = first + j / fps
        last = hi - (count - j)
        k = bisect.bisect_left(times, target, left, last)
        if k > left and target - times[k - 1] < times[k] - target:
            k -= 1
        indices.append(k)
        errors.append(abs(times[k] - target))
        left = k + 1
    return indices, hi - lo, max(errors)


def edit_timeline(
    takes: list[tuple[float, float, list[tuple[float, int]]]],
    wav: Path | None,
    work: Path,
    fps: int,
) -> tuple[list[dict[str, Any]], Path | None]:
    times = [int(row.split()[0]) / 1e9 for row in (work / "frames.txt").read_text(encoding="utf-8").splitlines()]
    raw_count = sp.check_output(
        ["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(work / "source.mkv")],
        text=True,
    ).strip()
    if int(raw_count) != len(times):
        raise RuntimeError(f"Encoded packet count ({raw_count}) != readback timestamps ({len(times)})")

    wav_data_off = 0
    wav_byte_rate = 0
    if wav is not None:
        with wav.open("rb") as f:
            header = f.read(4096)
        wav_data_off = header.index(b"data") + 8
        wav_byte_rate = struct.unpack_from("<I", header, 28)[0]

    timeline: list[dict[str, Any]] = []
    filters: list[str] = []
    total = 0
    for i, (start, stop, samples) in enumerate(takes):
        indices, captured, error = sample_times(times, start, stop, fps)
        count = len(indices)
        if error > 2 / fps:
            raise RuntimeError(
                f"Take {i + 1} missed target cadence by {error * 1000:.1f} ms (check disk/GPU load)"
            )
        duration = count / fps
        audio_start: float | None = None
        if wav is not None and samples:
            clock = median((size - wav_data_off) / wav_byte_rate - t for t, size in samples)
            audio_start = max(0.0, times[indices[0]] + clock)
            filters.append(
                f"[0:a]atrim=start={audio_start:.6f}:duration={duration:.6f},asetpts=PTS-STARTPTS,"
                f"afade=t=in:d=0.02,afade=t=out:st={max(0.0, duration - 0.02):.6f}:d=0.02[a{i}]"
            )
        timeline.append({
            "start": total / fps,
            "duration": duration,
            "audio_start": audio_start,
            "frames": count,
            "samples": captured,
            "index": indices,
            "max_error_ms": round(error * 1000, 3),
        })
        total += count
        print(f"  Take {i + 1:2d}   {count} of {captured} frames   max timing error {error * 1000:.1f} ms")

    cut: Path | None = None
    if wav is not None and filters:
        filters.append("".join(f"[a{i}]" for i in range(len(filters))) + f"concat=n={len(filters)}:v=0:a=1[mix]")
        cut = work / "cut.wav"
        sp.run(
            FFMPEG_BASE + ["-i", str(wav), "-filter_complex", ";".join(filters),
                           "-map", "[mix]", "-c:a", "pcm_f32le", str(cut)],
            check=True,
        )
    return timeline, cut


def verify_media(path: Path, *, check_audio: bool) -> dict[str, float]:
    args = ["ffmpeg", "-nostdin", "-nostats", "-hide_banner", "-xerror", "-i", str(path)]
    if path.suffix == ".mp4":
        args += ["-vf", "blackdetect=d=0.06:pix_th=0.02"]
    else:
        args += ["-vn"]
    if check_audio:
        args += ["-af", "volumedetect"]
    args += ["-f", "null", "-"]
    res = sp.run(args, stderr=sp.PIPE, text=True, check=True)
    if "black_start:" in res.stderr:
        raise RuntimeError(f"Detected black frame(s) in {path.name}")
    out: dict[str, float] = {}
    if check_audio:
        mean = float(re.search(r"mean_volume:\s*([-.\d]+)\s*dB", res.stderr).group(1))
        peak = float(re.search(r"max_volume:\s*([-.\d]+)\s*dB", res.stderr).group(1))
        if mean < -75 or peak < -60:
            raise RuntimeError(f"Inaudible audio track ({mean} dB RMS, {peak} dB peak)")
        out = {"rms_db": mean, "peak_db": peak}
    return out


def extract_stills(out: Path, name: str, movie: Path, timeline: list[dict[str, Any]], count: int) -> list[float]:
    if count <= 0:
        return []
    frames_dir = out / "frames" / name
    frames_dir.mkdir(parents=True, exist_ok=True)
    total_dur = sum(t["duration"] for t in timeline)
    stills = [total_dur * ((i + 0.5) / count) for i in range(count)]
    for i, at in enumerate(stills):
        sp.run(
            FFMPEG_BASE + ["-ss", f"{at:.4f}", "-i", str(movie), "-frames:v", "1", str(frames_dir / f"{i + 1:02}.png")],
            check=True,
        )
    cols = min(3, count)
    rows = (count + cols - 1) // cols
    sheet = out / "frames" / f"{name}_contact_sheet.png"
    sp.run(
        FFMPEG_BASE + [
            "-i", str(frames_dir / "%02d.png"),
            "-vf", f"scale=640:360,tile={cols}x{rows}:margin=4:padding=4:color=0x1e2228",
            "-frames:v", "1", str(sheet),
        ],
        check=True,
    )
    return stills


def encode_movie(
    out: Path,
    name: str,
    work: Path,
    proof: Path,
    timeline: list[dict[str, Any]],
    cut: Path | None,
    *,
    width: int,
    height: int,
    fps: int,
    stills_count: int,
) -> Path:
    movie = work / f"{name}.mp4"
    select = "+".join(f"eq(n,{i})" for take in timeline for i in take["index"])
    cmd = FFMPEG_BASE + ["-xerror", "-i", str(work / "source.mkv")]
    source_audio: dict[str, float] = {}
    gain = 0.0
    if cut is not None:
        source_audio = verify_media(cut, check_audio=True)
        gain = min(-19.0 - source_audio["rms_db"], -2.0 - source_audio["peak_db"])
        cmd += ["-i", str(cut)]

    cmd += [
        "-vf", f"select='{select}',settb=1/{fps},setpts=N", "-r", str(fps),
        "-c:v", "libx264", "-crf", "15", "-preset", "fast", "-pix_fmt", "yuv420p",
    ]
    if cut is not None:
        cmd += ["-af", f"volume={gain:.2f}dB", "-ar", "48000", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", str(movie)]
    sp.run(cmd, check=True)

    meta = json.loads(
        sp.check_output(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(movie)],
            text=True,
        )
    )
    streams = meta["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    if (video["codec_name"], video["width"], video["height"], video["avg_frame_rate"]) != (
        "h264", width, height, f"{fps}/1"
    ):
        raise RuntimeError(f"Unexpected video stream metadata in {movie}")
    if int(video["nb_frames"]) != sum(t["frames"] for t in timeline):
        raise RuntimeError("Encoded frame count differs from selected timeline frames")

    if cut is not None:
        audio = next(s for s in streams if s["codec_type"] == "audio")
        if abs(float(video["duration"]) - float(audio["duration"])) > 1 / fps:
            raise RuntimeError("Audio and video durations diverged")

    encoded_metrics = verify_media(movie, check_audio=cut is not None)
    stills = extract_stills(out, name, movie, timeline, stills_count)
    summary = {
        "takes": timeline,
        "stills": stills,
        "openal": source_audio,
        "gain_db": round(gain, 3) if cut is not None else None,
        "encoded": encoded_metrics,
        "movie_sha256": hashlib.sha256(movie.read_bytes()).hexdigest(),
        "streams": streams,
    }
    (proof / "capture.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    final_path = out / movie.name
    movie.replace(final_path)
    print(f"Wrote {final_path} ({float(video['duration']):.2f}s @ {fps} fps) {encoded_metrics}")
    return final_path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="marrow-capture",
        description="Record 60 fps in-game videos + review contact sheets from Marrow mc-driver scenarios.",
    )
    p.add_argument("--scenario", required=True, help="Scenario JSON/.json.txt with paired take_NN_in.png / take_NN_out.png cues")
    p.add_argument("--clot", default=None, help="Optional .clot mod archive (omit for vanilla+Marrow)")
    p.add_argument("--out-dir", required=True, help="Output directory for MP4, contact sheet, and proof run artifacts")
    p.add_argument("--name", default=None, help="Output basename (default: derived from scenario filename)")
    p.add_argument("--config", default=None, help="Optional fleet.json path for auto-resolving runtime/Java/Prism paths")
    p.add_argument("--runtime-dir", default=None, help="Marrow runtime directory (containing bin/marrow and lib/)")
    p.add_argument("--marrow-bin", default=None, help="Explicit path to marrow CLI binary")
    p.add_argument("--dll", default=None, help="Explicit path to libmarrow.so")
    p.add_argument("--agent-jar", default=None, help="Explicit path to marrow-agent-core.jar")
    p.add_argument("--java", default=None, help="Explicit path to Java 25 executable")
    p.add_argument("--prism", default=None, help="Explicit path to PrismLauncher data directory")
    p.add_argument("--mc", default="26.4.1", help="Minecraft version (default: 26.4.1)")
    p.add_argument("--width", type=int, default=1920, help="Capture width (default: 1920)")
    p.add_argument("--height", type=int, default=1080, help="Capture height (default: 1080)")
    p.add_argument("--fps", type=int, default=60, help="Output FPS (default: 60)")
    p.add_argument("--render", choices=["headless", "gpu"], default="headless", help="Render mode (default: headless)")
    p.add_argument("--stills", type=int, default=6, help="Number of review stills + contact sheet tiles (default: 6; 0 disables)")
    p.add_argument("--no-audio", action="store_true", help="Skip OpenAL WAV capture and audio muxing")
    p.add_argument("--timeout", type=int, default=450, help="mc-driver timeout in seconds (default: 450)")
    p.add_argument("--take-timeout", type=int, default=60, help="Per-take timeout in seconds (default: 60)")
    p.add_argument("--cxx", default=os.environ.get("CXX", "g++"), help="C++17 compiler for vulkan-frame-tap.cpp")
    return p


def main(argv: list[str] | None = None) -> int:
    signal.signal(signal.SIGTERM, _terminate)
    args = build_parser().parse_args(argv)
    capture_audio = not args.no_audio
    _check_prereqs(args.cxx, capture_audio)
    paths = _resolve_runtime_paths(args)

    scenario = Path(os.path.expanduser(args.scenario)).resolve()
    if not scenario.is_file():
        raise FileNotFoundError(f"Scenario file not found: {scenario}")
    clot = Path(os.path.expanduser(args.clot)).resolve() if args.clot else None
    if clot is not None and not clot.is_file():
        raise FileNotFoundError(f".clot file not found: {clot}")

    out = Path(os.path.expanduser(args.out_dir)).resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / "runs").mkdir(exist_ok=True)
    name = args.name or scenario.name.removesuffix(".json.txt").removesuffix(".json")

    with tempfile.TemporaryDirectory(prefix=".layer-", dir=out) as layer_tmp:
        build_layer(Path(layer_tmp), args.cxx)
        proof = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=out / "runs"))
        script = proof / scenario.name
        shutil.copyfile(scenario, script)
        inputs = {script.name: hashlib.sha256(script.read_bytes()).hexdigest()}
        if clot is not None:
            inputs[clot.name] = hashlib.sha256(clot.read_bytes()).hexdigest()
        (proof / "inputs.json").write_text(json.dumps(inputs, indent=2) + "\n", encoding="utf-8")

        with tempfile.TemporaryDirectory(prefix=".capture-", dir=out) as cap_tmp:
            work = Path(cap_tmp)
            with spool_frames(work, args.width, args.height):
                takes, wav = capture(
                    script, proof, work, Path(layer_tmp), paths, clot,
                    mc_version=args.mc,
                    width=args.width,
                    height=args.height,
                    render_mode=args.render,
                    timeout_sec=args.timeout,
                    take_timeout_sec=args.take_timeout,
                    capture_audio=capture_audio,
                )
            timeline, cut = edit_timeline(takes, wav, work, args.fps)
            encode_movie(
                out, name, work, proof, timeline, cut,
                width=args.width,
                height=args.height,
                fps=args.fps,
                stills_count=args.stills,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
