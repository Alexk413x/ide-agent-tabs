from __future__ import annotations

import io
import json
import os
import selectors
import socket
import socketserver
import sys
import threading
import time
import unittest
from typing import Any, Callable, NamedTuple
from urllib.parse import quote

from ide_agent_tabs.shared import bridge as bridge_module
from ide_agent_tabs.shared.ancestry import LOOKUP_TIMEOUT_S
from ide_agent_tabs.shared.bridge import (
    Output,
    Pending,
    PipeWire,
    Relay,
    SocketWire,
    Transport,
    Wire,
    connect,
    cwd_header_from,
    local_endpoint,
    open_endpoint,
    open_loopback,
    owner_is_self,
)
from ide_agent_tabs.shared.headers import helper_headers, option_env
from ide_agent_tabs.shared.peer import LocalEndpoint
from ide_agent_tabs.shared.state import SERVICE, ServerState, ensure_token, health_proof, write_state
from shared_support import free_port
from support import temp_home

TOKEN = "t" * 64
HEADERS = {
    "X-Agent-Tabs-Client": "client1",
    "X-Agent-Tabs-Tab": "tab-1",
    "X-Agent-Tabs-Agent": "codex",
    "X-Agent-Tabs-Cwd": "/work/dir",
    "X-Agent-Tabs-Pid": "4242",
    "X-Agent-Tabs-Pid-Start": "1700000000000",
}


class Seen(NamedTuple):
    request_line: str
    headers: dict[str, str]
    body: bytes
    conn: socket.socket

    @property
    def message(self) -> Any:
        return json.loads(self.body) if self.body else None


Respond = Callable[[Seen], "tuple[int, bytes] | None"]


def read_request(conn: socket.socket) -> Seen | None:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
    length = int(headers.get("content-length", "0"))
    while len(body) < length:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        body += chunk
    return Seen(lines[0], headers, body[:length], conn)


def send_reply(conn: socket.socket, status: int, body: bytes) -> None:
    head = f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    conn.sendall(head.encode("latin-1") + body)


class Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: Any = self.server
        seen = read_request(self.request)
        if seen is None:
            return
        server.seen.append(seen)
        answer = server.respond(seen)
        if answer is not None:
            try:
                send_reply(self.request, *answer)
            except OSError:
                pass


class TcpFake(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, respond: Respond, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), Handler)
        self.respond = respond
        self.seen: list[Seen] = []
        threading.Thread(target=lambda: self.serve_forever(0.01), daemon=True).start()

    @property
    def port(self) -> int:
        return int(self.server_address[1])


if sys.platform != "win32":

    class UnixFake(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

        def __init__(self, path: str, respond: Respond) -> None:
            super().__init__(path, Handler)
            self.respond = respond
            self.seen: list[Seen] = []
            threading.Thread(target=lambda: self.serve_forever(0.01), daemon=True).start()


def ok(request_id: Any, result: Any = None) -> tuple[int, bytes]:
    return 200, json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result or {}}).encode("utf-8")


