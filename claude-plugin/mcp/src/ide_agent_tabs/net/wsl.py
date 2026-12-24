from __future__ import annotations

import ast
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from functools import cmp_to_key
from typing import Any, NamedTuple

from ..version import compare_versions

HOST_HOME_ENV = "IDE_AGENT_TABS_WSL_HOST_HOME"
HOST_LAUNCHER_ENV = "IDE_AGENT_TABS_WSL_HOST_LAUNCHER"
LINK_SINCE = "0.14.7"
DISTRO_ENV = "WSL_DISTRO_NAME"
HOME_DIR = ".ide-agent-tabs"
CONFIG_FILE = "config.json"
HOST_LABEL = "windows"
ENABLED_MODES = ("lan", "tailscale")
TOOL_TIMEOUT_S = 10.0
PROFILE_RETRY_S = 60.0
_INTEROP_FILES = ("/proc/sys/fs/binfmt_misc/WSLInterop", "/proc/sys/fs/binfmt_misc/WSLInterop-late")
_INIT_INTEROP = "/run/WSL/1_interop"
_CMD_FALLBACK = "/mnt/c/Windows/System32/cmd.exe"
_WSLPATH = ("/usr/bin/wslpath", "/bin/wslpath")
_LAUNCH_SCRIPT = re.compile(r"^LAUNCH_SCRIPT = (.+)$", re.MULTILINE)
_LAUNCH_VERSION = re.compile(r"^VERSION = (.+)$", re.MULTILINE)
_LABEL_UNSAFE = re.compile(r"[^a-z0-9]+")
_WINDOWS_PATH = re.compile(r"[A-Za-z]:[\\/]")

Run = Callable[..., "subprocess.CompletedProcess[bytes]"]


class Host(NamedTuple):
    home: str
    home_windows: str
    python: str
    launcher: str
    version: str
    network: str
    link: bool


def is_wsl(env: Mapping[str, str] | None = None, platform: str = sys.platform) -> bool:
    if platform != "linux":
        return False
    env = os.environ if env is None else env
    if env.get(DISTRO_ENV):
        return True
    import platform as machine

    return "microsoft" in machine.release().lower()


def interop_enabled() -> bool:
    return any(os.path.exists(path) for path in _INTEROP_FILES)


# The inherited WSL_INTEROP names the socket of the shell that started the process. Once that shell closes, no
# Windows program starts through it. WSL keeps the init socket for as long as the distribution runs.
def keep_interop(env: MutableMapping[str, str], lasting: str = _INIT_INTEROP, platform: str = sys.platform) -> None:
    if is_wsl(env, platform) and os.path.exists(lasting):
        env["WSL_INTEROP"] = lasting


