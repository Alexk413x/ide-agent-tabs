from __future__ import annotations

import ntpath
import os
import posixpath
import re
import sys
from collections.abc import Mapping
from typing import Any, Callable, NamedTuple

from ..clock import now_ms
from ..files import write_new_private_file
from ..jsjson import parse
from ..net.wsl import DISTRO_ENV, Paths, is_wsl
from ..processes import RunResult, platform_name, run, terminal_environment
from ..profiles import rex_host_name, rex_label_problem
from ..spec import LaunchSpec, check_posix_env_names, posix_spec, power_shell_spec
from .driver import OpenOptions, TerminalContext, TerminalDriver, TerminalTab, caps, discard_on_error, new_tab
from .powershell import default_power_shell
from .processes import STARTUP_GRACE_MS, find_executable, require
from .shell import (
    ENTER_DELAY_MS,
    LAUNCHER_WSL,
    argv_mode_command,
    check_argv_paths,
    check_input_line,
    launcher_name,
    login_shell,
    sleep_ms,
    wsl_argv,
)
from .windows_terminal import LAUNCHER_PS1, power_shell_argv

REX = "rex"
REX_SESSION = "agent-tabs"
BLOCK_ENV = "REX_BLOCK"
NOT_FOUND_CODE = 3
LIST_TIMEOUT = "5s"
LIST_TIMEOUT_MS = 8_000
_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_BLOCK = re.compile(f"block:{_ID}")
_SESSION = re.compile(f"session:{_ID}")
_WINDOW = re.compile(f"window:{_ID}")
_DISTRO = re.compile(r"[A-Za-z0-9._-]+")
_NOT_RUNNING = re.compile(r"connect|no server|not running|autostart", re.IGNORECASE)

Runner = Callable[..., RunResult]


def rex_locations(platform: str, env: Mapping[str, str], home: str) -> list[str]:
    if platform == "win32":
        local = env.get("LOCALAPPDATA")
        return [ntpath.join(local, "Superlogical", "Rex", "rex.com")] if local else []
    return [posixpath.join(home, ".local", "bin", "rex"), "/usr/local/bin/rex", "/opt/homebrew/bin/rex"]


def _find_rex(ctx: TerminalContext) -> str | None:
    locations = rex_locations(platform_name(), ctx.env, os.path.expanduser("~"))
    names = ("rex.com", "rex.exe") if sys.platform == "win32" else ("rex",)
    for name in names:
        found = find_executable(ctx.path_var, name, ())
        if found is not None:
            return found
    return next((path for path in locations if os.path.exists(path)), None)


def _rex_path(ctx: TerminalContext) -> str:
    return require(_find_rex(ctx), "rex")


# Without --autostart=false the command starts a Rex server when none runs, and a tab opened in a server
# that no Rex app shows is one the user never sees.
def rex_args(args: list[str], server: str | None = None) -> list[str]:
    return ["--autostart=false", *(["-S", server] if server is not None else []), *args]


# Without --shell none the server starts the program in its login environment, which finds a CLI that only
# the user's PATH holds. A tab on another machine needs that.
def rex_new_args(
    title: str, session: str | None, cwd: str | None, focus: bool | None, argv: list[str], *, direct: bool = True
) -> list[str]:
    if session is not None and _SESSION.fullmatch(session) is None:
        raise ValueError(f"not a Rex session id: {session}")
    args = ["window", "new", title, *(["--shell", "none"] if direct else []), "--json"]
    if session is not None:
        args += ["-s", session]
    if cwd is not None:
        check_argv_paths("Rex", [cwd])
        args += ["-c", cwd]
    if focus is False:
        args.append("--focus=false")
    return [*args, "--", *argv]


def rex_input_args(block: str, text: str) -> tuple[list[str], list[str]]:
    check_input_line(text)
    return (["send", "-b", block, "--", text], ["send-key", "-b", block, "enter"])


def wsl_pane_argv(distro: str, shell: str, wrapper: str, launcher: str, spec_file: str) -> list[str]:
    if _DISTRO.fullmatch(distro) is None:
        raise ValueError(f"{DISTRO_ENV} names no distribution that Rex can start a tab in")
    check_argv_paths("Rex", [shell, wrapper, launcher, spec_file], ' ";')
    return wsl_argv(distro, wrapper, shell, launcher, spec_file)


