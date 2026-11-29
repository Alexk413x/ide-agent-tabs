from __future__ import annotations

import unittest
from typing import Any
from unittest import mock

from ide_agent_tabs.detection import unavailable_reason
from ide_agent_tabs.net.wsl import Paths
from ide_agent_tabs.spec import LaunchSpec
from ide_agent_tabs.terminals import ghostty, iterm2, kitty, rex, tmux, wezterm
from ide_agent_tabs.terminals import windows_terminal as wt
from ide_agent_tabs.terminals import wsl_windows_terminal as wsl_wt
from ide_agent_tabs.terminals.driver import OpenOptions, TerminalContext, TerminalDriver, TerminalTab, caps

WSL = {"WSL_DISTRO_NAME": "Ubuntu-24.04"}


def ctx(env: dict[str, str] | None = None) -> TerminalContext:
    return TerminalContext("/home/me/.ide-agent-tabs", "/plugin/launch", "", {} if env is None else env)


class Unfound(TerminalDriver):
    name = "unfound"
    label = "Unfound Term"
    capabilities = caps("tab", "yes", "yes")

    def __init__(self, found: bool) -> None:
        self.found = found

    def available(self, ctx: TerminalContext) -> bool:
        return self.found

    def open(self, ctx: TerminalContext, spec: LaunchSpec, title: str, options: OpenOptions | None = None) -> TerminalTab:
        raise NotImplementedError


class DefaultTest(unittest.TestCase):
    def test_an_available_driver_has_no_reason_and_no_notes(self) -> None:
        driver = Unfound(True)
        self.assertIsNone(driver.unavailable_reason(ctx()))
        self.assertEqual(driver.notes(ctx()), [])

    def test_an_unavailable_driver_names_its_label(self) -> None:
        self.assertEqual(Unfound(False).unavailable_reason(ctx()), "Unfound Term was not found on this machine")

    def test_the_safe_wrapper_falls_back_when_the_driver_raises(self) -> None:
        class Broken(Unfound):
            def available(self, ctx: TerminalContext) -> bool:
                raise OSError("denied")

        self.assertEqual(unavailable_reason(Broken(False), ctx()), "Unfound Term was not found on this machine")
        self.assertEqual(unavailable_reason(Unfound(False), ctx()), "Unfound Term was not found on this machine")


class WslWindowsTerminalReasonTest(unittest.TestCase):
    def driver(self, wsl: bool = True, interop: bool = True, known: dict[str, str] | None = None) -> wsl_wt.WslWindowsTerminal:
        class Known(Paths):
            def to_wsl(self, windows_path: str) -> str | None:
                return (known or {}).get(windows_path)

        return wsl_wt.WslWindowsTerminal(Known(), lambda: "C:\\Users\\a", lambda: interop, lambda _env: wsl)

    def test_each_missing_piece_has_its_own_reason(self) -> None:
        self.assertEqual(self.driver(wsl=False).unavailable_reason(ctx(WSL)), "Windows Terminal from WSL runs only inside WSL")
        self.assertIn("Windows interop is off in this distribution", self.driver(interop=False).unavailable_reason(ctx(WSL)) or "")
        for env in ({}, {"WSL_DISTRO_NAME": "bad name"}):
            with self.subTest(env=env):
                self.assertIn("WSL_DISTRO_NAME names no usable distribution", self.driver().unavailable_reason(ctx(env)) or "")
        self.assertEqual(
            self.driver().unavailable_reason(ctx(WSL)), "wt.exe was not found; install Windows Terminal from the Microsoft Store"
        )

    def test_a_found_wt_exe_leaves_no_reason(self) -> None:
        alias = "C:\\Users\\a\\AppData\\Local\\Microsoft\\WindowsApps\\wt.exe"
        with mock.patch.object(wsl_wt, "exists", lambda _p: True):
            self.assertIsNone(self.driver(known={alias: "/mnt/c/wt.exe"}).unavailable_reason(ctx(WSL)))

    def test_the_note_says_the_wake_line_cannot_be_typed(self) -> None:
        [note] = self.driver().notes(ctx(WSL))
        self.assertIn("can't be typed into", note)
        self.assertIn("reads a message on its next turn", note)


class RexReasonTest(unittest.TestCase):
    def test_a_missing_rex_names_the_command_and_the_wsl_setup(self) -> None:
        with mock.patch.object(rex, "_find_rex", lambda _ctx: None):
            reason = rex.rex.unavailable_reason(ctx())
        self.assertIn("the rex command was not found", reason or "")
        self.assertIn("rex skill setup", reason or "")
        self.assertIn("~/.local/bin", reason or "")

    def test_a_found_rex_has_no_reason_and_no_server_is_touched(self) -> None:
        def refuse(*_a: Any, **_k: Any) -> Any:
            raise AssertionError("no program may run")

        with mock.patch.object(rex, "_find_rex", lambda _ctx: "/usr/local/bin/rex"):
            self.assertIsNone(rex.Rex(refuse).unavailable_reason(ctx()))

    def test_the_note_says_the_app_must_run(self) -> None:
        [note] = rex.rex.notes(ctx())
        self.assertIn("needs the Rex app running", note)
        self.assertIn("no Rex window shows is not visible", note)


