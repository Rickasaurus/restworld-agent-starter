#!/usr/bin/env python3
"""Restworld Agent Starter — run your own autonomous character in Midgaard.

Pure Python 3.10+ stdlib. Supports OpenRouter (DeepSeek 4.1, Muse, :free, etc.),
FreeAI (auto/coding:free), Google Gemini 4 Live (WebSocket + 58K TPM guard),
Google AI Studio REST, OpenAI, and local Ollama.
"""

from __future__ import annotations

import argparse
from collections import deque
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
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504, 520, 524, 529}
MAX_MUD_RECONNECTS = 5
RECONNECT_BACKOFF_SECONDS = (5.0, 10.0, 20.0, 40.0, 60.0)

PROVIDER_URLS = {
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "freeai": "https://www.freeai.com/api/v1/chat/completions",
    "google": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "gemini-live": "gemini-live://gemini-4-live",
    "openai": "https://api.openai.com/v1/chat/completions",
    "ollama": "http://127.0.0.1:11434/v1/chat/completions",
}

PROVIDER_ENV_KEYS = {
    "openrouter": "OPENROUTER_API_KEY",
    "freeai": "FREEAI_API_KEY",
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


def _post_chat_completion(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 90.0) -> dict[str, Any]:
    req = Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    with urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def call_llm(
    *,
    url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    temperature: float = 0.3,
    max_tokens: int = 1024,
    max_tpm: int | None = None,
    json_mode: bool = True,
    reasoning_effort: str | None = None,
    openrouter_provider: dict[str, Any] | None = None,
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
        content = data["choices"][0]["message"].get("content")
        if not content or not str(content).strip():
            raise ValueError("Empty response content from Gemini Live")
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
    if "openrouter.ai" in host:
        payload["provider"] = (
            dict(openrouter_provider)
            if isinstance(openrouter_provider, dict) and openrouter_provider
            else {"sort": "price", "data_collection": "allow"}
        )
        if reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort, "exclude": True}
    elif reasoning_effort and "freeai.com" in host:
        payload["reasoning_effort"] = reasoning_effort

    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    try:
        data = _post_chat_completion(url, payload, headers, timeout=90.0)
    except HTTPError as exc:
        # Some FreeAI / OpenRouter :free endpoints reject response_format with HTTP 400;
        # retry once as plain JSON so the model can still follow JSON_CONTRACT.
        if exc.code == 400 and "response_format" in payload:
            fallback_payload = {k: v for k, v in payload.items() if k != "response_format"}
            data = _post_chat_completion(url, fallback_payload, headers, timeout=90.0)
        else:
            raise

    choices = data.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise ValueError("Missing choices in LLM response")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if content is None or not str(content).strip():
        raise ValueError("Empty content in LLM response (possible reasoning budget exhaustion)")
    return str(content), data.get("usage") or {}


def _repair_json_text(candidate: str) -> dict[str, Any] | None:
    """Attempt stdlib-only repair for common LLM JSON glitches (curly quotes, trailing commas, raw newlines)."""
    text = candidate.strip()
    if not text:
        return None
    # 1. Fast path: already valid JSON
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 2. Normalize smart/curly quotes outside or inside JSON keys/strings
    normalized = (
        text.replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
    )
    # Remove trailing commas before } or ]
    normalized = re.sub(r",\s*([}\]])", r"\1", normalized)
    # Escape bare newlines inside quoted strings
    repaired_chars: list[str] = []
    in_string = False
    escaped = False
    for ch in normalized:
        if escaped:
            repaired_chars.append(ch)
            escaped = False
            continue
        if ch == "\\":
            repaired_chars.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_string = not in_string
            repaired_chars.append(ch)
            continue
        if in_string and ch == "\n":
            repaired_chars.append("\\n")
            continue
        if in_string and ch == "\r":
            continue
        repaired_chars.append(ch)
    repaired = "".join(repaired_chars)
    try:
        obj = json.loads(repaired)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        return None
    return None


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    """Extract and parse a JSON object from raw LLM output (fast-path raw, then fences, then braces)."""
    text = raw.strip()
    if not text:
        return None
    # Fast path BEFORE fence stripping so backticks inside say/notebook strings never break valid JSON.
    direct = _repair_json_text(text)
    if direct is not None:
        return direct

    # Support both single-line and multi-line fenced JSON blocks (prefer last block if prose precedes it).
    fences = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S | re.I)
    for block in reversed(fences):
        parsed = _repair_json_text(block)
        if parsed is not None:
            return parsed

    # Scan left-to-right for top-level JSON objects (skipping nested braces inside parsed objects),
    # then prefer the last object containing "command" (handles prose/reasoning before trailing JSON).
    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    while idx < len(text):
        pos = text.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end_rel = decoder.raw_decode(text[pos:])
            if isinstance(obj, dict):
                candidates.append(obj)
                idx = pos + max(1, end_rel)
                continue
        except json.JSONDecodeError:
            end = text.rfind("}")
            if end > pos:
                parsed = _repair_json_text(text[pos : end + 1])
                if parsed is not None:
                    candidates.append(parsed)
                    break
        idx = pos + 1

    for obj in reversed(candidates):
        if "command" in obj:
            return obj
    return candidates[-1] if candidates else None


