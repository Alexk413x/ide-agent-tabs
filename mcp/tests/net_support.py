from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from unittest import mock

from ide_agent_tabs.net import ingress, wire
from ide_agent_tabs.net.certgen import CERT_FILE
from ide_agent_tabs.net.cli import Services
from ide_agent_tabs.net.cli import main as net_main
from ide_agent_tabs.net.client import local_device_id, peer_cert_path, peers_dir
from ide_agent_tabs.net.identity import der_from_pem
from ide_agent_tabs.net.listener import Listener, Options
from ide_agent_tabs.net.listener import log_file as listener_log_file
from ide_agent_tabs.net.policy import NetworkConfig, PeerGrant, Policy, load_policy, save_policy
from ide_agent_tabs.net.private_files import ensure_private_dir
from ide_agent_tabs.shared.state import HEADER_CHALLENGE, ServerState, ensure_token, health_proof, write_state

if TYPE_CHECKING:
    from typing_extensions import Self

OPENSSL = Path(r"C:\Program Files\Git\usr\bin\openssl.exe") if os.name == "nt" else Path(shutil.which("openssl") or "/nonexistent/openssl")
HAS_OPENSSL = OPENSSL.is_file()
LOOPBACK = "127.0.0.1"
TEST_NETWORK = "test-network"


def make_root(test: type[unittest.TestCase] | unittest.TestCase, prefix: str = "iat-net-") -> str:
    root = os.path.realpath(tempfile.mkdtemp(prefix=prefix))
    cleanup = test.addClassCleanup if isinstance(test, type) else test.addCleanup
    cleanup(shutil.rmtree, root, True)
    return root


def create_home(root: str, name: str) -> str:
    home = os.path.join(root, name)
    os.makedirs(home)
    services = Services(home=home, confirm=lambda _lines: True, notify=lambda _what: None, out=lambda _t: None, err=lambda _t: None)
    code = net_main(["lan", "setup", "--openssl", str(OPENSSL)], services)
    assert code == 0, f"lan setup failed with {code}"
    return home


def set_name(home: str, name: str) -> None:
    Path(home, "config.json").write_text(json.dumps({"network": {"deviceName": name}}), encoding="utf-8")


class HomesCase(unittest.TestCase):
    a: str
    b: str
    c: str
    home_names: tuple[str, ...] = ("a", "b", "c")
    named = False

    @classmethod
    def setUpClass(cls) -> None:
        root = make_root(cls)
        for name, device_name in zip(cls.home_names, ("alpha", "bravo", "charlie")):
            home = create_home(root, name)
            setattr(cls, name, home)
            if cls.named:
                set_name(home, device_name)


def device_of(home: str) -> str:
    identity = local_device_id(home)
    assert identity is not None
    return identity


def cert_of(home: str) -> Path:
    return Path(home) / "net" / "identity" / CERT_FILE


def reset_peers(home: str) -> None:
    shutil.rmtree(peers_dir(home), ignore_errors=True)
    for name in ("policy.json", "policy.json.lock"):
        try:
            os.remove(os.path.join(home, "net", name))
        except OSError:
            pass


def trust_peer(home: str, other: str, label: str, address: str = LOOPBACK) -> str:
    identity = device_of(other)
    ensure_private_dir(peers_dir(home))
    peer_cert_path(home, identity).write_text(cert_of(other).read_text(encoding="ascii"), encoding="ascii")
    policy = load_policy(home)
    peers = tuple(p for p in policy.peers if p.device_id != identity) + (PeerGrant(device_id=identity, label=label, address=address),)
    save_policy(home, Policy(peers, policy.generation))
    return identity


def forget_peer(home: str, identity: str) -> None:
    policy = load_policy(home)
    save_policy(home, Policy(tuple(p for p in policy.peers if p.device_id != identity), policy.generation))
    try:
        os.remove(peer_cert_path(home, identity))
    except OSError:
        pass


class Capture:
    def __init__(self) -> None:
        self.payloads: list[bytes] = []

    @property
    def frames(self) -> list[dict[str, Any]]:
        return [json.loads(payload) for payload in self.payloads]

    @property
    def kinds(self) -> list[str]:
        return [frame["t"] for frame in self.frames]


