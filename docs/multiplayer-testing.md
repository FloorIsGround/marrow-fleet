# Multi-Player Testing & Synchronized Screenshots

`marrow-fleet --kind multiplayer` (alias `mp`, Linux & Windows hosts) boots **one disposable loopback Minecraft `26.4.1` dedicated server** (`127.0.0.1`, ephemeral TCP port) and connects **1 to 8 independently scripted real Minecraft clients** driven by Marrow's HTTP agent (`fleet/host/linux/fleet-mp.py`).

Every client gets:
- Its own offline identity (`username` + deterministic offline UUID),
- Its own isolated `gameDir` and native library directory,
- Its own console/latest logs (`clients/<Name>/console-sessionN.log`, `latest-sessionN.log`),
- Its own screenshots (`clients/<Name>/*.png`) and state snapshots (`*.json`).

## Basic Invocation

```bash
./bin/marrow-fleet run \
  --kind multiplayer \
  --marrow-runtime 0.3.25 \
  --accept-mojang-eula \
  --mod /path/to/mod \
  --op-clients \
  --mp-width 800 --mp-height 450 \
  --server-cmd 'time set noon' \
  --client PlayerA=/path/to/player-a.json \
  --client PlayerB=/path/to/player-b.json \
  --server-expect-log 'PlayerA joined the game' \
  --server-expect-log 'PlayerB joined the game'
```

## Asymmetric Packs & Pure Vanilla Servers

| Scenario | Flags | What runs |
|---|---|---|
| Same mod on server & clients | `--mod /path/to/mod` | Both server and clients mount `mod`. |
| Server-only mod + different client mod | `--mod /path/to/srv_mod --client-mod /path/to/cli_mod` | Server mounts `srv_mod`; clients mount `cli_mod`. |
| Modded server vs vanilla client (pack mismatch test) | `--mod /path/to/mod --client-mod none` | Tests `PACK_SYNC_DECLINED` / `DisconnectedScreen` surfacing in `result.json`. |
| Client-only mod vs **0-mod Marrow server** | `--client-mod /path/to/cli_mod` (no `--mod`) | Dedicated server runs Marrow with 0 mods (sends empty `MPS1` `OFFER`, testing Marrow's `isRetainableClientOnly`). |
| Client-only mod vs **pure vanilla server** | `--vanilla-server --client-mod /path/to/cli_mod` | Dedicated server runs **without** Marrow's `-javaagent` (no `MPS1` handshake). Required in Marrow `0.3.25` for `side: .Client` mods that declare manifest `keybinds`, since `MPS1` empty-offer swaps reject non-empty `MCNT` `TBL_KEYBIND`. |

`result.json` records `server_clot`, `client_clot`, `server_vanilla`, per-client `joins`, `disconnects`, `exit_codes`, `screenshots`, `trap_count`, `disconnect_reason`, and `nbt_checks`.

## Scenario JSON Format

Each `--client NAME=PATH` file is a JSON object:

```json
{
  "name": "player-a",
  "op": true,
  "expect_logs": [],
  "forbid_logs": ["ERROR"],
  "expect_shots": ["01_initial.png", "02_after_action.png"],
  "steps": [
    {"type": "wait", "frames": 5},
    {"type": "assert_state", "path": "in_world", "equals": true},
    {"type": "barrier", "name": "both_ready"},
    {"type": "screenshot", "file": "01_initial.png"}
  ]
}
```

### Supported Step Types

| Step `type` | Fields | Behavior |
|---|---|---|
| `barrier` | `name`, `[parties]`, `[timeout_ms]` | Synchronizes clients (defaults to all participants). Aborts cleanly if another client errors. |
| `server_cmd` | `text`, `[wait_ms]`, `[expect_log]`, `[timeout_ms]` | Sends a command to the dedicated server's stdin (serialized across clients) and optionally waits for a new log match produced *after* the command. |
| `player_cmd` | `text` | Types a `/command` or chat message from the client (`T` -> `type_text` -> `enter`). |
| `act` | `action` (Marrow `/act` payload) OR `key`, `[action="tap"]` | Sends input to the client's Marrow HTTP `/act` endpoint. Unknown step `type`s are also forwarded directly to `/act`. |
| `click_menu_slot` | `slot` or `index`, `[button="left"]` | Reads live `client.menu.slots[]` from `/state` and clicks the exact GUI coordinates of that container slot (great for racing two players on the same inventory!). |
| `wait` | `frames` \| `state_eq` \| `idle` \| `ms`, `[timeout_ms]` | Waits on client frames, Marrow state condition, idle queue, or wall milliseconds. *(Remote clients have no integrated server tick counter; `ticks` is rejected.)* |
| `assert_state` | `path` (dot-separated), `equals`, `[timeout_ms]` | Polls `/state` until nested path equals expected value (e.g. `active_mods`, `in_world`, `client.screen_class`). |
| `screenshot` | `file` (relative `.png`) | Captures a live PNG from the client's framebuffer via `/screenshot` and verifies PNG signature. |
| `state` | `[save_as="state.json"]` | Dumps the full `/state` JSON into `clients/<Name>/<save_as>`. |
| `logs_contains` / `logs_absent` | `pattern`, `[target="client"\|"server"]` | Asserts a literal substring (or `re:<regex>` / `--regex`) in client or server logs. |
| `restart_server` | `[mode="clean"\|"kill"]`, `[flush=false]`, `[timeout_ms]` | Stops (`clean`) or abruptly kills (`kill`, no `stop`) ONLY this job's dedicated server JVM (optionally running `save-all flush` first) and restarts it on the exact same ephemeral world. Sync clients with `barrier` before/after, then run `reconnect` to rejoin the same players. |
| `disconnect` (alias `quit`) | `[timeout_ms]` | Cleanly quits the client JVM and waits for `<Name> left the game` on the server. |
| `reconnect` (alias `rejoin`) | `[timeout_ms]` | Relaunches the client JVM with the **same username, UUID, and `gameDir`** and waits for rejoin. |
| `assert_unsaved_entity` / `assert_saved_entity` | `entity`, `[player]`, `[check_root_vehicle=true]`, `[check_entities=true]`, `[where="any"\|"root_vehicle"\|"entities"]`, `[flush=false]` | Scans on-disk MC `26.4.1` `world/players/data/<uuid>.dat` (`RootVehicle`) and `world/dimensions/*/*/entities/*.mca` (including recursive `Passengers`), recording privacy-safe counts only. Set `"flush": true` to run `save-all flush` and wait for `Saved the game` first. |

## Remote-Client Gotchas

- **No integrated server ticks or `/act cmd`:** Remote multiplayer clients do not host an integrated server, so `{"type": "wait", "ticks": ...}` and `{"type": "act", "action": {"type": "cmd", ...}}` are rejected. Use `frames`/`ms`/`state_eq`/`barrier` for pacing and `server_cmd` or `player_cmd` for commands.
- **Matrix JSON:** Use `"kind": "multiplayer"` with `"clients": [{"name": "PlayerA", "scenario": "..."}, ...]`, optional `"client_mod"`, `"vanilla_server": true`, `"width"`, `"height"`, `"op_clients"`, `"server_expect_logs"`, `"server_forbid_logs"`.
