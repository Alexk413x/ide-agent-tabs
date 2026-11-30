from __future__ import annotations

import json
import os
import sys
import types
import unittest
from typing import Any, Callable
from unittest import mock

from ide_agent_tabs.net.wsl import Paths
from ide_agent_tabs.processes import RunResult, platform_name
from ide_agent_tabs.spec import LaunchSpec, posix_spec, power_shell_spec
from ide_agent_tabs.terminals import driver as driver_module
from ide_agent_tabs.terminals import drivers_for, ghostty, kitty, processes, tmux, wezterm
from ide_agent_tabs.terminals import windows_terminal as wt
from ide_agent_tabs.terminals import wsl_windows_terminal as wsl_wt
from ide_agent_tabs.terminals.driver import OpenOptions, TerminalContext, TerminalTab
from ide_agent_tabs.terminals.shell import argv_mode_command, login_shell, surface_argv
from support import temp_home

SPEC = LaunchSpec("tab-1", "claude", "/work/app", "claude", ["--model", "opus"], {"A": "1"}, "hi")


class Recorder:
    def __init__(self, answer: Callable[[list[str]], RunResult]) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def __call__(self, command: str, args: Any = (), **options: Any) -> RunResult:
        argv = [command, *args]
        self.calls.append({"argv": argv, **options})
        return self.answer(argv)


def ok(stdout: str = "") -> RunResult:
    return RunResult(0, stdout, "")


class Written:
    def __init__(self) -> None:
        self.files: dict[str, bytes | str] = {}

    def __call__(self, path: str, content: bytes | str) -> None:
        self.files[path] = content


class DriverOrderTest(unittest.TestCase):
    def test_drivers_keep_the_node_order_and_labels(self) -> None:
        self.assertEqual(
            [(d.name, d.label, d.can_input) for d in drivers_for(False)],
            [
                ("windows-terminal", "Windows Terminal", False),
                ("ghostty", "Ghostty", True),
                ("iterm2", "iTerm2", True),
                ("kitty", "kitty", True),
                ("wezterm", "WezTerm", True),
                ("tmux", "tmux", True),
                ("rex", "Rex", True),
            ],
        )

    def test_the_wsl_list_swaps_in_the_wsl_driver_for_the_native_windows_terminal_driver(self) -> None:
        native, wsl = drivers_for(False), drivers_for(True)
        self.assertIs(native[0], wt.windows_terminal)
        self.assertIs(wsl[0], wsl_wt.wsl_windows_terminal)
        self.assertEqual([d.name for d in native], [d.name for d in wsl])
        self.assertEqual(native[1:], wsl[1:])
        self.assertEqual([d.name for d in wsl].count("windows-terminal"), 1)


