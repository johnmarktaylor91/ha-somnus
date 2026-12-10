"""Tests proving the read-only guarantee, REST fallback, stdlib WS client, and token hygiene."""

from __future__ import annotations

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
from typing import Any

import pytest

from agent.somnus_survey import (
    WS_GUID,
    SurveyAuthError,
    SurveyTransportError,
    build_survey_report,
    collect_home_inventory,
    load_catalogue,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SURVEY_SCRIPT = REPO_ROOT / "agent" / "somnus_survey.py"
TEST_TOKEN = "super-secret-e2e-unit-token-do-not-leak"

RECORDED_FIXTURE: dict[str, Any] = {
    "/api/config": {
        "version": "2026.10.4",
        "unit_system": {"temperature": "°C"},
    },
    "/api/states": [
        {
            "entity_id": "climate.somnus_sleep_pad",
            "state": "off",
            "attributes": {"friendly_name": "Somnus Sleep Pad", "temperature": 19.0},
        },
        {
            "entity_id": "sensor.somnus_sleep_pad_temperature",
            "state": "20.0",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "°C"},
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_water_low",
            "state": "off",
            "attributes": {"device_class": "problem"},
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_fault",
            "state": "off",
            "attributes": {"device_class": "problem"},
        },
        {
            "entity_id": "person.casey",
            "state": "home",
            "attributes": {"friendly_name": "Casey"},
        },
        {
            "entity_id": "sensor.bedroom_temperature",
            "state": "21.5",
            "attributes": {
                "friendly_name": "Bedroom Temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        },
    ],
    "/api/services": [
        {
            "domain": "notify",
            "services": {
                "persistent_notification": {},
                "mobile_app_casey_phone": {"name": "Casey Phone"},
            },
        }
    ],
    "/api/config/config_entries/entry": [
        {"entry_id": "entry_01", "domain": "somnus", "title": "Somnus Sleep Pad", "state": "loaded"}
    ],
}


def _start_strict_get_server(
    expected_token: str,
) -> tuple[
    ThreadingHTTPServer, threading.Thread, str, list[tuple[str, str]], list[tuple[str, str]]
]:
    """Start a stub HTTP server that fails on any non-GET request."""
    requests_seen: list[tuple[str, str]] = []
    non_get_violations: list[tuple[str, str]] = []

    class StrictGetHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _record_and_reject_write(self) -> None:
            requests_seen.append((self.command, self.path))
            non_get_violations.append((self.command, self.path))
            self.send_response(405)
            self.end_headers()
            self.wfile.write(b'{"error": "writes forbidden"}')

        def do_POST(self) -> None:
            self._record_and_reject_write()

        def do_PUT(self) -> None:
            self._record_and_reject_write()

        def do_PATCH(self) -> None:
            self._record_and_reject_write()

        def do_DELETE(self) -> None:
            self._record_and_reject_write()

        def do_GET(self) -> None:
            requests_seen.append((self.command, self.path))
            if self.headers.get("Authorization") != f"Bearer {expected_token}":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"message": "Unauthorized"}')
                return
            payload = RECORDED_FIXTURE.get(self.path)
            if payload is None:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b'{"message": "Not Found"}')
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), StrictGetHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}", requests_seen, non_get_violations


