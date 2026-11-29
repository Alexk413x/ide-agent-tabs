from __future__ import annotations

import contextlib
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Mapping
from typing import Any

from ide_agent_tabs.shared import local
from ide_agent_tabs.shared.front import Front
from ide_agent_tabs.shared.host import Binding, BoundSession
from ide_agent_tabs.shared.local import LocalListener, open_local
from ide_agent_tabs.shared.peer import endpoint_for, read_endpoint
from ide_agent_tabs.shared.server import SharedServer
from ide_agent_tabs.shared.socket_owner import current_connection_pid
from ide_agent_tabs.shared.state import server_dir
from shared_support import serve
from store_host import Catalog
from support import temp_home

WINDOWS = sys.platform == "win32"
UNIX = not WINDOWS
HAS_START = sys.platform.startswith("linux") or sys.platform in ("win32", "darwin")

# Speaks one HTTP/1.1 request over the local endpoint, from a process of its own: argv is the endpoint and the raw request.
CLIENT = """
import socket, sys
endpoint, raw = sys.argv[1], sys.argv[2].encode("latin-1")
if sys.platform == "win32":
    f = open(endpoint, "r+b", buffering=0)
    f.write(raw)
    out = b""
    while True:
        chunk = f.read(65536)
        if not chunk:
            break
        out += chunk
else:
    s = socket.socket(socket.AF_UNIX)
    s.connect(endpoint)
    s.sendall(raw)
    out = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        out += chunk
sys.stdout.buffer.write(out)
"""


class _Owner:
    @property
    def id(self) -> str:
        return "s-owner"

    def call(self, name: str, arguments: dict[str, Any], cancel: threading.Event, meta: Mapping[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps({"owner": current_connection_pid()})}]}

    def end(self) -> None:
        return None

    def release(self) -> None:
        return None


class OwnerHost(Catalog):
    def bind(self, binding: Binding) -> BoundSession:
        return _Owner()

    def close(self) -> None:
        return None


def unix_socket() -> socket.socket:
    assert sys.platform != "win32"
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


def endpoint_of(test: unittest.TestCase, home: str, port: int) -> str:
    found = endpoint_for(home, port)
    if found is None:
        test.skipTest("no local endpoint on this platform")
    return found


def front_of(server: SharedServer) -> Front:
    assert server.front is not None
    return server.front


def http_request(port: int, token: str, body: dict[str, Any], cwd: str, extra: Mapping[str, str] | None = None) -> bytes:
    payload = json.dumps(body).encode("utf-8")
    headers = {
        "Host": f"127.0.0.1:{port}",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Agent-Tabs-Client": "local-test",
        "X-Agent-Tabs-Cwd": cwd,
        "Content-Length": str(len(payload)),
        "Connection": "close",
        **(extra or {}),
    }
    head = "POST /mcp HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
    return head.encode("latin-1") + payload


def split_reply(raw: bytes) -> tuple[int, dict[str, Any]]:
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(body.decode("utf-8")) if body else {}


def converse(endpoint: str, raw: bytes) -> bytes:
    if WINDOWS:
        with open(endpoint, "r+b", buffering=0) as f:
            f.write(raw)
            out = b""
            while True:
                chunk = f.read(65536)
                if not chunk:
                    return out
                out += chunk
    with unix_socket() as s:
        s.settimeout(30)
        s.connect(endpoint)
        s.sendall(raw)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return out
            out += chunk


class _Quiet:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, message: str) -> None:
        self.lines.append(message)


