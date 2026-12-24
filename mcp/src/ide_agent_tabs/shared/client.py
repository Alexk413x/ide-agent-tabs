from __future__ import annotations

import functools
import os
import socket
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from ..jsjson import is_number, js_ordered, parse, stringify
from ..liveness import pid_alive
from ..version import compare_versions
from .state import HEADER_CHALLENGE, PROOF_SINCE, SERVICE, ServerState, new_token, proof_matches, read_state, read_token

HEALTH_TIMEOUT_MS = 1_000
POLL_S = 0.05
STOP_WAIT_MS = 5_000
START_WAIT_MS = 3_000
_SIO_TCP_INITIAL_RTO = 0x98000011
_RTO_UNSPECIFIED_RTT = 0xFFFF
_RTO_NO_SYN_RETRANSMISSIONS = 0xFE


class Reply(NamedTuple):
    status: int
    body: str


# challenge is the random value this probe sent, and proof the server's answer to it, kept out of health.
class Probe(NamedTuple):
    kind: str
    health: dict[str, Any] | None = None
    challenge: str = ""
    proof: str = ""


@functools.cache
def _wsa_ioctl() -> Any:
    assert sys.platform == "win32"
    import ctypes
    from ctypes import wintypes

    ws2 = ctypes.WinDLL("ws2_32", use_last_error=True)
    ws2.WSAIoctl.argtypes = (
        ctypes.c_size_t,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    ws2.WSAIoctl.restype = ctypes.c_int
    return ws2.WSAIoctl


# Windows retries a refused SYN for about two seconds, so a probe of a free port would time out and read as
# "another program" instead of "free".
def _no_syn_retries(sock: socket.socket) -> None:
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class Rto(ctypes.Structure):
        _fields_ = (("Rtt", ctypes.c_ushort), ("MaxSynRetransmissions", ctypes.c_ubyte))

    params = Rto(_RTO_UNSPECIFIED_RTT, _RTO_NO_SYN_RETRANSMISSIONS)
    returned = wintypes.DWORD()
    _wsa_ioctl()(
        sock.fileno(), _SIO_TCP_INITIAL_RTO, ctypes.byref(params), ctypes.sizeof(params), None, 0, ctypes.byref(returned), None, None
    )


def connect_loopback(port: int, timeout_s: float) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _no_syn_retries(sock)
        sock.settimeout(timeout_s)
        sock.connect(("127.0.0.1", port))
    except BaseException:
        sock.close()
        raise
    return sock


def _read_reply(sock: socket.socket) -> Reply:
    data = b""
    head_end = -1
    length: int | None = None
    while True:
        if head_end == -1:
            head_end = data.find(b"\r\n\r\n")
            if head_end != -1:
                for line in data[:head_end].split(b"\r\n")[1:]:
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length" and value.strip().isdigit():
                        length = int(value.strip())
        if head_end != -1 and length is not None and len(data) >= head_end + 4 + length:
            break
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    status_line = data.split(b"\r\n", 1)[0].split(b" ")
    if head_end == -1 or len(status_line) < 2 or not status_line[0].startswith(b"HTTP/") or not status_line[1].isdigit():
        raise OSError("not an HTTP reply")
    body = data[head_end + 4 :]
    return Reply(int(status_line[1]), (body if length is None else body[:length]).decode("utf-8", "replace"))


# http.client pulls in the email package and ssl, which doubles the headers helper's start-up; these requests
# go only to loopback servers that answer with a Content-Length.
def request(
    port: int,
    method: str,
    route: str,
    token: str | None = None,
    timeout_ms: float = HEALTH_TIMEOUT_MS,
    payload: str = "",
    headers: Mapping[str, str] | None = None,
) -> Reply | None:
    timeout_s = timeout_ms / 1000
    body = payload.encode("utf-8")
    lines = [f"{method} {route} HTTP/1.1", f"Host: 127.0.0.1:{port}", f"Content-Length: {len(body)}", "Connection: close"]
    if token:
        lines.append(f"Authorization: Bearer {token}")
    lines.extend(f"{name}: {value}" for name, value in (headers or {}).items())
    if payload != "":
        lines.append("Content-Type: application/json")
    try:
        sock = connect_loopback(port, timeout_s)
    except ConnectionRefusedError:
        return None
    except OSError:
        return Reply(0, "")
    try:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
        return _read_reply(sock)
    except OSError:
        return Reply(0, "")
    finally:
        sock.close()


def probe(port: int, timeout_ms: float = HEALTH_TIMEOUT_MS) -> Probe:
    challenge = new_token()
    reply = request(port, "GET", "/health", None, timeout_ms, headers={HEADER_CHALLENGE: challenge})
    if reply is None:
        return Probe("free")
    try:
        health = parse(reply.body)
    except ValueError:
        return Probe("other")
    if (
        reply.status == 200
        and isinstance(health, dict)
        and health.get("service") == SERVICE
        and is_number(health.get("pid"))
        and isinstance(health.get("version"), str)
    ):
        proof = health.pop("proof", "")
        return Probe("ours", js_ordered(health), challenge, proof if isinstance(proof, str) else "")
    return Probe("other")


def answers_health(port: int, timeout_ms: float = HEALTH_TIMEOUT_MS) -> bool:
    return probe(port, timeout_ms).kind == "ours"


def _matching_state(home: str, port: int, health: dict[str, Any]) -> ServerState | None:
    state = read_state(home, port)
    if state is None or state.pid != health.get("pid") or health.get("port") != port or isinstance(health.get("port"), bool):
        return None
    return state


# Any local process can bind the port once the server is gone and answer /health with the pid in the state file,
# so a holder counts as this user's server only when it also answers this probe's challenge with the proof that
# needs the token. Only such a server gets the token.
def verified_state(home: str, port: int, found: Probe) -> ServerState | None:
    if found.kind != "ours" or found.health is None:
        return None
    state = _matching_state(home, port, found.health)
    token = read_token(home)
    if state is None or token is None or state.pid != int(state.pid):
        return None
    return state if proof_matches(token, port, int(state.pid), found.challenge, found.proof) else None


# A server older than the proof answers no challenge, so to replace or stop one after an update its pid and port
# matching the state file must do. It gets only that file's shutdown token, which stops only the server that wrote
# the file and is no key to anything else, so a program squatting on the port gains nothing from it.
def stoppable_state(home: str, port: int, found: Probe) -> ServerState | None:
    proven = verified_state(home, port, found)
    if proven is not None or found.kind != "ours" or found.health is None or found.proof:
        return proven
    if compare_versions(str(found.health.get("version")), PROOF_SINCE) >= 0:
        return None
    return _matching_state(home, port, found.health)


def running_servers(home: str, first: Sequence[int] = ()) -> list[tuple[int, str]]:
    from .state import server_dir

    ports = [port for port in first if port]
    try:
        names = sorted(os.listdir(server_dir(home)))
    except OSError:
        names = []
    for name in names:
        digits = name[len("state-") : -len(".json")] if name.startswith("state-") and name.endswith(".json") else ""
        if digits.isdigit() and int(digits) not in ports:
            ports.append(int(digits))
    found: list[tuple[int, str]] = []
    for port in dict.fromkeys(ports):
        probed = probe(port)
        token = verified_token(home, port, probed)
        if token is not None:
            found.append((port, token))
    return found


def stop_server(home: str, port: int, wait_ms: float = STOP_WAIT_MS) -> dict[str, Any]:
    found = probe(port)
    if found.kind == "free":
        return {"stopped": False, "problem": f"nothing listens on port {port}"}
    if found.kind == "other" or found.health is None:
        return {"stopped": False, "problem": f"port {port} belongs to another program"}
    state = stoppable_state(home, port, found)
    if state is None:
        return {"stopped": False, "pid": found.health.get("pid"), "problem": f"the server on port {port} matches no state file in {home}"}
    reply = request(port, "POST", "/shutdown", state.shutdown_token)
    if reply is None or reply.status != 200:
        status = "none" if reply is None else str(reply.status)
        return {"stopped": False, "pid": state.pid, "problem": f"the server refused to stop (status {status})"}
    deadline = time.monotonic() + wait_ms / 1000
    while time.monotonic() < deadline:
        if probe(port).kind == "free":
            return {"stopped": True, "pid": state.pid}
        time.sleep(POLL_S)
    return {"stopped": False, "pid": state.pid, "problem": f"the server still listens on port {port} after {wait_ms / 1000:g} s"}


def verified_token(home: str, port: int, found: Probe) -> str | None:
    return None if verified_state(home, port, found) is None else read_token(home)


def server_command(launcher: str, port: int, python: str | None = None) -> list[str]:
    return [python or sys.executable, "-I", "-S", launcher, "--port", str(port)]


def start_server(command: Sequence[str], home: str, env: Mapping[str, str] | None = None) -> int | None:
    from ..processes import spawn_detached, terminal_environment

    child_env = terminal_environment(os.environ if env is None else env)
    child_env["IDE_AGENT_TABS_HOME"] = home
    # The helper runs in the plugin's versioned folder; a server left in it would keep Windows from removing
    # that folder when the plugin updates.
    cwd = os.path.expanduser("~")
    try:
        child = spawn_detached(command, child_env, cwd)
    except OSError:
        return None
    if sys.platform != "win32":
        # On POSIX a server that exits while its starter still runs stays a zombie until the starter reaps it,
        # and pid_alive counts a zombie as running.
        threading.Thread(target=child.wait, daemon=True).start()
    return child.pid


# The server connects to other machines, so a starter whose Python lacks TLS 1.3, as Apple's does, hands it to the
# listener's.
def server_python(home: str) -> str:
    try:
        from ..net import tls

        if tls.runtime_problem() is None:
            return sys.executable
        from ..net.listener import tls_python

        return tls_python(home) or sys.executable
    except ImportError:
        return sys.executable


class Ensured(NamedTuple):
    started: bool
    health: dict[str, Any] | None = None
    token: str | None = None
    problem: str | None = None


# Claude Code caches a 403 as "needs auth" and stops connecting, so no caller sends a request without the
# token: each one waits for a server it can verify, starting one when nothing listens.
def ensure_server(
    command: Sequence[str],
    port: int,
    home: str,
    version: str,
    wait_ms: float = START_WAIT_MS,
    env: Mapping[str, str] | None = None,
) -> Ensured:
    deadline = time.monotonic() + wait_ms / 1000
    started = False
    child: int | None = None
    spare: Sequence[str] | None = None
    while True:
        found = probe(port)
        other = found.kind == "other" or found.health is None and found.kind == "ours"
        # A server handing the port to the one this caller started can reset a probe; only a holder seen before
        # any start counts as another program.
        if other and not started:
            return Ensured(started, problem=f"port {port} belongs to another program; set the Agent Tabs server_port option to a free port")
        health = None if other else found.health
        stale = health is not None and compare_versions(str(health.get("version")), version) < 0
        if health is not None and not stale:
            token = verified_token(home, port, found)
            if token is not None:
                return Ensured(started, health, token)
        if not started and (found.kind == "free" or stale):
            python = server_python(home) if command[0] == sys.executable else command[0]
            spare = None if python == command[0] else command
            child = start_server([python, *command[1:]], home, env)
            started = True
        # The other Python can be broken; the caller's own still serves this machine.
        elif spare is not None and (found.kind == "free" or stale) and (child is None or not pid_alive(child)):
            start_server(spare, home, env)
            spare = None
        if time.monotonic() >= deadline:
            if health is not None:
                token = verified_token(home, port, found)
                if token is not None:
                    return Ensured(started, health, token)
                return Ensured(
                    started,
                    health,
                    problem=(
                        f"the Agent Tabs server on port {port} (pid {health.get('pid')}) matches no state file in {home} "
                        "or gives no proof that it is this user's server"
                    ),
                )
            return Ensured(started, problem=f"the Agent Tabs server did not start on port {port} within {wait_ms / 1000:g} s")
        time.sleep(POLL_S)


def ask_to_stop(port: int, shutdown_token: str) -> bool:
    reply = request(port, "POST", "/shutdown", shutdown_token)
    return reply is not None and reply.status == 200


def notify_end(home: str, port: int, pid: int) -> bool:
    found = probe(port)
    if found.kind != "ours" or found.health is None:
        return False
    token = verified_token(home, port, found)
    if token is None:
        return False
    reply = request(port, "POST", "/end", token, HEALTH_TIMEOUT_MS, stringify({"pid": pid}))
    return reply is not None and reply.status == 200
