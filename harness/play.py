#!/usr/bin/env python3
"""Restworld Agent Starter — run your own autonomous character in Midgaard.

Pure Python 3.10+ stdlib. Supports OpenRouter (DeepSeek 4.1, etc.), Google
Gemini 4 Live (WebSocket + 52K TPM guard), Google AI Studio REST, OpenAI,
and local Ollama.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

HARNESS_DIR = Path(__file__).resolve().parent
REPO_ROOT = HARNESS_DIR.parent
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

from gemini_live_adapter import complete_gemini_live, is_gemini_live_url
from mud_client import MudClient, PROMPT_RE, login_or_create, sanitize_command
from notebook import NOTEBOOK_INSTRUCTIONS, Notebook, RollingMemory, compact_history

FATAL_HTTP_CODES = {400, 401, 402, 403, 404, 422}

PROVIDER_URLS = {
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "google": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "gemini-live": "gemini-live://gemini-4-live",
    "openai": "https://api.openai.com/v1/chat/completions",
    "ollama": "http://127.0.0.1:11434/v1/chat/completions",
}

PROVIDER_ENV_KEYS = {
    "openrouter": "OPENROUTER_API_KEY",
    "google": "GEMINI_API_KEY",
    "gemini-live": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "ollama": "",
}

JSON_CONTRACT = """Respond with ONLY a single JSON object (no markdown fences, no commentary):
{"command": "<one in-game MUD command>"}
Optionally include `"notebook": {"world": "...", "actors": "..."}` only when updating your notes."""


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def resolve_endpoint(cfg: dict[str, Any]) -> tuple[str, str]:
    provider = str(cfg.get("provider") or "openrouter").lower()
    url = str(cfg.get("api_url") or PROVIDER_URLS.get(provider, ""))
    if not url:
        raise ValueError(f"Unknown provider {provider!r}; set provider or api_url in character.json")
    env_var = PROVIDER_ENV_KEYS.get(provider, "OPENAI_API_KEY")
    api_key = os.environ.get(env_var, "").strip() if env_var else ""
    if env_var and not api_key:
        raise RuntimeError(f"Missing {env_var} in environment or .env")
    return url, api_key


def call_llm(
    *,
    url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    temperature: float = 0.3,
    max_tokens: int = 512,
    max_tpm: int | None = None,
    json_mode: bool = True,
) -> tuple[str, dict[str, Any]]:
    if is_gemini_live_url(url):
        data = complete_gemini_live(
            {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            },
            api_key=api_key,
            timeout=90.0,
            max_tpm=max_tpm,
        )
        content = data["choices"][0]["message"]["content"]
        return str(content), data.get("usage") or {}

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    host = (urlparse(url).hostname or "").lower()
    if "openrouter.ai" in host:
        headers["HTTP-Referer"] = "https://rest-world.com"
        headers["X-Title"] = "Restworld Agent Starter"

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    req = Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    with urlopen(req, timeout=90) as resp:
        data = json.load(resp)
    content = data["choices"][0]["message"]["content"]
    return str(content), data.get("usage") or {}


def parse_decision(raw: str) -> dict[str, Any]:
    text = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return {"command": sanitize_command(text.splitlines()[0] if text else "look")}
    obj = json.loads(text[start : end + 1])
    cmd = sanitize_command(str(obj.get("command") or "look"))
    return {"command": cmd or "look", "notebook": obj.get("notebook")}


def build_system_message(base_prompt: str, notebook: Notebook, memory: RollingMemory) -> str:
    """Pin live Notebook and compacted RollingMemory into the system message every turn."""
    sections = [base_prompt.strip(), notebook.render().strip()]
    mem_text = memory.render().strip()
    if mem_text:
        sections.append(mem_text)
    return "\n\n".join(s for s in sections if s)


def run(cfg_path: Path, *, max_turns_override: int | None = None) -> int:
    load_dotenv(REPO_ROOT / ".env")
    load_dotenv(HARNESS_DIR / ".env")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    name = str(cfg["name"])
    model = str(cfg["model"])
    provider = str(cfg.get("provider") or "openrouter").lower()
    mud_url = os.environ.get("RESTWORLD_MUD_URL") or str(cfg.get("mud_url") or "wss://mud.rest-world.com")
    invite_token = os.environ.get("RESTWORLD_INVITE_TOKEN", "").strip()
    if mud_url.lower().startswith(("ws://", "wss://")) and not invite_token:
        print(
            "Missing RESTWORLD_INVITE_TOKEN in .env (or environment).\n"
            "Copy .env.example to .env at the repo root and paste your invite token.",
            file=sys.stderr,
        )
        return 1
    max_turns = max_turns_override or int(cfg.get("max_turns", 150))
    max_minutes = int(cfg.get("max_minutes", 45))
    min_turn_seconds = max(1.0, float(cfg.get("min_turn_seconds", 3.0)))
    context_chars = int(cfg.get("context_tokens", 12000)) * 4
    default_compaction = "extractive" if provider == "gemini-live" else "llm"
    compaction_mode = str(cfg.get("compaction") or default_compaction).lower()

    personality_path = (cfg_path.parent / str(cfg.get("personality_file", "personality.md"))).resolve()
    compact = bool(cfg.get("compact_instructions", False))
    instructions_file = "how-to-play-compact.md" if compact else "how-to-play.md"
    behavior_file = "behavior.compact.md" if compact else "behavior.md"
    how_to_play = (HARNESS_DIR / "prompts" / instructions_file).read_text(encoding="utf-8")
    behavior_path = HARNESS_DIR / "prompts" / behavior_file
    behavior = behavior_path.read_text(encoding="utf-8") if behavior_path.is_file() else ""
    personality = personality_path.read_text(encoding="utf-8")
    max_tpm = int(cfg["max_tpm"]) if cfg.get("max_tpm") else None

    state_dir = REPO_ROOT / "state" / name.casefold()
    state_dir.mkdir(parents=True, exist_ok=True)
    notebook = Notebook(state_dir / "notebook.json")
    memory = RollingMemory(state_dir / "memory.json")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = state_dir / f"{name.casefold()}-{stamp}.jsonl"

    api_url, api_key = resolve_endpoint(cfg)
    prompt_parts = [personality.strip(), behavior.strip(), how_to_play.strip(), NOTEBOOK_INSTRUCTIONS, JSON_CONTRACT]
    base_system_prompt = "\n\n".join(part for part in prompt_parts if part)

    def log_event(event: str, **fields: Any) -> None:
        entry = {"time": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def summarize_evicted(summary_messages: list[dict[str, str]]) -> str:
        text, _ = call_llm(
            url=api_url,
            api_key=api_key,
            model=model,
            messages=summary_messages,
            temperature=0.2,
            max_tokens=320,
            max_tpm=max_tpm,
            json_mode=False,
        )
        return text

    print(f"Connecting {name} ({model}, compaction={compaction_mode}) to {mud_url} ...", flush=True)
    print(f"Transcript: {log_path}", flush=True)
    log_event("session", character=name, model=model, mud_url=mud_url, compaction=compaction_mode)

    deadline = time.monotonic() + max_minutes * 60
    consecutive_429 = 0
    total_429 = 0
    consecutive_err = 0

    with MudClient(mud_url, invite_token=invite_token) as mud:
        welcome = login_or_create(
            mud,
            name=name,
            state_dir=state_dir,
            char_class=str(cfg.get("class", "Fighter")),
            gender=str(cfg.get("gender", "m")),
            race=str(cfg.get("race", "Human")),
        )
        markup_cmd = "markup" if cfg.get("markup", True) else "nomarkup"
        for init_cmd in (markup_cmd, "autoassist on", "nobattlespam on", "autoloot on", "autogold on"):
            mud.send(init_cmd)
            mud.receive(quiet=0.4, timeout=5)
        mud.send("look")
        latest_output = mud.receive(quiet=0.5, timeout=10) or welcome
        print(latest_output.strip(), flush=True)

        history: list[dict[str, str]] = [{"role": "user", "content": latest_output}]

        for turn in range(1, max_turns + 1):
            if time.monotonic() >= deadline:
                print(f"Reached max_minutes ({max_minutes}m). Stopping cleanly.", flush=True)
                break
            turn_start = time.monotonic()

            sys_text = build_system_message(base_system_prompt, notebook, memory)
            history_budget = max(2400, context_chars - len(sys_text))
            history, did_compact = compact_history(
                history,
                max_chars=history_budget,
                memory=memory,
                mode=compaction_mode,
                summarizer=summarize_evicted if compaction_mode == "llm" else None,
            )
            if did_compact:
                log_event("compaction", turn=turn, mode=compaction_mode, summary_chars=len(memory.summary))
                sys_text = build_system_message(base_system_prompt, notebook, memory)

            messages = [{"role": "system", "content": sys_text}, *history]
            try:
                raw_reply, usage = call_llm(
                    url=api_url,
                    api_key=api_key,
                    model=model,
                    messages=messages,
                    temperature=float(cfg.get("temperature", 0.3)),
                    max_tpm=max_tpm,
                )
                consecutive_429 = 0
                consecutive_err = 0
            except HTTPError as exc:
                log_event("http_error", code=exc.code, detail=str(exc)[:200])
                if exc.code in FATAL_HTTP_CODES:
                    print(f"Fatal API error HTTP {exc.code}; stopping cleanly.", flush=True)
                    break
                if exc.code in (429, 503, 529):
                    consecutive_429 += 1
                    total_429 += 1
                    if consecutive_429 >= 3 or total_429 >= 10:
                        print(
                            f"Stopping cleanly after {consecutive_429} consecutive / "
                            f"{total_429} total HTTP {exc.code} rate-limit or overload responses.",
                            flush=True,
                        )
                        break
                    wait_s = min(120.0, 15.0 * (2 ** (consecutive_429 - 1)))
                    print(f"HTTP {exc.code} ({consecutive_429}/3, total {total_429}/10); backing off {wait_s:.0f}s...", flush=True)
                    time.sleep(wait_s)
                    continue
                consecutive_err += 1
                if consecutive_err >= 6:
                    break
                time.sleep(min(30.0, 2.0 * (2 ** (consecutive_err - 1))))
                continue
            except (URLError, TimeoutError, OSError, KeyError, ValueError) as exc:
                log_event("error", detail=str(exc)[:200])
                consecutive_err += 1
                if consecutive_err >= 6:
                    break
                time.sleep(min(30.0, 2.0 * (2 ** (consecutive_err - 1))))
                continue

            decision = parse_decision(raw_reply)
            cmd = decision["command"]
            if decision.get("notebook"):
                notebook.update(decision["notebook"])
            log_event("turn", turn=turn, command=cmd, usage=usage)
            print(f"\n[T{turn:03d}] > {cmd}", flush=True)

            mud.send(cmd)
            out = mud.receive(quiet=0.5, timeout=12)
            log_event("game_output", turn=turn, text=out)
            print(out.strip(), flush=True)

            history.append({"role": "assistant", "content": json.dumps({"command": cmd})})
            history.append({"role": "user", "content": out})

            elapsed = time.monotonic() - turn_start
            if elapsed < min_turn_seconds:
                time.sleep(min_turn_seconds - elapsed)

        try:
            mud.send("quit")
            reply = mud.receive(quiet=0.5, timeout=4)
            if "sure" in reply.lower():
                mud.send("y")
                mud.receive(quiet=0.5, timeout=3)
        except ConnectionError:
            pass

    print(f"Session finished. Log saved to {log_path}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=HARNESS_DIR / "openrouter" / "character.json",
        help="Path to character.json (default: harness/openrouter/character.json)",
    )
    parser.add_argument("--turns", type=int, help="Override max_turns from character.json")
    args = parser.parse_args()
    return run(args.config, max_turns_override=args.turns)


if __name__ == "__main__":
    raise SystemExit(main())