@unittest.skipUnless(sys.platform == "win32", "Windows Terminal paths use Windows separators")
class WindowsTerminalTest(unittest.TestCase):
    def test_open_starts_wt_with_the_spec_file_and_records_the_pid_file(self) -> None:
        home = temp_home(self)
        started: list[tuple[str, list[str], dict[str, str], float]] = []
        written = Written()
        ctx = TerminalContext(home, "C:\\plugin\\launch", "", {"LOCALAPPDATA": "C:\\L", "IDE_AGENT_TABS_ID": "me", "KEEP": "1"}, "pwsh.exe")
        with (
            mock.patch.object(wt, "find_windows_terminal", lambda *_: "C:\\L\\wt.exe"),
            mock.patch.object(wt, "start_detached", lambda c, a, e, s: started.append((c, a, dict(e), s))),
            mock.patch.object(wt, "write_new_private_file", written),
        ):
            tab = wt.windows_terminal.open(ctx, SPEC, "Claude; Code", OpenOptions("dedicated"))
        spec_file = os.path.join(home, "launch", "tab-1.json")
        pid_file = os.path.join(home, "launch", "tab-1.pid")
        command, args, env, settle = started[0]
        self.assertEqual(command, "C:\\L\\wt.exe")
        self.assertEqual(
            args,
            ["-w", "agent-tabs", "new-tab", "--title", "Claude Code", "pwsh.exe", "-NoLogo", "-NoExit", "-ExecutionPolicy", "Bypass", "-File",
             "C:\\plugin\\launch\\agent-launch.ps1", spec_file],
        )  # fmt: skip
        self.assertEqual(env, {"LOCALAPPDATA": "C:\\L", "KEEP": "1"})
        self.assertEqual(settle, wt.WT_SETTLE_MS)
        self.assertEqual(written.files[spec_file], power_shell_spec(SPEC.with_pid_file(pid_file)))
        self.assertEqual(
            {k: v for k, v in tab.items() if k != "createdAt"},
            {
                "id": "tab-1",
                "terminal": "windows-terminal",
                "agent": "claude",
                "path": "/work/app",
                "pidFile": pid_file,
                "window": "agent-tabs",
            },
        )

    def test_close_kills_the_shell_tree_only_when_the_pid_is_a_shell(self) -> None:
        home = temp_home(self)
        pid_file = os.path.join(home, "t.pid")
        with open(pid_file, "w", encoding="utf-8") as f:
            f.write("4321\n")
        runner = Recorder(lambda argv: ok('"pwsh.exe","4321","Console","1","1 K"\r\n') if argv[0] == "tasklist.exe" else ok())
        with mock.patch.object(wt, "run", runner):
            wt.windows_terminal.close(TerminalContext(home, "", "", {}), {"id": "t", "terminal": "windows-terminal", "pidFile": pid_file})
        self.assertEqual(
            [c["argv"] for c in runner.calls], [["tasklist.exe", "/FO", "CSV", "/NH"], ["taskkill.exe", "/PID", "4321", "/T", "/F"]]
        )
        self.assertFalse(os.path.exists(pid_file))


class TmuxTest(unittest.TestCase):
    def test_open_adds_a_window_to_the_attached_session(self) -> None:
        home = temp_home(self)

        def answer(argv: list[str]) -> RunResult:
            if "list-sessions" in argv:
                return ok("0 0 $2 agents\n1 1700 $1 main\n")
            return ok("@4 $1 999 /tmp/tmux-1/default\n")

        runner = Recorder(answer)
        written = Written()
        ctx = TerminalContext(home, "/plugin/launch", "", {"SHELL": "/bin/bash", "CLAUDECODE": "1"})
        with (
            mock.patch.object(tmux, "_find_tmux", lambda ctx: "/usr/bin/tmux"),
            mock.patch.object(tmux, "run", runner),
            mock.patch.object(tmux, "write_new_private_file", written),
        ):
            tab = tmux.tmux.open(ctx, SPEC, "Claude Code", OpenOptions(focus=False))
        spec_file = os.path.join(home, "launch", "tab-1.spec")
        launcher = os.path.join("/plugin/launch", "agent-launch.sh")
        shell = login_shell("/bin/bash", "linux")
        self.assertEqual(
            runner.calls[0]["argv"],
            ["/usr/bin/tmux", "list-sessions", "-F", "#{session_attached} #{session_last_attached} #{session_id} #{session_name}"],
        )
        self.assertEqual(
            runner.calls[1]["argv"],
            ["/usr/bin/tmux", "new-window", "-d", "-P", "-F", "#{window_id} #{session_id} #{pid} #{socket_path}", "-t", "$1:", "-n", "Claude Code", "--",
             "/usr/bin/env", f"IDE_AGENT_TABS_LAUNCHER={launcher}", f"IDE_AGENT_TABS_SPEC={spec_file}", *surface_argv(shell)],
        )  # fmt: skip
        self.assertNotIn("CLAUDECODE", runner.calls[1]["env"])
        self.assertEqual(written.files[spec_file], posix_spec(SPEC))
        self.assertEqual(tab["terminalId"], "@4")
        self.assertEqual(tab["serverPid"], 999)
        self.assertNotIn("note", tab)

    def test_a_detached_session_comes_with_a_note_and_close_checks_the_server(self) -> None:
        home = temp_home(self)
        runner = Recorder(lambda argv: RunResult(1, "", "no server running on /tmp/x") if "list-sessions" in argv else ok("@1 $0 77 /s\n"))
        with (
            mock.patch.object(tmux, "_find_tmux", lambda ctx: "/usr/bin/tmux"),
            mock.patch.object(tmux, "run", runner),
            mock.patch.object(tmux, "write_new_private_file", Written()),
        ):
            tab = tmux.tmux.open(TerminalContext(home, "/p", "", {}), SPEC, "C", OpenOptions("dedicated"))
        self.assertEqual(runner.calls[1]["argv"][1:5], ["new-session", "-d", "-s", "agent-tabs"])
        self.assertEqual(
            tab["note"],
            'No tmux client is attached, so the tab opened in the detached session "agent-tabs". Run: tmux attach -t agent-tabs',
        )
        closer = Recorder(lambda argv: ok("77 @1\n") if "list-windows" in argv else ok())
        with mock.patch.object(tmux, "_find_tmux", lambda ctx: "/usr/bin/tmux"), mock.patch.object(tmux, "run", closer):
            self.assertEqual(tmux.tmux.alive(TerminalContext(home, "/p", "", {}), [tab]), {"tab-1"})
            tmux.tmux.close(TerminalContext(home, "/p", "", {}), tab)
        self.assertEqual(closer.calls[-1]["argv"], ["/usr/bin/tmux", "-S", "/s", "kill-window", "-t", "@1"])


