"""Pure-stdlib Restworld MUD client supporting wss:// (invite token) and direct TCP.

Zero third-party packages required (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import base64
import os
import re
import secrets
import select
import socket
import ssl
import struct
import time
from pathlib import Path
from urllib.parse import urlparse

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
IAC_RE = re.compile(rb"\xff(?:[\xfb-\xfe].|\xfa.*?\xff\xf0|.)", re.S)
PROMPT_RE = re.compile(r"<\d+/\d+hp\s+\d+/\d+m\s+\d+/\d+mv[^>]*>", re.I)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text).replace("\r", "")


def sanitize_command(line: str, max_len: int = 240) -> str:
    """Ensure a single-line printable ASCII command (prevents multi-line injection)."""
    first = str(line or "").replace("\r", "\n").split("\n", 1)[0]
    cleaned = "".join(ch for ch in first if 32 <= ord(ch) <= 126)
    return cleaned.strip()[:max_len]


def _encode_client_ws_frame(payload: bytes, *, opcode: int = 0x1) -> bytes:
    """Encode a masked client->server RFC-6455 WebSocket frame."""
    mask = os.urandom(4)
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


class MudClient:
    """Connects to Restworld over wss:// (with Bearer invite token) or direct TCP."""

    def __init__(
        self,
        url: str,
        *,
        invite_token: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.url = url
        self.invite_token = invite_token.strip()
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self._is_ws = False
        self._ws_buf = bytearray()

    def __enter__(self) -> "MudClient":
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def connect(self) -> None:
        parsed = urlparse(self.url)
        scheme = (parsed.scheme or "tcp").lower()
        host = parsed.hostname or "127.0.0.1"
        if scheme in ("ws", "wss"):
            port = parsed.port or (443 if scheme == "wss" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            raw_sock = socket.create_connection((host, port), timeout=self.timeout)
            if scheme == "wss":
                ctx = ssl.create_default_context()
                sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
            else:
                sock = raw_sock
            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            hdrs = [
                f"GET {path} HTTP/1.1",
                f"Host: {host}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {ws_key}",
                "Sec-WebSocket-Version: 13",
            ]
            if self.invite_token:
                hdrs.append(f"Authorization: Bearer {self.invite_token}")
            sock.sendall(("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii"))

            resp = bytearray()
            while b"\r\n\r\n" not in resp:
                chunk = sock.recv(4096)
                if not chunk:
                    sock.close()
                    raise ConnectionError("Gateway closed connection during WebSocket handshake")
                resp.extend(chunk)
                if len(resp) > 16384:
                    sock.close()
                    raise ConnectionError("Handshake header too large")
            head, _, extra = bytes(resp).partition(b"\r\n\r\n")
            status_line = head.decode("latin-1").split("\r\n", 1)[0]
            if not re.match(r"^HTTP/1\.[01]\s+101\b", status_line):
                sock.close()
                raise PermissionError(f"Gateway rejected connection: {status_line}")
            self.sock = sock
            self._is_ws = True
            self._ws_buf.extend(extra)
        else:
            port = parsed.port or 5555
            self.sock = socket.create_connection((host, port), timeout=self.timeout)
            self._is_ws = False

    def close(self) -> None:
        if self.sock is not None:
            try:
                if self._is_ws:
                    self.sock.sendall(_encode_client_ws_frame(b"", opcode=0x8))
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def send(self, command: str) -> None:
        if self.sock is None:
            raise ConnectionError("Not connected")
        clean = sanitize_command(command)
        if self._is_ws:
            self.sock.sendall(_encode_client_ws_frame(clean.encode("utf-8"), opcode=0x1))
        else:
            self.sock.sendall((clean + "\r\n").encode("utf-8"))

    def _pop_ws_payload(self) -> bytes:
        out = bytearray()
        while len(self._ws_buf) >= 2:
            b1, b2 = self._ws_buf[0], self._ws_buf[1]
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            pos = 2
            if length == 126:
                if len(self._ws_buf) < 4:
                    break
                length = struct.unpack("!H", self._ws_buf[2:4])[0]
                pos = 4
            elif length == 127:
                if len(self._ws_buf) < 10:
                    break
                length = struct.unpack("!Q", self._ws_buf[2:10])[0]
                pos = 10
            mask_len = 4 if masked else 0
            if len(self._ws_buf) < pos + mask_len + length:
                break
            mask = bytes(self._ws_buf[pos : pos + mask_len])
            payload = bytes(self._ws_buf[pos + mask_len : pos + mask_len + length])
            del self._ws_buf[: pos + mask_len + length]
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("Server closed WebSocket")
            if opcode == 0x9 and self.sock is not None:
                self.sock.sendall(_encode_client_ws_frame(payload, opcode=0xA))
                continue
            if opcode in (0x0, 0x1, 0x2):
                out.extend(payload)
        return bytes(out)

    def drain_pending(self) -> str:
        """Non-blocking drain of unsolicited async MUD text buffered before the next command."""
        if self.sock is None:
            return ""
        raw_out = bytearray()
        if self._is_ws and self._ws_buf:
            pulled = self._pop_ws_payload()
            if pulled:
                raw_out.extend(pulled)
        while True:
            has_ssl_pending = isinstance(self.sock, ssl.SSLSocket) and self.sock.pending() > 0
            if not has_ssl_pending:
                ready, _, _ = select.select([self.sock], [], [], 0.0)
                if not ready:
                    break
            chunk = self.sock.recv(4096)
            if not chunk:
                if raw_out:
                    break
                raise ConnectionError("Disconnected from MUD")
            if self._is_ws:
                self._ws_buf.extend(chunk)
                pulled = self._pop_ws_payload()
                if pulled:
                    raw_out.extend(pulled)
            else:
                raw_out.extend(chunk)
        if not raw_out:
            return ""
        return strip_ansi(IAC_RE.sub(b"", bytes(raw_out)).decode("utf-8", errors="replace"))

    def receive(
        self,
        *,
        until: str | None = None,
        quiet: float = 0.5,
        timeout: float = 12.0,
        wait_for_prompt: bool = False,
    ) -> str:
        """Read from the MUD until regex `until` matches, prompt settles, or output is quiet.

        When `wait_for_prompt=True`, waits up to `timeout` for a game status prompt (`PROMPT_RE`)
        to arrive (then settles briefly for `min(quiet, 0.25)`s for any trailing lines) so async
        ticks or slow room renders never shift responses one turn late.
        """
        if self.sock is None:
            raise ConnectionError("Not connected")
        rx = re.compile(until, re.I) if until else None
        raw_out = bytearray()
        deadline = time.monotonic() + timeout
        last_data = time.monotonic()
        prompt_settle = min(quiet, 0.25)

        while True:
            if self._is_ws and self._ws_buf:
                pulled = self._pop_ws_payload()
                if pulled:
                    raw_out.extend(pulled)
                    last_data = time.monotonic()
            text = strip_ansi(IAC_RE.sub(b"", bytes(raw_out)).decode("utf-8", errors="replace"))
            if rx and rx.search(text):
                return text

            now = time.monotonic()
            if now >= deadline:
                return text
            if raw_out and rx is None:
                if wait_for_prompt:
                    has_prompt = bool(PROMPT_RE.search(text))
                    if has_prompt and (now - last_data) >= prompt_settle:
                        return text
                    if not has_prompt and (now - last_data) >= max(quiet, 2.0):
                        return text
                elif (now - last_data) >= quiet:
                    return text

            wait = min(0.25, max(0.02, deadline - now))
            has_ssl_pending = isinstance(self.sock, ssl.SSLSocket) and self.sock.pending() > 0
            if not has_ssl_pending:
                ready, _, _ = select.select([self.sock], [], [], wait)
                if not ready:
                    if raw_out and rx is None:
                        idle = time.monotonic() - last_data
                        if wait_for_prompt:
                            has_prompt = bool(PROMPT_RE.search(text))
                            if (has_prompt and idle >= prompt_settle) or (not has_prompt and idle >= max(quiet, 2.0)):
                                return text
                        elif idle >= quiet:
                            return text
                    continue
            chunk = self.sock.recv(4096)
            if not chunk:
                if raw_out:
                    return text
                raise ConnectionError("Disconnected from MUD")
            if self._is_ws:
                self._ws_buf.extend(chunk)
                pulled = self._pop_ws_payload()
                if pulled:
                    raw_out.extend(pulled)
                    last_data = time.monotonic()
            else:
                raw_out.extend(chunk)
                last_data = time.monotonic()


def password_for(character_name: str, state_dir: Path) -> str:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / f"{character_name.casefold()}.password"
    if not path.is_file():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_urlsafe(15))
    return path.read_text(encoding="utf-8").strip()


def login_or_create(
    mud: MudClient,
    *,
    name: str,
    state_dir: Path,
    char_class: str = "Fighter",
    gender: str = "m",
    race: str = "Human",
) -> str:
    """Log into an existing Restworld character, or auto-create it on first run."""
    mud.receive(until=r"Name:\s*$", timeout=15)
    mud.send(name)
    reply = mud.receive(until=r"create \(y/N\)\?|password:", timeout=15)
    if "create (y/N)?" in reply:
        mud.send("y")
        mud.receive(until=r"Enter a password:", timeout=15)
    mud.send(password_for(name, state_dir))

    for _ in range(20):
        reply = mud.receive(quiet=0.7, timeout=12)
        if PROMPT_RE.search(reply):
            return reply
        classes = re.search(r"following Classes:\s*\[([^\]]+)\]", reply, re.I)
        if classes:
            choices = re.findall(r"[A-Za-z]+", classes.group(1))
            pick = char_class if char_class in choices else next(
                (c for c in choices if c not in {"Apprentice", "and", "or"}), choices[0]
            )
            mud.send(pick)
            continue
        for pat, ans in [
            (r"Enter your e-mail address:", ""),
            (r"ANSI colors", "n"),
            (r"following races", race),
            (r"correct \(Y/n\)", "y"),
            (r"What is your gender", gender),
            (r"re-roll", "n"),
            (r"Select one:", "good"),
            (r"Press .*ENTER|hit .*ENTER", ""),
        ]:
            if re.search(pat, reply, re.I):
                mud.send(ans)
                break
    raise RuntimeError(f"Could not reach game prompt while logging in as {name}")
