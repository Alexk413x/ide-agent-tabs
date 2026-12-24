from __future__ import annotations

import contextlib
import os
import signal
import socket
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, Callable, cast

from ..clock import now_iso
from ..files import ensure_private_dir, read_text_if_exists
from ..home import agent_tabs_home
from ..liveness import pid_alive
from ..net.wsl import keep_interop
from ..server_copy import copy_root, own_build, write_copilot_bridge_config, write_copilot_config, write_port
from ..version import PACKAGE_VERSION
from .ancestry import Lookup, process_lookup
from .front import Front, FrontDeps
from .handover import HANDOVER_MS, claim_port
from .host import ToolHost
from .hub import Hub, every
from .local import LocalListener, open_local
from .peer import remove_endpoint, write_endpoint
from .socket_owner import socket_owner as find_socket_owner
from .state import (
    DEFAULT_PORT,
    PORT_OPTION_ENV,
    SERVICE,
    ServerState,
    ensure_token,
    new_token,
    parse_port,
    read_state,
    remove_state,
    server_dir,
    write_state,
)

IDLE_EXIT_MS = 8 * 60 * 60 * 1000
IDLE_CHECK_S = 60.0
STATE_CHECK_S = 2.0
LOG_LIMIT_BYTES = 1024 * 1024
# Repeated from profiles, which this module imports only inside functions to keep its own import light.
CONFIG_FILE = "config.json"
SHARED_TRANSPORT_KEY = "sharedTransport"


def port_of(args: Sequence[str], env: Mapping[str, str]) -> int:
    at = list(args).index("--port") if "--port" in args else -1
    given = parse_port(args[at + 1]) if 0 <= at < len(args) - 1 else None
    return given or parse_port(env.get(PORT_OPTION_ENV)) or DEFAULT_PORT


class Logger:
    def __init__(self, file: str) -> None:
        self.file = file
        self._lock = threading.Lock()

    def __call__(self, message: str) -> None:
        line = f"{now_iso()} {os.getpid()} {message}\n"
        with self._lock, contextlib.suppress(OSError):
            if os.path.exists(self.file) and os.path.getsize(self.file) > LOG_LIMIT_BYTES:
                with open(self.file, "w", encoding="utf-8"):
                    pass
            fd = os.open(self.file, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "ab") as f:
                f.write(line.encode("utf-8", "replace"))


def _own_build() -> str | None:
    try:
        return own_build()
    except OSError:
        return None