class KittyTest(unittest.TestCase):
    def test_open_launches_through_remote_control(self) -> None:
        home = temp_home(self)

        def answer(argv: list[str]) -> RunResult:
            if argv[-1] == "ls":
                return ok('[{"id": 1, "tabs": [{"windows": [{"id": 3}]}]}]')
            return ok("17\n")

        runner = Recorder(answer)
        ctx = TerminalContext(home, "/p", "", {"SHELL": "/usr/bin/fish"})
        with (
            mock.patch.object(kitty, "_find_kitty", lambda ctx: "/usr/bin/kitty"),
            mock.patch.object(kitty, "_find_kitten", lambda exe, path: "/usr/bin/kitten"),
            mock.patch.object(kitty, "kitty_addresses", lambda platform, env: ["unix:/run/kitty-agent-tabs-5"]),
            mock.patch.object(kitty, "run", runner),
            mock.patch.object(kitty, "write_new_private_file", Written()),
        ):
            tab = kitty.kitty.open(ctx, SPEC, "Claude Code", OpenOptions())
        spec_file = os.path.join(home, "launch", "tab-1.spec")
        shell = login_shell("/usr/bin/fish", "linux")
        self.assertEqual(
            runner.calls[-1]["argv"],
            ["/usr/bin/kitten", "@", "--to", "unix:/run/kitty-agent-tabs-5", "launch", "--type=tab", "--cwd", "/work/app",
             "--env", f"IDE_AGENT_TABS_LAUNCHER={os.path.join('/p', 'agent-launch.fish')}", "--env", f"IDE_AGENT_TABS_SPEC={spec_file}",
             "--tab-title", "Claude Code", "--", *surface_argv(shell)],
        )  # fmt: skip
        self.assertEqual((tab["terminalId"], tab["socket"]), ("17", "unix:/run/kitty-agent-tabs-5"))


