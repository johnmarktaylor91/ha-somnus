"""Minimal stdlib-only Home Assistant HTTP and WebSocket helpers for e2e scripts."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class ApiError(RuntimeError):
    """Error communicating with Home Assistant (never includes secret tokens)."""


def read_token_file(path: Path) -> str:
    """Read a Home Assistant token from a mode-600 file."""
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise ApiError(f"Token file {path} is empty")
    return token


def write_token_file(path: Path, token: str) -> None:
    """Write a token atomically with mode 0600 so it is never world-readable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
    except Exception:
        os.close(fd)
        raise


def http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: Any | None = None,
    form_data: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    """Send an HTTP request and return (status_code, decoded_json_or_text)."""
    url = f"{base_url.rstrip('/')}{path}"
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    body: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    elif form_data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(form_data).encode("utf-8")

    req = Request(url, data=body, method=method, headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, _try_parse_json(raw)
    except HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        return err.code, _try_parse_json(raw)
    except (URLError, OSError) as err:
        raise ApiError(f"{method} {path} failed: {err}") from None


def _try_parse_json(raw: str) -> Any:
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def wait_for_http(
    base_url: str, path: str, *, token: str | None = None, timeout_s: float = 120.0
) -> Any:
    """Poll an HTTP GET endpoint until it returns HTTP 200."""
    deadline = time.monotonic() + timeout_s
    last_err = "not started"
    while time.monotonic() < deadline:
        try:
            status, data = http_json(base_url, path, token=token, timeout=5.0)
            if status == 200:
                return data
            last_err = f"HTTP {status}"
        except ApiError as err:
            last_err = str(err)
        time.sleep(2.0)
    raise ApiError(f"Timed out waiting for GET {path} ({last_err})")


def wait_for_ha_running(base_url: str, token: str, *, timeout_s: float = 120.0) -> dict[str, Any]:
    """Poll GET /api/config until Home Assistant reports state == RUNNING."""
    deadline = time.monotonic() + timeout_s
    last_state = "unreachable"
    while time.monotonic() < deadline:
        try:
            status, data = http_json(base_url, "/api/config", token=token, timeout=5.0)
            if status == 200 and isinstance(data, dict):
                state = str(data.get("state", ""))
                if state == "RUNNING":
                    return data
                last_state = f"state={state}"
            else:
                last_state = f"HTTP {status}"
        except ApiError as err:
            last_state = str(err)
        time.sleep(1.5)
    raise ApiError(f"Timed out waiting for Home Assistant RUNNING state ({last_state})")


def wait_for_ha_down(base_url: str, token: str, *, timeout_s: float = 30.0) -> None:
    """Wait briefly for Home Assistant to disconnect or leave RUNNING during restart."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            status, data = http_json(base_url, "/api/config", token=token, timeout=2.0)
            if status != 200 or not isinstance(data, dict) or data.get("state") != "RUNNING":
                return
        except ApiError:
            return
        time.sleep(0.5)


class _Buf:
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buf = bytearray()

    def read_until(self, marker: bytes) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ApiError("EOF during WebSocket handshake")
            self._buf.extend(chunk)

    def read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ApiError("EOF reading WebSocket frame")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


class HaWebSocket:
    """Minimal stdlib RFC 6455 client for Home Assistant /api/websocket."""

    def __init__(self, base_url: str, token: str, timeout: float = 15.0) -> None:
        parsed = urlparse(base_url.rstrip("/"))
        use_tls = parsed.scheme == "https"
        port = parsed.port or (443 if use_tls else 80)
        ws_path = f"{parsed.path}/api/websocket" if parsed.path else "/api/websocket"
        assert parsed.hostname is not None
        raw = socket.create_connection((parsed.hostname, port), timeout=timeout)
        self._sock: socket.socket = (
            ssl.create_default_context().wrap_socket(raw, server_hostname=parsed.hostname)
            if use_tls
            else raw
        )
        self._sock.settimeout(timeout)
        self._buf = self._handshake(parsed.netloc, ws_path)
        self._next_id = 1
        self._authenticate(token)

    def _handshake(self, host_header: str, ws_path: str) -> _Buf:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {ws_path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        buf = _Buf(self._sock)
        header_text = buf.read_until(b"\r\n\r\n").decode("iso-8859-1")
        if " 101 " not in header_text.splitlines()[0]:
            raise ApiError(f"WebSocket upgrade failed: {header_text.splitlines()[0]}")
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode(
            "ascii"
        )
        if expected not in header_text:
            raise ApiError("WebSocket accept header mismatch")
        return buf

    def _authenticate(self, token: str) -> None:
        greeting = self._recv_json()
        if greeting.get("type") != "auth_required":
            raise ApiError(f"Unexpected WS greeting: {greeting.get('type')}")
        self._send_json({"type": "auth", "access_token": token})
        reply = self._recv_json()
        if reply.get("type") != "auth_ok":
            raise ApiError("WebSocket authentication failed")

    def call(self, msg_type: str, **kwargs: Any) -> Any:
        """Send a WebSocket command and return its result payload."""
        msg_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": msg_id, "type": msg_type, **kwargs}
        self._send_json(payload)
        for _ in range(32):
            msg = self._recv_json()
            if msg.get("id") != msg_id:
                continue
            if not msg.get("success", False):
                err = msg.get("error", {})
                raise ApiError(f"WS {msg_type} failed: {err}")
            return msg.get("result")
        raise ApiError(f"No WS reply for {msg_type}")

    def _send_json(self, obj: dict[str, Any]) -> None:
        self._send_frame(0x1, json.dumps(obj).encode("utf-8"))

    def _send_frame(self, opcode: int, data: bytes) -> None:
        mask = os.urandom(4)
        length = len(data)
        hdr = bytearray([0x80 | opcode])
        if length < 126:
            hdr.append(0x80 | length)
        elif length < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", length))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", length))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self._sock.sendall(bytes(hdr) + masked)

    def _read_frame(self) -> tuple[bool, int, bytes]:
        b1, b2 = self._buf.read_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._buf.read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._buf.read_exact(8))[0]
        mask = self._buf.read_exact(4) if masked else b""
        data = self._buf.read_exact(length)
        if masked:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return fin, opcode, data

    def _recv_json(self) -> dict[str, Any]:
        chunks = bytearray()
        while True:
            fin, opcode, data = self._read_frame()
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise ApiError("WebSocket closed by server")
            chunks.extend(data)
            if fin:
                break
        decoded = json.loads(chunks.decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ApiError("Expected JSON dict on WS")
        return decoded

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        finally:
            self._sock.close()

    def __enter__(self) -> HaWebSocket:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()