class SharedServer:
    def __init__(
        self,
        home: str,
        port: int,
        host: ToolHost,
        version: str = PACKAGE_VERSION,
        log: Callable[[str], None] | None = None,
        now: Callable[[], float] = time.monotonic,
        alive: Callable[[int], bool] | None = None,
        process_info: Callable[[], Lookup] | None = None,
        build: str | None = None,
        socket_owner: Callable[[socket.socket, Sequence[int]], int | None] = find_socket_owner,
    ) -> None:
        self.home = home
        self.socket_owner = socket_owner
        self.port = port
        self.host = host
        self.version = version
        self.build = build if build is not None or version != PACKAGE_VERSION else _own_build()
        self.log = log or Logger(os.path.join(server_dir(home), f"server-{port}.log"))
        self.now = now
        self.pid = os.getpid()
        self.started_at = now_iso()
        self.last_request = now()
        self.token = ensure_token(home)
        self.shutdown_token = new_token()
        self.hub = Hub(
            host,
            alive=alive or pid_alive,
            log=self.log,
            prepare=shared_store_mode,
            tab_owner=lambda tab: tab_owner(home, tab),
            now=now,
            process_info=process_info or process_lookup,
        )
        self.front: Front | None = None
        self.local: LocalListener | None = None
        self.stopped = threading.Event()
        self._stopping = threading.Lock()
        self._stop_started = False
        self._serving = False
        self._timers = threading.Event()
        self._poller: Any = None
        self._net_closed = False
        self._poller_lock = threading.Lock()
        self.rex_inbox: Any = None
        use_port = getattr(host, "use_port", None)
        if use_port is not None:
            use_port(port)

    def health(self) -> dict[str, Any]:
        from ..net import tls

        health: dict[str, Any] = {
            "service": SERVICE,
            "version": self.version,
            "pid": self.pid,
            "port": self.port,
            "sessions": self.hub.size,
            "startedAt": self.started_at,
        }
        if self.build is not None:
            health["build"] = self.build
        if tls.runtime_problem() is not None:
            health["netTls"] = False
        return health

    def touch(self) -> None:
        self.last_request = self.now()

    def deps(self) -> FrontDeps:
        return FrontDeps(
            port=self.port,
            token=self.token,
            shutdown_token=self.shutdown_token,
            server_info={"name": SERVICE, "version": self.version},
            health=self.health,
            tools=self.host.tools_for,
            instructions=self.host.instructions,
            call=self.hub.call,
            end=self.hub.end_pid,
            on_request=self.touch,
            on_shutdown=lambda: self.stop_soon("asked to stop"),
            net_ingress=getattr(self.host, "net_ingress", None),
            net_link=getattr(self.host, "net_link", None),
            ingress_token=lambda: ingress_token(self.home),
            socket_owner=self.socket_owner,
        )

    def claim(self, wait_ms: float = HANDOVER_MS) -> bool:
        sock = claim_port(self.port, self.home, self.version, self.log, wait_ms)
        if sock is None:
            return False
        self.front = Front(sock, self.deps())
        write_state(self.home, ServerState(self.pid, self.port, self.version, self.started_at, self.shutdown_token))
        with contextlib.suppress(OSError):
            ensure_private_dir(copy_root(self.home))
            write_port(self.home, self.port)
            write_copilot_config(self.home, self.port, self.token)
        with contextlib.suppress(OSError):
            write_copilot_bridge_config(self.home, self.port)
        self.log(f"{SERVICE} {self.version} serving http://127.0.0.1:{self.port}/mcp for {self.home}")
        self.start_local()
        return True

    def pipe_transport_enabled(self) -> bool:
        try:
            text = read_text_if_exists(os.path.join(self.home, CONFIG_FILE))
        except OSError:
            return True
        if text is None or SHARED_TRANSPORT_KEY not in text:
            return True
        from ..profiles import resolve_settings

        return resolve_settings(None, text).terminal.shared_transport != "http"

    def start_local(self) -> None:
        if not self.pipe_transport_enabled():
            return
        local = open_local(cast(Front, self.front), self.home, self.port, self.log)
        if local is None:
            return
        try:
            local.start()
            write_endpoint(self.home, self.port, self.pid, local.endpoint)
        except Exception as e:  # noqa: BLE001 - the local endpoint is optional; the TCP listener keeps serving
            self.log(f"local endpoint not started: {type(e).__name__}: {e}")
            local.close()
            return
        self.local = local
        self.log(f"serving the local endpoint {local.endpoint}")

    def idle_expired(self) -> bool:
        return (self.now() - self.last_request) * 1000 >= IDLE_EXIT_MS and self.hub.live_sessions() == 0

    def check_idle(self) -> bool:
        if self.idle_expired():
            self.stop_soon("idle for 8 hours")
            return True
        return False

    def sync_net(self) -> bool:
        from ..net.link import load_config
        from ..net.transport import network_enabled

        with self._poller_lock:
            if self._net_closed:
                return False
        sync_link = getattr(self.host, "sync_link", None)
        if sync_link is not None:
            sync_link()
        lan = network_enabled(load_config(self.home))
        with self._poller_lock:
            if self._net_closed:
                return False
            if lan and self._poller is None:
                from ..net.poller import Poller

                self._poller = Poller(self.home, log=self.log)
                self._poller.start()
            elif not lan and self._poller is not None:
                self._poller.stop()
                self._poller = None
        return False

    def check_idle_and_net(self) -> bool:
        self.sync_net()
        return self.check_idle()

    def check_state(self) -> bool:
        state = read_state(self.home, self.port)
        if state is None or state.pid != self.pid:
            self.stop_soon("its state file is gone" if state is None else f"its state file names pid {state.pid:g}")
            return True
        return False

    def start_timers(self, idle_s: float = IDLE_CHECK_S, state_s: float = STATE_CHECK_S) -> None:
        self.hub.start_liveness()

        self._quietly("starting the network poller", self.sync_net)
        every(self._timers, idle_s, self.check_idle_and_net, "idle-exit", self.log)
        every(self._timers, state_s, self.check_state, "state-check", self.log)
        self.start_rex_inbox()

    def start_rex_inbox(self) -> None:
        dispatch = getattr(self.host, "net_ingress", None)
        if dispatch is None:
            return
        from ..net.rex_inbox import POLL_S, RexInboxService
        from ..net.rex_transport import start_pull_loop

        self.rex_inbox = RexInboxService(self.home, dispatch, self.log)
        every(self._timers, POLL_S, self.rex_inbox.tick, "rex-inbox", self.log)
        start_pull_loop(self.home, self._timers, dispatch, self.log)

    def stop_soon(self, why: str) -> None:
        threading.Thread(target=self.stop, args=(why,), name="stop", daemon=True).start()

    def stop(self, why: str) -> None:
        with self._stopping:
            if self._stop_started:
                return
            self._stop_started = True
            serving = self._serving
        self.log(f"stopping: {why}")
        self._timers.set()
        with self._poller_lock:
            self._net_closed = True
            poller, self._poller = self._poller, None
        if poller is not None:
            self._quietly("stopping the network poller", poller.stop)
        if self.rex_inbox is not None:
            self._quietly("closing the Rex inbox", self.rex_inbox.close)
        close_link = getattr(self.host, "close_link", None)
        if close_link is not None:
            self._quietly("closing the WSL link", close_link)
        local, self.local = self.local, None
        if local is not None:
            self._quietly("closing the local endpoint", local.close)
            self._quietly("removing the endpoint file", lambda: remove_endpoint(self.home, self.port, self.pid))
        if self.front is not None:
            # socketserver's shutdown() waits for serve_forever() to return, so it would hang before serve() runs.
            if serving:
                self._quietly("shutting down the front", self.front.shutdown)
            self._quietly("closing the front", self.front.server_close)
        self._quietly("closing the hub", self.hub.close)
        self._quietly("closing the host", self.host.close)
        self._quietly("removing the state file", lambda: remove_state(self.home, self.port, self.pid))
        self.stopped.set()

    def _quietly(self, what: str, step: Callable[[], object]) -> None:
        try:
            step()
        except Exception as e:  # noqa: BLE001
            self.log(f"stopping: {what} failed: {e}")

    def serve(self) -> None:
        with self._stopping:
            if self.front is None or self._stop_started:
                return
            self._serving = True
        try:
            self.front.serve_forever(poll_interval=0.5)
        finally:
            self.stopped.wait(HANDOVER_MS / 1000)