@contextlib.contextmanager
def captured_frames() -> Iterator[Capture]:
    capture = Capture()
    real = wire.write_frame

    def record(sock: socket.socket, payload: bytes) -> None:
        capture.payloads.append(payload)
        real(sock, payload)

    with mock.patch.object(wire, "write_frame", record):
        yield capture


class FakeIngress:
    def __init__(
        self,
        home: str,
        reply: Callable[[str, dict[str, Any]], Any] | None = None,
        *,
        health_pid: int | None = None,
        state_pid: int | None = None,
        serve_health: bool = True,
        health_version: str = "1",
        prove: bool = True,
    ) -> None:
        self.home = home
        self.seen: list[dict[str, Any]] = []
        self.token = ingress.ensure_ingress_token(home)
        # A fake that can't read the local token answers no challenge, like a program squatting on the port.
        local_token = ensure_token(home) if prove else None
        self.reply = reply or (lambda peer, request: wire.ok_reply(request["id"], {"peer": peer}))
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _send(self, status: int, payload: Any) -> None:
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/health" and serve_health:
                    pid = health_pid or os.getpid()
                    health: dict[str, Any] = {"service": "ide-agent-tabs", "pid": pid, "version": health_version, "port": outer.port}
                    challenge = self.headers.get(HEADER_CHALLENGE)
                    if local_token is not None and challenge is not None:
                        health["proof"] = health_proof(local_token, outer.port, pid, challenge)
                    self._send(200, health)
                else:
                    self._send(404, b"not here")

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.seen.append(
                    {
                        "path": self.path,
                        "host": self.headers.get("Host"),
                        "auth": self.headers.get("Authorization"),
                        "type": self.headers.get("Content-Type"),
                        "body": body,
                    }
                )
                if self.path != ingress.INGRESS_PATH or self.headers.get("Authorization") != f"Bearer {outer.token}":
                    self._send(403, {"error": "forbidden"})
                    return
                self._send(200, outer.reply(body["peer"], body["request"]))

        self.server = ThreadingHTTPServer((LOOPBACK, 0), Handler)
        self.port: int = self.server.server_address[1]
        write_state(home, ServerState(state_pid or os.getpid(), self.port, "1", "now", "0" * 64))
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(5)


class ListenerThread:
    def __init__(self, home: str, options: Options) -> None:
        self.home = home
        self.options = options
        self.ready = threading.Event()
        self.port = 0
        self.code: int | None = None
        options.ready = self._ready
        self.listener = Listener(home, options)
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _ready(self, port: int) -> None:
        self.port = port
        self.ready.set()

    def _run(self) -> None:
        self.code = self.listener.run()
        self.ready.set()

    def start(self, test: unittest.TestCase | None = None, *, must_run: bool = True) -> Self:
        self.thread.start()
        if test is not None:
            test.addCleanup(self.stop)
        assert self.ready.wait(20), "the listener did not start"
        if must_run:
            assert self.code is None, f"the listener refused to start with {self.code}"
        return self

    def stop(self) -> None:
        self.options.stop.set()
        self.thread.join(10)

    def log(self) -> str:
        path = listener_log_file(self.home)
        return Path(path).read_text(encoding="utf-8") if os.path.exists(path) else ""


class RunningListener(ListenerThread):
    def __init__(self, home: str, server_port: int, *, network_check: Callable[[str], bool | None] = lambda _bind: False) -> None:
        super().__init__(
            home,
            Options(
                config=NetworkConfig(network="lan", bind=LOOPBACK, port=0, allowed_networks=(TEST_NETWORK,)),
                bind_check=lambda _address: True,
                network_check=network_check,
                network_id=lambda _bind: TEST_NETWORK,
                server_port=server_port,
            ),
        )


def lock_recorded(home: str, address: str) -> bool:
    # Reads pairing.json without its file lock: a poll that takes the lock starves the writer it waits for.
    try:
        data = json.loads(Path(home, "net", "pairing.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    entry = data.get("addresses", {}).get(address)
    return entry is not None and entry.get("lockedUntil", 0) > 0


def pem_der(home: str) -> bytes:
    return der_from_pem(cert_of(home).read_text(encoding="ascii"))
