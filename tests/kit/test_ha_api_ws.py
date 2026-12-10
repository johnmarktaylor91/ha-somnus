"""Unit tests for e2e/_ha_api.py HaWebSocket frame decoding and control handling."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
import struct
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = REPO_ROOT / "e2e"


@pytest.fixture
def ha_api_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Import e2e/_ha_api.py with e2e/ temporarily on sys.path."""
    monkeypatch.syspath_prepend(str(E2E_DIR))
    return importlib.import_module("_ha_api")


class _FakeSocket:
    """In-memory byte stream backing _Buf and HaWebSocket._send_frame."""

    def __init__(self, incoming: bytes) -> None:
        self._incoming = bytearray(incoming)
        self.sent = bytearray()

    def recv(self, size: int) -> bytes:
        chunk = bytes(self._incoming[:size])
        del self._incoming[:size]
        return chunk

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def _encode_frame(
    opcode: int,
    payload: bytes,
    *,
    fin: bool = True,
    mask: bytes | None = None,
    force_length_code: int | None = None,
) -> bytes:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    mask_bit = 0x80 if mask is not None else 0x00
    length = len(payload)
    header = bytearray([b1])
    if force_length_code == 127 or length >= 65536:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    elif force_length_code == 126 or length >= 126:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | length)
    if mask is not None:
        header.extend(mask)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    else:
        body = payload
    return bytes(header) + body


def _make_ws(ha_api_module: ModuleType, incoming: bytes) -> tuple[Any, _FakeSocket]:
    sock = _FakeSocket(incoming)
    ws = object.__new__(ha_api_module.HaWebSocket)
    ws._sock = sock
    ws._buf = ha_api_module._Buf(sock)
    return ws, sock


def test_recv_json_handles_fragmentation_ping_pong_and_masked_frames(
    ha_api_module: ModuleType,
) -> None:
    payload = json.dumps({"id": 7, "ok": True, "pad": "x" * 140}).encode("utf-8")
    part1, part2 = payload[:40], payload[40:]
    raw = (
        _encode_frame(0x9, b"hb")
        + _encode_frame(0xA, b"ignored")
        + _encode_frame(0x1, part1, fin=False, mask=b"\x12\x34\x56\x78")
        + _encode_frame(0x0, part2, fin=True, force_length_code=126)
    )
    ws, sock = _make_ws(ha_api_module, raw)
    result = ws._recv_json()
    assert result == {"id": 7, "ok": True, "pad": "x" * 140}

    # Verify ping triggered a masked pong frame echoing b"hb".
    assert sock.sent[0] == 0x8A
    assert sock.sent[1] == (0x80 | 2)
    pong_mask = sock.sent[2:6]
    pong_payload = bytes(b ^ pong_mask[i % 4] for i, b in enumerate(sock.sent[6:8]))
    assert pong_payload == b"hb"


def test_recv_json_handles_64bit_extended_length_frame(ha_api_module: ModuleType) -> None:
    payload = json.dumps({"type": "auth_ok"}).encode("utf-8")
    ws, _ = _make_ws(ha_api_module, _encode_frame(0x1, payload, force_length_code=127))
    assert ws._recv_json() == {"type": "auth_ok"}


def test_recv_json_raises_on_close_and_non_dict_json(ha_api_module: ModuleType) -> None:
    ws_close, _ = _make_ws(ha_api_module, _encode_frame(0x8, b""))
    with pytest.raises(ha_api_module.ApiError, match="closed by server"):
        ws_close._recv_json()

    ws_list, _ = _make_ws(ha_api_module, _encode_frame(0x1, b"[1, 2, 3]"))
    with pytest.raises(ha_api_module.ApiError, match="Expected JSON dict"):
        ws_list._recv_json()