@unittest.skipIf(WINDOWS, "this is the Unix socket listener")
class UnixListenerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self, "iat-local-")
        self.log = _Quiet()
        self.front = front_of(serve(self, self.home, OwnerHost(self.home)))
        self.port = 4801
        self.path = endpoint_of(self, self.home, self.port)

    def test_the_socket_file_is_private_and_a_stale_file_is_replaced(self) -> None:
        stale = unix_socket()
        stale.bind(self.path)
        stale.close()
        self.assertTrue(os.path.exists(self.path))
        listener = open_local(self.front, self.home, self.port, self.log)
        assert listener is not None
        self.addCleanup(listener.close)
        found = os.lstat(self.path)
        self.assertTrue(stat.S_ISSOCK(found.st_mode))
        self.assertEqual(stat.S_IMODE(found.st_mode), 0o600)
        listener.start()
        with unix_socket() as s:
            s.connect(self.path)

    def test_a_file_that_is_not_a_socket_is_left_alone_and_no_listener_opens(self) -> None:
        os.makedirs(server_dir(self.home), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("keep")
        self.assertIsNone(open_local(self.front, self.home, self.port, self.log))
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "keep")
        self.assertTrue(any("not a socket" in line for line in self.log.lines))

    def test_a_home_whose_socket_path_is_over_100_bytes_opens_no_listener(self) -> None:
        deep = os.path.join(tempfile.mkdtemp(prefix="iat-"), "d" * 90)
        self.addCleanup(os.rmdir, os.path.dirname(deep))
        self.assertIsNone(endpoint_for(deep, self.port))
        self.assertIsNone(open_local(self.front, deep, self.port, self.log))
        self.assertFalse(os.path.exists(deep))

    def test_closing_removes_the_socket_file_and_stops_accepting(self) -> None:
        listener = open_local(self.front, self.home, self.port, self.log)
        assert listener is not None
        listener.start()
        listener.close()
        self.assertFalse(os.path.exists(self.path))
        with self.assertRaises(OSError), unix_socket() as s:
            s.connect(self.path)
        listener.close()

    def test_closing_leaves_a_socket_file_that_a_newer_listener_made(self) -> None:
        listener = open_local(self.front, self.home, self.port, self.log)
        assert listener is not None
        listener.start()
        os.unlink(self.path)
        newer = unix_socket()
        self.addCleanup(newer.close)
        newer.bind(self.path)
        listener.close()
        self.assertTrue(os.path.exists(self.path))

    def test_a_peer_that_is_not_this_user_is_closed_before_a_byte_is_read(self) -> None:
        listener = open_local(self.front, self.home, self.port, self.log)
        assert listener is not None
        self.addCleanup(listener.close)
        listener.start()
        original = local.unix_peer
        local.unix_peer = lambda _sock: None
        self.addCleanup(setattr, local, "unix_peer", original)
        with unix_socket() as s:
            s.settimeout(10)
            s.connect(self.path)
            s.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:1\r\n\r\n")
            with contextlib.suppress(ConnectionResetError):
                self.assertEqual(s.recv(100), b"")


class EndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self, "iat-local-")
        self.server = serve(self, self.home, OwnerHost(self.home))
        self.endpoint = read_endpoint(self.home, self.server.port)
        if self.endpoint is None:
            self.skipTest("no local endpoint on this platform")
        self.cwd = os.path.realpath(self.home)

    def rpc(self, body: dict[str, Any], extra: Mapping[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        assert self.endpoint is not None
        return split_reply(converse(self.endpoint, http_request(self.server.port, self.server.token, body, self.cwd, extra)))

    def test_the_server_writes_the_endpoint_file_and_removes_it_on_stop(self) -> None:
        path = os.path.join(server_dir(self.home), f"local-{self.server.port}.json")
        self.assertTrue(os.path.exists(path))
        self.server.stop("test over")
        self.assertFalse(os.path.exists(path))
        if UNIX:
            self.assertFalse(os.path.exists(self.endpoint or ""))

    def test_initialize_and_a_tool_call_answer_over_the_local_endpoint(self) -> None:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "t"}}}
        status, reply = self.rpc(init)
        self.assertEqual(status, 200)
        self.assertEqual(reply["result"]["serverInfo"]["name"], "ide-agent-tabs")
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}
        status, reply = self.rpc(call)
        self.assertEqual(status, 200)
        self.assertEqual(reply["id"], 2)
        self.assertIn("owner", json.loads(reply["result"]["content"][0]["text"]))

    @unittest.skipUnless(HAS_START, "the connection owner needs a process start time")
    def test_the_connection_owner_is_this_process(self) -> None:
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}
        _, reply = self.rpc(call)
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"])["owner"], os.getpid())

    @unittest.skipUnless(HAS_START, "the connection owner needs a process start time")
    def test_a_child_is_the_owner_whatever_pid_its_headers_claim(self) -> None:
        assert self.endpoint is not None
        call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}
        claim = {"X-Agent-Tabs-Pid": str(os.getpid()), "X-Agent-Tabs-Pid-Start": "1"}
        raw = http_request(self.server.port, self.server.token, call, self.cwd, claim).decode("latin-1")
        done = subprocess.run([sys.executable, "-I", "-S", "-c", CLIENT, self.endpoint, raw], capture_output=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace"))
        status, reply = split_reply(done.stdout)
        self.assertEqual(status, 200)
        owner = json.loads(reply["result"]["content"][0]["text"])["owner"]
        self.assertIsInstance(owner, int)
        self.assertNotEqual(owner, os.getpid())

    def test_a_wrong_token_is_refused_over_the_local_endpoint_too(self) -> None:
        assert self.endpoint is not None
        raw = http_request(self.server.port, "wrong", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, self.cwd)
        self.assertEqual(split_reply(converse(self.endpoint, raw))[0], 403)


class DropTest(unittest.TestCase):
    def test_a_dropped_client_cancels_a_running_call(self) -> None:
        from test_shared_server import BlockingHost

        home = temp_home(self, "iat-local-")
        host = BlockingHost(home)
        server = serve(self, home, host)
        endpoint = read_endpoint(home, server.port)
        if endpoint is None:
            self.skipTest("no local endpoint on this platform")
        call = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}
        raw = http_request(server.port, server.token, call, os.path.realpath(home))
        if WINDOWS:
            client: Any = open(endpoint, "r+b", buffering=0)  # noqa: SIM115
            client.write(raw)
        else:
            client = unix_socket()
            client.connect(endpoint)
            client.sendall(raw)
        self.assertTrue(host.started.wait(20))
        client.close()
        for _ in range(100):
            if host.done:
                break
            threading.Event().wait(0.1)
        self.assertEqual(host.done, ["cancelled"])