def wait_for_eof(conn: socket.socket, gate: threading.Event, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    # Not select.select: the full test run holds enough descriptors to put a socket above its limit of 1023.
    with selectors.DefaultSelector() as selector:
        selector.register(conn, selectors.EVENT_READ)
        while time.monotonic() < deadline and not gate.is_set():
            if selector.select(0.05) and conn.recv(1, socket.MSG_PEEK) == b"":
                return True
    return False


class Lines:
    def __init__(self) -> None:
        self.items: list[bytes] = []
        self.cond = threading.Condition()

    def write(self, line: bytes) -> None:
        with self.cond:
            self.items.append(line)
            self.cond.notify_all()

    def wait(self, count: int, timeout: float = 10.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        with self.cond:
            while len(self.items) < count and time.monotonic() < deadline:
                self.cond.wait(0.05)
            return [json.loads(item) for item in self.items]


class RelayCase(unittest.TestCase):
    def serve(self, respond: Respond) -> TcpFake:
        server = TcpFake(respond)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def relay(
        self, port: int, renew: Callable[[], str | None] = lambda: None, token: str | None = TOKEN, tokens: list[str] | None = None
    ) -> tuple[Relay, Lines]:
        lines = Lines()

        def open_wire(sent: str) -> Wire:
            if tokens is not None:
                tokens.append(sent)
            return open_loopback(port, 5.0)

        relay = Relay(port, open_wire, renew, lines.write, lambda _m: None)
        relay.begin(HEADERS, token)
        return relay, lines

    def send(self, relay: Relay, message: Any) -> None:
        relay.receive((json.dumps(message) + "\n").encode("utf-8"))


class TranslationTest(RelayCase):
    def test_a_request_becomes_a_post_with_the_agent_tabs_headers(self) -> None:
        server = self.serve(lambda seen: ok(seen.message["id"], {"tools": []}))
        relay, lines = self.relay(server.port)
        request = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
        self.send(relay, request)
        self.assertEqual(lines.wait(1), [{"jsonrpc": "2.0", "id": 7, "result": {"tools": []}}])
        seen = server.seen[0]
        self.assertEqual(seen.request_line, "POST /mcp HTTP/1.1")
        self.assertEqual(seen.message, request)
        self.assertEqual(seen.headers["accept"], "application/json")
        self.assertEqual(seen.headers["content-type"], "application/json")
        self.assertEqual(seen.headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(seen.headers["host"], f"127.0.0.1:{server.port}")
        self.assertEqual(seen.headers["connection"], "close")
        for name, value in HEADERS.items():
            self.assertEqual(seen.headers[name.lower()], value)

    def test_the_version_header_is_left_off_initialize_and_sent_after_it(self) -> None:
        def respond(seen: Seen) -> tuple[int, bytes] | None:
            if seen.message["method"] == "initialize":
                return ok(seen.message["id"], {"protocolVersion": "2025-11-25"})
            return ok(seen.message.get("id"))

        server = self.serve(respond)
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "clientInfo": {}}})
        lines.wait(1)
        self.send(relay, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        lines.wait(2)
        self.send(relay, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        deadline = time.monotonic() + 10
        while len(server.seen) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        by_method = {seen.message["method"]: seen for seen in server.seen}
        self.assertNotIn("mcp-protocol-version", by_method["initialize"].headers)
        self.assertEqual(by_method["tools/list"].headers["mcp-protocol-version"], "2025-11-25")
        self.assertEqual(by_method["notifications/initialized"].headers["mcp-protocol-version"], "2025-11-25")

    def test_a_request_with_the_modern_envelope_carries_its_version_method_and_name(self) -> None:
        server = self.serve(lambda seen: ok(seen.message["id"]))
        relay, lines = self.relay(server.port)
        meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
        params = {"name": "send message", "arguments": {}, "_meta": meta}
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        lines.wait(1)
        headers = server.seen[0].headers
        self.assertEqual(headers["mcp-protocol-version"], "2026-07-28")
        self.assertEqual(headers["mcp-method"], "tools/call")
        self.assertEqual(headers["mcp-name"], "send%20message")

    def test_a_202_writes_nothing(self) -> None:
        server = self.serve(lambda seen: (202, b"") if "id" not in seen.message else ok(seen.message["id"]))
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.send(relay, {"jsonrpc": "2.0", "id": 5, "method": "ping"})
        self.assertEqual(lines.wait(1), [{"jsonrpc": "2.0", "id": 5, "result": {}}])
        time.sleep(0.1)
        self.assertEqual(len(lines.items), 1)

    def test_a_json_rpc_body_on_a_failure_status_goes_through_as_is(self) -> None:
        error = b'{"jsonrpc":"2.0","id":3,"error":{"code":-32601,"message":"Method not found"}}'
        server = self.serve(lambda seen: (404, error))
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "id": 3, "method": "nope"})
        lines.wait(1)
        self.assertEqual(lines.items, [error + b"\n"])

    def test_any_other_failure_becomes_an_internal_error_with_the_request_id(self) -> None:
        server = self.serve(lambda seen: (500, b"<html>boom</html>"))
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "id": "abc", "method": "tools/list"})
        (reply,) = lines.wait(1)
        self.assertEqual(reply["id"], "abc")
        self.assertEqual(reply["error"]["code"], -32603)
        self.assertIn("500", reply["error"]["message"])

    def test_a_failed_notification_gets_no_reply(self) -> None:
        server = self.serve(lambda seen: (500, b"boom") if "id" not in seen.message else ok(seen.message["id"]))
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.send(relay, {"jsonrpc": "2.0", "id": 9, "method": "ping"})
        self.assertEqual([m["id"] for m in lines.wait(1)], [9])
        time.sleep(0.1)
        self.assertEqual(len(lines.items), 1)

    def test_an_unreachable_server_becomes_an_internal_error(self) -> None:
        relay, lines = self.relay(free_port())
        self.send(relay, {"jsonrpc": "2.0", "id": 4, "method": "ping"})
        (reply,) = lines.wait(1)
        self.assertEqual((reply["id"], reply["error"]["code"]), (4, -32603))

    def test_a_missing_token_is_renewed_before_the_request(self) -> None:
        tokens: list[str] = []
        server = self.serve(lambda seen: ok(seen.message["id"]))
        relay, lines = self.relay(server.port, renew=lambda: "r" * 64, token=None, tokens=tokens)
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        lines.wait(1)
        self.assertEqual(tokens, ["r" * 64])

    def test_a_refused_token_is_renewed_and_the_request_retried_once(self) -> None:
        tokens: list[str] = []
        fresh = "f" * 64
        server = self.serve(
            lambda seen: ok(seen.message["id"]) if seen.headers["authorization"] == f"Bearer {fresh}" else (403, b'{"error":"bad token"}')
        )
        relay, lines = self.relay(server.port, renew=lambda: fresh, tokens=tokens)
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(lines.wait(1), [{"jsonrpc": "2.0", "id": 1, "result": {}}])
        self.assertEqual(tokens, [TOKEN, fresh])

    def test_a_refusal_that_a_renewal_does_not_change_is_reported(self) -> None:
        server = self.serve(lambda seen: (403, b'{"error":"missing or wrong bearer token"}'))
        relay, lines = self.relay(server.port, renew=lambda: TOKEN)
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        (reply,) = lines.wait(1)
        self.assertEqual(reply["error"]["code"], -32603)
        self.assertIn("bearer token", reply["error"]["message"])
        self.assertEqual(len(server.seen), 1)

    def test_a_message_that_is_not_json_gets_a_parse_error(self) -> None:
        relay, lines = self.relay(free_port())
        relay.receive(b"{not json\n")
        self.assertEqual(lines.wait(1), [{"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}])

    def test_a_reply_with_line_breaks_goes_out_as_one_line(self) -> None:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"text": "a\nb"}}, indent=2).encode("utf-8")
        server = self.serve(lambda seen: (200, body))
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        lines.wait(1)
        (line,) = lines.items
        self.assertEqual(line.count(b"\n"), 1)
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(json.loads(line)["result"]["text"], "a\nb")

    def test_a_reply_that_is_not_a_json_rpc_object_becomes_an_internal_error(self) -> None:
        for body in (b"not json", b"[1, 2]", b'{"id": 1, "result": {}}', b'"text"', b"[]", b"7"):
            with self.subTest(body=body):
                server = self.serve(lambda seen, body=body: (200, body))
                relay, lines = self.relay(server.port)
                self.send(relay, {"jsonrpc": "2.0", "id": 11, "method": "tools/list"})
                (reply,) = lines.wait(1)
                self.assertEqual((reply["id"], reply["error"]["code"]), (11, -32603))

    def test_an_error_status_with_a_body_that_is_not_a_json_rpc_object_becomes_an_internal_error(self) -> None:
        for body in (b"[]", b'{"jsonrpc"', b'{"error": "x"}'):
            with self.subTest(body=body):
                server = self.serve(lambda seen, body=body: (500, body))
                relay, lines = self.relay(server.port)
                self.send(relay, {"jsonrpc": "2.0", "id": 12, "method": "tools/list"})
                (reply,) = lines.wait(1)
                self.assertEqual((reply["id"], reply["error"]["code"]), (12, -32603))

    def test_a_reply_to_a_notification_that_is_not_a_json_rpc_object_writes_nothing(self) -> None:
        server = self.serve(lambda seen: (200, b"junk") if "id" not in seen.message else ok(seen.message["id"]))
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.send(relay, {"jsonrpc": "2.0", "id": 13, "method": "ping"})
        self.assertEqual([m["id"] for m in lines.wait(1)], [13])
        time.sleep(0.1)
        self.assertEqual(len(lines.items), 1)

    def test_a_version_that_is_not_a_plain_token_stays_out_of_the_headers(self) -> None:
        server = self.serve(lambda seen: ok(seen.message["id"]))
        relay, lines = self.relay(server.port)
        for count, version in enumerate(("2026-07-28\r\nX-Injected: 1", "x" * 65, "", "a b", "caf\u00e9"), start=1):
            meta = {"io.modelcontextprotocol/protocolVersion": version}
            self.send(relay, {"jsonrpc": "2.0", "id": count, "method": "tools/call", "params": {"name": "n", "_meta": meta}})
            lines.wait(count)
        self.assertEqual(len(server.seen), 5)
        for seen in server.seen:
            self.assertNotIn("mcp-protocol-version", seen.headers)
            self.assertNotIn("mcp-method", seen.headers)
            self.assertNotIn("x-injected", seen.headers)

    def test_an_initialize_reply_with_a_version_that_is_not_a_plain_token_is_not_remembered(self) -> None:
        def respond(seen: Seen) -> tuple[int, bytes] | None:
            if seen.message["method"] == "initialize":
                return ok(seen.message["id"], {"protocolVersion": "2025-11-25\r\nX-Injected: 1"})
            return ok(seen.message["id"])

        server = self.serve(respond)
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        lines.wait(1)
        self.send(relay, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        lines.wait(2)
        self.assertNotIn("mcp-protocol-version", server.seen[1].headers)
        self.assertNotIn("x-injected", server.seen[1].headers)

    def test_a_method_with_control_characters_stays_out_of_the_headers(self) -> None:
        server = self.serve(lambda seen: ok(seen.message["id"]))
        relay, lines = self.relay(server.port)
        meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "tools/list\r\nX-Injected: 1", "params": {"_meta": meta}})
        lines.wait(1)
        self.assertNotIn("mcp-method", server.seen[0].headers)
        self.assertNotIn("x-injected", server.seen[0].headers)
        self.assertEqual(server.seen[0].headers["mcp-protocol-version"], "2026-07-28")

    def test_a_tool_name_with_control_characters_is_sent_encoded(self) -> None:
        server = self.serve(lambda seen: ok(seen.message["id"]))
        relay, lines = self.relay(server.port)
        meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
        name = "a\r\nX-Injected: 1\u00e9"
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "_meta": meta}})
        lines.wait(1)
        self.assertNotIn("x-injected", server.seen[0].headers)
        self.assertEqual(server.seen[0].headers["mcp-name"], "a%0D%0AX-Injected%3A%201%C3%A9")


