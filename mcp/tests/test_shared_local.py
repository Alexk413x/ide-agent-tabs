from __future__ import annotations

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
from typing import Any, cast

from ide_agent_tabs.shared import bridge, local
from ide_agent_tabs.shared.bridge import open_endpoint
from ide_agent_tabs.shared.front import Front
from ide_agent_tabs.shared.host import Binding, BoundSession
from ide_agent_tabs.shared.local import LocalListener, open_local
from ide_agent_tabs.shared.peer import Peer, endpoint_for, read_endpoint
from ide_agent_tabs.shared.server import SharedServer
from ide_agent_tabs.shared.socket_owner import current_connection_pid
from ide_agent_tabs.shared.state import server_dir
from shared_support import serve
from store_host import Catalog
from support import SRC, temp_home

WINDOWS = sys.platform == "win32"
UNIX = not WINDOWS
HAS_START = sys.platform.startswith("linux") or sys.platform in ("win32", "darwin")
FILE_CREATE_PIPE_INSTANCE = 0x4

# Speaks one HTTP/1.1 request over the local endpoint, from a process of its own: argv is the endpoint and the raw request.
CLIENT = """
import socket, sys
endpoint, raw, src, pid = sys.argv[1], sys.argv[2].encode("latin-1"), sys.argv[3], int(sys.argv[4])
out = b""
if sys.platform == "win32":
    sys.path.insert(0, src)
    from ide_agent_tabs.shared.bridge import open_endpoint
    wire = open_endpoint(endpoint, 30.0, pid)
    wire.write(raw)
    while True:
        chunk = wire.read(65536)
        if not chunk:
            break
        out += chunk
else:
    s = socket.socket(socket.AF_UNIX)
    s.connect(endpoint)
    s.sendall(raw)
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        out += chunk
sys.stdout.buffer.write(out)
"""

# Connects a socket the caller passes in by number, reports it, and exits when its stdin closes.
CONNECT_AND_WAIT = """
import socket, sys
socket.socket(fileno=int(sys.argv[2])).connect(sys.argv[1])
print("up", flush=True)
sys.stdin.read()
"""


def pipe_home(test: unittest.TestCase, prefix: str = "iat-local-", transport: str | None = "pipe") -> str:
    home = temp_home(test, prefix)
    if transport is not None:
        with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"sharedTransport": transport}, f)
    return home


class _Owner:
    def __init__(self, host: OwnerHost) -> None:
        self.host = host

    @property
    def id(self) -> str:
        return "s-owner"

    def call(self, name: str, arguments: dict[str, Any], cancel: threading.Event, meta: Mapping[str, Any]) -> dict[str, Any]:
        self.host.calls += 1
        return {"content": [{"type": "text", "text": json.dumps({"owner": current_connection_pid()})}]}

    def end(self) -> None:
        return None

    def release(self) -> None:
        return None


class OwnerHost(Catalog):
    def __init__(self, home: str) -> None:
        super().__init__(home)
        self.calls = 0

    def bind(self, binding: Binding) -> BoundSession:
        return _Owner(self)

    def close(self) -> None:
        return None


def unix_socket() -> socket.socket:
    assert sys.platform != "win32"
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


