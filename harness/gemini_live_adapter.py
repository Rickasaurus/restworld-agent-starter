"""Stdlib-only WebSocket adapter for Google Gemini Live (BidiGenerateContent) API.

Translates OpenAI-style chat-completions payloads from play.py into Gemini Live
WebSocket sessions using structured function calling (so native-audio models
like gemini-4-live emit clean JSON tool calls without generating audio), while
enforcing a strict cross-process 65-second sliding-window TPM ceiling so we
never bust Google's 64K/65K TPM barrier.
"""

from __future__ import annotations

import atexit
import base64
import email.message
import fcntl
import json
import math
import os
import socket
import ssl
import struct
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

LIVE_HOST = "generativelanguage.googleapis.com"
LIVE_WS_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"

# Hard safety limits below Google's 64K/65K TPM ceiling.
DEFAULT_MAX_TPM = 52_000
ABSOLUTE_MAX_TPM = 56_000
WINDOW_SECONDS = 65.0  # 5s extra buffer beyond 60s for clock/bucket skew
MAX_SINGLE_REQUEST_TOKENS = 26_000
MAX_SESSION_AGE_SECONDS = 510.0  # Proactively rotate before Google's ~10m GoAway limit


def is_gemini_live_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return u.startswith("gemini-live://") or (
        "generativelanguage.googleapis.com" in u and "bidigeneratecontent" in u
    )


def estimate_tokens(text: str) -> int:
    """Conservative token estimator (~3.6 UTF-8 bytes/token + 256 output headroom)."""
    raw_bytes = len(text.encode("utf-8", errors="replace"))
    return max(256, math.ceil(raw_bytes / 3.6) + 256)


class SlidingWindowTPMGuard:
    """Cross-process file-locked 65-second sliding-window token-per-minute guard."""

    def __init__(
        self,
        ledger_path: Path,
        *,
        max_tpm: int = DEFAULT_MAX_TPM,
        window_seconds: float = WINDOW_SECONDS,
        max_single_request: int = MAX_SINGLE_REQUEST_TOKENS,
        clock=time.time,
        sleeper=time.sleep,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self.max_tpm = min(max(1_000, int(max_tpm)), ABSOLUTE_MAX_TPM)
        self.window_seconds = float(window_seconds)
        self.max_single_request = int(max_single_request)
        self._clock = clock
        self._sleeper = sleeper

    def _read_entries(self, fh) -> list[dict[str, Any]]:
        fh.seek(0)
        raw = fh.read().strip()
        if not raw:
            return []
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return [e for e in data if isinstance(e, dict) and "ts" in e and "tokens" in e]
        except json.JSONDecodeError:
            pass
        return []

    def _write_entries(self, fh, entries: list[dict[str, Any]]) -> None:
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps(entries))
        fh.flush()

    def acquire(self, est_tokens: int) -> tuple[str, float]:
        """Block until est_tokens fits strictly under max_tpm in the 65s window."""
        est_tokens = int(est_tokens)
        if est_tokens > self.max_single_request:
            raise ValueError(
                f"Gemini Live request too large ({est_tokens} est tokens > "
                f"{self.max_single_request} single-request safety cap)"
            )
        if est_tokens > self.max_tpm:
            raise ValueError(f"Request ({est_tokens} tokens) exceeds max_tpm ({self.max_tpm})")

        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        res_id = f"{os.getpid()}-{int(self._clock() * 1000)}-{os.urandom(4).hex()}"
        total_waited = 0.0

        while True:
            with self.ledger_path.open("a+", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    now = self._clock()
                    cutoff = now - self.window_seconds
                    entries = [e for e in self._read_entries(fh) if float(e["ts"]) > cutoff]
                    used = sum(int(e["tokens"]) for e in entries)
                    if used + est_tokens <= self.max_tpm:
                        entries.append({"id": res_id, "ts": now, "tokens": est_tokens})
                        self._write_entries(fh, entries)
                        return res_id, total_waited
                    entries.sort(key=lambda e: float(e["ts"]))
                    freed = 0
                    needed = (used + est_tokens) - self.max_tpm
                    wake_at = now + 1.0
                    for entry in entries:
                        freed += int(entry["tokens"])
                        wake_at = float(entry["ts"]) + self.window_seconds + 0.5
                        if freed >= needed:
                            break
                    sleep_s = max(0.5, wake_at - now)
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            self._sleeper(sleep_s)
            total_waited += sleep_s

    def reconcile(self, res_id: str, actual_tokens: int | None) -> None:
        """Update a reservation upward if actual usageMetadata exceeded our estimate."""
        if not actual_tokens or actual_tokens <= 0 or not self.ledger_path.exists():
            return
        with self.ledger_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                entries = self._read_entries(fh)
                changed = False
                for entry in entries:
                    if entry.get("id") == res_id and int(actual_tokens) > int(entry["tokens"]):
                        entry["tokens"] = int(actual_tokens)
                        changed = True
                if changed:
                    self._write_entries(fh, entries)
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def to_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Convert JSON Schema into Gemini FunctionDeclaration schema."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT", "properties": {}}

    out: dict[str, Any] = {}
    t = schema.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        t = non_null[0] if non_null else "string"
        out["nullable"] = True
    if isinstance(t, str):
        out["type"] = t.upper()

    if "description" in schema and isinstance(schema["description"], str):
        out["description"] = schema["description"]
    if "enum" in schema and isinstance(schema["enum"], list):
        out["enum"] = [str(v) for v in schema["enum"]]
    if "properties" in schema and isinstance(schema["properties"], dict):
        out["properties"] = {k: to_gemini_schema(v) for k, v in schema["properties"].items()}
        out.setdefault("type", "OBJECT")
    if "items" in schema and isinstance(schema["items"], dict):
        out["items"] = to_gemini_schema(schema["items"])
        out.setdefault("type", "ARRAY")
    if "required" in schema and isinstance(schema["required"], list) and schema["required"]:
        out["required"] = list(schema["required"])
    return out


