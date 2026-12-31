#!/usr/bin/env python3
"""Drive independent headless Marrow clients against one local Minecraft server.

Pass --client NAME=PATH once per player. NAME is the Minecraft username.
PATH contains JSON with a steps array and optional name (label), op (bool),
expect_logs, forbid_logs and expect_shots (arrays of strings). Each step has
a type and the following fields, with optional fields in brackets:

  barrier         name [parties] [timeout_ms]   (defaults to all clients)
  server_cmd      text [wait_ms] [expect_log] [timeout_ms]
  player_cmd      text                         (include the leading slash)
  act             action (Marrow action object), or key [action="tap"]
  wait            frames | state_eq | idle | ms [timeout_ms]
  click_menu_slot slot or index [button="left"]
  assert_state    path (dot-separated) equals [timeout_ms]
  screenshot      file (relative .png)
  state           [save_as="state.json"]
  logs_contains   pattern [target="client" or "server"]
  logs_absent     pattern [target="client" or "server"]
  restart_server  [mode="clean"|"kill"] [flush=false] [timeout_ms]
  disconnect      [timeout_ms]                 (alias quit)
  reconnect       [timeout_ms]                 (alias rejoin)

Other types are forwarded directly to /act. Remote cmd and ticks are rejected.
state_eq uses Marrow's {"field": ..., "value": ...} or {"fieldName": ...}.
Use assert_state for nested fields. Patterns are literal unless prefixed with
re: or --regex is set. Client log flags apply to each client separately.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
import http.client
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
from time import monotonic, sleep
import uuid
import zipfile
import zlib


FORBIDDEN = ("TRAP_", "FATAL", "Minecraft Crash Report", "UnsatisfiedLinkError")
IS_WINDOWS = os.name == "nt"
DEFAULT_MAX_FPS = 45


def render_options(max_fps: int, sound_test: bool) -> str:
    audio = (
        "soundCategory_master:1.0\n"
        "soundCategory_music:0.0\n"
        "soundCategory_record:0.0\n"
        "showSubtitles:true\n"
        if sound_test
        else "soundCategory_master:0.0\n"
        "soundCategory_music:0.0\n"
    )
    return (
        "pauseOnLostFocus:false\n"
        "enableVsync:false\n"
        f"maxFps:{max_fps}\n"
        f"{audio}"
        "narrator:0\n"
        "skipMultiplayerWarning:true\n"
        "onboardAccessibility:false\n"
        "tutorialStep:none\n"
        "renderDistance:4\n"
        "guiScale:2\n"
        "fboEnable:true\n"
        'inactivityFpsLimit:"minimized"\n'
    )


def arguments():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="""On-disk entity checks (exact namespaced entity ID, including passengers):
  assert_unsaved_entity  entity [player] [check_root_vehicle] [check_entities] [where] [flush]
  assert_saved_entity    entity [player] [check_root_vehicle] [check_entities] [where] [flush]