class ConcurrencyTest(RelayCase):
    def test_a_slow_call_does_not_block_a_ping(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)

        def respond(seen: Seen) -> tuple[int, bytes] | None:
            if seen.message["method"] == "tools/call":
                gate.wait(20)
            return ok(seen.message["id"])

        server = self.serve(respond)
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "wait_for_message"}})
        self.send(relay, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual([m["id"] for m in lines.wait(1)], [2])
        gate.set()
        self.assertEqual([m["id"] for m in lines.wait(2)], [2, 1])

    def test_a_cancel_closes_only_that_requests_connection_and_sends_no_reply_for_it(self) -> None:
        gates = {1: threading.Event(), 2: threading.Event()}
        closed = {1: threading.Event(), 2: threading.Event()}
        self.addCleanup(lambda: [gate.set() for gate in gates.values()])

        def respond(seen: Seen) -> tuple[int, bytes] | None:
            request_id = seen.message.get("id")
            if request_id not in gates:
                return ok(request_id)
            if wait_for_eof(seen.conn, gates[request_id]):
                closed[request_id].set()
                return None
            return ok(request_id)

        server = self.serve(respond)
        relay, lines = self.relay(server.port)
        for request_id in (1, 2):
            self.send(relay, {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": "wait_for_message"}})
        deadline = time.monotonic() + 10
        while len(server.seen) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.send(relay, {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        self.assertTrue(closed[1].wait(10))
        self.assertFalse(closed[2].is_set())
        gates[2].set()
        self.assertEqual([m["id"] for m in lines.wait(1)], [2])
        time.sleep(0.1)
        self.assertEqual(len(lines.items), 1)
        self.assertEqual([seen.message["method"] for seen in server.seen], ["tools/call", "tools/call"])

    def test_requests_past_the_cap_wait_for_a_free_slot(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        server = self.serve(lambda seen: (gate.wait(20), ok(seen.message["id"]))[1])
        relay, lines = self.relay(server.port)
        cap = bridge_module.MAX_CONCURRENT_REQUESTS
        feeder = threading.Thread(
            target=lambda: [self.send(relay, {"jsonrpc": "2.0", "id": n, "method": "tools/list"}) for n in range(cap + 1)], daemon=True
        )
        feeder.start()
        deadline = time.monotonic() + 10
        while len(server.seen) < cap and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.3)
        self.assertEqual(len(server.seen), cap)
        self.assertTrue(feeder.is_alive())
        gate.set()
        feeder.join(20)
        self.assertEqual(len(lines.wait(cap + 1, 20)), cap + 1)
        self.assertEqual(len(server.seen), cap + 1)

    def test_a_request_the_server_never_answers_becomes_an_internal_error_after_the_timeout(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)
        original = bridge_module.REQUEST_TIMEOUT_S
        bridge_module.REQUEST_TIMEOUT_S = 0.3
        self.addCleanup(setattr, bridge_module, "REQUEST_TIMEOUT_S", original)
        server = self.serve(lambda seen: (gate.wait(20), None)[1])
        relay, lines = self.relay(server.port)
        self.send(relay, {"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "wait_for_message"}})
        (reply,) = lines.wait(1)
        self.assertEqual((reply["id"], reply["error"]["code"]), (21, -32603))
        self.assertIn("no reply", reply["error"]["message"])

    def test_a_cancel_that_arrives_before_the_connection_is_attached_stops_the_request(self) -> None:
        pending = Pending()
        pending.cancel()
        sock = socket.socket()
        self.addCleanup(sock.close)
        self.assertFalse(pending.attach(SocketWire(sock, False)))


CWD_FLAGS = ["--port", "47828", "--cwd-from", "IDE_AGENT_TABS_CWD"]


class CwdFromTest(unittest.TestCase):
    def test_a_printable_ascii_value_is_the_header_as_is(self) -> None:
        for value in ("/work/dir", "C:\\work\\my repo", "/w/%E6%97%A5", "$HOME/x", "a" * 3072, " "):
            with self.subTest(value=value[:20]):
                self.assertEqual(cwd_header_from(CWD_FLAGS, {"IDE_AGENT_TABS_CWD": value}), value)

    def test_an_unexpanded_placeholder_too_long_or_non_ascii_value_is_refused(self) -> None:
        for value in ("${IDE_AGENT_TABS_CWD}", "${", "", "a" * 3073, "/w/日本", "/w/\x7f", "/w/\n", "/w/\t"):
            with self.subTest(value=value[:20]):
                self.assertIsNone(cwd_header_from(CWD_FLAGS, {"IDE_AGENT_TABS_CWD": value}))

    def test_an_unset_variable_or_a_missing_flag_gives_nothing(self) -> None:
        self.assertIsNone(cwd_header_from(CWD_FLAGS, {}))
        self.assertIsNone(cwd_header_from(["--port", "47828"], {"IDE_AGENT_TABS_CWD": "/w"}))
        self.assertIsNone(cwd_header_from([], {"IDE_AGENT_TABS_CWD": "/w"}))

    def test_only_the_tab_folder_variable_is_accepted(self) -> None:
        for name in ("HOME", "IDE_AGENT_TABS_ID", "ide_agent_tabs_cwd", "IDE_AGENT_TABS_CWD2", ""):
            with self.subTest(name=name):
                self.assertIsNone(cwd_header_from(["--cwd-from", name], {name: "/w", "IDE_AGENT_TABS_CWD": "/w"}))

    def test_the_flag_is_found_among_the_other_pairs(self) -> None:
        argv = ["-x", "1", "--cwd-from", "IDE_AGENT_TABS_CWD", "--tab", "t1"]
        self.assertEqual(cwd_header_from(argv, {"IDE_AGENT_TABS_CWD": "/w"}), "/w")
        self.assertEqual(option_env(argv), {"IDE_AGENT_TABS_ID": "t1"})


class OwnerFlagTest(unittest.TestCase):
    def test_only_the_self_value_makes_the_bridge_its_own_owner(self) -> None:
        self.assertTrue(owner_is_self(["--agent", "codex", "--owner", "self"]))
        self.assertFalse(owner_is_self(["--agent", "codex"]))
        self.assertFalse(owner_is_self(["--owner", "ancestor"]))
        self.assertFalse(owner_is_self(["--owner", "self", "--owner", "other"]))


class HelperCwdHeaderTest(unittest.TestCase):
    def headers(self, timeout_s: float = 0.1, **kwargs: Any) -> dict[str, str]:
        home = temp_home(self, "iat-cwd-header-")
        env = {"IDE_AGENT_TABS_HOME": home, "CLAUDE_PLUGIN_OPTION_SERVER_PORT": str(free_port())}
        return helper_headers(env, home, timeout_s, 0, launcher=os.path.join(home, "missing.py"), **kwargs)

    def test_a_given_header_replaces_the_working_folder(self) -> None:
        self.assertEqual(self.headers(cwd_header="/given%20x")["X-Agent-Tabs-Cwd"], "/given%20x")

    def test_without_one_the_header_is_the_encoded_working_folder(self) -> None:
        self.assertEqual(self.headers()["X-Agent-Tabs-Cwd"], quote(os.getcwd(), safe="/: \\"))

    def test_the_owner_is_the_nearest_agent_ancestor_unless_the_process_is_its_own_owner(self) -> None:
        self.assertEqual(self.headers(LOOKUP_TIMEOUT_S, owner_self=True)["X-Agent-Tabs-Pid"], str(os.getpid()))
        self.assertNotEqual(self.headers(LOOKUP_TIMEOUT_S).get("X-Agent-Tabs-Pid"), str(os.getpid()))


class OutputTest(unittest.TestCase):
    def test_each_line_is_written_whole_and_flushed(self) -> None:
        flushes: list[bytes] = []

        class Stream(io.BytesIO):
            def flush(self) -> None:
                flushes.append(self.getvalue())

        stream = Stream()
        output = Output(stream)
        output.write(b'{"a":1}\n')
        output.write(b'{"b":2}\n')
        self.assertEqual(flushes, [b'{"a":1}\n', b'{"a":1}\n{"b":2}\n'])


def health_body(token: str, port: int, challenge: str, good: bool) -> bytes:
    pid = os.getpid()
    proof = health_proof(token, port, pid, challenge) if good else "0" * 64
    return json.dumps({"service": SERVICE, "pid": pid, "version": "1.0.0", "port": port, "proof": proof}).encode("utf-8")


@unittest.skipIf(sys.platform == "win32", "the fake local endpoint is a Unix socket")
class LocalProofTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self, "iat-bridge-")
        self.port = free_port()
        self.token = ensure_token(self.home)
        write_state(self.home, ServerState(os.getpid(), self.port, "1.0.0", "", "s" * 64))
        self.tcp = TcpFake(lambda seen: ok(seen.message["id"]), self.port)
        self.addCleanup(self.tcp.server_close)
        self.addCleanup(self.tcp.shutdown)
        self.path = os.path.join(self.home, "e.sock")

    def local_server(self, good: bool) -> Any:
        assert sys.platform != "win32"

        def respond(seen: Seen) -> tuple[int, bytes] | None:
            if seen.request_line.startswith("GET /health"):
                return 200, health_body(self.token, self.port, seen.headers["x-agent-tabs-challenge"], good)
            return ok(seen.message["id"])

        server = UnixFake(self.path, respond)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def post(self, transport: Transport) -> Wire:
        wire = transport.open(self.token)
        body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
        head = f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Length: {len(body)}\r\nAuthorization: Bearer {self.token}\r\n\r\n"
        wire.write(head.encode("latin-1") + body)
        return wire

    def test_the_token_goes_over_the_local_endpoint_after_a_valid_proof(self) -> None:
        server = self.local_server(True)
        transport = Transport(self.home, self.port, lambda _h, _p: LocalEndpoint(self.path, os.getpid()))
        wire = self.post(transport)
        self.assertTrue(wire.local)
        wire.close()
        deadline = time.monotonic() + 10
        while len(server.seen) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([s.request_line.split()[1] for s in server.seen], ["/health", "/mcp"])
        self.assertNotIn("authorization", server.seen[0].headers)
        self.assertEqual(server.seen[1].headers["authorization"], f"Bearer {self.token}")

    def test_a_bad_proof_keeps_the_token_off_the_endpoint_and_moves_to_loopback(self) -> None:
        server = self.local_server(False)
        transport = Transport(self.home, self.port, lambda _h, _p: LocalEndpoint(self.path, os.getpid()))
        wire = self.post(transport)
        self.assertFalse(wire.local)
        wire.close()
        self.post(transport).close()
        deadline = time.monotonic() + 10
        while len(self.tcp.seen) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.tcp.seen), 2)
        self.assertEqual([s.request_line.split()[1] for s in server.seen], ["/health"])

    def test_the_endpoint_is_used_without_a_second_proof(self) -> None:
        server = self.local_server(True)
        transport = Transport(self.home, self.port, lambda _h, _p: LocalEndpoint(self.path, os.getpid()))
        self.post(transport).close()
        self.post(transport).close()
        deadline = time.monotonic() + 10
        while len(server.seen) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([s.request_line.split()[1] for s in server.seen], ["/health", "/mcp", "/mcp"])

    def test_a_forgotten_proof_is_checked_again(self) -> None:
        server = self.local_server(True)
        transport = Transport(self.home, self.port, lambda _h, _p: LocalEndpoint(self.path, os.getpid()))
        self.post(transport).close()
        deadline = time.monotonic() + 10
        # The server records each connection on its own thread, so wait for this request before the next proof.
        while len(server.seen) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        transport.forget()
        self.post(transport).close()
        while len(server.seen) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([s.request_line.split()[1] for s in server.seen], ["/health", "/mcp", "/health", "/mcp"])

    def test_a_dead_endpoint_falls_back_to_loopback(self) -> None:
        transport = Transport(self.home, self.port, lambda _h, _p: LocalEndpoint(os.path.join(self.home, "gone.sock"), os.getpid()))
        wire = transport.open(self.token)
        self.addCleanup(wire.close)
        self.assertFalse(wire.local)


class ConnectTest(unittest.TestCase):
    def test_no_endpoint_means_loopback(self) -> None:
        server = TcpFake(lambda seen: ok(1))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        home = temp_home(self)
        self.assertIsNone(local_endpoint(home, server.port))
        wire = connect(home, server.port, 5.0)
        self.addCleanup(wire.close)
        self.assertFalse(wire.local)

    def test_local_use_can_be_turned_off(self) -> None:
        server = TcpFake(lambda seen: ok(1))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        wire = connect("unused", server.port, 5.0, False, lambda _h, _p: LocalEndpoint("/does/not/matter", os.getpid()))
        self.addCleanup(wire.close)
        self.assertFalse(wire.local)


@unittest.skipUnless(sys.platform == "win32", "named pipes exist only on Windows")
class PipeTest(unittest.TestCase):
    token_error: int | None = None

    def make_pipe(self) -> tuple[str, Callable[[], None]]:
        assert sys.platform == "win32"
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
        kernel32.CreateNamedPipeW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
        )
        kernel32.ConnectNamedPipe.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
        kernel32.ReadFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
        kernel32.WriteFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32.GetCurrentThread.restype = wintypes.HANDLE
        adv.OpenThreadToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.POINTER(wintypes.HANDLE))
        adv.ImpersonateNamedPipeClient.argtypes = (wintypes.HANDLE,)
        name = rf"\\.\pipe\iat-bridge-test-{os.getpid()}-{free_port()}"
        handle = kernel32.CreateNamedPipeW(name, 0x3, 0, 1, 4096, 4096, 0, None)
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        self.hold = threading.Event()
        self.token_error = None

        def serve() -> None:
            kernel32.ConnectNamedPipe(handle, None)
            buffer = ctypes.create_string_buffer(4096)
            count = wintypes.DWORD()
            kernel32.ReadFile(handle, buffer, 4096, ctypes.byref(count), None)
            if buffer.raw[: count.value] == b"hold":
                self.hold.wait(20)
            else:
                token = wintypes.HANDLE()
                adv.ImpersonateNamedPipeClient(handle)
                opened = adv.OpenThreadToken(kernel32.GetCurrentThread(), 0x8, True, ctypes.byref(token))
                self.token_error = 0 if opened else ctypes.get_last_error()
                adv.RevertToSelf()
                reply = b"echo:" + buffer.raw[: count.value]
                kernel32.WriteFile(handle, reply, len(reply), ctypes.byref(count), None)
            kernel32.CloseHandle(handle)

        threading.Thread(target=serve, daemon=True).start()
        return name, self.hold.set

    def test_a_pipe_wire_exchanges_bytes(self) -> None:
        name, release = self.make_pipe()
        self.addCleanup(release)
        wire = open_endpoint(name, 5.0, os.getpid())
        self.addCleanup(wire.close)
        self.assertTrue(wire.local)
        wire.write(b"ping")
        self.assertEqual(wire.read(100), b"echo:ping")

    def test_the_pipe_is_opened_at_the_anonymous_level_so_its_server_cannot_act_as_this_user(self) -> None:
        name, release = self.make_pipe()
        self.addCleanup(release)
        wire = open_endpoint(name, 5.0, os.getpid())
        self.addCleanup(wire.close)
        wire.write(b"ping")
        wire.read(100)
        self.assertEqual(self.token_error, 1347)

    def test_a_plain_open_lets_the_server_take_this_users_token(self) -> None:
        name, release = self.make_pipe()
        self.addCleanup(release)
        with open(name, "r+b", buffering=0) as plain:
            plain.write(b"ping")
            plain.read(100)
        self.assertEqual(self.token_error, 0)

    def test_a_pipe_whose_server_is_another_process_than_the_endpoint_names_is_not_used(self) -> None:
        name, release = self.make_pipe()
        self.addCleanup(release)
        with self.assertRaises(OSError):
            open_endpoint(name, 5.0, os.getpid() + 1)
        tcp = TcpFake(lambda seen: ok(1))
        self.addCleanup(tcp.server_close)
        self.addCleanup(tcp.shutdown)
        name, release = self.make_pipe()
        self.addCleanup(release)
        wire = connect("unused", tcp.port, 5.0, True, lambda _h, _p: LocalEndpoint(name, os.getpid() + 1))
        self.addCleanup(wire.close)
        self.assertFalse(wire.local)

    def test_cancel_ends_a_blocked_read(self) -> None:
        name, release = self.make_pipe()
        self.addCleanup(release)
        wire = open_endpoint(name, 5.0, os.getpid())
        self.assertIsInstance(wire, PipeWire)
        wire.write(b"hold")
        result: list[object] = []

        def read() -> None:
            try:
                result.append(wire.read(100))
            except (OSError, ValueError) as e:
                result.append(e)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        time.sleep(0.3)
        wire.cancel()
        reader.join(5)
        self.assertFalse(reader.is_alive())


@unittest.skipUnless(sys.platform == "win32", "named pipes exist only on Windows")
class PoolFallbackTest(unittest.TestCase):
    def test_a_busy_pool_sends_the_request_over_loopback(self) -> None:
        from ide_agent_tabs.shared.local import POOL_SIZE, LocalListener
        from shared_support import OwnerHost, serve
        from test_shared_local import front_of

        home = temp_home(self, "iat-pool-")
        front = front_of(serve(self, home, OwnerHost(home)))
        name = rf"\\.\pipe\iat-pool-test-{os.getpid()}-{free_port()}"
        listener = LocalListener(front, name, lambda _m: None)
        self.addCleanup(listener.close)
        listener.start()
        original = bridge_module.PIPE_BUSY_WAIT_S
        bridge_module.PIPE_BUSY_WAIT_S = 0.2
        self.addCleanup(setattr, bridge_module, "PIPE_BUSY_WAIT_S", original)
        held = [open_endpoint(name, 5.0, os.getpid()) for _ in range(POOL_SIZE)]
        for wire in held:
            self.addCleanup(wire.close)
        tcp = TcpFake(lambda seen: ok(1))
        self.addCleanup(tcp.server_close)
        self.addCleanup(tcp.shutdown)
        wire = connect(home, tcp.port, 5.0, True, lambda _h, _p: LocalEndpoint(name, os.getpid()))
        self.addCleanup(wire.close)
        self.assertFalse(wire.local)
        held[0].close()
        deadline = time.monotonic() + 10
        while True:
            try:
                again = open_endpoint(name, 5.0, os.getpid())
            except OSError:
                if time.monotonic() > deadline:
                    raise
                continue
            break
        self.addCleanup(again.close)
        self.assertTrue(again.local)


if __name__ == "__main__":
    unittest.main()