class _MinimalWebSocket:
    """Minimal RFC 6455 TLS WebSocket client using Python stdlib only."""

    def __init__(self, host: str, path: str, timeout: float = 90.0) -> None:
        ctx = ssl.create_default_context()
        raw = socket.create_connection((host, 443), timeout=timeout)
        self.sock = ctx.wrap_socket(raw, server_hostname=host)
        self.sock.settimeout(timeout)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket closed during handshake")
            buf.extend(chunk)
        head, rest = bytes(buf).split(b"\r\n\r\n", 1)
        self._buf = bytearray(rest)
        status_line = head.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        parts = status_line.split()
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 502
        if code != 101:
            self.close()
            raise HTTPError(f"wss://{host}{path.split('?')[0]}", code, status_line, email.message.Message(), None)

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_json(self, obj: dict[str, Any]) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_frame(0x1, data)

    def _send_frame(self, opcode: int, data: bytes) -> None:
        mask = os.urandom(4)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(hdr) + masked)

    def recv_json(self) -> dict[str, Any]:
        frag_buf = bytearray()
        while True:
            hdr = self._recv_exact(2)
            fin = bool(hdr[0] & 0x80)
            op = hdr[0] & 0x0F
            masked = bool(hdr[1] & 0x80)
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if op == 0x8:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1000
                reason = payload[2:].decode("utf-8", errors="replace") if len(payload) > 2 else ""
                return {"_ws_close": code, "_ws_reason": reason}
            if op == 0x9:
                self._send_frame(0xA, payload)
                continue
            if op == 0xA:
                continue
            if op in (0x0, 0x1, 0x2):
                frag_buf.extend(payload)
                if fin:
                    return json.loads(frag_buf.decode("utf-8", errors="replace"))

    def close(self) -> None:
        try:
            self._send_frame(0x8, struct.pack("!H", 1000))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _default_ledger_path() -> Path:
    explicit = os.environ.get("RESTWORLD_GEMINI_LIVE_LEDGER", "").strip()
    if explicit:
        return Path(explicit)
    repo_state = Path(__file__).resolve().parents[1] / "state"
    if repo_state.is_dir():
        return repo_state / ".gemini-live-tpm.json"
    local_state = Path(__file__).resolve().parent / "state"
    if local_state.is_dir():
        return local_state / ".gemini-live-tpm.json"
    return Path("/tmp/restworld-gemini-live-tpm.json")