The player defaults to the current client. A named player requires a saved .dat
file. Use null or "" to scan only entity regions. Both check flags default to
true. Set where to any (default), root_vehicle or entities to choose which
counts must be zero (unsaved) or positive (saved). Set flush to true to run
save-all flush and wait for "Saved the game" before reading (default false).
""")
    parser.add_argument("--run-id", required=True)
    for flag in ("out-dir", "tmp-dir", "prism-dir", "server-jar", "dll", "agent-jar", "bridge-jar"):
        parser.add_argument("--" + flag, required=True, type=Path)
    parser.add_argument("--java-bin", required=True)
    parser.add_argument("--mc", default="26.4.1")
    parser.add_argument("--clot")
    parser.add_argument("--client-clot")
    parser.add_argument("--no-client-clot", action="store_true")
    parser.add_argument("--vk-icd")
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=360)
    parser.add_argument("--server-xmx", default="1536M")
    parser.add_argument("--client-xmx", default="1536M")
    parser.add_argument("--level-type", default="flat")
    parser.add_argument("--level-seed")
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--stop-timeout", type=float, default=60)
    parser.add_argument("--cmd-delay", type=float, default=1)
    parser.add_argument("--post-cmd-wait", type=float, default=1)
    parser.add_argument("--op-clients", action="store_true")
    parser.add_argument("--vanilla-server", action="store_true")
    parser.add_argument("--accept-eula", action="store_true")
    parser.add_argument("--server-bin")
    parser.add_argument("--server-arg", action="append", default=[])
    parser.add_argument("--server-env", action="append", default=[])
    parser.add_argument("--server-ready-pattern", default=r"Done \(")
    parser.add_argument("--server-stop-mode", choices=["stdin", "sigterm"], default="stdin")
    parser.add_argument("--server-rcon-password")
    parser.add_argument("--external-server")
    parser.add_argument("--no-headless", action="store_true")
    parser.add_argument("--per-client-xvfb", action="store_true")
    parser.add_argument("--sound-test", action="store_true")
    parser.add_argument("--max-fps", type=int, default=DEFAULT_MAX_FPS)
    parser.add_argument("--regex", action="store_true")
    parser.add_argument("--client", action="append", required=True, metavar="NAME=SCENARIO")
    for flag in ("server-cmd", "probe-jar", "jvm-arg", "mod-config", "expect-log", "forbid-log",
                 "server-expect-log", "server-forbid-log"):
        parser.add_argument("--" + flag, action="append", default=[])
    # Fleet also passes JVM/server flags as separate arguments starting with '-'.
    dash_value_flags = {"--jvm-arg", "--server-arg", "--server-env", "--server-ready-pattern", "--server-rcon-password"}
    argv = iter(sys.argv[1:])
    args = parser.parse_args([f"{x}={next(argv, '')}" if x in dash_value_flags else x for x in argv])
    for key in ("out_dir", "tmp_dir", "prism_dir", "server_jar", "dll", "agent_jar", "bridge_jar"):
        setattr(args, key, getattr(args, key).expanduser().absolute())
    if args.server_bin:
        args.server_bin = os.path.abspath(os.path.expanduser(args.server_bin))
    if "/" in args.java_bin or "\\" in args.java_bin:
        args.java_bin = os.path.abspath(os.path.expanduser(args.java_bin))
    if args.clot:
        args.clot = os.path.abspath(os.path.expanduser(args.clot))
    if args.client_clot:
        args.client_clot = os.path.abspath(os.path.expanduser(args.client_clot))
    if args.max_fps < 10 or args.max_fps > 260:
        parser.error(f"--max-fps must be in 10..=260, got {args.max_fps}")
    return args


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def offline_uuid(name):
    digest = hashlib.md5(("OfflinePlayer:" + name).encode("utf-8"), usedforsecurity=False).digest()
    return uuid.UUID(bytes=digest, version=3)


def parse_host_port(spec: str) -> tuple[str, int]:
    raw = (spec or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError(f"invalid --external-server (expected host:port): {spec!r}")
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 1 or end + 1 >= len(raw) or raw[end + 1] != ":":
            raise ValueError(f"invalid --external-server IPv6 address (expected [host]:port): {spec!r}")
        host = raw[1:end]
        port_s = raw[end + 2:]
    else:
        if ":" not in raw:
            raise ValueError(f"invalid --external-server (expected host:port): {spec!r}")
        host, port_s = raw.rsplit(":", 1)
    if not host:
        raise ValueError(f"invalid --external-server host: {spec!r}")
    try:
        port = int(port_s)
    except ValueError as exc:
        raise ValueError(f"invalid --external-server port: {spec!r}") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"invalid --external-server port (expected 1..65535): {port}")
    return host, port


def rcon_exec(host: str, port: int, password: str, command: str, timeout: float = 10.0) -> str:
    """Execute one Source RCON command over loopback TCP and return its text response."""
    def send_pkt(sock: socket.socket, req_id: int, ptype: int, body: str) -> None:
        payload = struct.pack("<ii", req_id, ptype) + body.encode("utf-8") + b"\x00\x00"
        sock.sendall(struct.pack("<i", len(payload)) + payload)

    def recv_pkt(sock: socket.socket) -> tuple[int, int, str]:
        hdr = b""
        while len(hdr) < 4:
            chunk = sock.recv(4 - len(hdr))
            if not chunk:
                raise EOFError("RCON connection closed while reading length")
            hdr += chunk
        length = struct.unpack("<i", hdr)[0]
        if length < 10 or length > 1024 * 1024:
            raise ValueError(f"invalid RCON packet length: {length}")
        buf = b""
        while len(buf) < length:
            chunk = sock.recv(length - len(buf))
            if not chunk:
                raise EOFError("RCON connection closed while reading payload")
            buf += chunk
        req_id, ptype = struct.unpack("<ii", buf[:8])
        return req_id, ptype, buf[8:-2].decode("utf-8", errors="replace")

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        send_pkt(sock, 1, 3, password)
        auth_id, _ptype, _body = recv_pkt(sock)
        if auth_id == -1:
            raise RuntimeError("RCON authentication failed")
        send_pkt(sock, 2, 2, command)
        _resp_id, _resp_type, resp_body = recv_pkt(sock)
        return resp_body


def read_nbt(data):
    """Decode one named, big-endian NBT root compound."""
    stream = io.BytesIO(data)

    def take(size):
        raw = stream.read(size)
        if len(raw) != size:
            raise ValueError("truncated NBT")
        return raw

    def number(fmt):
        return struct.unpack(">" + fmt, take(struct.calcsize(">" + fmt)))[0]

    def length():
        count = number("i")
        if count < 0:
            raise ValueError("negative NBT length")
        return count

    def string():
        # Java's modified UTF-8 encodes NUL in two bytes and supplementary
        # characters as pairs of UTF-16 surrogates. Accept ordinary UTF-8 too.
        raw = take(number("H"))
        try:
            return raw.decode()
        except UnicodeDecodeError:
            text = raw.replace(b"\xc0\x80", b"\0").decode("utf-8", "surrogatepass")
            return text.encode("utf-16-be", "surrogatepass").decode("utf-16-be", "surrogatepass")

    def payload(tag):
        if 1 <= tag <= 6:
            return number("bhiqfd"[tag - 1])
        if tag == 7:
            return take(length())
        if tag == 8:
            return string()
        if tag == 9:
            item, count = number("B"), length()
            if item > 12 or (item == 0 and count):
                raise ValueError("invalid NBT list type")
            return [payload(item) for _ in range(count)]
        if tag == 10:
            result = {}
            while child := number("B"):
                name = string()
                result[name] = payload(child)
            return result
        if tag in (11, 12):
            count = length()
            fmt, size = ("i", 4) if tag == 11 else ("q", 8)
            return struct.unpack(f">{count}{fmt}", take(count * size))
        raise ValueError("invalid NBT tag")

    if number("B") != 10:
        raise ValueError("expected NBT root compound")
    string()  # Root name
    result = payload(10)
    if stream.read(1):
        raise ValueError("trailing NBT data")
    return result


def entity_chunks(path):
    """Read allocated chunks in one Anvil entity region, failing on incomplete scans."""
    with path.open("rb") as region:
        locations = region.read(4096)
        if len(locations) != 4096 or len(region.read(4096)) != 4096:
            raise ValueError("truncated region header")
        for (entry,) in struct.iter_unpack(">I", locations):
            if not entry:
                continue
            sector, count = entry >> 8, entry & 255
            if sector < 2 or not count:
                raise ValueError("invalid region location")
            region.seek(sector * 4096)
            length, compression = struct.unpack(">IB", region.read(5))
            if not 1 < length <= count * 4096 - 4:
                raise ValueError("invalid chunk length")
            data = region.read(length - 1)
            if len(data) != length - 1:
                raise ValueError("truncated chunk")
            if compression in (1, 2):
                data = zlib.decompress(data, wbits=31 if compression == 1 else 15)
            elif compression != 3:
                raise ValueError("unsupported chunk compression")
            yield read_nbt(data)


def count_entities(entities, target):
    if not isinstance(entities, list):
        raise ValueError("expected entity list")
    matches = 0
    for entity in entities:
        if not isinstance(entity, dict) or not isinstance(entity.get("id"), str):
            raise ValueError("invalid saved entity")
        matches += entity["id"] == target
        if "Passengers" in entity:
            matches += count_entities(entity["Passengers"], target)
    return matches


def scan_entities(world, result, check_root_vehicle, check_entities):
    target, player = result["entity"], result["player"]
    if player:
        filename = f"{offline_uuid(player)}.dat"
        for folder in ("players/data", "playerdata"):
            path = world / folder / filename
            if path.is_file():
                break
        else:
            result["playerdata_found"] = False
            raise AssertionError("playerdata missing on disk, run save-all flush first")
        result["playerdata_found"] = True
        if check_root_vehicle:
            data = read_nbt(zlib.decompress(path.read_bytes(), wbits=31))
            result["root_vehicle_present"] = "RootVehicle" in data
            if "RootVehicle" in data:
                vehicle = data["RootVehicle"]
                if not isinstance(vehicle, dict):
                    raise ValueError("invalid RootVehicle")
                result["root_vehicle_matches"] = count_entities([vehicle.get("Entity")], target)

    if check_entities:
        # Fail on unreadable directories instead of silently skipping a dimension.
        def fail(error):
            raise error

        for folder, _, files in os.walk(world, onerror=fail):
            if Path(folder).name != "entities":
                continue
            for name in files:
                if name.endswith(".mca"):
                    for chunk in entity_chunks(Path(folder) / name):
                        result["entity_region_matches"] += count_entities(chunk.get("Entities"), target)
                        result["chunks_scanned"] += 1
                    result["mca_files_scanned"] += 1
    result["total_matches"] = result["root_vehicle_matches"] + result["entity_region_matches"]


def read_log(path, offset=0):
    if not path.is_file():
        return ""
    with path.open("rb") as stream:
        stream.seek(offset)
        return stream.read().decode("utf-8", errors="replace")


def relative(name):
    norm = name.replace("\\", "/")
    if not norm or Path(norm).is_absolute() or any(p in ("", ".", "..") for p in norm.split("/")):
        raise ValueError(f"unsafe relative path: {name!r}")
    return Path(norm)


def stage_configs(specs, root):
    for spec in specs:
        src, _, dest = spec.partition("=")
        src = Path(src).expanduser()
        if src.is_symlink() or not src.is_file():
            raise ValueError(f"expected regular mod config file: {src}")
        target = root / "config" / relative(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)


def platform_library(lib):
    rules = lib.get("rules", [])
    allowed = not rules
    want_names = ("windows", "windows-x86_64") if IS_WINDOWS else ("linux", "linux-x86_64")
    for rule in rules:
        platform = rule.get("os", {})
        if (platform.get("name", want_names[0]) in want_names
                and platform.get("arch", "x86_64") in ("x86_64", "amd64", "x64")
                and not any(rule.get("features", {}).values())):
            allowed = rule.get("action") == "allow"
    if IS_WINDOWS:
        bad = r"linux|osx|macos|arm64|aarch_?64|riscv64|windows-arm|windows-x86(?!_64)|natives-windows-x86(?!_64)"
    else:
        bad = r"windows|osx|macos|arm64|aarch_?64|riscv64|linux-arm|linux-x86(?!_64)"
    return allowed and not re.search(bad, lib["name"], re.I)


def prism_libraries(prism, mc):
    def jar(coord):
        group, artifact, version, *classifier = coord.split(":")
        filename = "-".join([artifact, version, *classifier]) + ".jar"
        path = prism / "libraries" / group.replace(".", "/") / artifact / version / filename
        if not path.is_file():
            raise FileNotFoundError(f"missing Prism library: {path}")
        return path

    meta = json.loads((prism / f"meta/net.minecraft/{mc}.json").read_bytes())
    docs = [meta]
    for req in meta.get("requires", []):
        if req["uid"] == "org.lwjgl3":
            version = req.get("suggests") or req["equals"]
            docs.append(json.loads((prism / f"meta/org.lwjgl3/{version}.json").read_bytes()))
    jars = dict.fromkeys(jar(lib["name"]) for doc in docs for lib in doc["libraries"] if platform_library(lib))
    jars[jar(meta["mainJar"]["name"])] = None
    return meta["mainClass"], meta["assetIndex"]["id"], list(jars)


def extract_natives(jars, target):
    target.mkdir()
    os_tag, ext = ("windows", ".dll") if IS_WINDOWS else ("linux", ".so")
    for jar in jars:
        if "native" not in jar.name or os_tag not in jar.name:
            continue
        with zipfile.ZipFile(jar) as archive:
            for entry in archive.infolist():
                path = PurePosixPath(entry.filename)
                if (path.suffix.lower() != ext or path.is_absolute() or ".." in path.parts
                        or "\\" in entry.filename or entry.is_dir()
                        or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)):
                    continue
                with archive.open(entry) as source, (target / path.name).open("wb") as dest:
                    shutil.copyfileobj(source, dest)


def properties(args, port):
    level = {"default": "normal", "superflat": "flat", "largeBiomes": "large_biomes"}.get(
        args.level_type, args.level_type)
    if level in ("normal", "flat", "large_biomes", "amplified"):
        level = "minecraft:" + level
    level = level.replace(":", r"\:")
    for value in (level, args.run_id, args.level_seed or ""):
        if any(c in value for c in "\r\n") or value.endswith("\\"):
            raise ValueError("invalid server property value")
    flat_gen = (
        'generator-settings={"layers":[{"block":"minecraft:bedrock","height":1},'
        '{"block":"minecraft:dirt","height":2},{"block":"minecraft:grass_block","height":1}],'
        '"biome":"minecraft:plains"}\n'
        if level == r"minecraft\:flat"
        else ""
    )
    return f"""server-ip=127.0.0.1