def _object(text: str, what: str) -> dict[str, Any]:
    try:
        found = parse(text)
    except ValueError:
        found = None
    if not isinstance(found, dict):
        raise TypeError(f"unexpected answer from {what}")
    return found  # pyright: ignore[reportUnknownVariableType]


def parse_new_window(stdout: str) -> tuple[str, str | None]:
    found = _object(stdout, "rex window new")
    blocks = found.get("block_ids")
    block = blocks[0] if isinstance(blocks, list) and blocks else None  # pyright: ignore[reportUnknownVariableType]
    window = found.get("window_id")
    if not isinstance(block, str) or _BLOCK.fullmatch(block) is None:
        raise TypeError("rex window new returned no block id")
    return block, window if isinstance(window, str) and _WINDOW.fullmatch(window) else None


class RexHost(NamedTuple):
    label: str
    host: str


def parse_hosts(stdout: str) -> list[RexHost]:
    listed = _object(stdout, "rex hosts").get("hosts")
    found: dict[str, RexHost] = {}
    for item in listed if isinstance(listed, list) else []:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, dict):
            continue
        entry = item.get("host")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(entry, dict) or item.get("this_machine") is True or entry.get("this_machine") is True:  # pyright: ignore[reportUnknownMemberType]
            continue
        label = entry.get("label")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(label, str) and rex_label_problem(label) is None:
            found.setdefault(rex_host_name(label), RexHost(label, rex_host_name(label)))
    return list(found.values())


def parse_sessions(stdout: str) -> list[tuple[str, str]]:
    sessions = _object(stdout, "rex ls").get("sessions")
    found: list[tuple[str, str]] = []
    for item in sessions if isinstance(sessions, list) else []:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(item, dict):
            session, label = item.get("session_id"), item.get("label")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(session, str) and _SESSION.fullmatch(session):
                found.append((session, label if isinstance(label, str) else ""))
    return found