class WeztermTest(unittest.TestCase):
    def test_open_spawns_a_pane_in_a_running_gui(self) -> None:
        home = temp_home(self)
        runner = Recorder(lambda argv: ok("12\n"))
        ctx = TerminalContext(home, "/p", "", {"SHELL": "/bin/zsh", "IDE_AGENT_TABS_AGENT": "x"}, "pwsh.exe")
        with (
            mock.patch.object(wezterm, "_find_wezterm", lambda ctx: "/usr/bin/wezterm"),
            mock.patch.object(wezterm, "_gui_sockets", lambda env: ["/run/gui-sock-5"]),
            mock.patch.object(wezterm, "run", runner),
            mock.patch.object(wezterm, "write_new_private_file", Written()),
        ):
            tab = wezterm.wezterm.open(ctx, SPEC, "Claude Code", OpenOptions())
        windows = sys.platform == "win32"
        spec_file = os.path.join(home, "launch", f"tab-1{'.json' if windows else '.spec'}")
        if windows:
            argv = [
                "pwsh.exe",
                "-NoLogo",
                "-NoExit",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                os.path.join("/p", "agent-launch.ps1"),
                spec_file,
            ]
        else:
            shell = login_shell("/bin/zsh", platform_name())
            argv = argv_mode_command(shell, os.path.join("/p", "agent-launch.sh"), spec_file)
        call = runner.calls[0]
        self.assertEqual(call["argv"], ["/usr/bin/wezterm", "cli", "--no-auto-start", "spawn", "--cwd", "/work/app", "--", *argv])
        self.assertEqual(call["env"]["WEZTERM_UNIX_SOCKET"], "/run/gui-sock-5")
        self.assertNotIn("IDE_AGENT_TABS_AGENT", call["env"])
        self.assertEqual((tab["terminalId"], tab["socket"]), ("12", "/run/gui-sock-5"))


class GhosttyLinuxTest(unittest.TestCase):
    def test_open_on_linux_starts_one_ghostty_window_per_agent(self) -> None:
        home = temp_home(self)
        started: list[tuple[str, list[str], dict[str, str]]] = []
        written = Written()
        with (
            mock.patch.object(ghostty, "sys", types.SimpleNamespace(platform="linux")),
            mock.patch.object(ghostty, "platform_name", lambda: "linux"),
            mock.patch.object(ghostty, "_find_on_linux", lambda ctx: "/usr/bin/ghostty"),
            mock.patch.object(ghostty, "start_detached", lambda c, a, e, s: started.append((c, a, dict(e)))),
            mock.patch.object(ghostty, "write_new_private_file", written),
        ):
            tab = ghostty.ghostty.open(TerminalContext(home, "/p", "", {"SHELL": "/bin/bash"}), SPEC, "Claude Code", OpenOptions())
        spec_file = os.path.join(home, "launch", "tab-1.spec")
        pid_file = os.path.join(home, "launch", "tab-1.pid")
        command, args, env = started[0]
        self.assertEqual(command, "/usr/bin/ghostty")
        self.assertEqual(args, ghostty.ghostty_linux_args("/work/app", login_shell("/bin/bash", "linux")))
        self.assertEqual(env["IDE_AGENT_TABS_SPEC"], spec_file)
        self.assertEqual(env["IDE_AGENT_TABS_LAUNCHER"], os.path.join("/p", "agent-launch.sh"))
        self.assertEqual(written.files[spec_file], posix_spec(SPEC.with_pid_file(pid_file)))
        self.assertEqual(tab["pidFile"], pid_file)


class FakePaths(Paths):
    def __init__(self, known: dict[str, str]) -> None:
        super().__init__()
        self.known = known

    def to_wsl(self, windows_path: str) -> str | None:
        return self.known.get(windows_path)


WINDOWS_PROFILE = "C:\\Users\\a"
ALIAS = f"{WINDOWS_PROFILE}\\AppData\\Local\\Microsoft\\WindowsApps\\wt.exe"
WSL_ENV = {"WSL_DISTRO_NAME": "Ubuntu-22.04", "SHELL": "/bin/bash", "KEEP": "1", "IDE_AGENT_TABS_ID": "me"}
CALLER = {"id": "c", "terminal": "windows-terminal", "pidFile": "/h/c.pid"}


