from __future__ import annotations

import contextlib
import os
import re
import socket
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, BinaryIO, Callable, NamedTuple, Protocol
from urllib.parse import quote

from ..home import agent_tabs_home
from ..jsjson import parse, stringify
from ..version import PACKAGE_VERSION
from .ancestry import kernel32
from .client import Probe, connect_loopback, ensure_server, server_command, verified_state
from .headers import HELPER_START_WAIT_MS, helper_headers, option_env
from .peer import PIPE_ENDED_ERRORS, LocalEndpoint, find_endpoint
from .state import DEFAULT_PORT, HEADER_CHALLENGE, PORT_OPTION_ENV, SERVER_LAUNCHER, SERVICE, new_token, parse_port, port_from_url

PARSE_ERROR = -32700
INTERNAL_ERROR = -32603
CONNECT_TIMEOUT_S = 5.0
HEALTH_TIMEOUT_S = 2.0
PIPE_BUSY_WAIT_S = 2.0
REQUEST_TIMEOUT_S = 300.0
MAX_CONCURRENT_REQUESTS = 32
_PIPE_BUSY = 231
_GENERIC_READ_WRITE = 0xC0000000
_OPEN_EXISTING = 3
_SECURITY_SQOS_PRESENT = 0x00100000
_SECURITY_ANONYMOUS = 0x0
_WRITE_CHUNK = 65536
_VERSION = re.compile(r"[0-9A-Za-z._-]{1,64}")
_HEADER_VALUE = re.compile(r"[\x21-\x7e]{1,1024}")
_CWD_HEADER = re.compile(r"[\x20-\x7e]{1,3072}")
CWD_ENV = "IDE_AGENT_TABS_CWD"
CWD_FROM_FLAG = "--cwd-from"
FALLBACK_FLAG = "--fallback"
FALLBACK_STDIO = "stdio"
OWNER_FLAG = "--owner"
OWNER_SELF = "self"
_MAX_HEAD_BYTES = 65536
_MAX_REPLY_BYTES = 32 * 1024 * 1024
_READ_CHUNK = 65536
# The server's front module imports the whole server, which would slow this process's start-up, so its key is repeated here.
_MODERN_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
Finder = Callable[[str, int], "LocalEndpoint | None"]


class Wire(Protocol):
    local: bool

    def read(self, size: int, /) -> bytes: ...

    def write(self, data: bytes, /) -> None: ...

    def cancel(self) -> None: ...

    def close(self) -> None: ...


