# Getting Started with `marrow-fleet`

This guide covers setting up `marrow-fleet` on a single workstation and optionally scaling out to remote Linux or Windows SSH test workers.

## 1. Prerequisites

1. **Minecraft `26.4.1` via PrismLauncher** on your local controller machine:
   - Install PrismLauncher and launch Minecraft `26.4.1` once so `meta/net.minecraft/26.4.1.json`, `meta/org.lwjgl3/*.json`, `assets/`, and `libraries/` exist locally.
2. **Java 25** (`java --version`).
3. **Blood toolchain** (`0.0.26`+) and **Marrow runtime** (`0.3.23+` or `0.3.25`).
   - `marrow-fleet bootstrap` can download official Marrow release bundles automatically.
4. **Python 3.10+** (standard library only — zero pip dependencies).

## 2. Configure `fleet.json`

Run the auto-detector to generate a single-host `fleet.json`:

```bash
./bin/marrow-fleet init
# Or record EULA acceptance immediately (after reading https://aka.ms/MinecraftEULA):
./bin/marrow-fleet init --accept-mojang-eula
```

`marrow-fleet` resolves its configuration in this order:
1. `--config /path/to/fleet.json`
2. `MARROW_FLEET_CONFIG=/path/to/fleet.json`
3. `./fleet.json`
4. `~/.config/marrow-fleet/fleet.json`
5. `<repo>/fleet.json`

Keep `fleet.json` out of git (it is in `.gitignore`) because it holds your machine paths and any private SSH hostnames.

## 3. Bootstrap & Health Check

```bash
./bin/marrow-fleet bootstrap
./bin/marrow-fleet doctor
./bin/marrow-fleet status
```

What `bootstrap` does per enabled host:
- Deploys the self-contained host worker (`fleet-host.sh` + `fleet-mp.py` + `fleet-cleanup.sh` on Linux; `fleet-host.ps1` + `fleet-cleanup.ps1` on Windows).
- Ensures the pinned Marrow release runtime is installed.
- Downloads the official Minecraft `server.jar` from Mojang (`piston-meta.mojang.com`) with SHA-1 verification.
- On remote SSH workers, syncs only the minimal OS-matched Minecraft `26.4.1` client cache (~645 MiB) needed for `mc-driver` and `fleet-mp.py`.
- Installs daily self-cleaning retention timers (`systemd --user` on Linux, Scheduled Task on Windows).

## 4. Side-by-Side Runtimes (Releases & Custom Git Builds)

You can keep a stable pinned default runtime while testing newer official releases or local Marrow branches side-by-side:

```bash
# Install an official release side-by-side without changing the default in fleet.json
./bin/marrow-fleet install-runtime --version 0.3.25 --hosts all

# Build & distribute a Marrow git ref, PR commit, or local checkout
./bin/marrow-fleet build-runtime --ref main --hosts all
./bin/marrow-fleet build-runtime --repo /path/to/local/marrow --hosts all

# List installed runtimes
./bin/marrow-fleet runtimes

# Run against a specific runtime
./bin/marrow-fleet run --marrow-runtime 0.3.25 --mod /path/to/mod --kind server,client
```

## 5. Multi-Host SSH Workers (Optional)

Copy additional host blocks from [`fleet.example.json`](../fleet.example.json) into your `fleet.json` and set `"enabled": true`:

- **Older Linux x86_64 CPUs (no AVX2/BMI1/BMI2):**
  Set `"blood_cpu": "x86-64-v2"` on that host entry. `marrow-fleet` automatically cross-compiles Marrow and `.clot` mods on your local controller with `BLOOD_CPU=x86-64-v2` and passes `-Dmarrow.isa.allow_legacy=true` to the JVM.
- **NVIDIA Linux GPUs without `VK_EXT_headless_surface`:**
  Set `"default_render": "gpu"` on that host. Linux workers automatically wrap `mc-driver` / `fleet-mp.py` with `xvfb-run` (or auto-detect an active local X11 `:0` display when `DISPLAY` is unset).
- **Windows SSH workers:**
  Configure OpenSSH Server with key-based auth and PowerShell. `fleet_cli.py` uses base64 `-EncodedCommand` / staged `.ps1` scripts and native `blood.exe` + Clang to build Windows `.clot` binaries directly on the Windows host.

## 6. Concurrency, Artifact Isolation & Self-Cleaning

- **Cross-process slot locks:** Linux uses `flock` under `<fleet_root>/locks/<pool>-slot-<N>.lock` (`cpu` vs `gpu`); Windows uses exclusive `FileStream` (`FileShare.None`). Multiple terminals or AI agents running `marrow-fleet` concurrently automatically queue instead of colliding on ports or GPU VRAM.
- **Collision-proof runs:** Every batch (`YYYYMMDDTHHMMSSZ-<6hex>`) and job (`<tag>-<HHMMSS>-<8hex>`) carries a CSPRNG suffix, and host runners atomically `mkdir` `runs/<RUN_ID>` so concurrent runs with equal input basenames never mix screenshots or logs.
- **Content-addressed caches:** Prebuilt `.clot` files, scenarios, JAR overrides, and `--mod-config` files are hashed with SHA-256 before caching and verified before reuse.
- **Self-cleaning retention:** Post-run background cleanup + daily timers prune old `runs/*` (`7d` / `50` runs / per-host GiB cap, skipping active `.active.lock`), orphaned `tmp/*` (`4h`), old caches (`14d` / `5 GiB`), and old custom `git-*` runtimes (`14d` / `5` newest). Preview or refresh anytime:

```bash
./bin/marrow-fleet maintain --dry-run
./bin/marrow-fleet maintain --sync-scripts --install-timers
```
