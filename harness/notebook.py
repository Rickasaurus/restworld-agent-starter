"""Persistent character memory: pinned Notebook + rolling history compaction.

Pure Python 3.10+ stdlib.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable

MAX_SECTION_BYTES = 3500
MAX_SUMMARY_BYTES = 3500

NOTEBOOK_INSTRUCTIONS = """You have a persistent personal notebook (`world` for places/quests/gear, `actors` for companions/NPCs) that stays pinned in your context across turns and sessions.
Only include a `"notebook"` field in your JSON reply when something worth remembering changes (keep notes concise)."""

COMPACTION_SYSTEM_PROMPT = """You summarize older turns of a text-based MUD adventure into a concise, factual rolling memory.
Preserve: key locations and routes learned, quests/goals, gear changes, gold/trades, kills/deaths/level-ups, and relationships or promises with other players and NPCs.
Drop repetitive movement failures, routine combat spam, and stale status prompts.
Reply with plain text only (max 1200 characters)."""

_ROOM_TITLE_RE = re.compile(r"^#\s+(.+)$", re.M)
_NOTABLE_OUT_RE = re.compile(
    r"(?:is DEAD!!|you gain \d+ experience|advance to level|you have died|arrest|jail|quest|graduated|bought|sold|gold)",
    re.I,
)
_SOCIAL_CMD_RE = re.compile(r"^(?:say|sayto|tell|gtell|gsay|group|follow)\b", re.I)


class Notebook:
    """Structured persistent notebook (`world` + `actors`) pinned into system context."""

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
        changed = False
        if isinstance(patch, str):
            cleaned = patch.strip()[:MAX_SECTION_BYTES]
            if cleaned:
                self.data["world"] = cleaned
                changed = True
        elif isinstance(patch, dict):
            for key in ("world", "actors"):
                if key in patch and isinstance(patch[key], str):
                    cleaned = patch[key].strip()[:MAX_SECTION_BYTES]
                    # Guard against accidental empty-string wipes from glitchy model replies.
                    if cleaned:
                        self.data[key] = cleaned
                        changed = True
        if not changed:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def render(self) -> str:
        world = self.data["world"] or "(empty)"
        actors = self.data["actors"] or "(empty)"
        return f"=== Your Notebook ===\n[world]\n{world}\n\n[actors]\n{actors}\n"


class RollingMemory:
    """Persistent rolling summary of older turns that aged out of the active window."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.summary = ""
        self.compactions = 0
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.summary = str(loaded.get("summary", ""))[:MAX_SUMMARY_BYTES]
                    self.compactions = int(loaded.get("compactions", 0))
            except (OSError, json.JSONDecodeError, ValueError):
                pass

    def save(self, summary: str) -> None:
        self.summary = summary.strip()[-MAX_SUMMARY_BYTES:]
        self.compactions += 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"summary": self.summary, "compactions": self.compactions}, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def render(self) -> str:
        if not self.summary:
            return ""
        return f"=== Earlier Session Memory (Compacted) ===\n{self.summary}\n"


def _format_evicted_turns(evicted: list[dict[str, str]]) -> str:
    lines: list[str] = []
    for msg in evicted:
        role = msg.get("role", "")
        content = str(msg.get("content", "")).strip()
        if role == "assistant":
            try:
                cmd = json.loads(content).get("command", content)
            except Exception:
                cmd = content
            lines.append(f"> {cmd}")
        else:
            snippet = " ".join(ln.strip() for ln in content.splitlines() if ln.strip())[:240]
            if snippet:
                lines.append(snippet)
    return "\n".join(lines)[:6000]


def extractive_digest(previous_summary: str, evicted: list[dict[str, str]]) -> str:
    """Zero-token deterministic summary of evicted turns (ideal for TPM-capped models)."""
    rooms: list[str] = []
    highlights: list[str] = []
    for msg in evicted:
        role = msg.get("role", "")
        content = str(msg.get("content", ""))
        if role == "assistant":
            try:
                cmd = str(json.loads(content).get("command", "")).strip()
            except Exception:
                cmd = content.strip()
            if _SOCIAL_CMD_RE.match(cmd):
                highlights.append(f"Said: {cmd[:110]}")
        else:
            for rm in _ROOM_TITLE_RE.findall(content):
                rm_clean = rm.strip()
                if rm_clean and (not rooms or rooms[-1] != rm_clean):
                    rooms.append(rm_clean)
            for ln in content.splitlines():
                s = ln.strip()
                if s and _NOTABLE_OUT_RE.search(s):
                    highlights.append(s[:120])

    parts: list[str] = []
    if rooms:
        parts.append("Route: " + " -> ".join(rooms[-10:]))
    if highlights:
        # Deduplicate while preserving order
        seen: set[str] = set()
        uniq = []
        for h in highlights:
            if h not in seen:
                seen.add(h)
                uniq.append(h)
        parts.append("Events: " + "; ".join(uniq[-8:]))

    new_chunk = " | ".join(parts)
    if not new_chunk:
        return previous_summary
    combined = f"{previous_summary}\n- {new_chunk}".strip() if previous_summary else f"- {new_chunk}"
    return combined[-MAX_SUMMARY_BYTES:]


def compact_history(
    history: list[dict[str, str]],
    *,
    max_chars: int,
    memory: RollingMemory,
    mode: str = "llm",
    summarizer: Callable[[list[dict[str, str]]], str] | None = None,
) -> tuple[list[dict[str, str]], bool]:
    """Keep recent turns within `max_chars`, folding evicted turns into `RollingMemory`.

    Returns `(kept_history, did_compact)`.
    """
    total = sum(len(m.get("content", "")) for m in history)
    if total <= max_chars or len(history) <= 4:
        return history, False

    # Target ~65% of budget so we compact in healthy batches instead of every single turn.
    target_chars = max(1200, int(max_chars * 0.65))
    kept: list[dict[str, str]] = []
    used = 0
    for msg in reversed(history):
        size = len(msg.get("content", ""))
        if kept and len(kept) >= 4 and used + size > target_chars:
            break
        kept.append(msg)
        used += size
    kept.reverse()

    # Keep turn pairs aligned so the active window starts with a user message when possible.
    if len(kept) > 2 and kept[0].get("role") == "assistant":
        kept = kept[1:]

    evict_count = len(history) - len(kept)
    if evict_count <= 0:
        return history, False

    evicted = history[:evict_count]
    norm_mode = (mode or "none").strip().lower()
    if norm_mode == "none":
        return kept, False

    if norm_mode == "llm" and summarizer is not None:
        transcript_text = _format_evicted_turns(evicted)
        user_prompt = (
            f"Previous rolling memory:\n{memory.summary or '(none)'}\n\n"
            f"New turns to fold into memory:\n{transcript_text}\n\n"
            "Write the updated concise rolling memory:"
        )
        try:
            updated = summarizer(
                [
                    {"role": "system", "content": COMPACTION_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ]
            ).strip()
            if updated:
                memory.save(updated)
                return kept, True
        except Exception:
            pass

    # Default / fallback: zero-token extractive digest
    memory.save(extractive_digest(memory.summary, evicted))
    return kept, True
