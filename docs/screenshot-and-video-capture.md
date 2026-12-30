# In-Game Screenshot, Dolly Camera & 60 FPS Video Capture

`marrow-fleet` supports two complementary visual verification workflows — both completely headless-capable and free of desktop window capture:

1. **Fast screenshot + contact-sheet runs (`marrow-fleet --kind client` or `--kind multiplayer`):** Best for CI, PR verification, and AI agents visually inspecting blocks, GUIs, lighting, overlays, or multi-player interactions.
2. **Smooth 60 fps showcase videos (`bin/marrow-capture` + `capture/scene_builder.py`):** Best for motion verification (animations, vehicles, particles, shaders, camera sweeps) and shareable H.264/AAC MP4 reels.

---

## 1. Authoring Deterministic Scenarios with `capture/scene_builder.py`

Writing raw 300-line JSON scenarios by hand is error-prone. `capture/scene_builder.py` provides a small Python `Scene` helper that prevents the most common `mc-driver` failure modes:

- **Automatic wait chunking (`<= 50` ticks):** `mc-driver`'s `/wait` HTTP endpoint times out around 5 seconds (`HTTP 408`). `s.wait(120)` automatically emits `[50, 50, 20]` so slower hosts never time out during brief TPS dips.
- **Functional block protection:** `s.block(..., functional=True)` and `s.place_mod_block(...)` track functional coordinates so later decorative `fill()` / `clone()` calls raise an error instead of silently overwriting your test rig.
- **HUD-free dolly cameras with sightline validation:** `s.camera(id, (x, y, z, yaw, pitch), ticks)` summons an invisible `minecraft:item_display` entity with `teleport_duration`, and `s.track(id, end_pose, ticks)` spectates it and smoothly interpolates along the path while checking the lens and forward sightline against occupied blocks (`check_view()`).
- **Automatic cue & limit checks:** Validates `preamble <= 1024`, `steps <= 1024`, and matched `take_NN_in.png` / `take_NN_out.png` pairs.

See [`examples/scenarios/showcase-dolly-example.py`](../examples/scenarios/showcase-dolly-example.py) for a runnable 45-line example.

### Scenario Tips for `--strict-logs` (MC `26.4.1`)
- Use **numeric times** (`/time set 12500`, `/time set 6000`) instead of `/time set sunset` (which logs `CMD_EXEC_FAIL` in `26.4.1`).
- Keep `allow_log_patterns` for expected offline-mode Mojang auth warnings (`Failed to fetch user properties`, `Failed to fetch Realms feature flags`, `MinecraftClientHttpException`).
- Put world setup in `"preamble"` and test/capture steps in `"steps"` so construction happens cleanly before screenshots or video takes begin.

---

## 2. Recording 60 FPS Videos with `bin/marrow-capture`

Marrow's `/screenshot` PNG endpoint is ideal for still frames, but cannot sustain 60 fps at 1080p. `bin/marrow-capture` bridges the gap cleanly:

1. Compiles [`capture/vulkan-frame-tap.cpp`](../capture/vulkan-frame-tap.cpp) on the fly into a temporary directory as an explicit Vulkan layer (`VK_LAYER_MARROW_capture`) scoped strictly to the single `mc-driver` child process (`VK_LAYER_PATH` + `VK_INSTANCE_LAYERS` — **zero global Vulkan changes**).
2. Starts a lossless `libx264rgb` FFmpeg FIFO spooler so raw 1080p BGRA frames don't bottleneck disk I/O.
3. Watches for paired `take_NN_in.png` and `take_NN_out.png` screenshot cues produced by the scenario, toggling `<work>/take` so only active takes are tapped from `vkQueuePresentKHR`.
4. Aligns monotonic frame readback timestamps to exact 60 Hz output cadence (no duplicated frames or synthetic motion interpolation) and syncs the trimmed OpenAL WAV audio track (`--audio-wav`) with 20 ms fade-in/out and peak/RMS normalization.
5. Verifies the final MP4 with `ffprobe`, FFmpeg `blackdetect` (zero black frames), and `volumedetect` (audible audio, unless `--no-audio`).
6. Outputs:
   - `<out-dir>/<name>.mp4` (H.264 `yuv420p` CRF 15 + AAC 192 kbps `+faststart`)
   - `<out-dir>/frames/<name>/01.png .. 06.png` + `<out-dir>/frames/<name>_contact_sheet.png`
   - `<out-dir>/runs/<name>-*/capture.json` (SHA-256, per-take timing error, stream metadata, audio levels) + `driver.log` + `report.json` + `camera.log`.

### Example Usage

```bash
# Vanilla demo (silent)
python3 examples/scenarios/showcase-dolly-example.py /tmp/dolly.json.txt
./bin/marrow-capture \
  --scenario /tmp/dolly.json.txt \
  --out-dir /tmp/dolly_out \
  --width 1280 --height 720 --fps 60 \
  --no-audio

# Mod showcase with OpenAL audio at 1080p60
./bin/marrow-capture \
  --scenario /path/to/mod_showcase.json.txt \
  --clot /path/to/mod.clot \
  --out-dir /tmp/mod_video \
  --width 1920 --height 1080 --fps 60
```

> **Note on disk space:** Uncompressed lossless `source.mkv` spooling at 1080p60 can use several GiB of temporary space during recording (cleaned up automatically on exit). For quick agent iterations, `--width 1280 --height 720 --fps 30` is much faster and lighter.