server-port={port}
online-mode=false
white-list=false
level-type={level}
gamemode=creative
difficulty=peaceful
pvp=false
max-players=8
view-distance=4
simulation-distance=4
spawn-protection=0
pause-when-empty-seconds=0
sync-chunk-writes=false
enable-rcon=false
enable-query=false
motd=marrow-fleet {args.run_id}
""" + flat_gen + (f"level-seed={args.level_seed}\n" if args.level_seed else "")


def seconds(value):
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"invalid duration: {value}")
    return value


def remaining(deadline, what):
    duration = deadline - monotonic()
    if duration <= 0:
        raise TimeoutError(f"timed out waiting for {what}")
    return duration


def reap(proc, deadline, errors):
    try:
        return proc.wait(timeout=max(0, deadline - monotonic()))
    except subprocess.TimeoutExpired:
        errors.append(f"shutdown timed out for PID {proc.pid}")
        proc.kill()
        return proc.wait()


class Session:
    def __init__(self, args):
        self.args = args
        self.start = monotonic()
        self.root = args.tmp_dir / "server"
        self.out = args.out_dir / "server"
        self.console = self.out / "console.log"
        self.server = None
        self.server_generation = 0
        self.server_restarting = False
        self.server_stages = []
        self.stage_consoles = []
        self.stage_latests = []
        self.interrupted = None
        self.clients = []
        self.cancelled = threading.Event()
        self.barriers = {}
        self.barrier_lock = threading.Lock()
        self.command_lock = threading.RLock()
        self.errors = []
        self.server_clot = "" if (args.server_bin or args.external_server) else (args.clot or "")
        if args.no_client_clot:
            self.client_clot = ""
        elif args.client_clot is not None:
            self.client_clot = args.client_clot
        else:
            self.client_clot = self.server_clot
        self.external_host = None
        self.external_port = None
        self.connect_host = "127.0.0.1"
        if args.external_server:
            self.external_host, self.external_port = parse_host_port(args.external_server)
            self.connect_host = self.external_host
            self.port = self.external_port
        else:
            self.port = None
        self.rcon_port = None
        self.rcon_password = args.server_rcon_password or ""
        self.rcon_log = args.out_dir / "rcon.log"
        self.ready_re = re.compile(args.server_ready_pattern or r"Done \(", re.MULTILINE)
        self.status = (
            dict(ready=True, ready_sec=0.0, exit_code=0, external=True)
            if args.external_server
            else dict(ready=False, ready_sec=None, exit_code=None)
        )
        self.result = dict(ok=False, kind="multiplayer", host=socket.gethostname(),
                           os="windows" if IS_WINDOWS else "linux",
                           run_id=args.run_id, port=self.port, clot=self.server_clot,
                           server_clot=self.server_clot, client_clot=self.client_clot,
                           server_vanilla=bool(args.vanilla_server),
                           server_bin=args.server_bin or "",
                           external_server=args.external_server or "",
                           server_stop_mode=args.server_stop_mode,
                           sound_test=bool(args.sound_test),
                           max_fps=args.max_fps,
                           server=self.status, clients={}, errors=self.errors, out_dir=str(args.out_dir))

    def abort(self):
        self.cancelled.set()
        with self.barrier_lock:
            for barrier in self.barriers.values():
                barrier.abort()

    def interrupt(self, signum, _frame):
        # A signal can arrive while Event.wait holds its own lock.
        self.interrupted = signal.Signals(signum).name

    def check(self):
        if self.interrupted:
            raise RuntimeError(f"received {self.interrupted}")
        if self.cancelled.is_set():
            raise RuntimeError("session cancelled")
        if not self.server_restarting and self.server is not None and self.server.poll() is not None:
            raise RuntimeError(f"server exited unexpectedly ({self.server.returncode})")

    def pause(self, duration):
        deadline = monotonic() + seconds(duration)
        while True:
            self.check()
            delay = deadline - monotonic()
            if delay <= 0:
                return
            self.cancelled.wait(min(.25, delay))

    def until(self, condition, deadline, what):
        while True:
            self.check()
            if condition():
                return
            self.pause(min(.1, remaining(deadline, what)))

    def barrier(self, name, parties, timeout):
        if not name or not 1 <= parties <= len(self.clients):
            raise ValueError(f"invalid barrier {name!r} with {parties} parties")
        with self.barrier_lock:
            self.check()
            barrier = self.barriers.setdefault(name, threading.Barrier(parties))
            if barrier.parties != parties:
                raise ValueError(f"conflicting parties for barrier {name!r}")
        try:
            barrier.wait(timeout)
        except threading.BrokenBarrierError:
            raise RuntimeError(f"barrier {name!r} aborted or timed out") from None

    def matches(self, pattern, text):
        if pattern.startswith("re:"):
            return re.search(pattern[3:], text) is not None
        return re.search(pattern, text) is not None if self.args.regex else pattern in text

    def check_logs(self, logs, expected, forbidden, errors):
        if re.search(r'\btrap_count\b"?\s*[:=]\s*[1-9]\d*', logs):
            errors.append("nonzero trap_count in logs")
        for pattern in FORBIDDEN:
            if pattern in logs:
                errors.append(f"forbidden log matched: {pattern}")
        for pattern in forbidden:
            if self.matches(pattern, logs):
                errors.append(f"forbidden log matched: {pattern}")
        for pattern in expected:
            if not self.matches(pattern, logs):
                errors.append(f"expected log missing: {pattern}")

    def command(self, text, delay, expected=None, timeout=10):
        if self.args.external_server:
            raise ValueError("server_cmd is not supported with --external-server")
        if "\n" in text or "\r" in text or not text.strip():
            raise ValueError("expected a single server command")
        with self.command_lock:
            self.check()
            cmd_line = text.lstrip("/")
            if self.rcon_port:
                offset = self.console.stat().st_size if self.console.is_file() else 0
                resp = rcon_exec("127.0.0.1", self.rcon_port, self.rcon_password, cmd_line, timeout=timeout)
                with self.rcon_log.open("a", encoding="utf-8") as rf:
                    rf.write(f"> {cmd_line}\n{resp}\n")
                if expected is not None:
                    self.until(
                        lambda: self.matches(expected, resp + "\n" + read_log(self.console, offset)),
                        monotonic() + timeout,
                        f"server command {text!r} log {expected!r}",
                    )
                self.pause(delay)
                return
            if self.args.server_bin and self.args.server_stop_mode == "sigterm":
                raise RuntimeError(
                    f"server_cmd {text!r} requires RCON ({{rcon_port}}) or --server-stop-mode stdin when using --server-bin"
                )
            # Match only output produced after this command, even for repeated 'list'.
            offset = self.console.stat().st_size
            self.server.stdin.write(cmd_line + "\n")
            self.server.stdin.flush()
            if expected is not None:
                self.until(lambda: self.matches(expected, read_log(self.console, offset)),
                           monotonic() + timeout, f"server command {text!r} log {expected!r}")
            self.pause(delay)

    def prepare(self):
        args = self.args
        for delay in (args.timeout, args.stop_timeout, args.cmd_delay, args.post_cmd_wait):
            seconds(delay)
        if len(args.client) > 8:
            raise ValueError("server supports up to eight clients")
        names = set()
        for spec in args.client:
            name, _, path = spec.partition("=")
            if not re.fullmatch("[A-Za-z0-9_]{1,16}", name) or name.lower() in names or not path:
                raise ValueError(f"invalid or duplicate client: {spec}")
            names.add(name.lower())
            client = Client(self, name, json.loads(Path(path).expanduser().read_bytes()))
            self.clients.append(client)
            self.result["clients"][name] = client.report

        if args.external_server:
            if args.server_bin or args.vanilla_server or args.clot or args.server_cmd or args.op_clients or args.server_expect_log or args.server_forbid_log:
                raise ValueError("--external-server cannot be combined with local server options (--server-bin, --vanilla-server, server --clot, --server-cmd, --op-clients, --server-expect-log, --server-forbid-log)")
        if args.vanilla_server and self.server_clot:
            raise ValueError("--vanilla-server cannot be combined with server --clot")
        if args.server_bin and args.clot:
            raise ValueError("--server-bin cannot be combined with server --clot; use --client-mod for client mods")
        if args.server_bin and not Path(args.server_bin).is_file():
            raise FileNotFoundError(f"missing --server-bin: {args.server_bin}")
        env_eula = os.environ.get("MARROW_FLEET_ACCEPT_EULA", "").strip().lower() in {"1", "true", "yes"}
        if not (args.accept_eula or env_eula):
            raise ValueError(
                "Mojang Minecraft EULA (https://aka.ms/MinecraftEULA) must be explicitly accepted "
                "(--accept-eula or MARROW_FLEET_ACCEPT_EULA=1)"
            )
        self.main, self.asset_index, self.jars = prism_libraries(args.prism_dir, args.mc)
        host = args.tmp_dir / "host-jars"
        host.mkdir()
        agent = host / "marrow-agent-core.jar"
        shutil.copyfile(args.agent_jar, agent)
        shutil.copyfile(args.bridge_jar, host / "marrow-bridge-core.jar")
        self.common_jvm = ["--enable-native-access=ALL-UNNAMED"]
        for probe in args.probe_jar:
            path, sep, opts = probe.partition("=")
            self.common_jvm.append(f"-javaagent:{Path(path).expanduser().absolute()}{sep}{opts}")
        self.common_jvm.extend(args.jvm_arg)
        self.common_jvm = [s.replace("{out_dir}", str(args.out_dir)) for s in self.common_jvm]
        self.marrow_jvm = [f"-javaagent:{agent}", f"-Dmarrow.mc={args.mc}", f"-Dmarrow.dll={args.dll}"]
        self.jvm = [*self.marrow_jvm, *self.common_jvm]
        self.root.mkdir()
        self.out.mkdir()
        stage_configs(args.mod_config, self.root)
        for client in self.clients:
            client.prepare()

    def _expand_server_placeholders(self, text):
        repl = {
            "{port}": str(self.port),
            "{rcon_port}": str(self.rcon_port or 0),
            "{rcon_password}": self.rcon_password or "",
            "{work_dir}": str(self.root),
            "{world_dir}": str(self.root / "world"),
            "{out_dir}": str(self.args.out_dir),
        }
        out = text
        for k, v in repl.items():
            out = out.replace(k, v)
        return out

    def _uses_rcon(self):
        args = self.args
        if args.server_rcon_password:
            return True
        for item in (*args.server_arg, *args.server_env):
            if "{rcon_port}" in item or "{rcon_password}" in item:
                return True
        return False

    def _stage_ops_json(self):
        ops = [
            {
                "uuid": str(offline_uuid(c.name)),
                "name": c.name,
                "level": 4,
                "bypassesPlayerLimit": False,
            }
            for c in self.clients
            if self.args.op_clients or c.scenario.get("op")
        ]
        if ops:
            (self.root / "ops.json").write_text(json.dumps(ops, indent=2) + "\n", encoding="utf-8")

    def _send_clean_stop(self, proc, label):
        if proc.poll() is not None:
            self.errors.append(f"{label} exited before stop")
            return
        if self.args.server_stop_mode == "sigterm":
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            proc.terminate()
        else:
            proc.stdin.write("stop\n")
            proc.stdin.flush()

    def start_server(self, stage=1, timeout=None):
        args = self.args
        self.check()
        if args.external_server:
            self.server_generation = stage
            return 0.0
        eff_timeout = args.timeout if timeout is None else timeout
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = self.result["port"] = sock.getsockname()[1]
        if self._uses_rcon():
            with socket.socket() as rsock:
                rsock.bind(("127.0.0.1", 0))
                self.rcon_port = self.result["rcon_port"] = rsock.getsockname()[1]
            if not self.rcon_password:
                self.rcon_password = secrets.token_hex(12)
        if stage == 1:
            (self.root / "eula.txt").write_text("eula=true\n")
            if args.server_bin:
                self._stage_ops_json()
            self.console = self.out / "console.log"
        else:
            self.console = self.out / f"console-stage{stage}.log"
        (self.root / "server.properties").write_text(properties(args, self.port))
        srv_env = os.environ.copy()
        for kv in args.server_env:
            if "=" not in kv:
                raise ValueError(f"invalid --server-env (expected KEY=VAL): {kv!r}")
            ek, ev = kv.split("=", 1)
            srv_env[ek] = self._expand_server_placeholders(ev)
        if args.server_bin:
            cmd = [args.server_bin, *(self._expand_server_placeholders(a) for a in args.server_arg)]
        elif args.vanilla_server:
            cmd = [args.java_bin, "-Xms512M", "-Xmx" + args.server_xmx, "-Xss8m",
                   *self.common_jvm, "-jar", str(args.server_jar), "nogui"]
        else:
            srv_clot = [f"-Dmarrow.clot={self.server_clot}"] if self.server_clot else []
            cmd = [args.java_bin, "-Xms512M", "-Xmx" + args.server_xmx, "-Xss8m",
                   "-Dmarrow.server=true", "-Dmarrow.headless=true", *srv_clot, *self.jvm,
                   "-jar", str(args.server_jar), "nogui"]
        start = monotonic()
        with self.console.open("wb") as log:
            self.server = subprocess.Popen(cmd, cwd=self.root, env=srv_env, stdin=subprocess.PIPE, stdout=log,
                                           stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        self.server_generation = stage
        self.until(lambda: self.ready_re.search(read_log(self.console)) is not None,
                   start + eff_timeout, f"server stage {stage} ready")
        ready_sec = round(monotonic() - start, 3)
        if stage == 1:
            self.status.update(ready=True, ready_sec=ready_sec)
            for cmd_txt in args.server_cmd:
                self.command(cmd_txt, args.cmd_delay)
            if args.server_cmd:
                self.pause(args.post_cmd_wait)
        return ready_sec

    def _archive_stage_logs(self, stage):
        if stage == 1 and self.console == self.out / "console.log":
            s1_console = self.out / "console-stage1.log"
            shutil.copyfile(self.console, s1_console)
            self.stage_consoles.append((1, s1_console))
        else:
            self.stage_consoles.append((stage, self.console))
        latest = self.root / "logs/latest.log"
        if latest.is_file():
            dst = self.out / f"latest-stage{stage}.log"
            shutil.copyfile(latest, dst)
            self.stage_latests.append((stage, dst))

    def restart_server(self, mode="clean", flush=False, timeout=None):
        if self.args.external_server:
            raise ValueError("restart_server is not supported with --external-server")
        if mode not in ("clean", "kill"):
            raise ValueError(f"restart_server mode must be 'clean' or 'kill', got {mode!r}")
        eff_timeout = self.args.timeout if timeout is None else timeout
        with self.command_lock:
            self.check()
            if self.server is None:
                raise RuntimeError("server is not running")
            if flush:
                self.command("save-all flush", 0, "Saved the game", eff_timeout)
            cur_stage = self.server_generation
            proc = self.server
            self.server_restarting = True
            try:
                if mode == "kill":
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                    if proc.poll() is None:
                        proc.kill()
                    exit_code = reap(proc, monotonic() + min(15.0, eff_timeout), self.errors)
                    if IS_WINDOWS:
                        sleep(0.3)
                else:
                    try:
                        self._send_clean_stop(proc, f"server stage {cur_stage}")
                    except OSError as exc:
                        self.errors.append(f"server stage {cur_stage} stop: {exc}")
                    finally:
                        exit_code = reap(proc, monotonic() + self.args.stop_timeout, self.errors)
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                    if exit_code != 0:
                        raise RuntimeError(f"server stage {cur_stage} clean stop failed (exit {exit_code})")
                self.server = None
                self._archive_stage_logs(cur_stage)
                stage_rec = dict(
                    stage=cur_stage,
                    stop_mode=mode,
                    exit_code=exit_code,
                    ready_sec=self.status.get("ready_sec") if cur_stage == 1 else self._last_ready_sec,
                )
                self.server_stages.append(stage_rec)
                next_stage = cur_stage + 1
                self._last_ready_sec = self.start_server(stage=next_stage, timeout=eff_timeout)
                self.status["restarts"] = len(self.server_stages)
                self.status["stages"] = list(self.server_stages)
            finally:
                self.server_restarting = False

    def all_server_logs(self):
        parts = [read_log(p) for _, p in self.stage_consoles]
        parts.extend(read_log(p) for _, p in self.stage_latests)
        parts.append(read_log(self.console))
        parts.append(read_log(self.root / "logs/latest.log"))
        parts.append(read_log(self.rcon_log))
        return "\n".join(p for p in parts if p)

    def stop_server(self):
        if self.args.external_server or self.server is None:
            return
        proc = self.server
        try:
            self._send_clean_stop(proc, "server")
        except OSError as exc:
            self.errors.append(f"server stop: {exc}")
        finally:
            self.status["exit_code"] = reap(proc, monotonic() + self.args.stop_timeout, self.errors)
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.returncode:
            self.errors.append(f"server exit {proc.returncode}")
        latest = self.root / "logs/latest.log"
        if self.server_generation > 1:
            self._archive_stage_logs(self.server_generation)
            self.server_stages.append(dict(
                stage=self.server_generation,
                stop_mode="clean",
                exit_code=self.status["exit_code"],
                ready_sec=getattr(self, "_last_ready_sec", None),
            ))
            self.status["restarts"] = len(self.server_stages) - 1
            self.status["stages"] = list(self.server_stages)
            combined_c = "\n".join(f"=== STAGE {st} ===\n{read_log(p)}" for st, p in self.stage_consoles)
            (self.out / "console.log").write_text(combined_c, encoding="utf-8")
            if self.stage_latests:
                combined_l = "\n".join(f"=== STAGE {st} ===\n{read_log(p)}" for st, p in self.stage_latests)
                (self.out / "latest.log").write_text(combined_l, encoding="utf-8")
            self.check_logs(self.all_server_logs(),
                            self.args.server_expect_log, self.args.server_forbid_log, self.errors)
        else:
            if latest.exists():
                shutil.copyfile(latest, self.out / "latest.log")
            self.check_logs(read_log(self.console) + "\n" + read_log(latest) + "\n" + read_log(self.rcon_log),
                            self.args.server_expect_log, self.args.server_forbid_log, self.errors)

    def drive(self):
        with ThreadPoolExecutor(max_workers=len(self.clients)) as pool:
            pending = [pool.submit(client.run) for client in self.clients]
            try:
                while pending:
                    done, pending = wait(pending, timeout=.2)
                    for future in done:
                        future.result()
                    self.check()
            except BaseException:
                self.abort()
                raise

    def run(self):
        args = self.args
        owned_tmp = False
        try:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            if args.tmp_dir.resolve() in (args.out_dir.resolve(), *args.out_dir.resolve().parents):
                raise ValueError("output directory cannot be inside temporary directory")
            # Never recursively remove a populated directory supplied by a caller.
            args.tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if args.tmp_dir.is_symlink() or any(args.tmp_dir.iterdir()):
                raise ValueError("tmp-dir must be new or empty")
            owned_tmp = True
            self.prepare()
            self.start_server()
            self.drive()
        except (Exception, KeyboardInterrupt) as exc:
            self.errors.append(str(exc) or type(exc).__name__)
            self.abort()
        finally:
            try:
                # Keep successful clients online until all workers have finished.
                with ThreadPoolExecutor(max_workers=8) as pool:
                    for future in [pool.submit(c.finish) for c in self.clients]:
                        try:
                            future.result()
                        except Exception as exc:
                            self.errors.append(f"client cleanup: {exc}")
            finally:
                try:
                    self.stop_server()
                except Exception as exc:
                    self.errors.append(f"server cleanup: {exc}")
                if owned_tmp:
                    for attempt in range(5):
                        try:
                            shutil.rmtree(args.tmp_dir)
                            break
                        except OSError as exc:
                            if IS_WINDOWS and attempt < 4:
                                sleep(0.4)
                                continue
                            self.errors.append(f"temp cleanup: {exc}")
        for c in self.clients:
            self.errors.extend(f"{c.name}: {err}" for err in c.errors)
        self.result.update(ok=not self.errors, elapsed_sec=round(monotonic() - self.start, 3))
        try:
            save(args.out_dir / "result.json", self.result)
        except OSError as exc:
            self.errors.append(f"writing result: {exc}")
            self.result["ok"] = False
        print(json.dumps(self.result, separators=(",", ":")), flush=True)
        return 0 if self.result["ok"] else 1


class Client:
    def __init__(self, session, name, scenario):
        self.session = session
        self.args = session.args
        self.name = name
        self.scenario = scenario
        self.steps = scenario["steps"]
        if not isinstance(self.steps, list) or not all(isinstance(s, dict) for s in self.steps):
            raise ValueError(f"{name}: steps must be an array of objects")
        for key in ("expect_logs", "forbid_logs", "expect_shots"):
            values = scenario.get(key, [])
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise ValueError(f"{name}: {key} must be an array of strings")
        if not isinstance(scenario.get("op", False), bool):
            raise ValueError(f"{name}: op must be boolean")
        self.root = self.args.tmp_dir / "clients" / name
        self.out = self.args.out_dir / "clients" / name
        self.control = self.root / ".marrow/control.json"
        self.uuid = offline_uuid(name).hex
        self.proc = self.agent = None
        self.xvfb_proc = None
        self.xvfb_display = None
        self.xvfb_xauth = None
        self.joined_gen = 0
        self.prepared = False
        self.errors = []
        self.report = dict(ok=False, joins=0, disconnects=0, exit_codes=[], screenshots=[],
                           trap_count=0, steps_passed=0, steps_total=len(self.steps), errors=self.errors)

    def prepare(self):
        self.root.mkdir(parents=True)
        self.out.mkdir(parents=True)
        self.prepared = True
        (self.root / "options.txt").write_text(render_options(self.args.max_fps, self.args.sound_test))
        stage_configs(self.args.mod_config, self.root)
        extract_natives(self.session.jars, self.root / "natives")

    def http(self, route, body=None, timeout=10):
        if self.agent is None:
            raise RuntimeError("client is disconnected")
        conn = http.client.HTTPConnection("127.0.0.1", self.agent["port"], timeout=timeout)
        headers = {"Authorization": "Bearer " + self.agent["token"], "Content-Type": "application/json"}
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request("GET" if data is None else "POST", route, data, headers)
            response = conn.getresponse()
            raw = response.read()
            if response.status != 200:
                raise RuntimeError(f"{route} HTTP {response.status}: {raw[:500]!r}")
            if route.startswith("/screenshot"):
                if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) < 33:
                    raise ValueError("expected PNG screenshot")
                return raw
            result = json.loads(raw)
            if result.get("ok") is False:
                raise RuntimeError(f"{route}: {result}")
            return result
        finally:
            conn.close()

    def state(self, timeout=5):
        state = self.http("/state", timeout=timeout)
        self.report["trap_count"] = max(self.report["trap_count"], state.get("trap_count", 0))
        return state

    def player_event(self, event, offset):
        return re.search(r"(?<!\w)" + self.name + " " + event + r" the game\b",
                         read_log(self.session.console, offset)) is not None

    def _start_xvfb(self, timeout=15):
        if IS_WINDOWS or not self.args.per_client_xvfb:
            return
        self._stop_xvfb()
        xauth = self.root / f"Xauthority-session{self.number}"
        cookie = secrets.token_bytes(16)
        # FamilyWild (0xFFFF) MIT-MAGIC-COOKIE-1 allows private auth for the display chosen by -displayfd.
        blob = struct.pack(">HHHH", 0xFFFF, 0, 0, 18) + b"MIT-MAGIC-COOKIE-1" + struct.pack(">H", len(cookie)) + cookie
        xauth.write_bytes(blob)
        xauth.chmod(0o600)
        xvfb_log = self.root / f"xvfb-session{self.number}.log"
        xvfb_w = max(self.args.width, 1280)
        xvfb_h = max(self.args.height, 720)
        rfd, wfd = os.pipe()
        os.set_inheritable(wfd, True)
        proc = None
        try:
            with xvfb_log.open("wb") as log:
                proc = subprocess.Popen(
                    ["Xvfb", "-displayfd", str(wfd), "-auth", str(xauth),
                     "-nolisten", "tcp", "-screen", "0", f"{xvfb_w}x{xvfb_h}x24"],
                    pass_fds=(wfd,), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                )
            os.close(wfd)
            wfd = -1
            buf = b""
            deadline = monotonic() + timeout
            while b"\n" not in buf:
                rem = deadline - monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Xvfb displayfd timed out after {timeout}s")
                ready, _, _ = select.select([rfd], [], [], min(0.25, rem))
                if ready:
                    chunk = os.read(rfd, 64)
                    if not chunk:
                        break
                    buf += chunk
                elif proc.poll() is not None:
                    break
            disp_str = buf.decode("ascii", errors="replace").strip()
            if not disp_str.isdigit() or proc.poll() is not None:
                detail = read_log(xvfb_log)[-400:].strip()
                raise RuntimeError(f"Xvfb failed to start (rc={proc.poll()}, disp={disp_str!r}): {detail}")
            self.xvfb_proc = proc
            self.xvfb_display = f":{disp_str}"
            self.xvfb_xauth = xauth
            self.report.setdefault("displays", []).append(self.xvfb_display)
        except BaseException:
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                reap(proc, monotonic() + 3, self.errors)
            raise
        finally:
            if wfd >= 0:
                os.close(wfd)
            os.close(rfd)

    def _stop_xvfb(self):
        proc = self.xvfb_proc
        self.xvfb_proc = None
        self.xvfb_display = None
        self.xvfb_xauth = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            reap(proc, monotonic() + 5, self.errors)

    def connect(self, timeout):
        if self.proc is not None:
            raise RuntimeError("client already connected")
        s, args, root = self.session, self.args, self.root
        self.control.unlink(missing_ok=True)
        natives = root / "natives"
        client_headless = [] if args.no_headless else ["-Dmarrow.headless=true"]
        client_clot = [f"-Dmarrow.clot={s.client_clot}"] if s.client_clot else []
        cp_str = os.pathsep.join(map(str, s.jars))
        if IS_WINDOWS or len(cp_str) > 6000:
            cp_file = root / "client-cp.argfile"
            cp_escaped = cp_str.replace("\\", "\\\\").replace('"', '\\"')
            cp_file.write_text(f'-cp "{cp_escaped}"\n', encoding="utf-8")
            cp_args = [f"@{cp_file}"]
        else:
            cp_args = ["-cp", cp_str]
        cmd = [args.java_bin, "-Xms256M", "-Xmx" + args.client_xmx, "-Xss8m",
               f"-Djava.io.tmpdir={root}", f"-Djava.library.path={natives}",
               f"-Dorg.lwjgl.librarypath={natives}", f"-XX:ErrorFile={root}/hs_err_pid%p.log",
               f"-Dmarrow.gamedir={root}", "-Dmarrow.agent=true", "-Dmarrow.agent.port=0",
               *client_headless, *client_clot, *s.jvm,
               *cp_args, s.main, "--username", self.name,
               "--version", args.mc, "--gameDir", str(root), "--assetsDir", str(args.prism_dir / "assets"),
               "--assetIndex", s.asset_index, "--uuid", self.uuid, "--accessToken", "0",
               "--userType", "msa", "--versionType", "release", "--width", str(args.width),
               "--height", str(args.height), "--quickPlayMultiplayer", f"{s.connect_host}:{s.port}"]
        self.number = len(self.report["exit_codes"]) + 1
        self._start_xvfb(min(15, timeout))
        env = dict(os.environ, ALSOFT_DRIVERS="null", TMPDIR=str(root), TMP=str(root), TEMP=str(root))
        if not IS_WINDOWS:
            if args.no_headless:
                if env.get("SDL_VIDEO_DRIVER") == "offscreen":
                    env.pop("SDL_VIDEO_DRIVER", None)
                if self.xvfb_display:
                    env["DISPLAY"] = self.xvfb_display
                    if self.xvfb_xauth:
                        env["XAUTHORITY"] = str(self.xvfb_xauth)
            else:
                env["SDL_VIDEO_DRIVER"] = "offscreen"
            if args.vk_icd:
                env.update(VK_ICD_FILENAMES=args.vk_icd, VK_DRIVER_FILES=args.vk_icd)
        self.console = self.out / f"console-session{self.number}.log"
        self.joined = False
        offset = s.console.stat().st_size if s.console.is_file() else 0
        deadline = monotonic() + timeout
        with self.console.open("wb") as log:
            self.proc = subprocess.Popen(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=subprocess.STDOUT)

        def ready():
            if self.proc.poll() is not None:
                raise RuntimeError(f"client exited during launch ({self.proc.returncode})")
            if self.agent is None:
                try:
                    control = json.loads(self.control.read_bytes())
                except (FileNotFoundError, json.JSONDecodeError):
                    return False
                if control.get("pid") != self.proc.pid:
                    return False
                if not control.get("token") or not 0 < control["port"] < 65536:
                    raise ValueError("invalid control.json")
                self.agent = control
            try:
                state = self.state(min(3, remaining(deadline, "client ready")))
            except (ConnectionError, TimeoutError):
                return False
            client = state.get("client") or {}
            if "DisconnectedScreen" in str(client.get("screen_class") or state.get("screen")):
                sleep(0.25)
                reasons = []
                for w in (client.get("screen_widgets") or []):
                    if isinstance(w, dict):
                        txt = str(w.get("message") or w.get("text") or "").strip()
                        if txt and txt not in ("Back to Server List", "Back to Title Screen", "Done"):
                            reasons.append(txt)
                srv_tail = read_log(s.console, offset)
                for line in srv_tail.splitlines():
                    if any(k in line for k in ("lost connection:", "disconnect", "PACK_SYNC", "mismatch", "Incompatible", "Missing")):
                        reasons.append(line.strip())
                cli_tail = read_log(self.console)
                for line in cli_tail.splitlines():
                    if any(k in line for k in ("PACK_SYNC", "mismatch", "Incompatible", "Disconnected", "disconnect")):
                        reasons.append(line.strip())
                detail = " | ".join(dict.fromkeys(reasons))[:600] if reasons else "DisconnectedScreen during join"
                self.report["disconnect_reason"] = detail
                raise RuntimeError(f"DisconnectedScreen during join: {detail}")
            if args.server_bin or args.external_server:
                return state.get("in_world") is True and client.get("ready") is True
            return (state.get("in_world") is True and client.get("ready") is True
                    and self.player_event("joined", offset))

        s.until(ready, deadline, f"{self.name} ready and joined")
        self.joined = True
        self.joined_gen = s.server_generation
        self.report["joins"] += 1
        if (args.op_clients or self.scenario.get("op")) and not (args.server_bin or args.external_server):
            s.command("op " + self.name, args.cmd_delay)

    def disconnect(self, timeout):
        proc = self.proc
        if proc is None:
            raise RuntimeError("client already disconnected")
        deadline = monotonic() + timeout
        server_restarted = self.joined_gen != self.session.server_generation
        offset = self.session.console.stat().st_size if self.session.console.is_file() else 0
        try:
            if proc.poll() is not None:
                if not server_restarted:
                    self.errors.append("client exited before quit")
            elif self.agent:
                try:
                    self.state(min(3, remaining(deadline, "final state")))
                except Exception as exc:
                    if not server_restarted:
                        self.errors.append(f"final state: {exc}")
                try:
                    self.http("/act", {"type": "quit"}, min(5, remaining(deadline, "quit")))
                except (ConnectionError, TimeoutError, RuntimeError):
                    if server_restarted and proc.poll() is None:
                        proc.terminate()
            else:
                proc.terminate()
        except Exception as exc:
            self.errors.append(f"quit: {exc}")
        finally:
            rc = reap(proc, deadline, self.errors)
            self.proc = self.agent = None
            self._stop_xvfb()
            self.report["exit_codes"].append(rc)
            if rc != 0 and not server_restarted:
                self.errors.append(f"client exit {rc}")
        latest = self.root / "logs/latest.log"
        if latest.is_file():
            shutil.copyfile(latest, self.out / f"latest-session{self.number}.log")
        for kind in ("console", "latest"):
            part = self.out / f"{kind}-session{self.number}.log"
            if part.is_file():
                with part.open("rb") as src, (self.out / f"{kind}.log").open("ab") as dst:
                    shutil.copyfileobj(src, dst)
        if self.joined:
            if server_restarted or self.args.external_server:
                self.report["disconnects"] += 1
            elif self.args.server_bin:
                sleep(0.2)
                if self.session.server is None or self.session.server.poll() is not None:
                    raise RuntimeError("server exited before disconnect settled")
                self.report["disconnects"] += 1
            else:
                # Other workers may already have cancelled. Still verify this JVM left.
                while not self.player_event("left", offset):
                    if self.session.server is None or self.session.server.poll() is not None:
                        raise RuntimeError("server exited before leave was observed")
                    sleep(min(.1, remaining(deadline, f"{self.name} left")))
                self.report["disconnects"] += 1

    def logs(self, target):
        if target == "server":
            if self.args.external_server:
                raise ValueError("target='server' logs are unavailable with --external-server")
            return self.session.all_server_logs()
        if target != "client":
            raise ValueError(f"unknown log target {target!r}")
        logs = [self.out / "console.log", self.out / "latest.log"]
        if self.proc:
            logs.extend([self.console, self.root / "logs/latest.log"])
        return "\n".join(map(read_log, logs))

    def assert_state(self, path, expected, timeout):
        deadline = monotonic() + timeout
        while True:
            value = self.state(min(5, remaining(deadline, path)))
            try:
                for key in path.split("."):
                    value = value[int(key)] if isinstance(value, list) else value[key]
                if value == expected and isinstance(value, bool) == isinstance(expected, bool):
                    return
            except (KeyError, IndexError, TypeError):
                value = "<missing>"
            if monotonic() + .1 >= deadline:
                raise AssertionError(f"{path}: expected {expected!r}, got {str(value)[:300]}")
            self.session.pause(.1)

    def assert_entity(self, step, timeout):
        if self.args.external_server:
            raise ValueError(f"{step['type']} is not supported with --external-server")
        target = step["entity"]
        player = step.get("player", self.name)
        if not isinstance(target, str) or not re.fullmatch(r"[a-z0-9_.-]+:[a-z0-9_./-]+", target):
            raise ValueError("expected a namespaced entity ID")
        if player is not None and (not isinstance(player, str) or not re.fullmatch("[A-Za-z0-9_]{0,16}", player)):
            raise ValueError("expected a username, empty string or null")
        for key in ("check_root_vehicle", "check_entities", "flush"):
            if key in step and not isinstance(step[key], bool):
                raise ValueError(f"{key} must be boolean")
        root = bool(player) and step.get("check_root_vehicle", True)
        regions = step.get("check_entities", True)
        where = step.get("where", "any")
        if where not in ("any", "root_vehicle", "entities"):
            raise ValueError("where must be any, root_vehicle or entities")
        if not (root or regions) or (where == "root_vehicle" and not root) or (where == "entities" and not regions):
            raise ValueError("requested entity search location is disabled")

        result = dict(step=self.report["steps_passed"] + 1, type=step["type"], ok=False,
                      entity=target, player=player, where=where, playerdata_found=None,
                      root_vehicle_present=None, root_vehicle_matches=0, mca_files_scanned=0,
                      chunks_scanned=0, entity_region_matches=0, total_matches=0)
        self.report.setdefault("step_results", []).append(result)
        # Keep other clients' commands out of the interval between flush and scan.
        with self.session.command_lock:
            if step.get("flush", False):
                self.session.command("save-all flush", 0, "Saved the game", timeout)
            try:
                scan_entities(self.session.root / "world", result, root, regions)
            except (OSError, ValueError, struct.error, zlib.error, RecursionError) as exc:
                # Paths include UUIDs and region coordinates. Never report raw decoder errors.
                raise RuntimeError(f"could not read saved entity data ({type(exc).__name__})") from None

        field = {"any": "total_matches", "root_vehicle": "root_vehicle_matches",
                 "entities": "entity_region_matches"}[where]
        count = result[field]
        saved = step["type"] == "assert_saved_entity"
        if bool(count) != saved:
            expected = "at least one match" if saved else "no matches"
            raise AssertionError(f"{target}: expected {expected}, {field}={count}")
        result["ok"] = True

    def act(self, action, timeout):
        if action["type"] == "cmd":
            raise ValueError("remote cmd unsupported, use server_cmd or player_cmd")
        if action["type"] == "quit":
            return self.disconnect(self.args.stop_timeout)
        self.http("/act", action, timeout)

    def click_slot(self, step, timeout):
        index = step["slot"] if "slot" in step else step["index"]
        menu = self.state()["client"].get("menu") or {}
        for slot in menu.get("slots", []):
            if slot.get("index", slot.get("slot")) == index:
                self.act(dict(type="click", space="gui", x=slot["x"] + slot["w"] // 2,
                              y=slot["y"] + slot["h"] // 2, button=step.get("button", "left")), timeout)
                return
        raise ValueError(f"menu slot {index} not found")

    def artifact(self, name, suffix):
        path = relative(name)
        if path.suffix.lower() != suffix or path == Path("report.json"):
            raise ValueError(f"invalid artifact name: {name!r}")
        dest = self.out / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest

    def step(self, step):
        s = self.session
        kind = step["type"]
        default = {"barrier": self.args.timeout, "reconnect": self.args.timeout, "rejoin": self.args.timeout,
                   "restart_server": self.args.timeout,
                   "disconnect": self.args.stop_timeout, "quit": self.args.stop_timeout}
        timeout = seconds(step.get("timeout_ms", default.get(kind, 15) * 1000) / 1000)
        if kind == "barrier":
            s.barrier(step["name"], step.get("parties", len(s.clients)), timeout)
        elif kind == "server_cmd":
            s.command(step["text"], step.get("wait_ms", self.args.cmd_delay * 1000) / 1000,
                      step.get("expect_log"), timeout)
        elif kind == "player_cmd":
            self.act(dict(type="key", key="t", action="tap"), timeout)
            self.http("/wait", {"frames": 2}, timeout)
            self.act(dict(type="type_text", text=step["text"]), timeout)
            self.http("/wait", {"frames": 2}, timeout)
            self.act(dict(type="key", key="enter", action="tap"), timeout)
        elif kind == "wait":
            if "ticks" in step:
                raise ValueError("remote ticks unsupported, use frames, state_eq, ms, idle or barrier")
            fields = [key for key in ("frames", "state_eq", "idle", "ms") if key in step]
            if len(fields) != 1:
                raise ValueError("wait requires exactly one of frames, state_eq, idle, ms")
            field = fields[0]
            if field == "ms":
                s.pause(step["ms"] / 1000)
            else:
                self.http("/wait", {field: step[field], "timeout_ms": int(timeout * 1000)}, timeout + 1)
        elif kind == "click_menu_slot":
            self.click_slot(step, timeout)
        elif kind == "assert_state":
            self.assert_state(step["path"], step["equals"], timeout)
        elif kind in ("assert_unsaved_entity", "assert_saved_entity"):
            self.assert_entity(step, timeout)
        elif kind == "state":
            save(self.artifact(step.get("save_as", "state.json"), ".json"), self.state(timeout))
        elif kind == "screenshot":
            path = self.artifact(step["file"], ".png")
            path.write_bytes(self.http("/screenshot?stage=final", timeout=timeout))
            self.report["screenshots"].append(step["file"])
        elif kind == "restart_server":
            mode = step.get("mode", "clean")
            flush = step.get("flush", False)
            if not isinstance(flush, bool):
                raise ValueError("restart_server flush must be boolean")
            s.restart_server(mode=mode, flush=flush, timeout=timeout)
        elif kind in ("disconnect", "quit"):
            self.disconnect(timeout)
        elif kind in ("reconnect", "rejoin"):
            if self.proc is not None and self.joined_gen != s.server_generation:
                self.disconnect(self.args.stop_timeout)
            self.connect(timeout)
        elif kind in ("logs_contains", "logs_absent"):
            target = step.get("target", "client")
            if s.matches(step["pattern"], self.logs(target)) != (kind == "logs_contains"):
                raise AssertionError(f"{target} {kind}: {step['pattern']}")
        elif kind == "act" and isinstance(step.get("action"), dict):
            self.act(step["action"], timeout)
        else:
            action = dict(step)
            if kind == "act":
                if "key" not in step:
                    raise ValueError("act requires an action object or key")
                action["type"] = "key"
            if action["type"] == "key":
                action.setdefault("action", "tap")
            self.act(action, timeout)

    def run(self):
        location = "join"
        try:
            self.session.check()
            self.connect(self.args.timeout)
            for i, step in enumerate(self.steps, 1):
                location = f"step {i} ({step.get('type')})"
                self.session.check()
                self.step(step)
                if self.errors:
                    raise RuntimeError("client session failed")
                self.report["steps_passed"] += 1
        except Exception as exc:
            self.errors.append(f"{location}: {exc}")
            self.session.abort()

    def finish(self):
        try:
            if self.proc is not None:
                self.disconnect(self.args.stop_timeout)
            self._stop_xvfb()
            self.session.check_logs(self.logs("client"),
                                    self.args.expect_log + self.scenario.get("expect_logs", []),
                                    self.args.forbid_log + self.scenario.get("forbid_logs", []), self.errors)
            if self.report["trap_count"]:
                self.errors.append(f"nonzero trap_count: {self.report['trap_count']}")
            for shot in self.scenario.get("expect_shots", []):
                if shot not in self.report["screenshots"] or not (self.out / shot).stat().st_size:
                    self.errors.append(f"missing or empty screenshot: {shot}")
        except Exception as exc:
            self.errors.append(f"cleanup: {exc}")
        self.report["ok"] = (not self.errors and self.report["joins"] > 0
                             and self.report["steps_passed"] == len(self.steps))
        if self.prepared:
            save(self.out / "report.json", self.report)


if __name__ == "__main__":
    session = Session(arguments())
    signal.signal(signal.SIGINT, session.interrupt)
    signal.signal(signal.SIGTERM, session.interrupt)
    sys.exit(session.run())
