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
        url_o, key_o = play.resolve_endpoint({"provider": "ollama", "model": "llama3"})
        self.assertIn("11434", url_o)
        self.assertEqual(key_o, "")

    def test_notebook_persists_and_trims(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "nb.json"
            nb = Notebook(p)
            nb.update({"world": "Temple Square", "actors": "Rovan - Fighter"})
            nb2 = Notebook(p)
            self.assertIn("Temple Square", nb2.render())
            self.assertIn("Rovan", nb2.render())

    def test_default_character_json_is_valid(self) -> None:
        cfg = json.loads((ROOT / "character.json").read_text(encoding="utf-8"))
        self.assertTrue(cfg["name"])
        self.assertTrue(cfg.get("markup", False))
        self.assertTrue((ROOT / cfg["personality_file"]).is_file())
        how_to_play = (ROOT / "prompts" / "how-to-play.md").read_text(encoding="utf-8")
        self.assertIn("[item]", how_to_play)
        self.assertIn("[npc]", how_to_play)


if __name__ == "__main__":
    unittest.main()