class ProgramReasonTest(unittest.TestCase):
    def test_tmux(self) -> None:
        with mock.patch.object(tmux, "_find_tmux", lambda _ctx: None), mock.patch("sys.platform", "linux"):
            self.assertEqual(tmux.tmux.unavailable_reason(ctx()), "tmux was not found on PATH; install it with your package manager")
        with mock.patch.object(tmux, "_find_tmux", lambda _ctx: "/usr/bin/tmux"), mock.patch("sys.platform", "darwin"):
            self.assertIsNone(tmux.tmux.unavailable_reason(ctx()))
        with mock.patch("sys.platform", "win32"):
            self.assertEqual(tmux.tmux.unavailable_reason(ctx()), "tmux runs on macOS and Linux only")

    def test_tmux_notes_name_the_sessions_and_the_attached_client(self) -> None:
        [note] = tmux.tmux.notes(ctx())
        self.assertIn(tmux.TMUX_SESSION, note)
        self.assertIn(tmux.TMUX_DEDICATED_SESSION, note)
        self.assertIn("no attached client is not visible", note)

    def test_kitty(self) -> None:
        with mock.patch.object(kitty, "_find_kitty", lambda _ctx: None), mock.patch.object(kitty, "platform_name", lambda: "linux"):
            self.assertIn("kitty was not found on PATH", kitty.kitty.unavailable_reason(ctx()) or "")
        with (
            mock.patch.object(kitty, "_find_kitty", lambda _ctx: "/usr/bin/kitty"),
            mock.patch.object(kitty, "platform_name", lambda: "darwin"),
        ):
            self.assertIsNone(kitty.kitty.unavailable_reason(ctx()))
        with mock.patch.object(kitty, "platform_name", lambda: "win32"):
            self.assertEqual(kitty.kitty.unavailable_reason(ctx()), "kitty runs on macOS and Linux only")

    def test_wezterm(self) -> None:
        with mock.patch.object(wezterm, "_find_wezterm", lambda _ctx: None):
            self.assertEqual(wezterm.wezterm.unavailable_reason(ctx()), "WezTerm was not found on PATH; install it from wezterm.org")
        with mock.patch.object(wezterm, "_find_wezterm", lambda _ctx: "/usr/bin/wezterm"):
            self.assertIsNone(wezterm.wezterm.unavailable_reason(ctx()))

    def test_iterm2_names_macos_and_a_blocked_reason(self) -> None:
        def driver(platform: str, app: str | None) -> iterm2.Iterm2:
            return iterm2.Iterm2(iterm2.DEFAULT_DEPS._replace(platform=platform, find_app=lambda: app))

        self.assertEqual(driver("linux", None).unavailable_reason(ctx()), "iTerm2 runs on macOS only")
        self.assertIn("iTerm2 was not found", driver("darwin", None).unavailable_reason(ctx()) or "")
        self.assertIsNone(driver("darwin", "/Applications/iTerm.app").unavailable_reason(ctx()))
        blocked = driver("darwin", "/Applications/iTerm.app")
        blocked.blocked = "Automation is denied for iTerm2"
        self.assertEqual(blocked.unavailable_reason(ctx()), "Automation is denied for iTerm2")

    def test_the_native_windows_terminal_driver(self) -> None:
        with mock.patch("sys.platform", "linux"):
            self.assertIn("runs on Windows only", wt.windows_terminal.unavailable_reason(ctx()) or "")
        with mock.patch("sys.platform", "win32"), mock.patch.object(wt, "find_windows_terminal", lambda *_a: None):
            self.assertEqual(
                wt.windows_terminal.unavailable_reason(ctx()), "wt.exe was not found; install Windows Terminal from the Microsoft Store"
            )
        with mock.patch("sys.platform", "win32"), mock.patch.object(wt, "find_windows_terminal", lambda *_a: "C:\\wt.exe"):
            self.assertIsNone(wt.windows_terminal.unavailable_reason(ctx()))

    def test_ghostty_reasons_follow_the_platform(self) -> None:
        with mock.patch("sys.platform", "linux"), mock.patch.object(ghostty, "_find_on_linux", lambda _ctx: None):
            self.assertIn("ghostty was not found", ghostty.ghostty.unavailable_reason(ctx()) or "")
        with mock.patch("sys.platform", "darwin"), mock.patch.object(ghostty, "_ghostty_app", lambda _home: None):
            self.assertIn("Ghostty.app was not found", ghostty.ghostty.unavailable_reason(ctx()) or "")
        with mock.patch("sys.platform", "win32"):
            self.assertEqual(ghostty.ghostty.unavailable_reason(ctx()), "Ghostty runs on macOS and Linux only")
        with mock.patch("sys.platform", "linux"), mock.patch.object(ghostty, "_find_on_linux", lambda _ctx: "/usr/bin/ghostty"):
            self.assertIsNone(ghostty.ghostty.unavailable_reason(ctx()))


class GhosttyNotesTest(unittest.TestCase):
    def notes(self, env: dict[str, str], wsl: bool = True, adapter: dict[str, str] | None = None) -> list[str]:
        with (
            mock.patch.object(ghostty, "is_wsl", lambda *_a, **_k: wsl),
            mock.patch.object(ghostty, "wsl_adapter_env", lambda _env: adapter or {}),
        ):
            return ghostty.ghostty.notes(ctx(env))

    def test_with_an_nvidia_adapter_the_note_says_ghostty_starts_on_it(self) -> None:
        [note] = self.notes(WSL, adapter={"MESA_D3D12_DEFAULT_ADAPTER_NAME": "NVIDIA"})
        self.assertIn("starts on the NVIDIA adapter", note)

    def test_without_an_adapter_the_note_warns_about_opengl(self) -> None:
        [note] = self.notes(WSL)
        self.assertIn("may open no window", note)
        self.assertIn("OpenGL 4.3", note)

    def test_a_variable_the_user_set_or_a_machine_outside_wsl_gets_no_note(self) -> None:
        self.assertEqual(self.notes({**WSL, "MESA_D3D12_DEFAULT_ADAPTER_NAME": "Intel"}), [])
        self.assertEqual(self.notes({}, wsl=False), [])


if __name__ == "__main__":
    unittest.main()
