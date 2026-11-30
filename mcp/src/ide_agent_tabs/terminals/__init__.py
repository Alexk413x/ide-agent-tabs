from __future__ import annotations

from collections.abc import Mapping

from ..net.wsl import DISTRO_ENV, is_wsl
from .driver import TerminalDriver
from .ghostty import GHOSTTY
from .ghostty import ghostty as _ghostty
from .iterm2 import ITERM2
from .iterm2 import iterm2 as _iterm2
from .kitty import KITTY
from .kitty import kitty as _kitty
from .rex import REX
from .rex import rex as _rex
from .tmux import TMUX
from .tmux import tmux as _tmux
from .wezterm import WEZTERM
from .wezterm import wezterm as _wezterm
from .windows_terminal import WINDOWS_TERMINAL
from .windows_terminal import windows_terminal as _windows_terminal
from .wsl_windows_terminal import wsl_windows_terminal as _wsl_windows_terminal


def drivers_for(wsl: bool) -> list[TerminalDriver]:
    return [_wsl_windows_terminal if wsl else _windows_terminal, _ghostty, _iterm2, _kitty, _wezterm, _tmux, _rex]


TERMINAL_DRIVERS: list[TerminalDriver] = drivers_for(is_wsl())
TERMINAL_NAMES: tuple[str, ...] = tuple(d.name for d in drivers_for(False))

_DEFAULT_ORDER: dict[str, list[str]] = {
    "win32": [WINDOWS_TERMINAL, WEZTERM, REX],
    "darwin": [GHOSTTY, ITERM2, KITTY, WEZTERM, TMUX, REX],
    "linux": [GHOSTTY, KITTY, WEZTERM, TMUX, REX],
    "wsl": [WINDOWS_TERMINAL, TMUX, WEZTERM, KITTY, GHOSTTY, REX],
}


def terminal_platform(platform: str, env: Mapping[str, str]) -> str:
    return "wsl" if platform == "linux" and env.get(DISTRO_ENV) else platform


def default_terminal_name(platform: str, available: list[str]) -> str | None:
    return next((name for name in _DEFAULT_ORDER.get(platform, []) if name in available), None)
