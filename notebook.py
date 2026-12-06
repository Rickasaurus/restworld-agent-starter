"""Lightweight persistent character notebook (world facts + people/companions)."""

from __future__ import annotations

import json
from pathlib import Path

MAX_SECTION_BYTES = 3500

NOTEBOOK_INSTRUCTIONS = """You have a persistent personal notebook (`world` for places/quests/gear, `actors` for companions/NPCs).
Only include a `"notebook"` field in your JSON reply when something worth remembering changes (keep notes concise)."""


class Notebook:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data = {"world": "", "actors": ""}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data["world"] = str(loaded.get("world", ""))[:MAX_SECTION_BYTES]
                    self.data["actors"] = str(loaded.get("actors", ""))[:MAX_SECTION_BYTES]
            except (OSError, json.JSONDecodeError):
                pass

    def update(self, patch: dict[str, object] | str | None) -> None:
        if not patch:
            return
        if isinstance(patch, str):
            self.data["world"] = patch.strip()[:MAX_SECTION_BYTES]
        elif isinstance(patch, dict):
            for key in ("world", "actors"):
                if key in patch and isinstance(patch[key], str):
                    self.data[key] = patch[key].strip()[:MAX_SECTION_BYTES]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")

    def render(self) -> str:
        world = self.data["world"] or "(empty)"
        actors = self.data["actors"] or "(empty)"
        return f"=== Your Notebook ===\n[world]\n{world}\n\n[actors]\n{actors}\n"