def parse_blocks(stdout: str) -> set[str]:
    blocks = _object(stdout, "rex block ls").get("blocks")
    found: set[str] = set()
    for item in blocks if isinstance(blocks, list) else []:  # pyright: ignore[reportUnknownVariableType]
        block = item.get("block_id") if isinstance(item, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(block, str):
            found.add(block)
    return found


def parse_session_of(stdout: str) -> str | None:
    session = _object(stdout, "rex block inspect").get("session_id")
    return session if isinstance(session, str) and _SESSION.fullmatch(session) else None


class Rex(TerminalDriver):
    name = REX
    label = "Rex"
    capabilities = caps("tab", "yes", "yes")
    can_input = True

    def __init__(self, runner: Runner = run, paths: Paths | None = None) -> None:
        self._run = runner
        self._paths = paths if paths is not None else Paths()

    def available(self, ctx: TerminalContext) -> bool:
        return _find_rex(ctx) is not None

    def missing(self, ctx: TerminalContext) -> str:
        return "the rex command was not found; install Rex and, in WSL, run `rex skill setup` or link `rex` into ~/.local/bin"

    def notes(self, ctx: TerminalContext) -> list[str]:
        return ["Rex needs the Rex app running, and a tab opened in a session that no Rex window shows is not visible"]

    def _call(self, exe: str, args: list[str], env: Mapping[str, str], timeout_ms: float = 15_000, server: str | None = None) -> RunResult:
        # Rex is a Windows program when the server runs in WSL, and a Windows program started in a Linux folder
        # warns about its working folder, so it starts beside itself.
        cwd = os.path.dirname(os.path.realpath(exe)) if is_wsl(env) else None
        return self._run(exe, rex_args(args, server), env=dict(env), timeout=timeout_ms / 1000, cwd=cwd)

    def _checked(
        self, exe: str, args: list[str], env: Mapping[str, str], what: str, timeout_ms: float = 15_000, server: str | None = None
    ) -> str:
        result = self._call(exe, args, env, timeout_ms, server)
        if result.code != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            if server is not None:
                raise RuntimeError(f"{what} on {server} failed: {detail}")
            if _NOT_RUNNING.search(detail):
                raise RuntimeError(f"Rex isn't running, so {what} did nothing. Start the Rex app and try again.")
            raise RuntimeError(f"{what} failed: {detail}")
        return result.stdout

    def _new_session(self, exe: str, env: Mapping[str, str], server: str | None = None) -> str:
        created = _object(self._checked(exe, ["new", REX_SESSION, "--json"], env, "rex new", server=server), "rex new").get("session_id")
        if isinstance(created, str) and _SESSION.fullmatch(created):
            return created
        raise TypeError("rex new returned no session id")

    def _session_for(self, exe: str, env: Mapping[str, str], own: str | None, options: OpenOptions | None) -> str | None:
        near = options.near if options is not None else None
        if near is not None and isinstance(near.get("session"), str) and _SESSION.fullmatch(near["session"]):
            return near["session"]
        sessions = parse_sessions(self._checked(exe, ["ls", "--json"], env, "rex ls"))
        if options is not None and options.window == "dedicated":
            named = next((session for session, label in sessions if label == REX_SESSION), None)
            if named is not None:
                return named
            return self._new_session(exe, env)
        if own and _BLOCK.fullmatch(own):
            result = self._call(exe, ["block", "inspect", own, "--json"], env)
            found = parse_session_of(result.stdout) if result.code == 0 else None
            if found is not None:
                return found
        return sessions[0][0] if sessions else None

    def _pane(self, ctx: TerminalContext, spec: LaunchSpec, env: Mapping[str, str]) -> tuple[list[str], str, str | None, bool]:
        if sys.platform == "win32":
            spec_file = os.path.join(ctx.home, "launch", f"{spec.id}.json")
            argv = power_shell_argv(ctx.power_shell or default_power_shell(ctx.env), os.path.join(ctx.scripts_dir, LAUNCHER_PS1), spec_file)
            check_argv_paths("Rex", argv)
            return argv, spec_file, spec.cwd, True
        check_posix_env_names(spec.env)
        spec_file = os.path.join(ctx.home, "launch", f"{spec.id}.spec")
        shell = login_shell(ctx.env.get("SHELL"), platform_name())
        launcher = os.path.join(ctx.scripts_dir, launcher_name(shell))
        if is_wsl(env):
            wrapper = os.path.join(ctx.scripts_dir, LAUNCHER_WSL)
            return wsl_pane_argv(env.get(DISTRO_ENV) or "", shell.path, wrapper, launcher, spec_file), spec_file, None, False
        return argv_mode_command(shell, launcher, spec_file), spec_file, spec.cwd, False

    def open(self, ctx: TerminalContext, spec: LaunchSpec, title: str, options: OpenOptions | None = None) -> TerminalTab:
        exe = _rex_path(ctx)
        env = terminal_environment(ctx.env)
        argv, spec_file, cwd, windows = self._pane(ctx, spec, env)
        session = self._session_for(exe, env, ctx.env.get(BLOCK_ENV), options)
        args = rex_new_args(title, session, cwd, options.focus if options is not None else None, argv)
        write_new_private_file(spec_file, power_shell_spec(spec) if windows else posix_spec(spec))
        with discard_on_error(spec_file):
            block, window = parse_new_window(self._checked(exe, args, env, "rex window new", 30_000))
        tab = new_tab(REX, spec, terminalId=block)
        if window is not None:
            tab["window"] = window
        if session is None:
            inspected = self._call(exe, ["block", "inspect", block, "--json"], env)
            session = parse_session_of(inspected.stdout) if inspected.code == 0 else None
        if session is not None:
            tab["session"] = session
        return tab

    def open_remote(
        self, ctx: TerminalContext, host: str, title: str, cwd: str, focus: bool | None, dedicated: bool, argv: list[str]
    ) -> tuple[str, str | None, str]:
        exe = _rex_path(ctx)
        env = terminal_environment(ctx.env)
        sessions = parse_sessions(self._checked(exe, ["ls", "--json"], env, "rex ls", server=host))
        named = next((session for session, label in sessions if label == REX_SESSION), None)
        found = named if dedicated else sessions[0][0] if sessions else None
        session = found if found is not None else self._new_session(exe, env, host)
        args = rex_new_args(title, session, cwd, focus, argv, direct=False)
        block, window = parse_new_window(self._checked(exe, args, env, "rex window new", 30_000, host))
        return block, window, session

    def hosts(self, ctx: TerminalContext) -> list[RexHost] | None:
        exe = _find_rex(ctx)
        if exe is None:
            return None
        try:
            result = self._call(exe, ["--timeout", LIST_TIMEOUT, "hosts", "--json"], terminal_environment(ctx.env), LIST_TIMEOUT_MS)
            return parse_hosts(result.stdout) if result.code == 0 else []
        except (OSError, RuntimeError, TimeoutError, TypeError, RecursionError):
            return []

    # A Windows rex reads and writes Windows paths, so in WSL the folder of the local file goes through wslpath. The
    # folder is a fixed one, which keeps the path cache of Paths small.
    def _near_path(self, env: Mapping[str, str], path: str) -> str:
        if not is_wsl(env):
            return path
        folder, name = os.path.split(path)
        translated = self._paths.to_windows(folder or os.sep)
        if translated is None:
            raise RuntimeError(f"cannot turn {folder} into a Windows path for rex")
        return ntpath.join(translated, name) if name else translated

    def copy(
        self, ctx: TerminalContext, host: str, local: str, remote: str, *, upload: bool, recursive: bool, timeout_s: float
    ) -> RunResult:
        exe = _rex_path(ctx)
        env = terminal_environment(ctx.env)
        near, far = self._near_path(env, local), f":{remote}"
        args = ["--timeout", f"{timeout_s:g}s", "cp", *(["-r"] if recursive else []), *((near, far) if upload else (far, near))]
        return self._call(exe, args, env, (timeout_s + 5) * 1000, host)

    def remote_blocks(self, ctx: TerminalContext, host: str, session: str) -> set[str] | None:
        if _SESSION.fullmatch(session) is None:
            return None
        args = ["--timeout", LIST_TIMEOUT, "block", "ls", "--json", "-s", session]
        try:
            result = self._call(_rex_path(ctx), args, terminal_environment(ctx.env), LIST_TIMEOUT_MS, host)
            if result.code == NOT_FOUND_CODE:
                return set()
            return parse_blocks(result.stdout) if result.code == 0 else None
        except (OSError, RuntimeError, TimeoutError, TypeError):
            return None

    def close_remote(self, ctx: TerminalContext, host: str, tab: TerminalTab) -> None:
        block = self._block_of(tab)
        result = self._call(_rex_path(ctx), ["block", "close", block], terminal_environment(ctx.env), server=host)
        if result.code == NOT_FOUND_CODE:
            raise RuntimeError(f"{host} has no pane {block}; the tab is already closed")
        if result.code != 0:
            raise RuntimeError(f"rex block close on {host} failed: {result.stderr.strip()}")

    def _blocks(self, exe: str, env: Mapping[str, str], session: str | None) -> set[str] | None:
        args = ["block", "ls", "--json", *(["-s", session] if session is not None else [])]
        result = self._call(exe, args, env)
        if result.code != 0:
            return None
        try:
            return parse_blocks(result.stdout)
        except TypeError:
            return None

    def alive(self, ctx: TerminalContext, tabs: list[TerminalTab]) -> set[str]:
        now = now_ms()
        alive = {t["id"] for t in tabs if t.get("terminalId") is None and now - t["createdAt"] < STARTUP_GRACE_MS}
        tracked = [t for t in tabs if isinstance(t.get("terminalId"), str)]
        if not tracked:
            return alive
        exe = _rex_path(ctx)
        env = terminal_environment(ctx.env)
        for session in dict.fromkeys(t.get("session") for t in tracked):
            blocks = self._blocks(exe, env, session if isinstance(session, str) and _SESSION.fullmatch(session) else None)
            alive.update(t["id"] for t in tracked if t.get("session") == session and blocks is not None and t["terminalId"] in blocks)
        return alive

    def _block_of(self, tab: TerminalTab) -> str:
        block = tab.get("terminalId")
        if not isinstance(block, str) or _BLOCK.fullmatch(block) is None:
            raise RuntimeError(f"tab {tab['id']} has no Rex pane id; close it in Rex")
        return block

    def close(self, ctx: TerminalContext, tab: TerminalTab) -> None:
        block = self._block_of(tab)
        result = self._call(_rex_path(ctx), ["block", "close", block], terminal_environment(ctx.env))
        if result.code == NOT_FOUND_CODE:
            raise RuntimeError(f"Rex has no pane {block}; the tab is already closed")
        if result.code != 0:
            raise RuntimeError(f"rex block close failed: {result.stderr.strip()}")

    def input(self, ctx: TerminalContext, tab: TerminalTab, text: str) -> None:
        typed, enter = rex_input_args(self._block_of(tab), text)
        exe = _rex_path(ctx)
        env = terminal_environment(ctx.env)
        self._checked(exe, typed, env, "rex send")
        sleep_ms(ENTER_DELAY_MS)
        self._checked(exe, enter, env, "rex send-key")


rex = Rex()
