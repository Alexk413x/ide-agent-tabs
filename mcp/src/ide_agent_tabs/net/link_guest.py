from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from typing import IO, Any

from ..version import PACKAGE_VERSION, compare_versions
from . import wsl
from .link_host import CALL_TIMEOUT_S, LINK_VERSION, LinkError

HELLO_TIMEOUT_S = 20.0
RELAY_EXIT_S = 4.0
RETRY_MIN_S = 5.0
RETRY_MAX_S = 60.0
NO_HOST_RETRY_S = 30.0
MAX_WORKERS = 8
MAX_LINE = 1024 * 1024

Ingress = Callable[..., "dict[str, Any]"]
Spawn = Callable[..., "subprocess.Popen[bytes]"]


class _Pending:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.message: dict[str, Any] | None = None


def relay_command(host: wsl.Host, label: str) -> list[str]:
    return [
        host.python,
        "-I",
        "-S",
        host.launcher,
        "net",
        "wsl",
        "relay",
        "--home",
        host.home_windows,
        "--guest",
        label,
        "--version",
        PACKAGE_VERSION,
    ]


class LinkClient:
    def __init__(
        self,
        home: str,
        ingress: Ingress,
        log: Callable[[str], None] = lambda _m: None,
        find_host: Callable[[], wsl.Host | None] = wsl.find_host,
        spawn: Spawn = subprocess.Popen,
        label: str | None = None,
        on_connect: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.home = home
        self.label = label or wsl.guest_label()
        self._ingress = ingress
        self._log = log
        self._find_host = find_host
        self._spawn = spawn
        self._on_connect = on_connect
        self._clock = clock
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._stdin: IO[bytes] | None = None
        self._pending: dict[int, _Pending] = {}
        self._next_id = 0
        self._workers = threading.BoundedSemaphore(MAX_WORKERS)
        self._connected = False
        self._host_version: str | None = None
        self._problem: str | None = "the link has not started"

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    def status(self) -> dict[str, Any]:
        with self._lock:
            process = self._process
            return {
                "role": "guest",
                "label": self.label,
                "connected": self._connected,
                "hostVersion": self._host_version,
                "relayPid": None if process is None else process.pid,
                "problem": None if self._connected else self._problem,
            }

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="agent-tabs-wsl-link", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._end_process()
        with self._lock:
            thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(3)

    def _end_process(self) -> None:
        with self._lock:
            process, self._process = self._process, None
            stdin, self._stdin = self._stdin, None
            self._connected = False
            pending = list(self._pending.values())
            self._pending.clear()
        for waiter in pending:
            waiter.done.set()
        if stdin is not None:
            with contextlib.suppress(OSError):
                stdin.close()
        if process is not None:
            # The relay tells the host goodbye when its input ends, so it gets a moment to exit by itself. A relay
            # that is killed first leaves the host holding the link for this label until its poll times out.
            try:
                process.wait(RELAY_EXIT_S)
            except (OSError, subprocess.SubprocessError):
                with contextlib.suppress(OSError):
                    process.terminate()
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    process.wait(2)

    def _note(self, problem: str) -> None:
        with self._lock:
            changed = problem != self._problem
            self._problem = problem
        if changed:
            self._log(f"net: WSL link: {problem}")

    def _run(self) -> None:
        delay = RETRY_MIN_S
        while not self._stop.is_set():
            host = self._find_host()
            if host is None or host.network == "off" or not host.link:
                self._note("the Windows host has no Agent Tabs network turned on, or its WSL link is off")
                self._stop.wait(NO_HOST_RETRY_S)
                continue
            if compare_versions(host.version, wsl.LINK_SINCE) < 0:
                self._note(f"the Windows host has Agent Tabs {host.version}; the WSL link needs {wsl.LINK_SINCE} or later there")
                self._stop.wait(NO_HOST_RETRY_S)
                continue
            started = self._clock()
            self._session(host)
            self._end_process()
            delay = RETRY_MIN_S if self._clock() - started > RETRY_MAX_S else min(RETRY_MAX_S, delay * 2)
            self._stop.wait(delay)

    def _session(self, host: wsl.Host) -> None:
        try:
            process = self._spawn(
                relay_command(host, self.label),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=os.path.dirname(host.python),
            )
        except OSError as error:
            self._note(f"the relay did not start: {error}")
            return
        if process.stdin is None or process.stdout is None:
            return
        with self._lock:
            self._process, self._stdin = process, process.stdin
        timer = threading.Timer(HELLO_TIMEOUT_S, self._hello_timeout, (process,))
        timer.daemon = True
        timer.start()
        try:
            for raw in process.stdout:
                if len(raw) > MAX_LINE:
                    break
                try:
                    message = json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._incoming(message)  # pyright: ignore[reportUnknownArgumentType]
        except OSError:
            pass
        finally:
            timer.cancel()
        if self.connected:
            self._note("the relay ended; it starts again shortly")

    def _hello_timeout(self, process: subprocess.Popen[bytes]) -> None:
        if not self.connected:
            self._note("the Windows host did not answer the link hello; it may run Agent Tabs older than 0.14.7")
            with contextlib.suppress(OSError):
                process.terminate()

    def _incoming(self, message: Mapping[str, Any]) -> None:
        kind = message.get("t")
        if kind == "hello":
            if message.get("link") != LINK_VERSION:
                self._note(f"the Windows host speaks another WSL link version ({message.get('link')})")
                return
            with self._lock:
                self._connected = True
                self._host_version = message.get("version") if isinstance(message.get("version"), str) else None
                self._problem = None
            self._log(f"net: WSL link: linked to the Windows host as {self.label}")
            if self._on_connect is not None:
                threading.Thread(target=self._on_connect, name="agent-tabs-wsl-link-connect", daemon=True).start()
        elif kind == "error":
            self._note(str(message.get("reason") or "the relay reported an error"))
        elif kind == "res":
            with self._lock:
                waiter = self._pending.pop(message.get("id"), None)  # pyright: ignore[reportArgumentType, reportCallIssue]
            if waiter is not None:
                waiter.message = dict(message)
                waiter.done.set()
        elif kind == "req":
            threading.Thread(target=self._serve, args=(dict(message),), name="agent-tabs-wsl-link-req", daemon=True).start()

    def _serve(self, message: dict[str, Any]) -> None:
        peer, rex_label = message.get("peer"), message.get("rex")
        through_host = (rex_label,) if isinstance(rex_label, str) else ()
        reply: dict[str, Any] = {"ok": False}
        with self._workers:
            if isinstance(peer, str):
                try:
                    reply = self._ingress(peer, message.get("request"), *through_host)
                except Exception as error:  # noqa: BLE001 - the host gets a refusal, never a missing reply
                    self._log(f"net: WSL link: a request from the host failed: {type(error).__name__}")
        self._write({"t": "res", "id": message.get("id"), "reply": reply})

    def _write(self, message: Mapping[str, Any]) -> bool:
        line = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            with self._lock:
                stdin = self._stdin
            if stdin is None:
                return False
            try:
                stdin.write(line)
                stdin.flush()
            except (OSError, ValueError):
                return False
        return True

    def call(self, op: str, args: Mapping[str, Any], timeout_s: float = CALL_TIMEOUT_S) -> dict[str, Any]:
        waiter = _Pending()
        with self._lock:
            if not self._connected:
                raise LinkError(self._problem or "the WSL link to the Windows host is down")
            self._next_id += 1
            call_id = self._next_id
            self._pending[call_id] = waiter
        if not self._write({"t": "req", "id": call_id, "op": op, "args": dict(args)}):
            with self._lock:
                self._pending.pop(call_id, None)
            raise LinkError("the WSL link to the Windows host is down")
        if not waiter.done.wait(timeout_s) or waiter.message is None:
            with self._lock:
                self._pending.pop(call_id, None)
            raise LinkError("the Windows host did not answer over the WSL link")
        body = waiter.message.get("body")
        if not isinstance(body, dict):
            raise LinkError("the Windows host sent a reply that is not valid")
        error = body.get("error")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if error is not None:
            raise LinkError(str(error))  # pyright: ignore[reportUnknownArgumentType]
        return body  # pyright: ignore[reportUnknownVariableType]