class ListenerFailureTest(unittest.TestCase):
    def test_a_listener_that_cannot_open_is_none_and_logged(self) -> None:
        home = temp_home(self, "iat-local-")
        log = _Quiet()
        server = serve(self, home, OwnerHost(home))
        original = local.endpoint_for
        local.endpoint_for = lambda *_a, **_k: os.path.join(home, "missing", "deeper", "x" * 300)
        self.addCleanup(setattr, local, "endpoint_for", original)
        self.assertIsNone(open_local(front_of(server), home, 1, log))
        self.assertEqual(len(log.lines), 1)

    def test_the_constructor_names_the_listener_it_opened(self) -> None:
        home = temp_home(self, "iat-local-")
        server = serve(self, home, OwnerHost(home))
        endpoint = endpoint_of(self, home, 4802)
        listener = LocalListener(front_of(server), endpoint, _Quiet())
        self.addCleanup(listener.close)
        self.assertEqual(listener.endpoint, endpoint)


@unittest.skipUnless(WINDOWS, "named pipes are Windows only")
class PipeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self, "iat-pipe-")
        self.server = serve(self, self.home, OwnerHost(self.home))
        self.name = endpoint_of(self, self.home, 4803)

    def test_a_second_first_instance_of_the_same_pipe_name_is_refused(self) -> None:
        transport = local._PipeTransport(self.name)
        self.addCleanup(transport.close)
        with self.assertRaises(OSError):
            local._PipeTransport(self.name)

    def test_a_connection_names_the_process_that_opened_the_pipe(self) -> None:
        from ide_agent_tabs.shared.peer import pipe_peer

        transport = local._PipeTransport(self.name)
        self.addCleanup(transport.close)
        code = "import sys; f = open(sys.argv[1], 'r+b', buffering=0); print('up', flush=True); sys.stdin.read()"
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", code, self.name], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(child.wait, 10)
        assert child.stdin is not None and child.stdout is not None
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.stdin.close)
        connection = transport.accept()
        assert isinstance(connection, local._PipeConnection)
        self.addCleanup(connection.discard)
        self.assertEqual(child.stdout.readline().strip(), "up")
        found = pipe_peer(connection.handle)
        assert found is not None
        self.assertEqual(found.pid, child.pid)
        self.assertIsNotNone(found.start_ms)

    def test_closing_unblocks_a_pending_accept(self) -> None:
        listener = LocalListener(front_of(self.server), self.name, lambda _m: None)
        listener.start()
        listener.close()
        assert listener._thread is not None
        self.assertFalse(listener._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
