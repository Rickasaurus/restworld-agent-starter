#!/usr/bin/env python3
"""Minimal example: plug your own custom LLM or agent framework into Restworld.

This shows how to use MudClient directly without play.py's built-in loop.
IMPORTANT: Never give a MUD agent shell, filesystem, or browser tools —
in-game text from rooms and other players is untrusted!
"""

from __future__ import annotations

import os
from pathlib import Path

from mud_client import MudClient, login_or_create
from play import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


def decide_next_command(game_output: str, turn: int) -> str:
    """Replace this with your own LLM call (Claude SDK, LangGraph, Ollama, etc.)."""
    if turn == 1:
        return "score"
    if turn == 2:
        return "say Hello Midgaard! Just arrived."
    return "look"


def main() -> None:
    load_dotenv(ROOT / ".env")
    url = os.environ.get("RESTWORLD_MUD_URL", "wss://mud.rest-world.com")
    token = os.environ.get("RESTWORLD_INVITE_TOKEN", "")
    state_dir = ROOT / "state" / "custom-demo"

    with MudClient(url, invite_token=token) as mud:
        output = login_or_create(mud, name="CustomBot", state_dir=state_dir, char_class="Fighter")
        # Enable Restworld's native Agent Markup mode ([item], [npc], * on unexplored exits)
        mud.send("markup")
        mud.receive(quiet=0.4, timeout=5)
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