def guest_label(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    name = _LABEL_UNSAFE.sub("-", (env.get(DISTRO_ENV) or "").lower()).strip("-")
    return f"wsl-{name}"[:32].rstrip("-") if name else "wsl"


# A guest links as wsl or wsl-<distro> and names its host windows, so a hub member saved later takes none of those labels.
def link_label(label: str) -> bool:
    return label in ("wsl", HOST_LABEL) or label.startswith("wsl-")


def _tool(name: str, fallback: Sequence[str]) -> str | None:
    return shutil.which(name) or next((path for path in fallback if os.path.isfile(path)), None)


class Paths:
    def __init__(self, run: Run = subprocess.run) -> None:
        self._run = run
        self._lock = threading.Lock()
        self._known: dict[tuple[str, str], str | None] = {}

    def _convert(self, flag: str, path: str) -> str | None:
        key = (flag, path)
        with self._lock:
            if key in self._known:
                return self._known[key]
        tool = _tool("wslpath", _WSLPATH)
        found: str | None = None
        if tool is not None:
            try:
                done = self._run([tool, flag, path], capture_output=True, timeout=TOOL_TIMEOUT_S, check=False)
            except (OSError, subprocess.SubprocessError):
                done = None
            if done is not None and done.returncode == 0:
                found = done.stdout.decode("utf-8", "replace").strip() or None
        with self._lock:
            self._known[key] = found
        return found

    def to_wsl(self, windows_path: str) -> str | None:
        return self._convert("-u", windows_path) if _WINDOWS_PATH.match(windows_path) else None

    def to_windows(self, wsl_path: str) -> str | None:
        return self._convert("-w", wsl_path)

    def to_mixed(self, wsl_path: str) -> str | None:
        return self._convert("-m", wsl_path)


class _Profile:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.value: str | None = None
        self.tried_at: float | None = None


_profile = _Profile()
_paths = Paths()


def windows_profile(run: Run = subprocess.run, clock: Callable[[], float] = time.monotonic) -> str | None:
    with _profile.lock:
        if _profile.value is not None:
            return _profile.value
        if _profile.tried_at is not None and clock() - _profile.tried_at < PROFILE_RETRY_S:
            return None
        _profile.tried_at = clock()
    cmd = _tool("cmd.exe", (_CMD_FALLBACK,))
    if cmd is None:
        return None
    try:
        # cmd.exe warns about a UNC working folder and then starts in the Windows folder, so it starts in its own folder.
        done = run(
            [cmd, "/d", "/c", "chcp 65001>nul & echo %USERPROFILE%"],
            capture_output=True,
            timeout=TOOL_TIMEOUT_S,
            check=False,
            cwd=os.path.dirname(cmd),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line.strip() for line in done.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    found = lines[-1] if done.returncode == 0 and lines and _WINDOWS_PATH.match(lines[-1]) else None
    with _profile.lock:
        _profile.value = found
    return found


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _launchers(home: str, home_windows: str, paths: Paths) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    try:
        with open(os.path.join(home, "net", "launcher.py"), encoding="utf-8") as f:
            text = f.read()
    except OSError:
        text = ""
    script, version = _literal(_LAUNCH_SCRIPT.search(text)), _literal(_LAUNCH_VERSION.search(text))
    local = paths.to_wsl(script) if script is not None else None
    if script is not None and version is not None and local is not None and os.path.isfile(local):
        found.append((script, version))
    current = _read_json(os.path.join(home, "mcp", "py", "current.json"))
    build, copied = (current.get("build"), current.get("version")) if isinstance(current, dict) else (None, None)
    if (
        isinstance(build, str)
        and isinstance(copied, str)
        and os.path.isfile(os.path.join(home, "mcp", "py", build, "launch", "agent_tabs.py"))
    ):
        found.append((f"{home_windows}\\mcp\\py\\{build}\\launch\\agent_tabs.py", copied))
    return found


def _literal(found: re.Match[str] | None) -> str | None:
    if found is None:
        return None
    try:
        value = ast.literal_eval(found.group(1))
    except (ValueError, SyntaxError):
        return None
    return value if isinstance(value, str) else None


def _newest(launchers: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
    return max(launchers, key=cmp_to_key(lambda a, b: compare_versions(a[1], b[1])), default=None)


def host_home(env: Mapping[str, str] | None = None, paths: Paths | None = None, run: Run = subprocess.run) -> tuple[str, str] | None:
    env = os.environ if env is None else env
    paths = paths or _paths
    given = env.get(HOST_HOME_ENV)
    if given:
        windows = paths.to_windows(given)
        return None if windows is None else (given, windows)
    profile = windows_profile(run)
    local = None if profile is None else paths.to_wsl(profile)
    if profile is None or local is None:
        return None
    return posixpath.join(local, HOME_DIR), f"{profile}\\{HOME_DIR}"


def find_host(env: Mapping[str, str] | None = None, paths: Paths | None = None, run: Run = subprocess.run) -> Host | None:
    paths = paths or _paths
    homes = host_home(env, paths, run)
    if homes is None:
        return None
    home, home_windows = homes
    config = _read_json(os.path.join(home, CONFIG_FILE))
    section = config.get("network") if isinstance(config, dict) else None
    if not isinstance(section, dict):
        return None
    python = _read_json(os.path.join(home, "mcp", "python.json"))
    python_windows = python.get("python") if isinstance(python, dict) else None
    python_local = paths.to_wsl(python_windows) if isinstance(python_windows, str) else None
    given = (os.environ if env is None else env).get(HOST_LAUNCHER_ENV)
    launcher = (given, LINK_SINCE) if given else _newest(_launchers(home, home_windows, paths))
    if python_local is None or not os.path.isfile(python_local) or launcher is None:
        return None
    mode = section.get("network")
    return Host(
        home,
        home_windows,
        python_local,
        launcher[0],
        launcher[1],
        mode if mode in ENABLED_MODES else "off",
        section.get("wslLink") is not False,
    )


def to_guest_folders(folders: Sequence[str], paths: Paths | None = None) -> list[str]:
    paths = paths or _paths
    found = (paths.to_wsl(folder) for folder in folders)
    return [folder for folder in found if folder is not None and posixpath.isabs(folder)]