def test_survey_cli_is_strictly_get_only_and_never_leaks_token() -> None:
    server, thread, url, requests_seen, violations = _start_strict_get_server(TEST_TOKEN)
    try:
        env = os.environ.copy()
        env["HA_URL"] = url
        env["HA_TOKEN"] = TEST_TOKEN
        proc = subprocess.run(
            [sys.executable, str(SURVEY_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert proc.returncode == 0, proc.stderr
    assert not violations, f"Non-GET requests detected: {violations}"
    assert all(method == "GET" for method, _ in requests_seen)
    assert TEST_TOKEN not in proc.stdout
    assert TEST_TOKEN not in proc.stderr

    report = json.loads(proc.stdout)
    assert report["home_assistant"]["version"] == "2026.10.4"
    assert report["home_assistant"]["registry_source"] == "rest_only"
    assert report["home_assistant"]["warnings"]
    assert report["somnus"]["configured"] is True
    by_id = {e["id"]: e for e in report["catalogue"]}
    assert by_id["bedtime_precool"]["status"] == "ready"
    assert by_id["away_off"]["status"] == "ready"
    assert by_id["problem_notify"]["status"] == "ready"
    assert by_id["room_aware_offset"]["status"] == "ready"


def test_auth_failure_does_not_leak_token() -> None:
    server, thread, url, _, violations = _start_strict_get_server("different-token")
    try:
        with pytest.raises(SurveyAuthError) as exc_info:
            collect_home_inventory(url, TEST_TOKEN)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert not violations
    assert TEST_TOKEN not in str(exc_info.value)


def test_redirects_are_refused_so_the_token_is_not_sent_elsewhere() -> None:
    target_hits: list[str] = []

    class TargetHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            target_hits.append(self.headers.get("Authorization") or "")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

    target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_url = f"http://127.0.0.1:{target.server_address[1]}"

    class RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"{target_url}{self.path}")
            self.end_headers()

    front = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    threads = [threading.Thread(target=srv.serve_forever, daemon=True) for srv in (target, front)]
    for thread in threads:
        thread.start()
    try:
        with pytest.raises(SurveyTransportError) as exc_info:
            collect_home_inventory(f"http://127.0.0.1:{front.server_address[1]}", TEST_TOKEN)
    finally:
        for srv in (target, front):
            srv.shutdown()
            srv.server_close()
        for thread in threads:
            thread.join(timeout=5)

    assert "redirect" in str(exc_info.value)
    assert TEST_TOKEN not in str(exc_info.value)
    assert target_hits == []


def _ws_send_server_text(conn: socket.socket, payload: dict[str, Any]) -> None:
    data = json.dumps(payload).encode("utf-8")
    header = bytearray([0x81])
    if len(data) < 126:
        header.append(len(data))
    elif len(data) < 65536:
        header.append(126)
        header.extend(struct.pack("!H", len(data)))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", len(data)))
    conn.sendall(bytes(header) + data)


def _ws_recv_client_json(conn: socket.socket) -> tuple[int, dict[str, Any] | None]:
    raw = conn.recv(2)
    if len(raw) < 2:
        return 0x8, None
    opcode = raw[0] & 0x0F
    masked = bool(raw[1] & 0x80)
    length = raw[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", conn.recv(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", conn.recv(8))[0]
    mask = conn.recv(4) if masked else b""
    buf = bytearray()
    while len(buf) < length:
        chunk = conn.recv(length - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(buf)) if masked else bytes(buf)
    if opcode == 0x8:
        return opcode, None
    return opcode, json.loads(data.decode("utf-8"))


def test_stdlib_websocket_fetches_registries_read_only() -> None:
    ws_commands_seen: list[str] = []
    http_methods_seen: list[str] = []

    class RestAndWsHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            http_methods_seen.append(self.command)
            if self.path == "/api/websocket":
                key = self.headers.get("Sec-WebSocket-Key", "")
                accept = base64.b64encode(
                    hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                )
                self.connection.sendall(resp.encode("ascii"))
                self._serve_ws()
                return

            payload = RECORDED_FIXTURE.get(self.path)
            if payload is None:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve_ws(self) -> None:
            _ws_send_server_text(self.connection, {"type": "auth_required"})
            _, auth_msg = _ws_recv_client_json(self.connection)
            assert auth_msg is not None
            assert auth_msg.get("type") == "auth"
            assert auth_msg.get("access_token") == TEST_TOKEN
            _ws_send_server_text(self.connection, {"type": "auth_ok"})

            replies: dict[str, list[dict[str, Any]]] = {
                "config/entity_registry/list": [
                    {
                        "entity_id": "climate.somnus_sleep_pad",
                        "platform": "somnus",
                        "area_id": "a_bed",
                    },
                    {
                        "entity_id": "sensor.bedroom_temperature",
                        "platform": "esphome",
                        "device_id": "d_bed",
                    },
                ],
                "config/device_registry/list": [{"id": "d_bed", "area_id": "a_bed"}],
                "config/area_registry/list": [{"area_id": "a_bed", "name": "Master Bedroom"}],
                "config_entries/get": [
                    {
                        "entry_id": "entry_ws",
                        "domain": "somnus",
                        "title": "Somnus Sleep Pad",
                        "state": "loaded",
                    }
                ],
            }
            while True:
                opcode, msg = _ws_recv_client_json(self.connection)
                if opcode == 0x8 or msg is None:
                    break
                cmd_type = str(msg["type"])
                ws_commands_seen.append(cmd_type)
                _ws_send_server_text(
                    self.connection,
                    {
                        "id": msg["id"],
                        "type": "result",
                        "success": True,
                        "result": replies.get(cmd_type, []),
                    },
                )

    server = ThreadingHTTPServer(("127.0.0.1", 0), RestAndWsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        inv = collect_home_inventory(f"http://127.0.0.1:{port}", TEST_TOKEN)
        catalogue, _ = load_catalogue()
        report = build_survey_report(inv, catalogue)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert all(m == "GET" for m in http_methods_seen)
    assert ws_commands_seen == [
        "config/entity_registry/list",
        "config/device_registry/list",
        "config/area_registry/list",
        "config_entries/get",
        "config_entries/flow/progress",
    ]
    assert report["somnus"]["discovery_flows"] == []
    assert report["home_assistant"]["areas"] == ["Master Bedroom"]
    assert report["home_assistant"]["registry_source"] == "websocket"
    assert not report["home_assistant"]["warnings"]
    assert report["somnus"]["config_entries"][0]["entry_id"] == "entry_ws"
    by_id = {e["id"]: e for e in report["catalogue"]}
    assert by_id["room_aware_offset"]["status"] == "ready"


def test_survey_cli_missing_env_exits_two() -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("HA_URL", "HA_TOKEN")}
    proc = subprocess.run(
        [sys.executable, str(SURVEY_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 2
    assert "HA_URL" in proc.stderr