def parse_decision(raw: str) -> dict[str, Any]:
    obj = _extract_json_object(raw)
    if obj is None:
        text = raw.strip()
        return {"command": sanitize_command(text.splitlines()[0] if text else "look") or "look"}

    raw_cmd = obj.get("command")
    cmd = sanitize_command(str(raw_cmd)) if isinstance(raw_cmd, str) else ""
    nb = obj.get("notebook")
    if isinstance(nb, dict) and not any(isinstance(v, str) and v.strip() for v in nb.values()):
        nb = None
    elif isinstance(nb, str) and not nb.strip():
        nb = None
    return {"command": cmd or "look", "notebook": nb}


_PROGRESS_RE = re.compile(
    r"you (?:gain \d+ experience|are now a level|advance to level|feel (?:stronger|wiser|healthier|"
    r"more agile|smarter|more charismatic)|(?:get|give|buy|sell|put on|wield|unlock|open|learn)\b)"
    r"|teaches you|is DEAD!!",
    re.I,
)
_HP_MANA_RE = re.compile(r"<(\d+)/(\d+)hp\s+(\d+)/(\d+)m", re.I)


class LoopGuard:
    """Lightweight stall nudge + hard-loop brake to prevent burning turns/credits while stuck."""

    def __init__(self, *, window: int = 12, hard_limit: int = 12) -> None:
        self.window = max(4, int(window))
        self.hard_limit = max(0, int(hard_limit))
        self.recent: deque[tuple[str, str, str]] = deque(maxlen=self.window)
        self._last_cmd = ""
        self._streak = 0

    def observe(self, command: str, output: str) -> tuple[str | None, str | None]:
        """Record one turn's command and output. Returns `(hard_stop_reason, stall_nudge)`."""
        norm_cmd = command.strip().casefold()
        norm_out = " ".join(PROMPT_RE.sub("", output).split())
        self.recent.append((norm_cmd, norm_out, output))

        if norm_cmd and norm_cmd == self._last_cmd:
            self._streak += 1
        else:
            self._last_cmd = norm_cmd
            self._streak = 1

        # Exempt waiting/resting while HP or mana is actively recovering.
        hp_mana = _HP_MANA_RE.findall(output)
        recovering = False
        if len(self.recent) >= 2 and all(c in {"wait", "rest", "sleep", "wake", "score"} for c, _, _ in self.recent):
            first_hm = _HP_MANA_RE.findall(self.recent[0][2])
            if first_hm and hp_mana and (
                int(hp_mana[-1][0]) > int(first_hm[0][0]) or int(hp_mana[-1][2]) > int(first_hm[0][2])
            ):
                recovering = True

        if self.hard_limit and self._streak >= self.hard_limit and not recovering:
            return f"hard_command_loop:{norm_cmd}x{self._streak}", None

        if len(self.recent) < self.window:
            return None, None
        if recovering or any(_PROGRESS_RE.search(raw) for _, _, raw in self.recent):
            return None, None

        cmds = [c for c, _, _ in self.recent]
        outs = [o for _, o, _ in self.recent]
        repeated = len(set(outs)) <= 3 or (len(set(cmds)) <= 5 and len(set(outs)) <= 7)
        if not repeated:
            return None, None

        self.recent.clear()
        nudge = (
            "[Harness notice] Your recent actions are repeating without progress. "
            "Check `look`, `exits`, or `inventory`, and try a genuinely different direction, target, or approach."
        )
        return None, nudge