def wsl_driver(
    known: dict[str, str] | None = None,
    profile: str | None = WINDOWS_PROFILE,
    interop: bool = True,
    wsl: bool = True,
) -> wsl_wt.WslWindowsTerminal:
    return wsl_wt.WslWindowsTerminal(FakePaths(known or {}), lambda: profile, lambda: interop, lambda env: wsl)


class WslWindowsTerminalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)
        self.bin = temp_home(self, "iat-wt-")
        self.wt = os.path.join(self.bin, "wt.exe")
        with open(self.wt, "w", encoding="utf-8"):
            pass
        self.started: list[tuple[str, list[str], dict[str, str], float, str | None]] = []
        self.written = Written()

    def ctx(self, env: dict[str, str] | None = None, scripts: str = "/plugin/launch", home: str | None = None) -> TerminalContext:
        return TerminalContext(home or self.home, scripts, self.bin, WSL_ENV if env is None else env)

    def open(self, options: OpenOptions | None = None, title: str = "Claude; Code", **ctx: Any) -> Any:
        def start(c: str, a: list[str], e: Any, s: float, cwd: str | None = None) -> None:
            self.started.append((c, a, dict(e), s, cwd))

        with (
            mock.patch.object(wsl_wt, "start_detached", start),
            mock.patch.object(wsl_wt, "write_new_private_file", self.written),
        ):
            return wsl_driver().open(self.ctx(**ctx), SPEC, title, options)

    def argv(self, window: str, *profile: str, home: str | None = None) -> list[str]:
        return [
            "-w", window, "new-tab", "--title", "Claude\u00a0Code", *profile,
            "wsl.exe", "-d", "Ubuntu-22.04", "--cd", "~", "-e", "/bin/sh",
            os.path.join("/plugin/launch", "agent-launch.wsl"), "/bin/bash", os.path.join("/plugin/launch", "agent-launch.sh"),
            os.path.join(home or self.home, "launch", "tab-1.spec"),
        ]  # fmt: skip

    def test_open_starts_wt_in_the_dedicated_window_and_records_the_pid_file(self) -> None:
        tab = self.open(OpenOptions("dedicated"))
        spec_file = os.path.join(self.home, "launch", "tab-1.spec")
        pid_file = os.path.join(self.home, "launch", "tab-1.pid")
        command, args, env, settle, cwd = self.started[0]
        self.assertEqual(command, self.wt)
        self.assertEqual(args, self.argv("agent-tabs"))
        self.assertEqual(env, {"WSL_DISTRO_NAME": "Ubuntu-22.04", "SHELL": "/bin/bash", "KEEP": "1"})
        self.assertEqual(settle, wt.WT_SETTLE_MS)
        self.assertEqual(cwd, self.bin)
        self.assertEqual(self.written.files[spec_file], posix_spec(SPEC.with_pid_file(pid_file)))
        self.assertEqual(
            {k: v for k, v in tab.items() if k != "createdAt"},
            {
                "id": "tab-1",
                "terminal": "windows-terminal",
                "agent": "claude",
                "path": "/work/app",
                "pidFile": pid_file,
                "window": "agent-tabs",
            },
        )

    def test_open_uses_the_last_window_and_leaves_it_out_of_the_record(self) -> None:
        tab = self.open(OpenOptions("last"))
        self.assertEqual(self.started[0][1], self.argv("0"))
        self.assertNotIn("window", tab)
        self.open(None)
        self.assertEqual(self.started[1][1], self.argv("0"))

    def test_open_near_a_caller_tab_uses_its_window(self) -> None:
        tab = self.open(OpenOptions("dedicated", {**CALLER, "window": "agent-tabs"}))
        self.assertEqual(self.started[0][1], self.argv("agent-tabs"))
        self.assertEqual(tab["window"], "agent-tabs")
        self.open(OpenOptions("dedicated", {**CALLER, "window": "named"}))
        self.assertEqual(self.started[1][1], self.argv("named"))
        tab = self.open(OpenOptions("dedicated", CALLER))
        self.assertEqual(self.started[2][1], self.argv("0"))
        self.assertNotIn("window", tab)

    def test_open_passes_the_profile_only_when_one_is_set(self) -> None:
        self.open(OpenOptions("last"))
        self.open(OpenOptions("last", None, None, None))
        self.open(OpenOptions("last", None, None, "Ubuntu"))
        self.assertEqual([a[1] for a in self.started], [self.argv("0"), self.argv("0"), self.argv("0", "-p", "Ubuntu")])

    def test_open_runs_the_shell_the_environment_names_with_its_launcher(self) -> None:
        self.open(OpenOptions("last"), env={**WSL_ENV, "SHELL": "/usr/bin/fish"})
        args = self.started[0][1]
        self.assertEqual(args[-4:], [
            os.path.join("/plugin/launch", "agent-launch.wsl"), "/usr/bin/fish", os.path.join("/plugin/launch", "agent-launch.fish"),
            os.path.join(self.home, "launch", "tab-1.spec"),
        ])  # fmt: skip

    def test_open_refuses_what_the_wt_command_line_cannot_carry(self) -> None:
        bad_ctx: list[dict[str, Any]] = [
            {"home": "/h;x"},
            {"home": '/h"x'},
            {"home": "/h x"},
            {"home": "/h\nx"},
            {"scripts": "/p;q"},
            {"scripts": '/p"q'},
            {"scripts": "/p q"},
            {"env": {**WSL_ENV, "WSL_DISTRO_NAME": "Ubuntu 22"}},
            {"env": {**WSL_ENV, "WSL_DISTRO_NAME": "Ub;untu"}},
            {"env": {**WSL_ENV, "WSL_DISTRO_NAME": 'Ub"untu'}},
            {"env": {**WSL_ENV, "WSL_DISTRO_NAME": "-Ubuntu"}},
            {"env": {**WSL_ENV, "WSL_DISTRO_NAME": ""}},
        ]
        for ctx in bad_ctx:
            with self.subTest(ctx=ctx), self.assertRaises(ValueError):
                self.open(OpenOptions("last"), **ctx)
        for options in (
            OpenOptions("last", {**CALLER, "window": "a;b"}),
            OpenOptions("last", {**CALLER, "window": "a b"}),
            OpenOptions("last", {**CALLER, "window": 'a"b'}),
            OpenOptions("last", None, None, "Ubuntu Preview"),
            OpenOptions("last", None, None, "Ubu;ntu"),
            OpenOptions("last", None, None, 'Ubu"ntu'),
            OpenOptions("last", None, None, "Ubu\x07ntu"),
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.open(options)
        with self.assertRaises(ValueError):
            self.open(OpenOptions("last"), title='Say "hi"')
        self.assertEqual(self.started, [])
        self.assertEqual(self.written.files, {})

    def test_a_title_with_a_semicolon_or_line_break_opens_with_them_replaced(self) -> None:
        self.open(OpenOptions("last"), title="A; B\nC")
        self.assertEqual(self.started[0][1][4], "A\u00a0B\u00a0C")

    def test_a_failed_start_removes_the_spec_file(self) -> None:
        def fail(*_a: Any) -> None:
            raise RuntimeError("wt.exe exited with code 1")

        discarded: list[str] = []
        with (
            mock.patch.object(wsl_wt, "start_detached", fail),
            mock.patch.object(wsl_wt, "write_new_private_file", self.written),
            mock.patch.object(driver_module, "discard_file", discarded.append),
            self.assertRaises(RuntimeError),
        ):
            wsl_driver().open(self.ctx(), SPEC, "t", OpenOptions("last"))
        self.assertEqual(discarded, [os.path.join(self.home, "launch", "tab-1.spec")])

    def test_open_without_wt_fails_clearly(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "wt.exe"):
            wsl_driver().open(TerminalContext(self.home, "/p", "", WSL_ENV), SPEC, "t")

    def test_available_needs_wsl_interop_a_distribution_name_and_wt(self) -> None:
        ctx = self.ctx()
        self.assertTrue(wsl_driver().available(ctx))
        self.assertFalse(wsl_driver(interop=False).available(ctx))
        self.assertFalse(wsl_driver(wsl=False).available(ctx))
        self.assertFalse(wsl_driver().available(self.ctx(env={"SHELL": "/bin/bash"})))
        self.assertFalse(wsl_driver().available(self.ctx(env={**WSL_ENV, "WSL_DISTRO_NAME": "bad name"})))
        self.assertFalse(wsl_driver().available(TerminalContext(self.home, "/p", "", WSL_ENV)))

    def test_available_finds_wt_in_the_windows_profile_when_it_is_not_on_the_path(self) -> None:
        ctx = TerminalContext(self.home, "/p", "", WSL_ENV)
        asked: list[str] = []

        def profile() -> str | None:
            asked.append("profile")
            return WINDOWS_PROFILE

        driver = wsl_wt.WslWindowsTerminal(FakePaths({ALIAS: self.wt}), profile, lambda: True, lambda env: True)
        self.assertTrue(driver.available(ctx))
        self.assertTrue(driver.available(ctx))
        self.assertEqual(asked, ["profile"], "a found alias is cached")
        self.assertFalse(wsl_driver({ALIAS: os.path.join(self.bin, "missing.exe")}).available(ctx))
        self.assertFalse(wsl_driver({}).available(ctx))
        self.assertFalse(wsl_driver({ALIAS: self.wt}, profile=None).available(ctx))

    def pid_tab(self, pid: int = 4321) -> TerminalTab:
        pid_file = os.path.join(self.home, "t.pid")
        with open(pid_file, "w", encoding="utf-8") as f:
            f.write(f"{pid}\n")
        return {"id": "t", "terminal": "windows-terminal", "agent": "a", "path": "/", "createdAt": 0, "pidFile": pid_file}

    def test_alive_reads_the_pid_files_of_the_tabs(self) -> None:
        tab = self.pid_tab()
        gone: TerminalTab = {**tab, "id": "gone", "pidFile": os.path.join(self.home, "gone.pid")}
        with mock.patch.object(processes, "shell_running", lambda pid: pid == 4321):
            self.assertEqual(wsl_driver().alive(self.ctx(), [tab, gone]), {"t"})

    @unittest.skipIf(sys.platform == "win32", "close sends SIGHUP to a process group")
    def test_close_hangs_up_the_shells_process_group_and_removes_the_pid_file(self) -> None:
        tab = self.pid_tab()
        killed: list[tuple[int, int]] = []
        with (
            mock.patch.object(processes, "shell_running", lambda pid: True),
            mock.patch.object(processes.os, "killpg", lambda pid, sig: killed.append((pid, int(sig))), create=True),
        ):
            wsl_driver().close(self.ctx(), tab)
        self.assertEqual(killed, [(4321, 1)])
        self.assertFalse(os.path.exists(tab["pidFile"]))
        with self.assertRaisesRegex(RuntimeError, "no running shell"):
            wsl_driver().close(self.ctx(), tab)

    def test_the_driver_is_a_tracked_tab_that_takes_no_input(self) -> None:
        driver = wsl_driver()
        self.assertEqual((driver.name, driver.label, driver.can_input), ("windows-terminal", "Windows Terminal", False))
        self.assertEqual(driver.capabilities, {"open": "tab", "list": "tracked", "close": "best-effort"})


class SpecTest(unittest.TestCase):
    def test_power_shell_spec_lists_env_pairs(self) -> None:
        self.assertEqual(
            json.loads(power_shell_spec(SPEC))["env"],
            [{"name": "A", "value": "1"}],
        )


if __name__ == "__main__":
    unittest.main()
