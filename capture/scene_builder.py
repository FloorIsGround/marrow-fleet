"""Reusable scenario builder for Marrow mc-driver screenshot & dolly video tests.

Provides:
- Relative block coordinate helpers over a configurable superflat base Y.
- Safe wait splitting (<= 50 ticks per step so slower hosts never hit mc-driver's
  5-second /wait HTTP timeout).
- Spatial occupancy tracking (preventing decorative fills from overwriting working
  mod blocks and checking dolly sightlines for obstructions).
- Smooth HUD-free spectated dolly cameras using vanilla minecraft:item_display
  entities with teleport_duration interpolation.
- Paired take_NN_in.png / take_NN_out.png cue generation for marrow-capture.
"""

from __future__ import annotations

import json
import math
from itertools import product
from pathlib import Path
from typing import Any

DEFAULT_ALLOW_LOG_PATTERNS = [
    "Failed to fetch user properties",
    "Failed to fetch Realms feature flags",
    "MinecraftClientHttpException",
]


def box(a: tuple[int, int, int], b: tuple[int, int, int]):
    return product(*(range(min(x, y), max(x, y) + 1) for x, y in zip(a, b)))


class Scene:
    """Programmatic builder for deterministic Marrow mc-driver scenarios."""

    def __init__(
        self,
        name: str,
        *,
        base_y: int = -60,
        mc_version: str = "26.4.1",
        timeout_ms: int = 90000,
        max_wait_ticks: int = 50,
        world_name: str | None = None,
        world_preset: str = "superflat",
        world_time: str | int = "noon",
        weather: str = "clear",
        difficulty: str = "peaceful",
    ) -> None:
        self.name = name
        self.base_y = base_y
        self.mc_version = mc_version
        self.timeout_ms = timeout_ms
        self.max_wait_ticks = max(1, min(50, max_wait_ticks))
        self.world = {
            "name": world_name or f"scene_{name}",
            "preset": world_preset,
            "mode": "creative",
            "cheats": True,
            "time": world_time,
            "weather": weather,
            "difficulty": difficulty,
        }
        self.preamble: list[dict[str, Any]] = []
        self.steps: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = self.preamble
        self.slots: dict[int, str] = {}
        self.takes = 0
        self.functional: set[tuple[int, int, int]] = set()
        self.occupied: set[tuple[int, int, int]] = set()
        self.cameras: dict[int, tuple[float, float, float, float, float]] = {}

    def begin_steps(self) -> None:
        """Switch from construction preamble to main test/recording steps."""
        self.actions = self.steps

    def pos(self, x: float, y: float, z: float) -> list[float]:
        return [x, self.base_y + y, z]

    def xyz(self, p: tuple[float, float, float]) -> str:
        return " ".join(map(str, self.pos(*p)))

    def emit(self, kind: str, **fields: Any) -> None:
        self.actions.append({"type": kind, **fields})

    def cmd(self, text: str) -> None:
        self.emit("cmd", text="/" + text.lstrip("/"))

    def act(self, kind: str, **fields: Any) -> None:
        self.emit("act", body={"type": kind, **fields})

    def wait(self, ticks: int) -> None:
        """Wait N ticks, auto-chunked into <= max_wait_ticks steps."""
        rem = int(ticks)
        while rem > 0:
            chunk = min(self.max_wait_ticks, rem)
            self.emit("wait", ticks=chunk)
            rem -= chunk

    def photo(self, name: str, *, non_blank: bool = True) -> None:
        fname = name if name.endswith(".png") else f"{name}.png"
        self.emit("screenshot", save=fname, non_blank=non_blank)

    def teleport(self, feet: tuple[float, float, float], yaw: float = 0, pitch: float = 30) -> None:
        self.cmd(f"tp @p {self.xyz(feet)} {yaw} {pitch}")
        self.wait(3)

    def item(self, slot: int, item_id: str) -> None:
        if self.slots.get(slot) != item_id:
            self.cmd(f"item replace entity @p hotbar.{slot} with {item_id}")
            self.slots[slot] = item_id

    def select(self, slot: int) -> None:
        self.act("select_hotbar", slot=slot)
        self.wait(3)

    def interact(self, p: tuple[int, int, int], *, face: str = "up", sneak: bool = False) -> None:
        extra = {"sneak": True} if sneak else {}
        self.act("interact", pos=self.pos(*p), face=face, **extra)
        self.wait(5)

    def check_block(self, p: tuple[int, int, int], block_id: str) -> None:
        self.emit("block_state", pos=self.pos(*p), block=block_id)

    def require_free(self, a: tuple[int, int, int], b: tuple[int, int, int]) -> None:
        overlap = self.functional.intersection(box(a, b))
        if overlap:
            raise ValueError(f"Operation would overwrite functional blocks at {sorted(overlap)}")

    def block(self, p: tuple[int, int, int], block_id: str, *, functional: bool = False) -> None:
        self.require_free(p, p)
        full_id = block_id if ":" in block_id else f"minecraft:{block_id}"
        if full_id == "minecraft:air":
            self.occupied.discard(p)
        else:
            self.occupied.add(p)
            if functional:
                self.functional.add(p)
        self.cmd(f"setblock {self.xyz(p)} {full_id}")

    def fill(self, a: tuple[int, int, int], b: tuple[int, int, int], block_id: str) -> None:
        if a == b:
            self.block(a, block_id)
            return
        self.require_free(a, b)
        full_id = block_id if ":" in block_id else f"minecraft:{block_id}"
        if full_id == "minecraft:air":
            self.occupied.difference_update(box(a, b))
        else:
            self.occupied.update(box(a, b))
        self.cmd(f"fill {self.xyz(a)} {self.xyz(b)} {full_id}")

    def clone(self, a: tuple[int, int, int], b: tuple[int, int, int], to: tuple[int, int, int]) -> None:
        dest_end = tuple(z + abs(x - y) for x, y, z in zip(a, b, to))
        self.require_free(a, b)
        self.require_free(to, dest_end)
        offset = tuple(z - min(x, y) for x, y, z in zip(a, b, to))
        copied = self.occupied.intersection(box(a, b))
        self.occupied.update(tuple(x + d for x, d in zip(p, offset)) for p in copied)
        self.cmd(f"clone {self.xyz(a)} {self.xyz(b)} {self.xyz(to)} masked")

    def place_mod_block(self, p: tuple[int, int, int], item_id: str, *, slot: int = 1, verify: bool = True) -> None:
        self.require_free(p, p)
        self.functional.add(p)
        self.occupied.add(p)
        self.item(slot, item_id)
        x, y, z = p
        self.act("place", pos=self.pos(x, y - 1, z), face="up", hotbar_slot=slot)
        self.wait(3)
        if verify:
            self.check_block(p, item_id)

    def take(self, opening: bool) -> None:
        """Emit paired take_NN_in.png / take_NN_out.png cues for marrow-capture."""
        if opening:
            self.takes += 1
        self.photo(f"take_{self.takes:02}_{'in' if opening else 'out'}.png")

    def check_view(
        self,
        cam_id: int,
        start: tuple[float, float, float, float, float],
        end: tuple[float, float, float, float, float],
        *,
        clearance_blocks: float = 4.0,
    ) -> None:
        """Verify camera lens and forward sightline remain clear of occupied blocks."""
        steps = max(1, math.ceil(math.dist(start[:3], end[:3]) * 10))
        ray_steps = int(clearance_blocks * 10)
        for k in range(steps + 1):
            x, y, z, yaw, pitch = (a + (b - a) * k / steps for a, b in zip(start, end))
            h, v = math.radians(yaw), math.radians(pitch)
            dx, dy, dz = -math.sin(h) * math.cos(v), -math.sin(v), math.cos(h) * math.cos(v)
            for j in range(ray_steps + 1):
                t = j / 10.0
                p = (math.floor(x + t * dx), math.floor(y + t * dy), math.floor(z + t * dz))
                if p in self.occupied:
                    raise ValueError(f"{self.name}: camera {cam_id} obstructed at relative block {p}")

    def camera(self, cam_id: int, start: tuple[float, float, float, float, float], ticks: int = 40) -> None:
        """Summon an invisible minecraft:item_display camera anchor for smooth dolly motion."""
        if not 1 <= ticks <= 59:
            raise ValueError(f"teleport_duration ticks must be in 1..59, got {ticks}")
        self.check_view(cam_id, start, start)
        self.cameras[cam_id] = start
        x, y, z, yaw, pitch = start
        self.cmd(
            f'summon minecraft:item_display {self.xyz((x, y, z))} '
            f'{{Tags:["shot{cam_id}"],teleport_duration:{ticks},Rotation:[{yaw}f,{pitch}f]}}'
        )

    def track(
        self,
        cam_id: int,
        end: tuple[float, float, float, float, float],
        ticks: int = 40,
        *,
        via: tuple[float, float, float, float, float] | None = None,
    ) -> None:
        """Spectate camera anchor, emit opening cue, smoothly dolly to end, emit closing cue."""
        self.cmd(f"spectate @e[tag=shot{cam_id},limit=1] @p")
        self.wait(3)
        self.take(True)
        waypoints = [via, end] if via is not None else [end]
        for dest in waypoints:
            self.check_view(cam_id, self.cameras[cam_id], dest)
            self.cameras[cam_id] = dest
            x, y, z, yaw, pitch = dest
            self.cmd(f"tp @e[tag=shot{cam_id}] {self.xyz((x, y, z))} {yaw} {pitch}")
            self.wait(ticks if dest == end else max(1, ticks - 1))
        self.take(False)

    def to_dict(self, *, extra_forbid_logs: list[str] | None = None) -> dict[str, Any]:
        if max(len(self.preamble), len(self.steps)) > 1024:
            raise ValueError(
                f"{self.name}: mc-driver caps preamble and steps at 1024 each "
                f"(got preamble={len(self.preamble)}, steps={len(self.steps)})"
            )
        cues = [
            a["save"]
            for a in self.preamble + self.steps
            if a.get("type") == "screenshot" and str(a.get("save", "")).startswith("take_")
        ]
        expected = [f"take_{i:02}_{edge}.png" for i in range(1, self.takes + 1) for edge in ("in", "out")]
        if cues != expected:
            raise ValueError(f"{self.name}: take cues must be matched in/out pairs (got {cues})")
        forbid = ["TRAP_", "CMD_EXEC_FAIL", *(extra_forbid_logs or [])]
        doc: dict[str, Any] = {
            "id": self.name,
            "mc_versions": [self.mc_version],
            "timeout_ms": self.timeout_ms,
            "strict_input": True,
            "strict_logs": True,
            "allow_log_patterns": list(DEFAULT_ALLOW_LOG_PATTERNS),
            "world": dict(self.world),
            "steps": list(self.steps),
            "assertions": [
                {"type": "ring_counters", "dropped_commands": 0},
                {"type": "logs_absent", "patterns": forbid},
            ],
        }
        if self.preamble:
            doc["preamble"] = list(self.preamble)
        return doc

    def write(self, path: str | Path, **kwargs: Any) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(self.to_dict(**kwargs), indent=2) + "\n", encoding="utf-8")
        return out