class _GeminiLiveSession:
    """Holds an open BidiGenerateContent WebSocket across consecutive mud_turn calls."""

    def __init__(
        self,
        *,
        ws: Any,
        model: str,
        tool_name: str,
        tool_params_json: str,
        system_text: str,
        history_turns: list[tuple[str, str]],
        pending_call_id: str,
    ) -> None:
        self.ws = ws
        self.model = model
        self.tool_name = tool_name
        self.tool_params_json = tool_params_json
        self.system_text = system_text
        self.history_turns = list(history_turns)
        self.pending_call_id = pending_call_id
        self.opened_at = time.monotonic()
        self.turns_served = 1
        self.go_away = False

    def can_continue(
        self,
        *,
        model: str,
        tool_name: str,
        tool_params_json: str,
        system_text: str,
        turn_pairs: list[tuple[str, str]],
    ) -> str | None:
        """Return the new user observation text if this session can continue via toolResponse, else None."""
        if self.ws is None or self.go_away or not self.pending_call_id:
            return None
        if (time.monotonic() - self.opened_at) >= MAX_SESSION_AGE_SECONDS:
            return None
        if (
            self.model != model
            or self.tool_name != tool_name
            or self.tool_params_json != tool_params_json
            or self.system_text != system_text
        ):
            return None
        prev_len = len(self.history_turns)
        if len(turn_pairs) <= prev_len or turn_pairs[:prev_len] != self.history_turns:
            return None
        delta = turn_pairs[prev_len:]
        new_user_texts = [text for role, text in delta if role == "user" and text]
        if not new_user_texts:
            return None
        return "\n\n".join(new_user_texts)

    def close(self) -> None:
        ws = self.ws
        self.ws = None
        self.pending_call_id = ""
        if ws is not None:
            ws.close()


_PERSISTENT_SESSION: _GeminiLiveSession | None = None


def close_persistent_session() -> None:
    """Close any open persistent Gemini Live WebSocket session."""
    global _PERSISTENT_SESSION
    if _PERSISTENT_SESSION is not None:
        _PERSISTENT_SESSION.close()
        _PERSISTENT_SESSION = None


atexit.register(close_persistent_session)


def _receive_live_turn(
    ws: Any,
    *,
    timeout: float,
) -> tuple[dict[str, Any] | None, str | None, list[str], dict[str, Any], bool]:
    """Read one model turn from an open Gemini Live WebSocket."""
    tool_args: dict[str, Any] | None = None
    call_id: str | None = None
    transcript_chunks: list[str] = []
    usage_meta: dict[str, Any] = {}
    go_away = False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg = ws.recv_json()
        if "goAway" in msg:
            go_away = True
        if "usageMetadata" in msg and isinstance(msg["usageMetadata"], dict):
            usage_meta = msg["usageMetadata"]
        if "_ws_close" in msg:
            reason = msg.get("_ws_reason", "")
            low = reason.lower()
            if "quota" in low or "rate" in low or "resource_exhausted" in low:
                raise HTTPError(f"wss://{LIVE_HOST}{LIVE_WS_PATH}", 429, f"HTTP 429 WS {msg['_ws_close']}: {reason}", email.message.Message(), None)
            if "unavailable" in low or "demand" in low or "overload" in low or msg["_ws_close"] in (1011, 1013):
                raise HTTPError(f"wss://{LIVE_HOST}{LIVE_WS_PATH}", 503, f"HTTP 503 WS {msg['_ws_close']}: {reason}", email.message.Message(), None)
            break
        tc = msg.get("toolCall")
        if isinstance(tc, dict):
            calls = tc.get("functionCalls") or []
            if calls and isinstance(calls[0], dict):
                args = calls[0].get("args")
                if isinstance(args, dict):
                    tool_args = args
                    raw_id = calls[0].get("id")
                    call_id = str(raw_id) if raw_id else None
                    break
        sc = msg.get("serverContent")
        if isinstance(sc, dict):
            ot = sc.get("outputTranscription")
            if isinstance(ot, dict) and ot.get("text"):
                transcript_chunks.append(str(ot["text"]))
            mt = sc.get("modelTurn")
            if isinstance(mt, dict):
                for part in mt.get("parts") or []:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        transcript_chunks.append(part["text"])
            if sc.get("turnComplete") and transcript_chunks:
                break
    return tool_args, call_id, transcript_chunks, usage_meta, go_away


