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
from notebook import Notebook, RollingMemory, compact_history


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

    def test_openrouter_preset_and_prompts_are_valid(self) -> None:
        cfg_path = ROOT / "openrouter" / "character.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertTrue(cfg["name"])
        self.assertEqual(cfg["provider"], "openrouter")
        self.assertEqual(cfg["compaction"], "llm")
        self.assertTrue(cfg.get("markup", False))
        self.assertTrue((cfg_path.parent / cfg["personality_file"]).is_file())
        self.assertTrue((ROOT / "openrouter" / "README.md").is_file())
        self.assertTrue((ROOT / "README.md").is_file())
        self.assertTrue((ROOT.parent / "README.md").is_file())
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

        cfg_path = ROOT / "gemini-4-live" / "character.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["provider"], "gemini-live")
        self.assertEqual(cfg["model"], "gemini-4-live")
        self.assertEqual(cfg["compaction"], "extractive")
        self.assertTrue(cfg.get("compact_instructions"))
        self.assertTrue((cfg_path.parent / cfg["personality_file"]).is_file())
        self.assertTrue((ROOT / "gemini-4-live" / "README.md").is_file())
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
            _, waited = guard.acquire(12_000)
            self.assertGreaterEqual(waited, 65.0)
            self.assertTrue(len(slept) >= 1)

            # Verify smooth pacing & bidirectional calibration keep every 62s window <= 58K
            now2 = [20_000.0]
            smooth_guard = SlidingWindowTPMGuard(
                Path(tmp) / "tpm_smooth.json",
                max_tpm=58_000,
                window_seconds=62.0,
                clock=lambda: now2[0],
                sleeper=lambda s: now2.__setitem__(0, now2[0] + s),
            )
            ts_log: list[tuple[float, int]] = []
            for _ in range(20):
                rid, _ = smooth_guard.acquire(4_200)
                ts_log.append((now2[0], 3_900))
                smooth_guard.reconcile(rid, 3_900, prompt_bytes=16_000, actual_prompt_tokens=3_850)
                now2[0] += 0.5
            for i, (t_end, _) in enumerate(ts_log):
                win_tok = sum(tok for t, tok in ts_log[: i + 1] if t > t_end - 62.0)
                self.assertLessEqual(win_tok, 58_000)
            self.assertGreater(smooth_guard.current_bytes_per_token(), 3.9)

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

    def test_pinned_memory_and_rolling_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nb = Notebook(Path(tmp) / "nb.json")
            nb.update({"world": "Temple Square", "actors": "Aldric - ally"})
            mem = RollingMemory(Path(tmp) / "memory.json")

            # Build long history to trigger compaction
            history: list[dict[str, str]] = []
            for i in range(10):
                history.append({"role": "user", "content": f"# Room {i}\nA fierce rat is DEAD!! " + ("x" * 260)})
                history.append({"role": "assistant", "content": json.dumps({"command": f"say Hi from room {i}"})})

            # Extractive mode compacts with zero LLM calls and persists summary
            kept, compacted = compact_history(history, max_chars=2500, memory=mem, mode="extractive")
            self.assertTrue(compacted)
            self.assertLess(len(kept), len(history))
            self.assertIn("Room 0", mem.summary)
            self.assertIn("is DEAD!!", mem.summary)

            # Reload from disk and verify pinned system message includes both Notebook and RollingMemory
            mem2 = RollingMemory(Path(tmp) / "memory.json")
            sys_msg = play.build_system_message("BASE PROMPT", nb, mem2)
            self.assertIn("Temple Square", sys_msg)
            self.assertIn("Earlier Session Memory", sys_msg)

            # LLM compaction mode calls summarizer and persists result
            mem_llm = RollingMemory(Path(tmp) / "memory_llm.json")
            kept_llm, compacted_llm = compact_history(
                history,
                max_chars=2500,
                memory=mem_llm,
                mode="llm",
                summarizer=lambda msgs: "Explored Rooms 0-5 and defeated rats with Aldric.",
            )
            self.assertTrue(compacted_llm)
            self.assertLess(len(kept_llm), len(history))
            self.assertEqual(mem_llm.summary, "Explored Rooms 0-5 and defeated rats with Aldric.")

    def test_gemini_live_persistent_session_reuses_socket_and_rotates(self) -> None:
        from gemini_live_adapter import SlidingWindowTPMGuard, close_persistent_session, complete_gemini_live

        class FakeWS:
            created: list["FakeWS"] = []

            def __init__(self, host, path, timeout=60.0) -> None:
                self.sent: list[dict] = []
                self.closed = False
                self.idx = len(FakeWS.created)
                self._turn = 0
                FakeWS.created.append(self)

            def send_json(self, obj: dict) -> None:
                self.sent.append(obj)

            def recv_json(self) -> dict:
                last = self.sent[-1]
                if "setup" in last:
                    return {"setupComplete": {}}
                self._turn += 1
                return {
                    "usageMetadata": {"promptTokenCount": 500 + self._turn * 40, "responseTokenCount": 10, "totalTokenCount": 510 + self._turn * 40},
                    "toolCall": {
                        "functionCalls": [
                            {"id": f"call_{self.idx}_{self._turn}", "name": "mud_turn", "args": {"command": f"step{self._turn}"}}
                        ]
                    },
                }

            def close(self) -> None:
                self.closed = True

        close_persistent_session()
        try:
            with tempfile.TemporaryDirectory() as td:
                guard = SlidingWindowTPMGuard(Path(td) / "tpm.json", max_tpm=52_000)
                base_msgs = [
                    {"role": "system", "content": "Play the MUD."},
                    {"role": "user", "content": "# Temple Square"},
                ]
                r1 = complete_gemini_live({"model": "gemini-4-live", "messages": list(base_msgs)}, api_key="k", guard=guard, ws_factory=FakeWS)
                self.assertEqual(len(FakeWS.created), 1)
                self.assertFalse(r1["usage"]["reused_ws_session"])

                msgs2 = base_msgs + [
                    {"role": "assistant", "content": '{"command": "step1"}'},
                    {"role": "user", "content": "# Northern Gate"},
                ]
                r2 = complete_gemini_live({"model": "gemini-4-live", "messages": msgs2}, api_key="k", guard=guard, ws_factory=FakeWS)
                self.assertEqual(len(FakeWS.created), 1)
                self.assertTrue(r2["usage"]["reused_ws_session"])
                self.assertEqual(FakeWS.created[0].sent[-2]["toolResponse"]["functionResponses"][0]["scheduling"], "SILENT")
                self.assertIn("clientContent", FakeWS.created[0].sent[-1])

                msgs3 = [
                    {"role": "system", "content": "Play the MUD."},
                    {"role": "user", "content": "Compacted summary"},
                ]
                r3 = complete_gemini_live({"model": "gemini-4-live", "messages": msgs3}, api_key="k", guard=guard, ws_factory=FakeWS)
                self.assertEqual(len(FakeWS.created), 2)
                self.assertTrue(FakeWS.created[0].closed)
                self.assertFalse(r3["usage"]["reused_ws_session"])
        finally:
            close_persistent_session()

    def test_freeai_preset_endpoint_and_http_400_fallback(self) -> None:
        from urllib.error import HTTPError
        import email.message

        cfg_path = ROOT / "freeai" / "character.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["provider"], "freeai")
        self.assertEqual(cfg["model"], "auto/coding:free")
        self.assertTrue((cfg_path.parent / cfg["personality_file"]).is_file())
        self.assertTrue((ROOT / "freeai" / "README.md").is_file())

        with mock.patch.dict(os.environ, {"FREEAI_API_KEY": "fai_test_key"}, clear=False):
            url, key = play.resolve_endpoint(cfg)
            self.assertEqual(url, "https://www.freeai.com/api/v1/chat/completions")
            self.assertEqual(key, "fai_test_key")

        # Verify HTTP 400 on response_format retries once without response_format and sends reasoning_effort
        seen_payloads: list[dict] = []

        def fake_post(url_arg, payload, headers, timeout=90.0):
            seen_payloads.append(dict(payload))
            if len(seen_payloads) == 1:
                raise HTTPError(url_arg, 400, "request_rejected", email.message.Message(), None)
            return {"choices": [{"message": {"content": '{"command": "look"}'}}], "usage": {"total_tokens": 42}}

        with mock.patch.object(play, "_post_chat_completion", side_effect=fake_post):
            content, usage = play.call_llm(
                url="https://www.freeai.com/api/v1/chat/completions",
                api_key="fai_test_key",
                model="auto/coding:free",
                messages=[{"role": "user", "content": "hi"}],
                reasoning_effort="low",
            )
        self.assertEqual(content, '{"command": "look"}')
        self.assertEqual(usage["total_tokens"], 42)
        self.assertEqual(len(seen_payloads), 2)
        self.assertEqual(seen_payloads[0]["response_format"], {"type": "json_object"})
        self.assertEqual(seen_payloads[0]["reasoning_effort"], "low")
        self.assertNotIn("response_format", seen_payloads[1])

    def test_openrouter_payload_includes_price_routing_and_reasoning_effort(self) -> None:
        seen: list[dict] = []

        def fake_post(url_arg, payload, headers, timeout=90.0):
            seen.append(dict(payload))
            return {"choices": [{"message": {"content": '{"command": "north"}'}}], "usage": {"cost": 0.0002}}

        with mock.patch.object(play, "_post_chat_completion", side_effect=fake_post):
            content, usage = play.call_llm(
                url="https://openrouter.ai/api/v1/chat/completions",
                api_key="sk-or-test",
                model="deepseek/deepseek-v4.1-flash-1214",
                messages=[{"role": "user", "content": "hi"}],
                reasoning_effort="low",
            )
        self.assertEqual(content, '{"command": "north"}')
        self.assertEqual(usage["cost"], 0.0002)
        self.assertEqual(seen[0]["provider"], {"sort": "price", "data_collection": "allow"})
        self.assertEqual(seen[0]["reasoning"], {"effort": "low", "exclude": True})

    def test_json_repair_and_notebook_anti_wipe_and_user_merge(self) -> None:
        # Backticks inside a valid JSON say command must not break fast-path parsing
        d_bt = play.parse_decision('{"command": "say Check ```look``` here"}')
        self.assertEqual(d_bt["command"], "say Check ```look``` here")
        # Curly quotes & trailing comma repair
        d_fix = play.parse_decision('{“command”: “east”, “notebook”: {“world”: “At gate”,},}')
        self.assertEqual(d_fix["command"], "east")
        self.assertEqual(d_fix["notebook"]["world"], "At gate")
        # Prose followed by trailing JSON and empty notebook stripped
        d_trail = play.parse_decision('Thinking out loud...\n{"command": "score", "notebook": {"world": "", "actors": "   "}}')
        self.assertEqual(d_trail["command"], "score")
        self.assertIsNone(d_trail["notebook"])
        # Earlier JSON mention followed by trailing actual decision with nested notebook
        d_multi = play.parse_decision('Not {"command": "north"}; instead: {"command": "south", "notebook": {"world": "South Gate"}}')
        self.assertEqual(d_multi["command"], "south")
        self.assertEqual(d_multi["notebook"]["world"], "South Gate")
        # Single-line fence
        d_fence = play.parse_decision('```json {"command": "west"} ```')
        self.assertEqual(d_fence["command"], "west")

        # Notebook anti-wipe guard preserves non-empty sections on empty patch
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "nb.json"
            nb = Notebook(p)
            nb.update({"world": "Temple Square", "actors": "Rovan - Fighter"})
            nb.update({"world": "", "actors": "   "})
            self.assertEqual(nb.data["world"], "Temple Square")
            self.assertEqual(nb.data["actors"], "Rovan - Fighter")

        # Prevent consecutive [user, user] turns on reconnect
        hist = [{"role": "user", "content": "Room A"}]
        play._append_user_message(hist, "Reconnected to Room A")
        self.assertEqual(len(hist), 1)
        self.assertIn("Room A", hist[0]["content"])
        self.assertIn("Reconnected", hist[0]["content"])

    def test_gemini_live_setup_overload_maps_to_503(self) -> None:
        from urllib.error import HTTPError
        from gemini_live_adapter import SlidingWindowTPMGuard, close_persistent_session, complete_gemini_live

        class OverloadWS:
            def __init__(self, host, path, timeout=60.0) -> None:
                pass
            def send_json(self, obj: dict) -> None:
                pass
            def recv_json(self) -> dict:
                return {"_ws_close": 1013, "_ws_reason": "Try again later"}
            def close(self) -> None:
                pass

        close_persistent_session()
        with tempfile.TemporaryDirectory() as td:
            guard = SlidingWindowTPMGuard(Path(td) / "tpm.json", max_tpm=58_000)
            with self.assertRaises(HTTPError) as ctx:
                complete_gemini_live(
                    {"model": "gemini-4-live", "messages": [{"role": "user", "content": "hi"}]},
                    api_key="k",
                    guard=guard,
                    ws_factory=OverloadWS,
                )
            self.assertEqual(ctx.exception.code, 503)

    def test_loop_guard_winddown_and_frozen_notebook_prefix(self) -> None:
        # 1. Stall nudge fires after 12 alternating no-progress turns; hard loop stops after 12 identical turns
        guard = play.LoopGuard(window=6, hard_limit=5)
        nudge = None
        for i in range(6):
            cmd = "east" if i % 2 == 0 else "west"
            hard, nudge = guard.observe(cmd, "The door is locked.\n<20/20hp 100/100m 100/100mv>")
            self.assertIsNone(hard)
        self.assertIsNotNone(nudge)
        self.assertIn("repeating without progress", nudge)

        hard_guard = play.LoopGuard(window=12, hard_limit=4)
        for i in range(3):
            hard, _ = hard_guard.observe("north", "Alas, you cannot go that way.")
            self.assertIsNone(hard)
        hard, _ = hard_guard.observe("north", "Alas, you cannot go that way.")
        self.assertEqual(hard, "hard_command_loop:northx4")

        # Waiting while HP recovers is exempt from hard-loop stop
        heal_guard = play.LoopGuard(window=4, hard_limit=3)
        for hp in (10, 12, 14, 16):
            hard, nudge = heal_guard.observe("wait", f"You rest.\n<{hp}/20hp 100/100m 100/100mv>")
            self.assertIsNone(hard)
            self.assertIsNone(nudge)

        # 2. Graceful winddown notice on final 5 turns (and final 60s)
        self.assertIsNone(play.winddown_notice(6, max_turns=150))
        self.assertIn("5 turns", play.winddown_notice(5, max_turns=150))
        self.assertIn("1 turn.", play.winddown_notice(1, max_turns=150))
        self.assertIsNone(play.winddown_notice(3, max_turns=5))  # short test sessions don't spam winddown
        self.assertIn("about a minute", play.winddown_notice(20, max_turns=150, seconds_remaining=45.0))

        # 3. Frozen notebook snapshot keeps build_system_message byte-identical across mid-cycle notebook edits
        with tempfile.TemporaryDirectory() as tmp:
            nb = Notebook(Path(tmp) / "nb.json")
            nb.update({"world": "Temple Square"})
            mem = RollingMemory(Path(tmp) / "mem.json")
            pinned = nb.render()
            sys_before = play.build_system_message("BASE", pinned, mem)
            nb.update({"world": "Temple Square + Sewer Entrance"})
            sys_mid_cycle = play.build_system_message("BASE", pinned, mem)
            self.assertEqual(sys_before, sys_mid_cycle)
            sys_after_compact = play.build_system_message("BASE", nb.render(), mem)
            self.assertIn("Sewer Entrance", sys_after_compact)


if __name__ == "__main__":
    unittest.main()
