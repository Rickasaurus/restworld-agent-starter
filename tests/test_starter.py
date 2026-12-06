"""Offline unit tests for restworld-agent-starter."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mud_client
import play
from notebook import Notebook


class StarterTests(unittest.TestCase):
    def test_sanitize_command_strips_multiline_and_control_chars(self) -> None:
        self.assertEqual(mud_client.sanitize_command("look\nquit\ny"), "look")
        self.assertEqual(mud_client.sanitize_command("  say hi\x00\x07  "), "say hi")
        self.assertEqual(len(mud_client.sanitize_command("a" * 400)), 240)

    def test_ws_client_frame_is_masked_rfc6455(self) -> None:
        frame = mud_client._encode_client_ws_frame(b"look", opcode=0x1)
        self.assertEqual(frame[0], 0x81)
        self.assertEqual(frame[1], 0x80 | 4)  # FIN + masked + length 4
        mask = frame[2:6]
        masked_payload = frame[6:10]
        unmasked = bytes(b ^ mask[i % 4] for i, b in enumerate(masked_payload))
        self.assertEqual(unmasked, b"look")

    def test_parse_decision_handles_json_fences_and_fallback(self) -> None:
        d1 = play.parse_decision('```json\n{"command": "north", "notebook": {"world": "At square"}}\n```')
        self.assertEqual(d1["command"], "north")
        self.assertEqual(d1["notebook"]["world"], "At square")
        d2 = play.parse_decision("look\nextra line")
        self.assertEqual(d2["command"], "look")

    def test_provider_endpoint_resolution(self) -> None:
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "g-key"}, clear=False):
            url, key = play.resolve_endpoint({"provider": "google", "model": "gemma-4-31b-it"})
            self.assertIn("generativelanguage.googleapis.com", url)
            self.assertEqual(key, "g-key")
            url_live, key_live = play.resolve_endpoint({"provider": "gemini-live", "model": "gemini-4-live"})
            self.assertTrue(url_live.startswith("gemini-live://"))
            self.assertEqual(key_live, "g-key")
        url_o, key_o = play.resolve_endpoint({"provider": "ollama", "model": "llama3"})
        self.assertIn("11434", url_o)
        self.assertEqual(key_o, "")

    def test_notebook_persists_and_trims(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "nb.json"
            nb = Notebook(p)
            nb.update({"world": "Temple Square", "actors": "Aldric - Fighter"})
            nb2 = Notebook(p)
            self.assertIn("Temple Square", nb2.render())
            self.assertIn("Aldric", nb2.render())

    def test_default_character_json_is_valid(self) -> None:
        cfg = json.loads((ROOT / "character.json").read_text(encoding="utf-8"))
        self.assertTrue(cfg["name"])
        self.assertTrue(cfg.get("markup", False))
        self.assertTrue((ROOT / cfg["personality_file"]).is_file())
        how_to_play = (ROOT / "prompts" / "how-to-play.md").read_text(encoding="utf-8")
        self.assertIn("[item]", how_to_play)
        self.assertIn("[player]", how_to_play)
        self.assertIn("[npc]", how_to_play)
        self.assertIn("# ", how_to_play)
        behavior = (ROOT / "prompts" / "behavior.md").read_text(encoding="utf-8")
        self.assertIn("Play the person described in your personality", behavior)
        self.assertTrue((ROOT / "prompts" / "behavior.compact.md").is_file())
        self.assertTrue((ROOT / "pi" / "turn.mjs").is_file())
        self.assertTrue((ROOT / "pi" / "package.json").is_file())

    def test_gemini_live_preset_and_tpm_guard(self) -> None:
        from gemini_live_adapter import ABSOLUTE_MAX_TPM, SlidingWindowTPMGuard, to_gemini_schema

        cfg = json.loads((ROOT / "character.gemini-live.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["provider"], "gemini-live")
        self.assertEqual(cfg["model"], "gemini-4-live")
        self.assertTrue(cfg.get("compact_instructions"))
        self.assertTrue((ROOT / cfg["personality_file"]).is_file())
        compact = (ROOT / "prompts" / "how-to-play-compact.md").read_text(encoding="utf-8")
        self.assertIn("[item]", compact)
        self.assertIn("[player]", compact)
        self.assertIn("[npc]", compact)
        self.assertIn("# ", compact)

        # Verify TPM guard enforces < 64K ceiling and blocks when window fills.
        slept: list[float] = []
        now = [1000.0]

        def fake_sleep(s: float) -> None:
            slept.append(s)
            now[0] += s

        with tempfile.TemporaryDirectory() as tmp:
            guard = SlidingWindowTPMGuard(
                Path(tmp) / "tpm.json",
                max_tpm=999_999,
                window_seconds=65.0,
                clock=lambda: now[0],
                sleeper=fake_sleep,
            )
            self.assertEqual(guard.max_tpm, ABSOLUTE_MAX_TPM)
            self.assertLess(guard.max_tpm, 64_000)
            guard.acquire(25_000)
            guard.acquire(25_000)
            _, waited = guard.acquire(10_000)
            self.assertGreaterEqual(waited, 65.0)
            self.assertTrue(len(slept) >= 1)

        out_schema = to_gemini_schema({"type": "object", "properties": {"command": {"type": "string"}}, "additionalProperties": False})
        self.assertEqual(out_schema["type"], "OBJECT")
        self.assertNotIn("additionalProperties", out_schema)

    def test_custom_brain_parses_agent_markup(self) -> None:
        from examples.custom_brain import decide_next_command, parse_room_markup

        sample_room = (
            "# Temple Square\n"
            "You stand beneath the marble pillars of Midgaard Temple.\n"
            "[item] A wooden torch lies here.\n"
            "[player] Aldric is standing here.\n"
            "[npc] Hassan the guard stands here.\n"
            "Obvious exits:\n"
            "North* : The Temple of Mota\n"
            "South  : Market Square\n"
            "East*  : A quiet alleyway\n"
        )
        parsed = parse_room_markup(sample_room)
        self.assertEqual(parsed["title"], "Temple Square")
        self.assertEqual(parsed["items"], ["A wooden torch lies here."])
        self.assertEqual(parsed["players"], ["Aldric is standing here."])
        self.assertEqual(parsed["npcs"], ["Hassan the guard stands here."])
        self.assertEqual(parsed["unexplored_exits"], ["north", "east"])
        self.assertEqual(decide_next_command(sample_room, turn=3), "north")


if __name__ == "__main__":
    unittest.main()