def reply_to_a_refused_peer(path: str) -> bytes:
    with unix_socket() as s:
        s.settimeout(10)
        s.connect(path)
        # The listener may close before the request leaves: macOS then fails the send with ENOTCONN, Linux with EPIPE.
        try:
            s.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:1\r\n\r\n")
            return s.recv(100)
        except socket.timeout:
            raise
        except OSError:
            return b""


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
        wire = open_endpoint(endpoint, 30.0, os.getpid())
        try:
            wire.write(raw)
            out = b""
            while True:
                chunk = wire.read(65536)
                if not chunk:
                    return out
                out += chunk
        finally:
            wire.close()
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
        self.assertEqual(reply_to_a_refused_peer(self.path), b"")

    def test_a_peer_with_no_start_time_is_closed_before_a_byte_is_read(self) -> None:
        listener = open_local(self.front, self.home, self.port, self.log)
        assert listener is not None
        self.addCleanup(listener.close)
        listener.start()
        original = local.unix_peer
        local.unix_peer = lambda _sock: Peer(os.getpid(), None, None)
        self.addCleanup(setattr, local, "unix_peer", original)
        self.assertEqual(reply_to_a_refused_peer(self.path), b"")

    def test_an_accept_that_fails_is_logged_once_and_the_listener_keeps_serving(self) -> None:
        listener = open_local(self.front, self.home, self.port, self.log)
        assert listener is not None
        self.addCleanup(listener.close)
        transport = listener._transport
        assert isinstance(transport, local._UnixTransport)
        real = transport.sock

        class Flaky:
            failures = 3

            def accept(self) -> Any:
                if self.failures:
                    self.failures -= 1
                    raise RuntimeError("accept broke")
                return real.accept()

            def close(self) -> None:
                real.close()

        transport.sock = cast(Any, Flaky())
        original = local._RETRY_S
        local._RETRY_S = 0.01
        self.addCleanup(setattr, local, "_RETRY_S", original)
        listener.start()
        with unix_socket() as s:
            s.settimeout(10)
            s.connect(self.path)
            s.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:1\r\n\r\n")
            self.assertTrue(s.recv(100).startswith(b"HTTP/1.1"))
        self.assertEqual(sum("accept broke" in line for line in self.log.lines), 1)


class EndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = pipe_home(self)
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
        done = subprocess.run(
            [sys.executable, "-I", "-S", "-c", CLIENT, self.endpoint, raw, SRC, str(os.getpid())],
            capture_output=True,
            timeout=60,
            check=False,
        )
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

        home = pipe_home(self)
        host = BlockingHost(home)
        server = serve(self, home, host)
        endpoint = read_endpoint(home, server.port)
        if endpoint is None:
            self.skipTest("no local endpoint on this platform")
        call = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}
        raw = http_request(server.port, server.token, call, os.path.realpath(home))
        if WINDOWS:
            client: Any = open_endpoint(endpoint, 30.0, os.getpid())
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


class SettingTest(unittest.TestCase):
    def local_files(self, home: str) -> list[str]:
        folder = server_dir(home)
        return sorted(name for name in (os.listdir(folder) if os.path.isdir(folder) else []) if name.startswith(("s-", "local-")))

    def test_the_pipe_setting_opens_the_listener_and_writes_the_endpoint_file(self) -> None:
        home = pipe_home(self)
        server = serve(self, home, OwnerHost(home))
        if endpoint_for(home, server.port) is None:
            self.skipTest("no local endpoint on this platform")
        self.assertIsNotNone(server.local)
        self.assertIsNotNone(read_endpoint(home, server.port))

    def test_http_opens_nothing(self) -> None:
        home = pipe_home(self, transport="http")
        server = serve(self, home, OwnerHost(home))
        self.assertIsNone(server.local)
        self.assertEqual(self.local_files(home), [])
        self.assertIsNone(read_endpoint(home, server.port))
        endpoint = endpoint_for(home, server.port)
        if endpoint is not None:
            with self.assertRaises(OSError):
                converse(endpoint, b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:1\r\n\r\n")

    def test_no_setting_or_an_unknown_value_opens_the_listener(self) -> None:
        for transport in (None, "tcp", "PIPE"):
            with self.subTest(transport=transport):
                home = pipe_home(self, transport=transport)
                server = serve(self, home, OwnerHost(home))
                if endpoint_for(home, server.port) is None:
                    self.skipTest("no local endpoint on this platform")
                self.assertIsNotNone(server.local)
                self.assertIsNotNone(read_endpoint(home, server.port))

    def test_a_config_file_that_is_not_json_opens_the_listener(self) -> None:
        home = temp_home(self, "iat-local-")
        with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
            f.write('{"sharedTransport": "http",')
        server = serve(self, home, OwnerHost(home))
        if endpoint_for(home, server.port) is None:
            self.skipTest("no local endpoint on this platform")
        self.assertIsNotNone(server.local)

    def test_a_config_file_that_cannot_be_read_opens_the_listener(self) -> None:
        home = temp_home(self, "iat-local-")
        os.mkdir(os.path.join(home, "config.json"))
        server = serve(self, home, OwnerHost(home))
        if endpoint_for(home, server.port) is None:
            self.skipTest("no local endpoint on this platform")
        self.assertIsNotNone(server.local)

    def test_the_setting_is_read_when_the_server_claims_its_port(self) -> None:
        home = pipe_home(self, transport="http")
        server = serve(self, home, OwnerHost(home))
        with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"sharedTransport": "pipe"}, f)
        self.assertIsNone(server.local)
        self.assertEqual(self.local_files(home), [])


