from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Callable, Mapping

from ..home import HOME_ENV, agent_tabs_home
from ..jsjson import parse
from ..processes import read_stdin, spawn_detached, terminal_environment
from ..version import PACKAGE_VERSION
from .client import ensure_server, notify_end, server_command
from .state import DEFAULT_PORT, PORT_OPTION_ENV, parse_port

STDIN_WAIT_S = 1.0


def _reason(raw: bytes) -> object:
    try:
        data = parse(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return data.get("reason") if isinstance(data, dict) else None


def _sync_login_launcher(home: str) -> None:
    from ..net.login_task import LoginTaskError, sync_launcher

    with contextlib.suppress(LoginTaskError, OSError):
        sync_launcher(home)


def _restart_older_listener(
    home: str, port: int, env: Mapping[str, str], launcher: str, version: str, spawn: Callable[..., object]
) -> None:
    from ..net.listener import interpreter_of, is_older, live_listener

    info = live_listener(home)
    if info is None or not is_older(info, version):
        return
    from ..net.rex_inbox import started_by_peer

    if started_by_peer(home):
        return
    script = os.path.join(os.path.dirname(launcher), "agent_tabs.py")
    child = {**terminal_environment(env), HOME_ENV: home, PORT_OPTION_ENV: str(port)}
    with contextlib.suppress(OSError):
        spawn([interpreter_of(info.pid) or sys.executable, "-I", "-S", script, "net", "lan", "upgrade"], child, os.path.expanduser("~"))


def run(
    event: str,
    env: Mapping[str, str],
    launcher: str,
    stdin: bytes | None = None,
    version: str = PACKAGE_VERSION,
    spawn: Callable[..., object] = spawn_detached,
) -> str | None:
    port = parse_port(env.get(PORT_OPTION_ENV)) or DEFAULT_PORT
    home = agent_tabs_home(env)
    if event == "SessionEnd":
        reason = _reason(read_stdin(STDIN_WAIT_S) if stdin is None else stdin)
        text = env.get("CLAUDE_PID") or ""
        pid = int(text) if text.isdigit() and len(text) <= 16 else 0
        if reason != "clear" and pid > 0:
            notify_end(home, port, pid)
        return None
    if event != "SessionStart":
        return None
    ensured = ensure_server(server_command(launcher, port, home), port, home, version, env=env)
    _sync_login_launcher(home)
    _restart_older_listener(home, port, env, launcher, version, spawn)
    return None if ensured.problem is None else f"Agent Tabs: {ensured.problem}."