# One process writes for every Claude Code session, so a busy store returns at once and retries off the lock.
def shared_store_mode() -> None:
    from ..messaging.db import SHARED_BUSY_TIMEOUT_MS, set_busy_timeout

    set_busy_timeout(SHARED_BUSY_TIMEOUT_MS)


def tab_owner(home: str, tab: str) -> tuple[int, int | None] | None:
    from ..messaging.sessions import tab_owner as owner

    return owner(home, tab)


def ingress_token(home: str) -> str | None:
    from ..net.ingress import IngressTokenError, read_ingress_token

    try:
        return read_ingress_token(home)
    except IngressTokenError:
        return None


def load_host(home: str, log: Callable[[str], None]) -> ToolHost:
    from .engine import load_host as load

    return load(home, log)


def main(
    args: Sequence[str],
    env: Mapping[str, str] | None = None,
    version: str = PACKAGE_VERSION,
    load: Callable[[str, Callable[[str], None]], ToolHost] = load_host,
) -> int:
    if env is None:
        keep_interop(os.environ)
        env = os.environ
    home = agent_tabs_home(env)
    port = port_of(args, env)
    log = Logger(os.path.join(server_dir(home), f"server-{port}.log"))
    try:
        server = SharedServer(home, port, load(home, log), version, log)
        if not server.claim():
            return 0
    except Exception:  # noqa: BLE001 - a server that can't start logs why and exits; the helper reports the rest
        import traceback

        log(f"start failed: {traceback.format_exc()}")
        return 1
    server.start_timers()
    for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(number, lambda _n, _f, name=name: server.stop_soon(name))
    server.serve()
    return 0