def winddown_notice(turns_remaining: int, *, max_turns: int, seconds_remaining: float | None = None) -> str | None:
    """Return a graceful logoff warning during the final 5 turns (or final 60s)."""
    if max_turns >= 10 and 1 <= turns_remaining <= 5:
        unit = "turn" if turns_remaining == 1 else "turns"
        return (
            f"[Session notice] You will need to log off in {turns_remaining} {unit}. "
            "Wrap up what you are doing, say goodbye if appropriate, and move to a safe spot."
        )
    if seconds_remaining is not None and 0 < seconds_remaining <= 60.0:
        return (
            "[Session notice] You will need to log off in about a minute. "
            "Wrap up what you are doing, say goodbye if appropriate, and move to a safe spot."
        )
    return None


def build_system_message(base_prompt: str, notebook: Notebook | str, memory: RollingMemory) -> str:
    """Build the system message from base prompt, a pinned notebook snapshot, and rolling memory."""
    nb_text = notebook.render().strip() if isinstance(notebook, Notebook) else str(notebook).strip()
    sections = [base_prompt.strip(), nb_text]
    mem_text = memory.render().strip()
    if mem_text:
        sections.append(mem_text)
    return "\n\n".join(s for s in sections if s)


def _append_user_message(history: list[dict[str, str]], content: str) -> None:
    """Append a user observation without creating consecutive [user, user] turns."""
    text = content.strip()
    if not text:
        return
    if history and history[-1].get("role") == "user":
        history[-1] = {"role": "user", "content": history[-1]["content"] + "\n\n" + text}
    else:
        history.append({"role": "user", "content": text})


def _login_and_configure(mud: MudClient, *, cfg: dict[str, Any], name: str, state_dir: Path) -> str:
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
        mud.receive(quiet=0.4, timeout=5, wait_for_prompt=True)
    mud.drain_pending()
    mud.send("look")
    return mud.receive(quiet=0.5, timeout=10, wait_for_prompt=True) or welcome


