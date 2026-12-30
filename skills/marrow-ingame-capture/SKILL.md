---
name: marrow-ingame-capture
description: Design and run deterministic in-game visual proofs for Minecraft 26.4.1 / Marrow mods — single-client screenshots, synchronized multi-player in-world perspectives, HUD-free dolly cameras, and 60 fps Vulkan showcase videos.
version: 1.0.0
platforms: [linux]
---

# In-Game Visual Verification & Capture (`marrow-fleet` + `marrow-capture`)

Use this workflow when you need **real in-game visual evidence** (screenshots, contact sheets, or 60 fps videos) to verify rendering, lighting, overlays, custom models, GUIs, animations, or multi-player visual consistency.

## 1. Choose the Right Capture Mode

| What you need to prove | Mode | Output |
|---|---|---|
| Static block/item/GUI/overlay/lighting states | `marrow-fleet run --kind client` | Per-step PNGs + `contact_sheet.png` + `report.json` |
| Two or more real players viewing each other, shared GUIs, mounts/seats, or disconnect/reconnect | `marrow-fleet run --kind multiplayer` | Per-client synchronized PNGs (`clients/<Name>/*.png`) + `/state` JSON + logs |
| Smooth motion, animations, particles, camera sweeps, or shareable showcase reels | `marrow-capture` + `capture/scene_builder.py` | 60 fps H.264/AAC MP4 + 6 review stills + `contact_sheet.png` + `capture.json` |

## 2. Synchronized Multi-Player In-World Screenshots

When verifying features visible to **other players** (e.g., sitting/mounting, custom entity rendering, shared block-entity state, overlays, or cleanup on disconnect):

1. Write one scenario JSON per client (`PlayerA`, `PlayerB`, ...) using `marrow-fleet --kind multiplayer`.
2. **Stage the world deterministically** from one client using `server_cmd` (`fill`, `setblock`, `tp`, `time set 6000`), then sync everyone with `{"type": "barrier", "name": "staged"}`.
3. **Position the observer (`PlayerB`)** facing the subject (`PlayerA`) at a clean camera angle (`server_cmd`: `tp PlayerB <x> <y> <z> <yaw> <pitch>`), wait `5` frames, and take a "before" screenshot from **both** perspectives.
4. **Trigger the interaction** (`act`, `click_menu_slot`, or `player_cmd`), sync at a second `barrier`, wait `5–10` frames for rendering/network sync, and capture "during" screenshots from both players (plus `state` dumps or `assert_state`).
5. **Verify cleanup / persistence** with `disconnect` on `PlayerA` while `PlayerB` captures an "after disconnect" screenshot (and optionally `assert_unsaved_entity` / `assert_saved_entity` with `"flush": true`), then `reconnect` `PlayerA` and capture the rejoin state.
6. **Always inspect the actual PNGs** (never trust exit code 0 alone — verify the rendered block/entity/GUI/overlay is visibly right, properly lit, unobstructed, and free of Z-fighting or black frames).

## 3. Programmatic Single-Client & Dolly Video Scenarios (`capture/scene_builder.py`)

For multi-angle screenshots or 60 fps video takes, author the scenario in Python using `Scene` from `capture/scene_builder.py`:

```python
from scene_builder import Scene

s = Scene("my_mod_showcase", base_y=-60, timeout_ms=120000)

# 1. Put all set construction in preamble (before capture starts)
s.fill((-10, 0, -10), (10, 0, 10), "smooth_stone")
s.place_mod_block((0, 1, 0), "my_mod:my_block")

# 2. Switch to recording / assertion steps
s.begin_steps()
s.cmd("time set 6000")
s.wait(10)

# 3. HUD-free smooth dolly via spectated minecraft:item_display
#    check_view() automatically verifies the lens & sightline are unobstructed!
s.camera(1, (-6.5, 4.0, -6.5, -45.0, 22.0), ticks=45)
s.track(1, (6.5, 4.0, -6.5, 45.0, 22.0), ticks=45)

s.write("/tmp/my_mod_showcase.json.txt")
```

Why `Scene` avoids common failures:
- `s.wait(ticks)` automatically splits waits into `<= 50`-tick steps so `mc-driver` never hits its 5 s `/wait` timeout.
- `s.camera()` + `s.track()` emit paired `take_NN_in.png` / `take_NN_out.png` cues and use vanilla `minecraft:item_display` (`teleport_duration` 1..59 ticks) for jitter-free, HUD-free camera dollies.
- `s.check_view()` catches posts/walls blocking the dolly path *before* booting Minecraft.
- `s.to_dict()` enforces `mc-driver`'s 1024-step cap per section (`preamble` / `steps`).

## 4. Recording 60 FPS Videos (`marrow-capture`)

```bash
marrow-capture \
  --scenario /tmp/my_mod_showcase.json.txt \
  --clot /path/to/my_mod.clot \
  --out-dir /tmp/my_mod_video \
  --width 1280 --height 720 --fps 60 \
  --no-audio   # omit --no-audio when recording OpenAL in-game sound
```

What `marrow-capture` guarantees:
- Compiles a process-local Vulkan explicit layer (`capture/vulkan-frame-tap.cpp`) scoped **only** to the `mc-driver` child process (zero global Vulkan changes, zero desktop recording).
- Aligns monotonic frame timestamps to exact target FPS without frame duplication.
- Verifies zero black frames (`blackdetect`), valid H.264/AAC streams (`ffprobe`), and audible sound (`volumedetect` when audio is enabled).
- Emits `<out-dir>/frames/<name>_contact_sheet.png` so an agent can visually review the whole video in one image read without needing to parse every frame of the MP4.

## 5. Visual QA Checklist Before Signing Off

- **Check lighting & framing:** Use clear daytime (`/time set 6000`) and optionally twilight (`/time set 12500`, never `sunset`) so emissive blocks/overlays are clearly visible.
- **Verify negative controls:** Capture an "off" / "before" frame alongside the "on" / "after" frame so visual diffs prove your mod actually rendered (not just vanilla terrain).
- **Inspect both full stills and contact sheets:** Always read the produced PNGs directly and verify `trap_count == 0`, zero unexpected `ERROR` lines in `latest.log`, and expected `active_mods` in `/state`.
