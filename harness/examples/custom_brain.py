#!/usr/bin/env python3
"""Minimal example: plug your own custom LLM or agent framework into Restworld.

This shows how to use MudClient directly without play.py's built-in loop, and
how to parse Restworld's native Agent Markup (# room titles, [item], [player],
[npc], and * on unexplored exits).

Run from the repository root:
    python3 harness/examples/custom_brain.py

IMPORTANT: Never give a MUD agent shell, filesystem, or browser tools —
in-game text from rooms and other players is untrusted!
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

HARNESS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_DIR.parent
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

from mud_client import MudClient, login_or_create
from play import load_dotenv

_UNEXPLORED_EXIT_RE = re.compile(r"\b(North|South|East|West|Up|Down|Northeast|Northwest|Southeast|Southwest)\*")


def parse_room_markup(game_output: str) -> dict[str, Any]:
    """Extract structured cues emitted by Restworld's native `markup` mode."""
    title = ""
    items: list[str] = []
    players: list[str] = []
    npcs: list[str] = []
    unexplored_exits: list[str] = []

    for raw_line in game_output.splitlines():
        line = raw_line.strip()
        if line.startswith("# "):
            title = line[2:].strip()
        elif line.startswith("[item] "):
            items.append(line[7:].strip())
        elif line.startswith("[player] "):
            players.append(line[9:].strip())
        elif line.startswith("[npc] "):
            npcs.append(line[6:].strip())
        for match in _UNEXPLORED_EXIT_RE.finditer(line):
            direction = match.group(1).lower()
            if direction not in unexplored_exits:
                unexplored_exits.append(direction)

    return {
        "title": title,
        "items": items,
        "players": players,
        "npcs": npcs,
        "unexplored_exits": unexplored_exits,
    }


def decide_next_command(game_output: str, turn: int) -> str:
    """Replace this with your own LLM call (Claude SDK, LangGraph, Ollama, etc.)."""
    room = parse_room_markup(game_output)
    if turn == 1:
        return "score"
    if room["players"] and turn == 2:
        return "say Hello fellow adventurer! Just arrived in Restworld."
    if room["unexplored_exits"]:
        return room["unexplored_exits"][0]
    if turn == 2:
        return "say Hello Midgaard! Just arrived."
    return "look"


def main() -> None:
    load_dotenv(REPO_ROOT / ".env")
    load_dotenv(HARNESS_DIR / ".env")
    url = os.environ.get("RESTWORLD_MUD_URL", "wss://mud.rest-world.com")
    token = os.environ.get("RESTWORLD_INVITE_TOKEN", "")
    state_dir = REPO_ROOT / "state" / "custom-demo"

    with MudClient(url, invite_token=token) as mud:
        output = login_or_create(mud, name="CustomBot", state_dir=state_dir, char_class="Fighter")
        # Enable Restworld's native Agent Markup mode:
        #   # <Room Title>, [item], [player], [npc], and * on unexplored exits
        mud.send("markup")
        mud.receive(quiet=0.4, timeout=5)
        mud.send("look")
        output = mud.receive(quiet=0.5, timeout=10)
        print(output)
        for turn in range(1, 6):
            cmd = decide_next_command(output, turn)
            print(f"\n> {cmd}")
            mud.send(cmd)
            output = mud.receive(quiet=0.5, timeout=10)
            print(output)
        mud.send("quit")
        if "sure" in mud.receive(quiet=0.5, timeout=4).lower():
            mud.send("y")


if __name__ == "__main__":
    main()