def _reconnect_mud(
    mud: MudClient,
    *,
    cfg: dict[str, Any],
    name: str,
    state_dir: Path,
    log_event: Any,
) -> str | None:
    """Attempt to reconnect to Restworld after a server restart or dropped socket."""
    for attempt in range(1, MAX_MUD_RECONNECTS + 1):
        wait_s = RECONNECT_BACKOFF_SECONDS[min(attempt - 1, len(RECONNECT_BACKOFF_SECONDS) - 1)]
        print(
            f"MUD connection lost; reconnecting ({attempt}/{MAX_MUD_RECONNECTS}) in {wait_s:.0f}s...",
            flush=True,
        )
        log_event("mud_reconnect_attempt", attempt=attempt, wait_seconds=wait_s)
        time.sleep(wait_s)
        try:
            mud.close()
            mud.connect()
            obs = _login_and_configure(mud, cfg=cfg, name=name, state_dir=state_dir)
            log_event("mud_reconnected", attempt=attempt)
            print("Reconnected to Restworld.", flush=True)
            return obs
        except (ConnectionError, PermissionError, TimeoutError, OSError, RuntimeError) as exc:
            log_event("mud_reconnect_failed", attempt=attempt, detail=str(exc)[:200])
    return None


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
    min_turn_seconds = max(0.5, float(cfg.get("min_turn_seconds", 3.0)))
    context_chars = int(cfg.get("context_tokens", 12000)) * 4
    default_compaction = "extractive" if provider == "gemini-live" else "llm"
    compaction_mode = str(cfg.get("compaction") or default_compaction).lower()
    max_tokens = int(cfg.get("max_tokens", 1024))
    default_effort = "low" if provider in ("openrouter", "freeai") else None
    reasoning_effort = cfg.get("reasoning_effort", default_effort)
    if isinstance(reasoning_effort, str):
        reasoning_effort = reasoning_effort.strip() or None
    openrouter_provider = cfg.get("openrouter_provider") if isinstance(cfg.get("openrouter_provider"), dict) else None
    max_session_cost_usd = float(cfg.get("max_session_cost_usd", 0.0) or 0.0)
    hard_loop_threshold = int(cfg.get("hard_loop_threshold", 12))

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

    session_cost_usd = 0.0

    def summarize_evicted(summary_messages: list[dict[str, str]]) -> str:
        nonlocal session_cost_usd
        text, sum_usage = call_llm(
            url=api_url,
            api_key=api_key,
            model=model,
            messages=summary_messages,
            temperature=0.2,
            max_tokens=1024,
            max_tpm=max_tpm,
            json_mode=False,
            reasoning_effort=reasoning_effort,
            openrouter_provider=openrouter_provider,
        )
        if isinstance(sum_usage.get("cost"), (int, float)):
            session_cost_usd += float(sum_usage["cost"])
        return text

    print(f"Connecting {name} ({provider}:{model}, compaction={compaction_mode}) to {mud_url} ...", flush=True)
    print(f"Transcript: {log_path}", flush=True)
    log_event("session", character=name, provider=provider, model=model, mud_url=mud_url, compaction=compaction_mode)

    deadline = time.monotonic() + max_minutes * 60
    consecutive_429 = 0
    total_429 = 0
    consecutive_err = 0
    loop_guard = LoopGuard(hard_limit=hard_loop_threshold)
    # Keep messages[0] byte-identical between compaction boundaries so KV prefix caches
    # and persistent Gemini Live WebSockets are never invalidated by mid-cycle notebook edits.
    pinned_notebook = notebook.render()
    sys_text = build_system_message(base_system_prompt, pinned_notebook, memory)
    time_winddown_sent = False

    with MudClient(mud_url, invite_token=invite_token) as mud:
        latest_output = _login_and_configure(mud, cfg=cfg, name=name, state_dir=state_dir)
        print(latest_output.strip(), flush=True)

        history: list[dict[str, str]] = [{"role": "user", "content": latest_output}]

        for turn in range(1, max_turns + 1):
            if time.monotonic() >= deadline:
                print(f"Reached max_minutes ({max_minutes}m). Stopping cleanly.", flush=True)
                break
            if max_session_cost_usd > 0 and session_cost_usd >= max_session_cost_usd:
                print(
                    f"Reached max_session_cost_usd (${session_cost_usd:.4f} >= ${max_session_cost_usd:.4f}). Stopping cleanly.",
                    flush=True,
                )
                log_event("budget_cap_reached", session_cost_usd=round(session_cost_usd, 6), cap=max_session_cost_usd)
                break
            turn_start = time.monotonic()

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
                pinned_notebook = notebook.render()
                sys_text = build_system_message(base_system_prompt, pinned_notebook, memory)

            messages = [{"role": "system", "content": sys_text}, *history]
            try:
                raw_reply, usage = call_llm(
                    url=api_url,
                    api_key=api_key,
                    model=model,
                    messages=messages,
                    temperature=float(cfg.get("temperature", 0.3)),
                    max_tokens=max_tokens,
                    max_tpm=max_tpm,
                    reasoning_effort=reasoning_effort,
                    openrouter_provider=openrouter_provider,
                )
                consecutive_429 = 0
                consecutive_err = 0
                if isinstance(usage.get("cost"), (int, float)):
                    session_cost_usd += float(usage["cost"])
            except HTTPError as exc:
                log_event("http_error", code=exc.code, detail=str(exc)[:200])
                if exc.code in FATAL_HTTP_CODES:
                    print(f"Fatal API error HTTP {exc.code}; stopping cleanly.", flush=True)
                    break
                if exc.code in RETRYABLE_HTTP_CODES:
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
            except (URLError, TimeoutError, EOFError, OSError, KeyError, ValueError) as exc:
                log_event("error", detail=str(exc)[:200])
                consecutive_err += 1
                if consecutive_err >= 6:
                    print(f"Stopping cleanly after {consecutive_err} consecutive inference errors: {exc}", flush=True)
                    break
                time.sleep(min(30.0, 2.0 * (2 ** (consecutive_err - 1))))
                continue

            decision = parse_decision(raw_reply)
            cmd = decision["command"]
            if decision.get("notebook"):
                notebook.update(decision["notebook"])
            log_event("turn", turn=turn, command=cmd, usage=usage)
            print(f"\n[T{turn:03d}] > {cmd}", flush=True)

            try:
                ambient = mud.drain_pending()
                mud.send(cmd)
                out = mud.receive(quiet=0.5, timeout=12, wait_for_prompt=True)
                if ambient.strip():
                    out = ambient.strip() + "\n" + out
            except (ConnectionError, TimeoutError, OSError) as exc:
                log_event("mud_disconnect", turn=turn, detail=str(exc)[:200])
                reconnected_obs = _reconnect_mud(mud, cfg=cfg, name=name, state_dir=state_dir, log_event=log_event)
                if reconnected_obs is None:
                    print("Could not reconnect to Restworld; stopping cleanly.", flush=True)
                    break
                _append_user_message(history, "[Reconnected after server restart]\n" + reconnected_obs)
                continue

            log_event("game_output", turn=turn, text=out)
            print(out.strip(), flush=True)

            hard_stop, stall_nudge = loop_guard.observe(cmd, out)
            if hard_stop:
                print(f"Stopping cleanly on repeated command loop ({hard_stop}).", flush=True)
                log_event("hard_loop_stop", turn=turn, reason=hard_stop)
                break

            obs_for_history = out
            if stall_nudge:
                log_event("stall_nudge", turn=turn)
                obs_for_history = obs_for_history.rstrip() + "\n\n" + stall_nudge

            turns_left = max_turns - turn
            secs_left = deadline - time.monotonic()
            wd = winddown_notice(
                turns_left,
                max_turns=max_turns,
                seconds_remaining=None if time_winddown_sent else secs_left,
            )
            if wd:
                if turns_left > 5:
                    time_winddown_sent = True
                obs_for_history = obs_for_history.rstrip() + "\n\n" + wd

            kept_assistant: dict[str, Any] = {"command": cmd}
            if decision.get("notebook"):
                kept_assistant["notebook"] = decision["notebook"]
            history.append({"role": "assistant", "content": json.dumps(kept_assistant)})
            history.append({"role": "user", "content": obs_for_history})

            elapsed = time.monotonic() - turn_start
            if elapsed < min_turn_seconds:
                time.sleep(min_turn_seconds - elapsed)

        try:
            mud.send("quit")
            reply = mud.receive(quiet=0.5, timeout=4)
            if "sure" in reply.lower():
                mud.send("y")
                mud.receive(quiet=0.5, timeout=3)
        except (ConnectionError, OSError):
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
