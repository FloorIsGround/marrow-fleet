# marrow-fleet

Reproducible single-host and multi-host test runner, multi-client visual verification harness, and 60 fps Vulkan in-game video capture toolkit for **[Marrow](https://github.com/MarrowMC/marrow)** (Blood / Minecraft 26.4.1) mods.

Built so both **human mod developers** and **AI coding agents** can compile, boot, drive, screenshot, record, and verify real Minecraft servers and Vulkan clients — including **multi-player sessions with multiple real clients taking synchronized in-world screenshots** — with zero persistent shared world state and cross-process slot isolation.

## What's Inside

| Component | Path | What it does |
|---|---|---|
| **Fleet CLI & scheduler** | [`bin/marrow-fleet`](bin/marrow-fleet), [`fleet/lib/`](fleet/lib/) | Compiles `.clot` mods, manages pinned & commit-built Marrow runtimes, schedules parallel/queued jobs across local + SSH Linux/Windows hosts, pulls back isolated artifacts. |
| **Host workers & locking** | [`fleet/host/linux/`](fleet/host/linux/), [`fleet/host/windows/`](fleet/host/windows/) | Cross-process `flock` (Linux) and exclusive `FileStream` (Windows) CPU/GPU slot locks, atomic per-run directories, single-slot multi-JVM restart persistence, isolated `--mod-config` staging, and self-cleaning retention timers. |
| **Multi-client loopback runner** | [`fleet/host/linux/fleet-mp.py`](fleet/host/linux/fleet-mp.py) | Spins up one disposable loopback MC `26.4.1` server + *N* independently scripted Vulkan clients with separate UUIDs, logs, and screenshots, named `barrier` sync, GUI `click_menu_slot`, `disconnect`/`reconnect`, asymmetric `--client-mod`, `--vanilla-server`, and on-disk Anvil/playerdata NBT assertions. |
| **In-game screenshot & 60 fps video toolkit** | [`bin/marrow-capture`](bin/marrow-capture), [`capture/`](capture/) | Programmatic `Scene` builder with HUD-free `minecraft:item_display` dolly cameras + process-local Vulkan explicit layer (`vulkan-frame-tap.cpp`) that captures 60 fps H.264/AAC MP4s with OpenAL audio sync, black-frame detection, and review contact sheets. |
| **Reusable AI Agent Skills** | [`skills/`](skills/) | Drop-in `SKILL.md` guides for Claude Code, Codex, Antigravity, Hermes, and other coding agents covering fleet testing and visual/video verification workflows. |

---

## Quickstart (Single Machine)

### Prerequisites
- **A licensed copy of Minecraft `26.4.1`** installed locally via [PrismLauncher](https://prismlauncher.org/) (run MC `26.4.1` once so `meta/net.minecraft/26.4.1.json`, assets, and libraries are populated).
- **Java 25** (`java --version`).
- **Marrow** (`0.3.23+`, `0.3.25` recommended) and **Blood** (`0.0.26`) toolchains (or let `marrow-fleet bootstrap` / `install-runtime` download official Marrow releases).
- **Linux x86_64** (full feature set including `--kind multiplayer` and `marrow-capture`) or **Windows 11 x86_64** (server, client, bench, fuzz workers).
- For 60 fps video capture (`bin/marrow-capture`): Linux with Vulkan headers, `g++` (C++17), `ffmpeg` (`libx264rgb`, `libx264`, `aac`), and `ffprobe`.

### 1. Generate a local `fleet.json`

```bash
# Auto-detect local Java, Blood, Marrow, and PrismLauncher paths
./bin/marrow-fleet init

# Review Mojang's Minecraft EULA (https://aka.ms/MinecraftEULA) before enabling server runs:
# either pass --accept-mojang-eula to init/run, set MARROW_FLEET_ACCEPT_EULA=1,
# or set "accept_mojang_eula": true in fleet.json.
```

### 2. Provision caches & check health

```bash
./bin/marrow-fleet bootstrap
./bin/marrow-fleet doctor
```

### 3. Run tests

```bash
# Single-client screenshot smoke test (headless Vulkan + automatic contact_sheet.png)
./bin/marrow-fleet run \
  --mod /path/to/your-mod \
  --kind client \
  --scenario examples/scenarios/render-smoke.json.txt \
  --expect-shot 01_spawn.png \
  --expect-shot 02_sunset.png

# Dedicated server + clean restart persistence on the same disposable world
./bin/marrow-fleet run \
  --mod /path/to/your-mod \
  --kind server \
  --accept-mojang-eula \
  --server-cmd 'forceload add 0 0' \
  --server-cmd 'setblock 0 -60 0 minecraft:barrel{CustomName:"\"saved\""}' \
  --server-cmd 'save-all flush' \
  --restart-cmd 'data get block 0 -60 0 CustomName' \
  --restart-expect-log 'saved'

# Multi-player visual verification: 2 real Vulkan clients in one world taking synchronized screenshots
./bin/marrow-fleet run \
  --mod /path/to/your-mod \
  --kind multiplayer \
  --accept-mojang-eula \
  --client PlayerA=examples/scenarios/multiplayer-two-client/player-a.json \
  --client PlayerB=examples/scenarios/multiplayer-two-client/player-b.json \
  --server-expect-log 'PlayerA joined the game' \
  --server-expect-log 'PlayerB joined the game'
```

### 4. Record a 60 fps showcase video + contact sheet

```bash
# Generate a 2-take HUD-free dolly camera scenario
python3 examples/scenarios/showcase-dolly-example.py /tmp/dolly_demo.json.txt

# Record 1080p @ 60 fps via process-local Vulkan frame tap (outputs MP4 + 6 stills + 3x2 contact sheet)
./bin/marrow-capture \
  --scenario /tmp/dolly_demo.json.txt \
  --out-dir /tmp/dolly_out \
  --no-audio
```

---

## Multi-Player Visual Verification (Why Agents Use This)

A common gap in automated Minecraft mod testing is proving that **two real players in the same world** see consistent rendering, animations, shared containers/menus, seats/mounts, and clean disconnect/reconnect behavior.

`marrow-fleet --kind multiplayer` solves this without fragile desktop automation:
- **Real server + real Vulkan clients:** Boots one disposable `127.0.0.1` dedicated server and 1–8 headless (or `xvfb`/X11 GPU) Minecraft `26.4.1` clients with distinct usernames, offline UUIDs, game directories, logs, and screenshots.
- **Synchronized choreography (`barrier`):** Clients pause at named barriers (`{"type": "barrier", "name": "both_seated"}`) so Player B can screenshot Player A's state, or both can race-click the same container slot (`click_menu_slot`) on cue.
- **Asymmetric & vanilla server testing:** Pass `--client-mod <mod|none>` to test client-only mods, server-only mods, or pack-sync mismatches, and `--vanilla-server` to test client-only mods (including mods with manifest keybinds) against a pure vanilla Minecraft server with no Marrow server agent.
- **Disconnect / reconnect & on-disk NBT checks:** Clients can `disconnect` and `reconnect` with their exact same identity and `gameDir`, and scenarios can run `assert_unsaved_entity` / `assert_saved_entity` directly against MC `26.4.1`'s `world/players/data/*.dat` (`RootVehicle`) and `world/dimensions/*/*/entities/*.mca` region files.
- **Agent-readable outputs:** Every run outputs structured `result.json`, per-client `state.json` dumps, `console-sessionN.log` / `latest-sessionN.log`, and crisp PNGs ready for multimodal inspection.

See [`docs/multiplayer-testing.md`](docs/multiplayer-testing.md) for the full step reference.

---

## Platform & Feature Matrix

| Feature | Linux (`local` / `ssh`) | Windows (`ssh`) |
|---|---|---|
| `--kind server` (+ `--restart`, `--restart-mod`, per-stage logs) | Yes | Yes |
| `--kind client` (`mc-driver` screenshots + contact sheets) | Yes (`headless`, `gpu` via `xvfb`/X11) | Yes (`headless`, native `gpu`) |
| `--kind multiplayer` (`1..8` clients, barriers, NBT checks, `--client-mod`, `--vanilla-server`) | Yes | Yes (requires Python 3) |
| `--kind bench` / `java` (`--agent-jar`, `--probe-jar`, `--no-agent`, ABBA `--rounds`) | Yes | Yes |
| `--kind fuzz` | Yes | Yes |
| `--mod-config` isolated per-job staging | Server, bench, multiplayer, client | Server, bench, multiplayer |
| `marrow-capture` 60 fps Vulkan frame tap (`capture/`) | Yes | Not yet |
| Cross-process slot locking + atomic run directories + retention timers | Yes (`flock`, `systemd --user`) | Yes (`FileStream`, Scheduled Task) |

---

## Agent Skills & Docs

- **Skills (drop into your agent's skills directory):**
  - [`skills/marrow-fleet-testing/SKILL.md`](skills/marrow-fleet-testing/SKILL.md) — Complete operating guide and pitfall checklist for coding agents running server, client, multiplayer, restart, config, and benchmark suites.
  - [`skills/marrow-ingame-capture/SKILL.md`](skills/marrow-ingame-capture/SKILL.md) — Guide for designing deterministic visual-proof scenarios, synchronized multi-player screenshots, `item_display` dolly cameras, and 60 fps Vulkan capture runs.
- **Documentation:**
  - [`docs/getting-started.md`](docs/getting-started.md) — Setup, multi-host SSH fleets, legacy `x86-64-v2` CPUs, retention policies.
  - [`docs/multiplayer-testing.md`](docs/multiplayer-testing.md) — Full multiplayer scenario DSL, asymmetric packs, and on-disk NBT assertions.
  - [`docs/screenshot-and-video-capture.md`](docs/screenshot-and-video-capture.md) — Single-client screenshots, `Scene` builder API, and `marrow-capture` 60 fps Vulkan recording.

---

## Legal, EULA & Security Notices

- **Bring your own Minecraft:** This repository contains **zero** Minecraft JARs, assets, or proprietary Mojang files. You must own a valid copy of Minecraft and provide your own local PrismLauncher installation. Official server JARs are fetched directly from Mojang's `piston-meta.mojang.com` / `piston-data.mojang.com` endpoints during `bootstrap`.
- **Explicit Mojang EULA opt-in:** Server and multiplayer runs refuse to start until you explicitly accept the [Minecraft EULA](https://aka.ms/MinecraftEULA) via `--accept-mojang-eula`, `MARROW_FLEET_ACCEPT_EULA=1`, or `"accept_mojang_eula": true` in `fleet.json`.
- **Local loopback test clients:** Synthetic multiplayer clients bind strictly to `127.0.0.1` (`online-mode=false`, offline UUIDs) for local automated testing only.
- **Trusted-input execution model:** `marrow-fleet` compiles and executes native `.clot` mod binaries, custom JVM flags (`--jvm-arg`), and Java agents (`--probe-jar`, `--agent-jar`). It is a **developer/CI test harness for trusted mods and scenarios**, not an isolation sandbox for untrusted third-party code.
- **Affiliation:** Not an official Minecraft product; not approved by or associated with Mojang or Microsoft.

## License

[MIT](LICENSE)