def complete_gemini_live(
    request_body: dict[str, Any],
    *,
    api_key: str,
    timeout: float = 90.0,
    max_tpm: int | None = None,
    guard: SlidingWindowTPMGuard | None = None,
    persistent: bool = True,
    ws_factory: Any = _MinimalWebSocket,
) -> dict[str, Any]:
    """Execute one chat-completion turn over Gemini Live WebSocket.

    When `persistent=True` (default) and calling `mud_turn`, keeps a single
    WebSocket open across consecutive turns and replies to each `toolCall` with
    a `toolResponse` carrying only the new observation. Automatically rotates
    the socket on compaction, system-prompt changes, `goAway`, or after 8.5 min.

    Returns an OpenAI-compatible dict: {"choices": [{"message": {"content": ...}}], "usage": ...}.
    """
    global _PERSISTENT_SESSION
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is required when targeting Gemini Live")

    model = str(request_body.get("model") or "gemini-4-live").strip()
    if not model.startswith("models/"):
        model = f"models/{model}"

    messages = request_body.get("messages") or []
    system_parts: list[str] = []
    turns: list[dict[str, Any]] = []
    turn_pairs: list[tuple[str, str]] = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if isinstance(content, list):
            content = "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        text = str(content)
        if role == "system":
            system_parts.append(text)
        else:
            gemini_role = "model" if role == "assistant" else "user"
            turn_pairs.append((gemini_role, text))
            if turns and turns[-1]["role"] == gemini_role:
                turns[-1]["parts"].append({"text": text})
            else:
                turns.append({"role": gemini_role, "parts": [{"text": text}]})

    if not turns:
        turns.append({"role": "user", "parts": [{"text": "Proceed."}]})
        turn_pairs.append(("user", "Proceed."))

    raw_fmt = request_body.get("response_format") or {}
    raw_schema = (
        (raw_fmt.get("json_schema") or {}).get("schema")
        if isinstance(raw_fmt, dict) and "json_schema" in raw_fmt
        else raw_fmt.get("schema")
        if isinstance(raw_fmt, dict)
        else None
    )
    tool_params = to_gemini_schema(raw_schema) if isinstance(raw_schema, dict) else {
        "type": "OBJECT",
        "properties": {
            "command": {"type": "STRING", "description": "One valid in-game MUD command"},
            "notebook": {
                "type": "OBJECT",
                "properties": {
                    "world": {"type": "STRING"},
                    "actors": {"type": "STRING"},
                },
            },
        },
        "required": ["command"],
    }
    tool_params_json = json.dumps(tool_params, sort_keys=True, ensure_ascii=False)
    is_summary = "summary" in (tool_params.get("properties") or {})
    tool_name = "submit_summary" if is_summary else "mud_turn"
    tool_instruction = (
        f"IMPORTANT: Respond ONLY by calling the `{tool_name}` function with valid arguments. "
        "Do NOT speak or output plain audio/text."
    )
    system_parts.append(tool_instruction)
    system_text = "\n\n".join(system_parts)

    setup_msg: dict[str, Any] = {
        "setup": {
            "model": model,
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "temperature": float(request_body.get("temperature", 0.3)),
            },
            "outputAudioTranscription": {},
            "systemInstruction": {"parts": [{"text": system_text}]},
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": tool_name,
                            "description": "Submit the structured JSON response for this MUD turn.",
                            "parameters": tool_params,
                        }
                    ]
                }
            ],
        }
    }
    client_msg = {"clientContent": {"turns": turns, "turnComplete": True}}

    if guard is None:
        effective_tpm = max_tpm or int(os.environ.get("RESTWORLD_GEMINI_LIVE_MAX_TPM", str(DEFAULT_MAX_TPM)))
        guard = SlidingWindowTPMGuard(_default_ledger_path(), max_tpm=effective_tpm)
    est = estimate_tokens(json.dumps(setup_msg, ensure_ascii=False) + json.dumps(client_msg, ensure_ascii=False))
    res_id, waited_s = guard.acquire(est)

    use_persistent = persistent and tool_name == "mud_turn"
    tool_args: dict[str, Any] | None = None
    call_id: str | None = None
    transcript_chunks: list[str] = []
    usage_meta: dict[str, Any] = {}
    reused_session = False
    session_turns = 1

    # 1. Fast path: reuse existing persistent WebSocket via toolResponse.
    if use_persistent and _PERSISTENT_SESSION is not None:
        new_obs = _PERSISTENT_SESSION.can_continue(
            model=model,
            tool_name=tool_name,
            tool_params_json=tool_params_json,
            system_text=system_text,
            turn_pairs=turn_pairs,
        )
        if new_obs is not None:
            try:
                _PERSISTENT_SESSION.ws.send_json(
                    {
                        "toolResponse": {
                            "functionResponses": [
                                {
                                    "id": _PERSISTENT_SESSION.pending_call_id,
                                    "name": tool_name,
                                    "response": {"status": "ok"},
                                    "scheduling": "SILENT",
                                }
                            ]
                        }
                    }
                )
                _PERSISTENT_SESSION.ws.send_json(
                    {
                        "clientContent": {
                            "turns": [{"role": "user", "parts": [{"text": new_obs}]}],
                            "turnComplete": True,
                        }
                    }
                )
                tool_args, call_id, transcript_chunks, usage_meta, go_away = _receive_live_turn(
                    _PERSISTENT_SESSION.ws, timeout=timeout
                )
                if tool_args is not None and call_id:
                    _PERSISTENT_SESSION.history_turns = list(turn_pairs)
                    _PERSISTENT_SESSION.pending_call_id = call_id
                    _PERSISTENT_SESSION.turns_served += 1
                    _PERSISTENT_SESSION.go_away = go_away
                    reused_session = True
                    session_turns = _PERSISTENT_SESSION.turns_served
                elif tool_args is not None or transcript_chunks:
                    reused_session = True
                    session_turns = _PERSISTENT_SESSION.turns_served + 1
                    close_persistent_session()
                else:
                    close_persistent_session()
            except HTTPError:
                close_persistent_session()
                raise
            except (OSError, EOFError, json.JSONDecodeError):
                close_persistent_session()
        else:
            close_persistent_session()

    # 2. Fresh WebSocket path.
    if not reused_session:
        ws = ws_factory(LIVE_HOST, f"{LIVE_WS_PATH}?key={api_key}", timeout=timeout)
        keep_open = False
        try:
            ws.send_json(setup_msg)
            setup_resp = ws.recv_json()
            if "_ws_close" in setup_resp:
                reason = setup_resp.get("_ws_reason", "")
                code = 503 if "unavailable" in reason.lower() or "demand" in reason.lower() else (
                    429 if "quota" in reason.lower() or "rate" in reason.lower() or "resource_exhausted" in reason.lower() else 400
                )
                raise HTTPError(f"wss://{LIVE_HOST}{LIVE_WS_PATH}", code, f"WS close {setup_resp['_ws_close']}: {reason}", email.message.Message(), None)

            ws.send_json(client_msg)
            tool_args, call_id, transcript_chunks, usage_meta, go_away = _receive_live_turn(ws, timeout=timeout)
            if use_persistent and tool_args is not None and call_id and not go_away:
                _PERSISTENT_SESSION = _GeminiLiveSession(
                    ws=ws,
                    model=model,
                    tool_name=tool_name,
                    tool_params_json=tool_params_json,
                    system_text=system_text,
                    history_turns=turn_pairs,
                    pending_call_id=call_id,
                )
                keep_open = True
                session_turns = 1
        finally:
            if not keep_open:
                ws.close()

    total_tokens = usage_meta.get("totalTokenCount")
    guard.reconcile(res_id, int(total_tokens) if isinstance(total_tokens, int) else None)

    if tool_args is not None:
        content_str = json.dumps(tool_args, ensure_ascii=False)
    else:
        raw_text = "".join(transcript_chunks).strip()
        if not raw_text:
            raise RuntimeError("Expected toolCall or text response from Gemini Live")
        content_str = raw_text

    return {
        "model": model.removeprefix("models/"),
        "provider": "Google Live",
        "choices": [{"message": {"role": "assistant", "content": content_str}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": usage_meta.get("promptTokenCount") or est,
            "completion_tokens": usage_meta.get("responseTokenCount") or 0,
            "total_tokens": total_tokens or est,
            "tpm_guard_waited_seconds": round(waited_s, 2),
            "reused_ws_session": reused_session,
            "ws_session_turns": session_turns,
        },
    }
