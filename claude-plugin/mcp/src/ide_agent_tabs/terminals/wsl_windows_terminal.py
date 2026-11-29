from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping

from ..clock import now_ms
from ..files import discard_file, write_new_private_file
from ..installed import exists, find_on_path
from ..net.wsl import DISTRO_ENV, Paths, interop_enabled, is_wsl, windows_profile
from ..processes import terminal_environment
from ..spec import LaunchSpec, check_posix_env_names, posix_spec
from .driver import OpenOptions, TerminalContext, TerminalDriver, TerminalTab, caps
from .processes import hang_up, pid_tabs_alive, start_detached
from .shell import LoginShell, check_argv_paths, launcher_name, login_shell
from .windows_terminal import WINDOWS_TERMINAL, WT_LAST_WINDOW, WT_SETTLE_MS, wt_title, wt_window

LAUNCHER_WSL = "agent-launch.wsl"
_DISTRO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ALIAS = "\\AppData\\Local\\Microsoft\\WindowsApps\\wt.exe"
_LABEL = "Windows Terminal from WSL"
_NO_SPACE = ';" '
_QUOTED = ';"'


# The title reaches wt.exe through WSL interop and wsl.exe quoting, so it holds no-break spaces instead of spaces.
def wsl_title(label: str) -> str:
    return wt_title(label).replace(" ", "\u00a0")


def check_distribution(distro: str) -> None:
    if not _DISTRO.fullmatch(distro):
        raise ValueError(f"{_LABEL} can't use the distribution name {distro!r}: it must be letters, digits, '.', '_' or '-'")


def wsl_args(
    distro: str, window: str, title: str, profile: str | None, wrapper: str, shell: LoginShell, launcher: str, spec: str
) -> list[str]:
    check_distribution(distro)
    check_argv_paths(_LABEL, [window, wrapper, shell.path, launcher, spec], _NO_SPACE)
    clean_title = wsl_title(title)
    check_argv_paths(_LABEL, [clean_title], _QUOTED)
    chosen = [] if profile is None else ["-p", profile]
    check_argv_paths(_LABEL, chosen, _NO_SPACE)
    return [
        "-w",
        window,
        "new-tab",
        "--title",
        clean_title,
        *chosen,
        "wsl.exe",
        "-d",
        distro,
        "--cd",
        "~",
        "-e",
        "/bin/sh",
        wrapper,
        shell.path,
        launcher,
        spec,
    ]


class WslWindowsTerminal(TerminalDriver):
    name = WINDOWS_TERMINAL
    label = "Windows Terminal"
    capabilities = caps("tab", "tracked", "best-effort")

    def __init__(
        self,
        paths: Paths | None = None,
        profile: Callable[[], str | None] = windows_profile,
        interop: Callable[[], bool] = interop_enabled,
        wsl: Callable[[Mapping[str, str]], bool] = is_wsl,
    ) -> None:
        self._paths = paths or Paths()
        self._profile = profile
        self._interop = interop
        self._wsl = wsl
        self._alias: str | None = None

    def _find(self, ctx: TerminalContext) -> str | None:
        on_path = find_on_path(ctx.path_var, "wt.exe")
        if on_path:
            return on_path
        if self._alias is None:
            home = self._profile()
            local = self._paths.to_wsl(home + _ALIAS) if home else None
            self._alias = local if local is not None and exists(local) else None
        return self._alias

    def available(self, ctx: TerminalContext) -> bool:
        distro = ctx.env.get(DISTRO_ENV, "")
        return self._wsl(ctx.env) and self._interop() and _DISTRO.fullmatch(distro) is not None and self._find(ctx) is not None

    def unavailable_reason(self, ctx: TerminalContext) -> str | None:
        if self.available(ctx):
            return None
        if not self._wsl(ctx.env):
            return "Windows Terminal from WSL runs only inside WSL"
        if not self._interop():
            return "Windows interop is off in this distribution; set enabled = true under [interop] in /etc/wsl.conf and restart WSL"
        if _DISTRO.fullmatch(ctx.env.get(DISTRO_ENV, "")) is None:
            return f"{DISTRO_ENV} names no usable distribution; it must hold letters, digits, '.', '_' or '-'"
        return "wt.exe was not found; install Windows Terminal from the Microsoft Store"

    def notes(self, ctx: TerminalContext) -> list[str]:
        return ["Windows Terminal from WSL can't be typed into, so an idle agent there reads a message on its next turn"]

    def open(self, ctx: TerminalContext, spec: LaunchSpec, title: str, options: OpenOptions | None = None) -> TerminalTab:
        wt = self._find(ctx)
        if not wt:
            raise RuntimeError("Windows Terminal (wt.exe) was not found")
        check_posix_env_names(spec.env)
        shell = login_shell(ctx.env.get("SHELL"), "linux")
        folder = os.path.join(ctx.home, "launch")
        spec_file = os.path.join(folder, f"{spec.id}.spec")
        pid_file = os.path.join(folder, f"{spec.id}.pid")
        window = wt_window(options)
        args = wsl_args(
            ctx.env.get(DISTRO_ENV, ""),
            window,
            title,
            options.windows_terminal_profile if options is not None else None,
            os.path.join(ctx.scripts_dir, LAUNCHER_WSL),
            shell,
            os.path.join(ctx.scripts_dir, launcher_name(shell)),
            spec_file,
        )
        write_new_private_file(spec_file, posix_spec(spec.with_pid_file(pid_file)))
        try:
            start_detached(wt, args, terminal_environment(ctx.env), WT_SETTLE_MS, os.path.dirname(wt))
        except BaseException:
            discard_file(spec_file)
            raise
        tab: TerminalTab = {
            "id": spec.id,
            "terminal": WINDOWS_TERMINAL,
            "agent": spec.agent,
            "path": spec.cwd,
            "createdAt": now_ms(),
            "pidFile": pid_file,
        }
        if window != WT_LAST_WINDOW:
            tab["window"] = window
        return tab

    def alive(self, ctx: TerminalContext, tabs: list[TerminalTab]) -> set[str]:
        return pid_tabs_alive(tabs)

    def close(self, ctx: TerminalContext, tab: TerminalTab) -> None:
        hang_up(tab)


wsl_windows_terminal = WslWindowsTerminal()