class SocketWire:
    def __init__(self, sock: socket.socket, local: bool) -> None:
        sock.settimeout(None)
        self._sock = sock
        self.local = local

    def read(self, size: int, /) -> bytes:
        return self._sock.recv(size)

    def write(self, data: bytes, /) -> None:
        self._sock.sendall(data)

    # On Windows, shutdown does not wake a recv that another thread is blocked in; closing the socket does.
    def cancel(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        if sys.platform == "win32":
            self.close()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()


class PipeWire:
    local = True

    def __init__(self, handle: int) -> None:
        self._handle: int | None = handle
        self._cancelled = False
        self._lock = threading.Lock()

    def _live(self) -> int:
        handle = self._handle
        if handle is None or self._cancelled:
            raise OSError("the pipe is closed")
        return handle

    # The server disconnects a pipe instance after its reply, so a read past the reply fails with a broken-pipe error.
    # That error is the end of the stream.
    def read(self, size: int, /) -> bytes:
        assert sys.platform == "win32"
        import ctypes
        from ctypes import wintypes

        handle = self._live()
        buffer = ctypes.create_string_buffer(size)
        count = wintypes.DWORD()
        if kernel32().ReadFile(handle, buffer, size, ctypes.byref(count), None):
            return buffer.raw[: count.value]
        error = ctypes.get_last_error()
        if error in PIPE_ENDED_ERRORS:
            return b""
        raise ctypes.WinError(error)

    def write(self, data: bytes, /) -> None:
        assert sys.platform == "win32"
        import ctypes
        from ctypes import wintypes

        view = memoryview(data)
        while view:
            chunk = bytes(view[:_WRITE_CHUNK])
            count = wintypes.DWORD()
            if not kernel32().WriteFile(self._live(), chunk, len(chunk), ctypes.byref(count), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if count.value == 0:
                raise OSError("the pipe accepted no bytes")
            view = view[count.value :]

    # Closing a pipe handle while another thread waits in a read on it blocks on Windows, so cancel only ends the read.
    # The thread that owns the wire closes it.
    def cancel(self) -> None:
        assert sys.platform == "win32"
        self._cancelled = True
        handle = self._handle
        if handle is not None:
            kernel32().CancelIoEx(handle, None)

    def close(self) -> None:
        assert sys.platform == "win32"
        with self._lock:
            handle, self._handle = self._handle, None
        if handle is not None:
            kernel32().CloseHandle(handle)


def _open_pipe(endpoint: str, server_pid: int) -> Wire:
    assert sys.platform == "win32"
    import ctypes
    from ctypes import wintypes

    k32 = kernel32()
    invalid = int(ctypes.c_void_p(-1).value or 0)
    deadline = time.monotonic() + PIPE_BUSY_WAIT_S
    while True:
        # An anonymous impersonation level keeps a server that took the pipe name from acting as this user.
        handle = k32.CreateFileW(endpoint, _GENERIC_READ_WRITE, 0, None, _OPEN_EXISTING, _SECURITY_SQOS_PRESENT | _SECURITY_ANONYMOUS, None)
        if handle is not None and handle != invalid:
            break
        error = ctypes.get_last_error()
        if error != _PIPE_BUSY or time.monotonic() >= deadline:
            raise ctypes.WinError(error)
        time.sleep(0.01)
    owner = wintypes.ULONG()
    if not k32.GetNamedPipeServerProcessId(handle, ctypes.byref(owner)) or owner.value != server_pid:
        k32.CloseHandle(handle)
        raise OSError(f"the pipe belongs to process {owner.value}, not to server process {server_pid}")
    return PipeWire(int(handle))


def _open_unix(endpoint: str, timeout_s: float) -> Wire:
    assert sys.platform != "win32"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout_s)
        sock.connect(endpoint)
    except BaseException:
        sock.close()
        raise
    return SocketWire(sock, True)


def open_endpoint(endpoint: str, timeout_s: float, server_pid: int) -> Wire:
    return _open_pipe(endpoint, server_pid) if sys.platform == "win32" else _open_unix(endpoint, timeout_s)


def local_endpoint(home: str, port: int) -> LocalEndpoint | None:
    try:
        return find_endpoint(home, port)
    except Exception:  # noqa: BLE001 - an unreadable endpoint file leaves the loopback path to serve
        return None


def open_loopback(port: int, timeout_s: float) -> Wire:
    return SocketWire(connect_loopback(port, timeout_s), False)


def connect(home: str, port: int, timeout_s: float, local: bool = True, find: Finder = local_endpoint) -> Wire:
    found = find(home, port) if local else None
    if found is not None:
        try:
            return open_endpoint(found.endpoint, timeout_s, found.pid)
        except OSError as e:
            _log(f"local endpoint unavailable ({e}); using loopback")
    return open_loopback(port, timeout_s)


def _log(message: str) -> None:
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write(f"ide-agent-tabs-bridge: {message}\n")
        sys.stderr.flush()


class Answer(NamedTuple):
    status: int
    body: bytes


def read_answer(wire: Wire) -> Answer:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = wire.read(_READ_CHUNK)
        if not chunk:
            raise OSError("the server closed the connection before it replied")
        data += chunk
        if len(data) > _MAX_HEAD_BYTES and b"\r\n\r\n" not in data:
            raise OSError("the reply head is too long")
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status_line = lines[0].split(b" ")
    if len(status_line) < 2 or not status_line[0].startswith(b"HTTP/") or not status_line[1].isdigit():
        raise OSError("not an HTTP reply")
    length: int | None = None
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length" and value.strip().isdigit():
            length = int(value.strip())
    if length is not None and length > _MAX_REPLY_BYTES:
        raise OSError("the reply is too large")
    while length is None or len(body) < length:
        chunk = wire.read(_READ_CHUNK)
        if not chunk:
            if length is None:
                break
            raise OSError("the server closed the connection during the reply")
        body += chunk
        if len(body) > _MAX_REPLY_BYTES:
            raise OSError("the reply is too large")
    return Answer(int(status_line[1]), body if length is None else body[:length])


def http_request(method: str, route: str, port: int, headers: Mapping[str, str], body: bytes = b"") -> bytes:
    lines = [f"{method} {route} HTTP/1.1", f"Host: 127.0.0.1:{port}", "Connection: close", f"Content-Length: {len(body)}"]
    lines.extend(f"{name}: {value}" for name, value in headers.items())
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def health_is_ours(wire: Wire, home: str, port: int) -> bool:
    challenge = new_token()
    timer = threading.Timer(HEALTH_TIMEOUT_S, wire.cancel)
    timer.daemon = True
    timer.start()
    try:
        wire.write(http_request("GET", "/health", port, {HEADER_CHALLENGE: challenge}))
        answer = read_answer(wire)
        health = parse(answer.body.decode("utf-8"))
    except (OSError, ValueError):
        return False
    finally:
        timer.cancel()
        wire.close()
    if answer.status != 200 or not isinstance(health, dict) or health.get("service") != SERVICE or not isinstance(health.get("pid"), int):
        return False
    proof = health.pop("proof", "")
    return verified_state(home, port, Probe("ours", health, challenge, proof if isinstance(proof, str) else "")) is not None


class Transport:
    def __init__(self, home: str, port: int, find: Finder = local_endpoint) -> None:
        self._home = home
        self._port = port
        self._find = find
        self._local_allowed = True
        self._verified = False
        self._lock = threading.Lock()

    def forget(self) -> None:
        with self._lock:
            self._verified = False

    # The bearer token goes over the local endpoint only after that endpoint proved it can read this user's token;
    # a failed proof ends local use for this process.
    def open(self, token: str) -> Wire:
        wire = connect(self._home, self._port, CONNECT_TIMEOUT_S, self._local_allowed, self._find)
        if not wire.local:
            return wire
        with self._lock:
            verified = self._verified
        if verified:
            return wire
        if health_is_ours(wire, self._home, self._port):
            with self._lock:
                self._verified = True
            return connect(self._home, self._port, CONNECT_TIMEOUT_S, True, self._find)
        _log("the local endpoint gave no valid health proof; using loopback")
        with self._lock:
            self._local_allowed = False
        return open_loopback(self._port, CONNECT_TIMEOUT_S)


class Pending:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wire: Wire | None = None
        self.cancelled = False

    def attach(self, wire: Wire) -> bool:
        with self._lock:
            if self.cancelled:
                return False
            self._wire = wire
            return True

    def detach(self) -> None:
        with self._lock:
            self._wire = None

    def cancel(self) -> None:
        with self._lock:
            self.cancelled = True
            wire = self._wire
        if wire is not None:
            wire.cancel()


class Job(NamedTuple):
    body: bytes
    message: Any
    request_id: Any
    is_request: bool
    pending: Pending


def error_line(request_id: Any, code: int, message: str) -> bytes:
    return (stringify({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}) + "\n").encode("utf-8")


def _valid_id(value: Any) -> bool:
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _modern_version(message: Any) -> str | None:
    params = message.get("params") if isinstance(message, dict) else None
    meta = params.get("_meta") if isinstance(params, dict) else None
    return _safe_version(meta.get(_MODERN_VERSION_KEY) if isinstance(meta, dict) else None)


def _safe_version(value: Any) -> str | None:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else None


def _safe_header(value: str) -> str | None:
    return value if _HEADER_VALUE.fullmatch(value) else None


class Standalone(Protocol):
    def start(self, replay: Sequence[bytes]) -> None: ...

    def feed(self, line: bytes) -> None: ...

    def stop(self) -> None: ...


class _NotSent(Exception):
    def __init__(self, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.cause = cause


class Relay:
    def __init__(
        self,
        port: int,
        open_wire: Callable[[str], Wire],
        renew: Callable[[], str | None],
        write: Callable[[bytes], None],
        log: Callable[[str], None] = _log,
        standalone: Standalone | None = None,
    ) -> None:
        self._port = port
        self._open_wire = open_wire
        self._renew = renew
        self._write = write
        self._log = log
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._renew_lock = threading.Lock()
        self._headers: dict[str, str] = {}
        self._token: str | None = None
        self._version: str | None = None
        self._pending: dict[str, Pending] = {}
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        self._standalone = standalone
        self._gave_up = False
        self._diverted = False
        self._divert_lock = threading.Lock()
        self._greeting: dict[str, bytes] = {}

    def begin(self, headers: Mapping[str, str], token: str | None) -> None:
        self._headers = dict(headers)
        self._token = token
        self._gave_up = token is None and self._standalone is not None
        self._ready.set()

    def finish(self) -> None:
        if self._diverted and self._standalone is not None:
            self._standalone.stop()

    def receive(self, line: bytes) -> None:
        body = line.rstrip(b"\r\n")
        if not body.strip():
            return
        if self._diverted and self._standalone is not None:
            self._standalone.feed(body)
            return
        try:
            message = parse(body.decode("utf-8"))
        except (ValueError, RecursionError):
            self._write(error_line(None, PARSE_ERROR, "Parse error"))
            return
        if not isinstance(message, dict):
            self._spawn(Job(body, message, None, True, Pending()), None)
            return
        method = message.get("method")
        if not isinstance(method, str):
            self._log("ignored a message that has no method")
            return
        if method in ("initialize", "notifications/initialized"):
            self._greeting[method] = body
        if "id" not in message:
            if method == "notifications/cancelled":
                self._cancel(message.get("params"))
                return
            self._spawn(Job(body, message, None, False, Pending()), None)
            return
        request_id = message["id"]
        key = stringify(request_id) if _valid_id(request_id) else None
        job = Job(body, message, request_id if key is not None else None, True, Pending())
        self._spawn(job, key)

    def _cancel(self, params: Any) -> None:
        request_id = params.get("requestId") if isinstance(params, dict) else None
        if not _valid_id(request_id):
            return
        with self._lock:
            pending = self._pending.get(stringify(request_id))
        if pending is not None:
            pending.cancel()

    def _spawn(self, job: Job, key: str | None) -> None:
        self._slots.acquire()
        if key is not None:
            with self._lock:
                self._pending[key] = job.pending
        threading.Thread(target=self._run, args=(job, key), name="relay", daemon=True).start()

    def _run(self, job: Job, key: str | None) -> None:
        try:
            self._relay(job)
        except Exception as e:  # noqa: BLE001 - one failed request must not end the bridge
            self._log(f"request failed: {e!r}")
            self._fail(job, f"bridge error: {e}")
        finally:
            if key is not None:
                with self._lock:
                    if self._pending.get(key) is job.pending:
                        del self._pending[key]
            self._slots.release()

    def _fail(self, job: Job, message: str) -> None:
        if job.is_request and not job.pending.cancelled:
            self._write(error_line(job.request_id, INTERNAL_ERROR, message))

    def _unavailable(self, job: Job, message: str) -> None:
        standalone = self._standalone
        if standalone is None:
            self._fail(job, message)
            return
        with self._divert_lock:
            if not self._diverted:
                self._log(f"{message}; running the standalone server in this process")
                standalone.start([self._greeting[m] for m in ("initialize", "notifications/initialized") if m in self._greeting])
                self._diverted = True
        standalone.feed(job.body)

    def _renewed(self, stale: str | None) -> str | None:
        with self._renew_lock:
            if self._token is not None and self._token != stale:
                return self._token
            token = self._renew()
            if token is not None:
                self._token = token
            return token

    def _extra_headers(self, message: Any) -> dict[str, str]:
        method = message.get("method") if isinstance(message, dict) else None
        if method == "initialize":
            return {}
        modern = _modern_version(message)
        with self._lock:
            version = modern or self._version
        extra: dict[str, str] = {}
        if version is not None:
            extra["MCP-Protocol-Version"] = version
        safe_method = _safe_header(method) if isinstance(method, str) else None
        if modern is not None and safe_method is not None:
            extra["Mcp-Method"] = safe_method
            params = message.get("params")
            if method == "tools/call" and isinstance(params, dict) and isinstance(params.get("name"), str):
                name = _safe_header(quote(params["name"], safe=""))
                if name is not None:
                    extra["Mcp-Name"] = name
        return extra

    def _exchange(self, job: Job, token: str) -> Answer | None:
        try:
            wire = self._open_wire(token)
        except OSError as e:
            raise _NotSent(e) from e
        try:
            if not job.pending.attach(wire):
                return None
            headers = {**self._headers, **self._extra_headers(job.message)}
            headers["Authorization"] = f"Bearer {token}"
            headers["Accept"] = "application/json"
            headers["Content-Type"] = "application/json"
            timed_out = threading.Event()

            def expire() -> None:
                timed_out.set()
                wire.cancel()

            timer = threading.Timer(REQUEST_TIMEOUT_S, expire)
            timer.daemon = True
            timer.start()
            try:
                wire.write(http_request("POST", "/mcp", self._port, headers, job.body))
                return read_answer(wire)
            except (OSError, ValueError):
                if job.pending.cancelled:
                    return None
                if timed_out.is_set():
                    raise TimeoutError(f"the Agent Tabs server gave no reply within {REQUEST_TIMEOUT_S:g} s") from None
                raise
            finally:
                timer.cancel()
        finally:
            job.pending.detach()
            wire.close()

    def _relay(self, job: Job) -> None:
        self._ready.wait()
        token = self._token or (None if self._gave_up else self._renewed(None))
        retried = False
        while True:
            if token is None:
                self._unavailable(job, "the Agent Tabs server is not available")
                return
            try:
                answer = self._exchange(job, token)
            except _NotSent as e:
                fresh = None if retried else self._renewed(token)
                if fresh is None:
                    self._unavailable(job, f"cannot reach the Agent Tabs server: {e.cause}")
                    return
                retried, token = True, fresh
                continue
            if answer is None or job.pending.cancelled:
                return
            if answer.status == 403 and not retried and not _is_rpc(answer.body):
                fresh = self._renewed(token)
                if fresh is not None and fresh != token:
                    retried, token = True, fresh
                    continue
            self._finish(job, answer)
            return

    def _finish(self, job: Job, answer: Answer) -> None:
        if answer.status == 202:
            return
        if answer.status == 200:
            if not job.is_request:
                return
            reply = _rpc_reply(answer.body)
            if reply is None:
                self._fail(job, "the Agent Tabs server sent an empty or unreadable reply")
                return
            self._remember_version(job, reply[0])
            self._write(reply[1])
            return
        reply = _rpc_reply(answer.body)
        if reply is not None:
            self._write(reply[1])
            return
        self._fail(job, _status_message(answer))

    def _remember_version(self, job: Job, reply: dict[str, Any]) -> None:
        if not isinstance(job.message, dict) or job.message.get("method") != "initialize":
            return
        result = reply.get("result")
        version = _safe_version(result.get("protocolVersion") if isinstance(result, dict) else None)
        if version is not None:
            with self._lock:
                self._version = version


def _is_rpc(body: bytes) -> bool:
    return _rpc_reply(body) is not None


def _rpc_reply(body: bytes) -> tuple[dict[str, Any], bytes] | None:
    text = body.strip()
    try:
        data = parse(text.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or "jsonrpc" not in data:
        return None
    if b"\n" in text or b"\r" in text:
        return data, stringify(data).encode("utf-8") + b"\n"
    return data, text + b"\n"


def _status_message(answer: Answer) -> str:
    detail = ""
    try:
        data = parse(answer.body.decode("utf-8"))
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("error"), str):
        detail = f": {data['error']}"
    return f"the Agent Tabs server answered HTTP {answer.status}{detail}"


class Output:
    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()

    def write(self, line: bytes) -> None:
        with self._lock, contextlib.suppress(OSError, ValueError):
            self._stream.write(line)
            self._stream.flush()


def _port_from(env: Mapping[str, str]) -> int:
    return port_from_url(env.get("CLAUDE_CODE_MCP_SERVER_URL")) or parse_port(env.get(PORT_OPTION_ENV)) or DEFAULT_PORT


def _flag(argv: Sequence[str], name: str) -> str | None:
    named = [value for flag, value in zip(argv[::2], argv[1::2]) if flag == name]
    return named[-1] if named else None


def cwd_header_from(argv: Sequence[str], env: Mapping[str, str]) -> str | None:
    if _flag(argv, CWD_FROM_FLAG) != CWD_ENV:
        return None
    value = env.get(CWD_ENV)
    if value is None or _CWD_HEADER.fullmatch(value) is None or value.startswith("${"):
        return None
    return value


def fallback_from(argv: Sequence[str]) -> bool:
    return _flag(argv, FALLBACK_FLAG) == FALLBACK_STDIO


def owner_is_self(argv: Sequence[str]) -> bool:
    return _flag(argv, OWNER_FLAG) == OWNER_SELF


class StdioFallback:
    def __init__(self, argv: Sequence[str], write: Callable[[bytes], None]) -> None:
        self._argv = list(argv)
        self._write = write
        self._muted = False
        self._standalone: Any = None

    def write(self, data: bytes, /) -> None:
        if not self._muted:
            self._write(data)

    def flush(self) -> None:
        return None

    # The server module imports the whole tool layer, so only a bridge that takes the fallback loads it.
    def start(self, replay: Sequence[bytes]) -> None:
        from ..processes import utf8_stdio
        from ..stdio_server import Standalone as StdioStandalone

        os.environ.update(option_env(self._argv))
        utf8_stdio()
        standalone = StdioStandalone(agent_tabs_home(), self)
        self._muted = True
        try:
            for line in replay:
                standalone.server.receive_line(line)
        finally:
            self._muted = False
        standalone.arm()
        self._standalone = standalone

    def feed(self, line: bytes) -> None:
        self._standalone.server.receive_line(line)

    def stop(self) -> None:
        self._standalone.stopper.stop()


def _package_root() -> str:
    root = os.path.abspath(__file__)
    for _ in range(4):
        root = os.path.dirname(root)
    return root


def main(argv: Sequence[str], stdin: BinaryIO, stdout: BinaryIO) -> int:
    env = {**os.environ, **option_env(list(argv))}
    cwd_header = cwd_header_from(argv, env)
    port = _port_from(env)
    home = agent_tabs_home(env)
    root = _package_root()
    launcher = os.path.join(root, "launch", SERVER_LAUNCHER)
    transport = Transport(home, port)
    output = Output(stdout)

    def renew() -> str | None:
        transport.forget()
        ensured = ensure_server(server_command(launcher, port, home), port, home, PACKAGE_VERSION, HELPER_START_WAIT_MS, env)
        if ensured.problem is not None:
            _log(ensured.problem)
        return ensured.token

    relay = Relay(port, transport.open, renew, output.write, standalone=StdioFallback(argv, output.write) if fallback_from(argv) else None)

    def start() -> None:
        headers: dict[str, str] = {}
        try:
            headers = helper_headers(env, root, launcher=launcher, cwd_header=cwd_header, owner_self=owner_is_self(argv))
        except Exception as e:  # noqa: BLE001 - the relay then asks for the token on the first request
            _log(f"start-up failed: {e!r}")
        authorization = headers.pop("Authorization", "")
        token = authorization[len("Bearer ") :] if authorization.startswith("Bearer ") else None
        relay.begin(headers, token)

    threading.Thread(target=start, name="bridge-start", daemon=True).start()
    for line in iter(stdin.readline, b""):
        relay.receive(line)
    relay.finish()
    return 0