class GoneCallerTest(unittest.TestCase):
    def test_a_request_whose_caller_can_no_longer_be_named_gets_no_reply_and_runs_no_call(self) -> None:
        home = pipe_home(self)
        host = OwnerHost(home)
        server = serve(self, home, host)
        endpoint = read_endpoint(home, server.port)
        if endpoint is None:
            self.skipTest("no local endpoint on this platform")
        call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}
        raw = http_request(server.port, server.token, call, os.path.realpath(home), {"X-Agent-Tabs-Pid": str(os.getpid())})
        original = local.still
        local.still = lambda _peer: None
        self.addCleanup(setattr, local, "still", original)
        self.assertEqual(converse(endpoint, raw), b"")
        local.still = original
        self.assertEqual(host.calls, 0)
        status, _ = split_reply(
            converse(
                endpoint, http_request(server.port, server.token, {"jsonrpc": "2.0", "id": 6, "method": "ping"}, os.path.realpath(home))
            )
        )
        self.assertEqual(status, 200)


@unittest.skipUnless(UNIX and HAS_START, "this needs the kernel's peer pid on a Unix socket")
class DeadCallerTest(unittest.TestCase):
    def test_a_request_from_a_process_that_has_exited_runs_no_tool_call(self) -> None:
        home = pipe_home(self)
        host = OwnerHost(home)
        server = serve(self, home, host)
        endpoint = read_endpoint(home, server.port)
        if endpoint is None:
            self.skipTest("no local endpoint on this platform")
        named = threading.Event()
        original = local.unix_peer

        def watch(sock: socket.socket) -> Peer | None:
            found = original(sock)
            named.set()
            return found

        local.unix_peer = watch
        self.addCleanup(setattr, local, "unix_peer", original)
        client = unix_socket()
        self.addCleanup(client.close)
        client.settimeout(30)
        connector = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", CONNECT_AND_WAIT, endpoint, str(client.fileno())],
            pass_fds=[client.fileno()],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        assert connector.stdin is not None and connector.stdout is not None
        self.addCleanup(connector.stdout.close)
        self.assertEqual(connector.stdout.readline().strip(), b"up")
        self.assertTrue(named.wait(30), "the server did not accept the connection")
        connector.stdin.close()
        connector.wait(30)
        call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}
        client.sendall(http_request(server.port, server.token, call, os.path.realpath(home)))
        self.assertEqual(client.recv(65536), b"")
        self.assertEqual(host.calls, 0)
        ping = {"jsonrpc": "2.0", "id": 6, "method": "ping"}
        status, _ = split_reply(converse(endpoint, http_request(server.port, server.token, ping, os.path.realpath(home))))
        self.assertEqual(status, 200)
        self.assertEqual(host.calls, 0)


