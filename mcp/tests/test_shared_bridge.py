from __future__ import annotations

import io
import json
import os
import select
import socket
import socketserver
import sys
import threading
import time
import unittest
from typing import Any, Callable, NamedTuple

from ide_agent_tabs.shared.bridge import (
    Output,
    Pending,
    PipeWire,
    Relay,
    SocketWire,
    Transport,
    Wire,
    connect,
    local_endpoint,
    open_endpoint,
    open_loopback,
)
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
    while time.monotonic() < deadline and not gate.is_set():
        readable, _, _ = select.select([conn], [], [], 0.05)
        if readable and conn.recv(1, socket.MSG_PEEK) == b"":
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

    def test_a_cancel_that_arrives_before_the_connection_is_attached_stops_the_request(self) -> None:
        pending = Pending()
        pending.cancel()
        sock = socket.socket()
        self.addCleanup(sock.close)
        self.assertFalse(pending.attach(SocketWire(sock, False)))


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
        transport = Transport(self.home, self.port, lambda _h, _p: self.path)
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
        transport = Transport(self.home, self.port, lambda _h, _p: self.path)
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
        transport = Transport(self.home, self.port, lambda _h, _p: self.path)
        self.post(transport).close()
        self.post(transport).close()
        deadline = time.monotonic() + 10
        while len(server.seen) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([s.request_line.split()[1] for s in server.seen], ["/health", "/mcp", "/mcp"])

    def test_a_forgotten_proof_is_checked_again(self) -> None:
        server = self.local_server(True)
        transport = Transport(self.home, self.port, lambda _h, _p: self.path)
        self.post(transport).close()
        transport.forget()
        self.post(transport).close()
        deadline = time.monotonic() + 10
        while len(server.seen) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual([s.request_line.split()[1] for s in server.seen], ["/health", "/mcp", "/health", "/mcp"])

    def test_a_dead_endpoint_falls_back_to_loopback(self) -> None:
        transport = Transport(self.home, self.port, lambda _h, _p: os.path.join(self.home, "gone.sock"))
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
        wire = connect("unused", server.port, 5.0, False, lambda _h, _p: "/does/not/matter")
        self.addCleanup(wire.close)
        self.assertFalse(wire.local)


@unittest.skipUnless(sys.platform == "win32", "named pipes exist only on Windows")
class PipeTest(unittest.TestCase):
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
        name = rf"\\.\pipe\iat-bridge-test-{os.getpid()}-{free_port()}"
        handle = kernel32.CreateNamedPipeW(name, 0x3, 0, 1, 4096, 4096, 0, None)
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        self.hold = threading.Event()

        def serve() -> None:
            kernel32.ConnectNamedPipe(handle, None)
            buffer = ctypes.create_string_buffer(4096)
            count = wintypes.DWORD()
            kernel32.ReadFile(handle, buffer, 4096, ctypes.byref(count), None)
            if buffer.raw[: count.value] == b"hold":
                self.hold.wait(20)
            else:
                reply = b"echo:" + buffer.raw[: count.value]
                kernel32.WriteFile(handle, reply, len(reply), ctypes.byref(count), None)
            kernel32.CloseHandle(handle)

        threading.Thread(target=serve, daemon=True).start()
        return name, self.hold.set

    def test_a_pipe_wire_exchanges_bytes(self) -> None:
        name, release = self.make_pipe()
        self.addCleanup(release)
        wire = open_endpoint(name, 5.0)
        self.addCleanup(wire.close)
        self.assertTrue(wire.local)
        wire.write(b"ping")
        self.assertEqual(wire.read(100), b"echo:ping")

    def test_cancel_ends_a_blocked_read(self) -> None:
        name, release = self.make_pipe()
        self.addCleanup(release)
        wire = open_endpoint(name, 5.0)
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


if __name__ == "__main__":
    unittest.main()
