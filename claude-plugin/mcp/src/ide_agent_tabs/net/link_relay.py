from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

from ..server_copy import read_port
from ..shared.client import ensure_server, probe, request, running_servers, server_command, verified_token
from ..shared.state import DEFAULT_PORT, SERVER_LAUNCHER
from ..version import PACKAGE_VERSION
from .link_host import LINK_VERSION, POLL_WAIT_S

LINK_PATH = "/net/link"
SERVER_WAIT_MS = 10_000
POLL_TIMEOUT_MS = (POLL_WAIT_S + 10) * 1000
CALL_TIMEOUT_MS = 130_000
BYE_TIMEOUT_MS = 2_000
RETRY_S = 1.0
GIVE_UP_S = 60.0

Post = Callable[[str, Mapping[str, Any], float], "dict[str, Any] | None"]


def _server_launcher() -> str:
    return str(Path(__file__).resolve().parents[3] / "launch" / SERVER_LAUNCHER)


class HostServer:
    def __init__(self, home: str, port: int) -> None:
        self.home = home
        self.port = port
        self._lock = threading.Lock()
        self._token: str | None = None

    def _find_token(self) -> str | None:
        running = running_servers(self.home, [self.port])
        if running and running[0][0] != self.port:
            self.port = running[0][0]
        launcher = _server_launcher()
        if os.path.isfile(launcher):
            # As the headers helper does, this replaces a server older than this install and starts one when none runs.
            return ensure_server(server_command(launcher, self.port), self.port, self.home, PACKAGE_VERSION, SERVER_WAIT_MS).token
        found = probe(self.port)
        return verified_token(self.home, self.port, found)

    def post(self, _path: str, payload: Mapping[str, Any], timeout_ms: float) -> dict[str, Any] | None:
        with self._lock:
            token = self._token
        if token is None:
            token = self._find_token()
            with self._lock:
                self._token = token
        if token is None:
            return None
        reply = request(self.port, "POST", LINK_PATH, token, timeout_ms, json.dumps(payload, separators=(",", ":")))
        if reply is None or reply.status != 200:
            # A restarted server keeps the token; another program on the port must never receive it again.
            with self._lock:
                self._token = None
            return {"error": "host-older"} if reply is not None and reply.status == 404 else None
        try:
            body = json.loads(reply.body)
        except ValueError:
            return None
        return body if isinstance(body, dict) else None  # pyright: ignore[reportUnknownVariableType]


class Relay:
    def __init__(
        self,
        guest: str,
        version: str,
        post: Post,
        source: IO[bytes],
        sink: IO[bytes],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        end: Callable[[int], object] = os._exit,
    ) -> None:
        self.guest = guest
        self.version = version
        self.session = secrets.token_hex(8)
        self._post = post
        self._source = source
        self._sink = sink
        self._clock = clock
        self._sleep = sleep
        self._end = end
        self._write_lock = threading.Lock()
        self._stop = threading.Event()

    def _write(self, message: Mapping[str, Any]) -> None:
        line = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                self._sink.write(line)
                self._sink.flush()
            except (OSError, ValueError):
                self._stop.set()

    def _hello(self) -> bool:
        payload = {"op": "hello", "guest": self.guest, "session": self.session, "version": self.version, "link": LINK_VERSION}
        reply = self._post(LINK_PATH, payload, CALL_TIMEOUT_MS)
        if reply is None:
            self._write({"t": "error", "reason": "the Agent Tabs server on the Windows host did not answer"})
            return False
        if reply.get("error") == "host-older":
            self._write({"t": "error", "reason": "the Windows host runs an Agent Tabs server older than 0.14.7; update the plugin there"})
            return False
        if reply.get("ok") is not True:
            self._write({"t": "error", "reason": str(reply.get("error") or "the Windows host refused the link")})
            return False
        return True

    def _poll(self) -> None:
        failing_since: float | None = None
        while not self._stop.is_set():
            reply = self._post(
                LINK_PATH, {"op": "poll", "guest": self.guest, "session": self.session, "wait": POLL_WAIT_S}, POLL_TIMEOUT_MS
            )
            requests = None if reply is None else reply.get("requests")
            if reply is not None and reply.get("gone") is True:
                break
            if not isinstance(requests, list):
                # A host server that restarted has no record of this guest until the next hello.
                now = self._clock()
                failing_since = now if failing_since is None else failing_since
                if now - failing_since > GIVE_UP_S:
                    break
                self._sleep(RETRY_S)
                self._hello_quietly()
                continue
            failing_since = None
            for item in requests:  # pyright: ignore[reportUnknownVariableType]
                if isinstance(item, dict):
                    self._write({"t": "req", "id": item.get("id"), "peer": item.get("peer"), "request": item.get("request")})  # pyright: ignore[reportUnknownMemberType]
        self._stop.set()
        # The main thread blocks reading the guest's pipe, so only ending the process makes the guest see end of file
        # and start a new relay.
        self._end(0)

    def _hello_quietly(self) -> None:
        payload = {"op": "hello", "guest": self.guest, "session": self.session, "version": self.version, "link": LINK_VERSION}
        self._post(LINK_PATH, payload, CALL_TIMEOUT_MS)

    def _call(self, message: Mapping[str, Any]) -> None:
        args = message.get("args")
        payload = {**(args if isinstance(args, dict) else {}), "op": message.get("op"), "guest": self.guest, "session": self.session}
        reply = self._post(LINK_PATH, payload, CALL_TIMEOUT_MS)
        self._write(
            {"t": "res", "id": message.get("id"), "body": reply if reply is not None else {"error": "the Windows host did not answer"}}
        )

    def _answer(self, message: Mapping[str, Any]) -> None:
        payload = {"op": "reply", "guest": self.guest, "session": self.session, "id": message.get("id"), "reply": message.get("reply")}
        self._post(LINK_PATH, payload, CALL_TIMEOUT_MS)

    def run(self) -> int:
        if not self._hello():
            return 1
        self._write({"t": "hello", "link": LINK_VERSION, "version": PACKAGE_VERSION})
        threading.Thread(target=self._poll, name="agent-tabs-wsl-relay-poll", daemon=True).start()
        for raw in self._source:
            if self._stop.is_set():
                break
            try:
                message = json.loads(raw.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            target = self._call if message.get("t") == "req" else self._answer if message.get("t") == "res" else None  # pyright: ignore[reportUnknownMemberType]
            if target is not None:
                threading.Thread(target=target, args=(message,), name="agent-tabs-wsl-relay-call", daemon=True).start()
        self._stop.set()
        self._post(LINK_PATH, {"op": "bye", "guest": self.guest, "session": self.session}, BYE_TIMEOUT_MS)
        return 0


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent-tabs net wsl relay", add_help=False)
    parser.add_argument("--home", required=True)
    parser.add_argument("--guest", required=True)
    parser.add_argument("--version", default="")
    options = parser.parse_args(list(argv))
    home = os.path.abspath(options.home)
    port = read_port(home) or DEFAULT_PORT
    server = HostServer(home, port)
    return Relay(options.guest, options.version, server.post, sys.stdin.buffer, sys.stdout.buffer).run()