@unittest.skipUnless(WINDOWS, "named pipes are Windows only")
class PipePoolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self, "iat-pipe-")
        self.server = serve(self, self.home, OwnerHost(self.home))
        self.name = endpoint_of(self, self.home, 4803)

    def pool(self, size: int) -> local._PipePool:
        pool = local._PipePool(self.name, size)
        self.addCleanup(pool.close)
        return pool

    def test_a_second_first_instance_of_the_same_pipe_name_is_refused(self) -> None:
        self.pool(2)
        with self.assertRaises(OSError):
            local._PipePool(self.name, 2)

    def test_a_connection_names_the_process_that_opened_the_pipe(self) -> None:
        from ide_agent_tabs.shared.peer import pipe_peer

        pool = self.pool(1)
        code = "import sys; f = open(sys.argv[1], 'r+b', buffering=0); print('up', flush=True); sys.stdin.read()"
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", code, self.name], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(child.wait, 10)
        assert child.stdin is not None and child.stdout is not None
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.stdin.close)
        handle = pool._handles[0]
        self.assertTrue(local._kernel32().ConnectNamedPipe(handle, None) or ctypes_error() == local._ERROR_PIPE_CONNECTED)
        self.assertEqual(child.stdout.readline().strip(), "up")
        found = pipe_peer(handle)
        assert found is not None
        self.assertEqual(found.pid, child.pid)
        self.assertIsNotNone(found.start_ms)
        self.assertIsNotNone(found.start_raw)

    def test_an_outside_process_cannot_add_an_instance_to_the_live_pipe(self) -> None:
        self.pool(4)
        code = (
            "import ctypes, sys\n"
            "from ctypes import wintypes\n"
            "k = ctypes.WinDLL('kernel32', use_last_error=True)\n"
            "k.CreateNamedPipeW.restype = wintypes.HANDLE\n"
            "k.CreateNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,"
            " wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)\n"
            "for instances in (4, 5, 255):\n"
            "    h = k.CreateNamedPipeW(sys.argv[1], 0x3, 0x8, instances, 4096, 4096, 0, None)\n"
            "    print(h == ctypes.c_void_p(-1).value, ctypes.get_last_error())\n"
        )
        done = subprocess.run([sys.executable, "-I", "-S", "-c", code, self.name], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        rows = [line.split() for line in done.stdout.splitlines()]
        self.assertEqual([row[0] for row in rows], ["True", "True", "True"], done.stdout)

    def test_every_instance_carries_a_dacl_that_grants_the_user_no_create_instance_right(self) -> None:
        import re

        from ide_agent_tabs.net import private_files

        pool = self.pool(4)
        sid = private_files._user_sid()
        found = [pipe_dacl(handle) for handle in pool._handles]
        self.assertEqual(len(set(found)), 1, found)
        # Windows writes the built-in Administrator account (RID 500), which the CI runner uses, as LA.
        trustee = f"(?:{re.escape(sid)}|LA)" if sid.endswith("-500") else re.escape(sid)
        match = re.search(rf"\(A;;(0x[0-9a-fA-F]+);;;{trustee}\)", found[0])
        assert match is not None, found[0]
        mask = int(match.group(1), 16)
        self.assertEqual(mask & FILE_CREATE_PIPE_INSTANCE, 0, found[0])
        self.assertEqual(mask, 0x12019B)

    def test_a_listener_serves_many_requests_on_a_pool_that_never_grows(self) -> None:
        pool = self.pool(1)
        pool.start(front_of(self.server), lambda _m: None)
        raw = b"GET /health HTTP/1.1\r\nHost: 127.0.0.1:1\r\n\r\n"
        for _ in range(5):
            self.assertTrue(converse(self.name, raw).startswith(b"HTTP/1.1"))

    def test_the_pool_refuses_a_client_past_its_size(self) -> None:
        listener = LocalListener(front_of(self.server), self.name, lambda _m: None)
        self.addCleanup(listener.close)
        listener.start()
        original = bridge.PIPE_BUSY_WAIT_S
        bridge.PIPE_BUSY_WAIT_S = 0.2
        self.addCleanup(setattr, bridge, "PIPE_BUSY_WAIT_S", original)
        held = [open_endpoint(self.name, 5.0, os.getpid()) for _ in range(local.POOL_SIZE)]
        for wire in held:
            self.addCleanup(wire.close)
        with self.assertRaises(OSError) as refused:
            open_endpoint(self.name, 5.0, os.getpid())
        self.assertEqual(getattr(refused.exception, "winerror", None), 231)

    def test_closing_ends_every_instance_thread(self) -> None:
        pool = local._PipePool(self.name, 8)
        pool.start(front_of(self.server), lambda _m: None)
        threads = list(pool._threads.values())
        pool.close()
        self.assertFalse(any(thread.is_alive() for thread in threads))


def ctypes_error() -> int:
    assert sys.platform == "win32"
    import ctypes

    return ctypes.get_last_error()


def pipe_dacl(handle: int) -> str:
    assert sys.platform == "win32"
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.GetKernelObjectSecurity.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    )
    needed = wintypes.DWORD()
    adv.GetKernelObjectSecurity(handle, 0x4, None, 0, ctypes.byref(needed))
    buffer = ctypes.create_string_buffer(needed.value)
    if not adv.GetKernelObjectSecurity(handle, 0x4, buffer, needed.value, ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    text = ctypes.c_void_p()
    if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(buffer, 1, 0x4, ctypes.byref(text), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return ctypes.wstring_at(text.value or 0)


if __name__ == "__main__":
    unittest.main()
