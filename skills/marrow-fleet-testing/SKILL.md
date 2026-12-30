---
name: marrow-fleet-testing
description: Run and verify Blood/Marrow Minecraft mod tests (server, restart persistence, client screenshots, multi-player loopback sessions, isolated mod configs, benchmarks, and fuzzing) with marrow-fleet.
version: 1.0.0
platforms: [linux, windows]
---

# Testing Marrow Mods with `marrow-fleet`

Use `marrow-fleet` to run repeatable, isolated tests for Blood/Marrow Minecraft `26.4.1` mods across one or more Linux/Windows hosts without colliding on ports, worlds, Blood DB locks, or GPU slots.

## 1. Preflight & Discovery

Always verify host health and available runtimes before launching a long test matrix:

```bash
marrow-fleet doctor
marrow-fleet runtimes
marrow-fleet status
```

- If `fleet.json` does not exist yet on a single workstation, generate one with `marrow-fleet init` (and review https://aka.ms/MinecraftEULA before enabling `accept_mojang_eula`).
- Never assume the default runtime matches the mod's `sdk:` requirement — check `marrow-fleet runtimes` and pass `--marrow-runtime <ver>` (or install side-by-side with `marrow-fleet install-runtime --version <ver>`).

## 2. Choose the Right `--kind`

| Goal | Command pattern |
|---|---|
| Dedicated server smoke + command checks | `marrow-fleet run --kind server --mod <dir-or-clot> --server-cmd '...' --expect-log '...' --forbid-log '/ERROR]'` |
| Save/load persistence across JVM restart (clean or crash) | Add `--restart-cmd '...' --restart-expect-log '...'` (add `--restart-hard` or matrix `stop_mode: "kill"` for an abrupt crash kill without `stop`; optionally `--restart-mod <dir-or-clot\|none>`, `--stage1-expect-log`, `--stage1-forbid-log`) |
| Isolated `.bcfg` / mod config matrix | Add repeatable `--mod-config /path/variant.bcfg=my-mod.bcfg` (regular non-symlink copy into disposable `<gameDir>/config/`) |
| Single-client rendering & screenshot proof | `marrow-fleet run --kind client --mod <dir-or-clot> --scenario <scenario.json.txt> --expect-shot shot.png` |
| Multi-player interaction / GUI races / reconnect / asymmetric packs | `marrow-fleet run --kind multiplayer --mod <srv_mod> [--client-mod <cli_mod\|none>] [--vanilla-server] --client A=a.json --client B=b.json` |
| Standalone Java harness / ABBA benchmark | `marrow-fleet run --kind bench --bench-jar <jar> --main-class <fqcn> --rounds 3 --interleave abba [--no-agent]` |
| Fuzzing `.clot` runtime stability | `marrow-fleet run --kind fuzz --mod <dir-or-clot> --fuzz-runs 40 --fuzz-steps 40` |

## 3. Multi-Player Testing Patterns (`--kind multiplayer`)

Use `--kind multiplayer` (Linux & Windows hosts) whenever a mod involves:
- Two real players viewing the same block/container/entity simultaneously,
- Racing inventory/menu actions (`click_menu_slot` synchronized via `barrier`),
- Disconnect + reconnect with the same player identity/UUID (`disconnect` -> `reconnect`),
- On-disk NBT verification (`assert_unsaved_entity` / `assert_saved_entity` with `"flush": true`),
- Asymmetric server/client mod packs (`--client-mod <mod|none>` or `--vanilla-server`).

### Key Multiplayer Rules
- **Remote clients have no integrated server:** Never use `{"type": "wait", "ticks": N}` or `{"type": "act", "action": {"type": "cmd", ...}}` in multiplayer client scenarios. Use `frames`, `ms`, `state_eq`, or `barrier` for timing, `server_cmd` for server console commands, and `player_cmd` for player-issued chat/commands.
- **Pure vanilla server vs 0-mod Marrow server:**
  - Omitting `--mod` (without `--vanilla-server`) runs a **0-mod Marrow server** (sends an empty `MPS1` `OFFER`, testing Marrow pack-sync retention). Note that in Marrow `0.3.25`, `side: .Client` mods that declare manifest `keybinds` produce `MCNT` `TBL_KEYBIND` and a non-zero `required_pack_hash`, so a 0-mod Marrow server unloads them during `MPS1` pack sync.
  - Pass **`--vanilla-server`** (alias `--no-agent`, matrix `"vanilla_server": true`) to test client-only mods against a true vanilla Minecraft server (no `-javaagent` on server, no `MPS1` handshake).

## 4. Battle-Tested Pitfalls to Avoid

1. **Keep single-client `wait` steps `<= 50` ticks:** `mc-driver`'s `/wait` HTTP endpoint times out around 5 seconds (`HTTP 408`). Split longer waits (e.g. 100 ticks) into consecutive 40–50 tick steps so slower hosts never time out on brief TPS dips.
2. **Use numeric time values under `--strict-logs`:** In MC `26.4.1`, `/time set sunset` logs `CMD_EXEC_FAIL`. Use `/time set 12500` (sunset), `/time set 6000` (noon), `/time set 18000` (midnight).
3. **Log matching is literal by default:** `--expect-log` and `--forbid-log` match literal substrings unless you prefix a pattern with `re:` or pass `--regex`.
4. **Multi-package Blood mods:** If a mod depends on sibling local `Library`/`Kit` packages, pass the parent directory containing all packages to `--mod` so `marrow fuse` resolves them.
5. **Prebuilt `.clot` vs source directory:** Both work everywhere (`--mod`, `--client-mod`, `--restart-mod`). Prebuilt `.clot` files are content-hashed by SHA-256 before caching so rebuilding a `.clot` in place never serves stale bytes.
6. **Concurrent invocations are safe:** Every batch and job gets a CSPRNG suffix and atomic host output directory, and cross-process slot locks queue overflow jobs automatically — no need to invent manual sleep/retry loops.
7. **Older x86_64 CPUs & NVIDIA Linux GPUs:** Configure `"blood_cpu": "x86-64-v2"` for hosts lacking AVX2/BMI2, and `"default_render": "gpu"` (uses `xvfb-run` or X11 `:0`) on NVIDIA Linux GPUs that lack `VK_EXT_headless_surface` (MC `26.4.1` RenderPearl skips `llvmpipe`).

## 5. Inspecting Results

Artifacts are pulled locally to `<out-dir>/<batch-id>/`:
- `summary.json` — aggregated pass/fail status, timing, and host results.
- `<host>/<job-id>/result.json` — structured outcome (`ok`, `errors`, `screenshots`, `server_clot`/`client_clot`/`server_vanilla`, `stage_clots`, `nbt_checks`, `disconnect_reason`).
- `<host>/<job-id>/console*.log` & `latest*.log` — full JVM and Minecraft logs (including per-stage restart logs and per-client multiplayer session logs).
- `<host>/<job-id>/*.png` & `contact_sheet.png` — inspect every relevant screenshot visually before declaring a visual change verified.
