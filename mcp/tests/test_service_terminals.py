from __future__ import annotations

import json
import ntpath
import os
import threading
import time
import unittest
from collections.abc import Sequence
from typing import Any

from fake_ide import FakeIde, fake_ide
from ide_agent_tabs import terminals
from ide_agent_tabs.clock import iso, now_ms, parse_iso
from ide_agent_tabs.detection import detect_ori
from ide_agent_tabs.list_ides_cli import SessionPresence
from ide_agent_tabs.processes import RunResult
from ide_agent_tabs.service import FRESH_TAB_START_MS, Service, ServiceDeps, ToolError
from ide_agent_tabs.spec import LaunchSpec
from ide_agent_tabs.terminals.driver import OpenOptions, TerminalContext, TerminalDriver, TerminalTab, caps
from ide_agent_tabs.terminals.powershell import ShellProbe
from ide_agent_tabs.terminals.rex import Rex
from support import temp_home
from test_messaging import session
from test_service import STUDIO, FakeLauncher, FakeRex, FakeTerminal, Setup, write

MSI = "C:/Program Files/PowerShell/7/pwsh.exe"
STORE = "C:/Users/a/AppData/Local/Microsoft/WindowsApps/pwsh.exe"
CUSTOM = "D:/tools/pwsh.exe"
MSI_WIN = ntpath.normpath(MSI)


class ShellRecorder(TerminalDriver):
    name = "fake-term"
    label = "Fake Terminal"
    capabilities = caps("tab", "yes", "yes")

    def __init__(self) -> None:
        self.seen: list[str | None] = []

    def available(self, ctx: TerminalContext) -> bool:
        return True

    def open(self, ctx: TerminalContext, spec: LaunchSpec, title: str, options: OpenOptions | None = None) -> TerminalTab:
        self.seen.append(ctx.power_shell)
        return {"id": spec.id, "terminal": self.name, "agent": spec.agent, "path": spec.cwd, "createdAt": now_ms()}

    def alive(self, ctx: TerminalContext, tabs: list[TerminalTab]) -> set[str]:
        return set()

    def close(self, ctx: TerminalContext, tab: TerminalTab) -> None:
        pass


class WindowsShells:
    def __init__(self, test: unittest.TestCase, files: list[str]) -> None:
        self.home = temp_home(test, "iat-shell-")
        self.work = temp_home(test, "iat-shell-w-")
        self.ran: list[str] = []
        self.driver = ShellRecorder()
        ids = iter(f"tab-{i}" for i in range(1, 100))

        def version(exe: str) -> str:
            self.ran.append(exe)
            return "7.5.2"

        def probe(run_shells: bool) -> ShellProbe:
            return ShellProbe(
                {"ProgramFiles": "C:\\Program Files", "PATH": ""},
                lambda f: f in files,
                lambda d: ["7"] if d.lower().endswith("powershell") else None,
                lambda _f: None,
                lambda _f: 0,
                version if run_shells else None,
            )

        self.service = Service(
            ServiceDeps(
                home=self.home,
                scripts_dir=self.home,
                platform="win32",
                env={"PATH": ""},
                call_ide=lambda *_a: {},
                drivers=[self.driver],
                new_id=lambda: next(ids),
                shell_probe=probe,
            )
        )


class PowerShellChoiceTest(unittest.TestCase):
    def test_a_windows_terminal_tab_gets_the_power_shell_from_detection_the_setting_or_a_quick_look(self) -> None:
        s = WindowsShells(self, [MSI_WIN, STORE, CUSTOM])
        s.service.open_tab({"path": s.work, "ide": "fake-term"})
        self.assertEqual(s.driver.seen[-1], MSI_WIN)
        self.assertEqual(s.ran, [], "a tab launch never runs a shell")

        shells = [{"path": STORE, "label": "PowerShell 7.6.0 (Store)", "version": "7.6.0", "source": "store"}]
        write(
            os.path.join(s.home, "detected.json"),
            {"version": 1, "detectedAt": iso(now_ms()), "platform": "win32", "terminals": [], "shells": shells},
        )
        s.service.open_tab({"path": s.work, "ide": "fake-term"})
        self.assertEqual(s.driver.seen[-1], STORE)

        write(os.path.join(s.home, "config.json"), {"shell": CUSTOM})
        s.service.open_tab({"path": s.work, "ide": "fake-term"})
        self.assertEqual(s.driver.seen[-1], CUSTOM)

    def test_refresh_detection_writes_the_terminals_and_shells_running_each_shell_once_at_most(self) -> None:
        s = WindowsShells(self, [MSI_WIN])
        detection = s.service.refresh_detection()
        self.assertEqual(detection["terminals"], [{"id": "fake-term", "name": "Fake Terminal"}])
        self.assertEqual(detection["shells"], [{"path": MSI_WIN, "label": "PowerShell 7.5.2 (MSI)", "version": "7.5.2", "source": "msi"}])
        with open(os.path.join(s.home, "detected.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), detection)
        self.assertEqual(len(s.ran), 1)
        s.service.refresh_detection()
        self.assertEqual(len(s.ran), 1, "an unchanged shell keeps its detected version")


class OriDetectionTest(unittest.TestCase):
    def test_ori_detection_keeps_only_the_agents_ori_can_launch_and_a_missing_ori_is_none(self) -> None:
        calls: list[list[str]] = []

        def runner(_exe: str, args: list[str]) -> RunResult:
            calls.append(args)
            launchable: list[dict[str, Any]] = [
                {"kind": "claude", "installed": True},
                {"kind": "grok", "installed": False},
                {"kind": "codex", "installed": True},
            ]
            data: dict[str, Any] = {"version": "0.14.3+6e62568"} if args[0] == "--version" else {"launchable": launchable}
            return RunResult(0, json.dumps({"ok": True, "data": data}), "")

        self.assertEqual(
            detect_ori("C:\\bin\\ori.exe", runner), {"path": "C:\\bin\\ori.exe", "version": "0.14.3", "agents": ["claude", "codex"]}
        )
        self.assertEqual(sorted(" ".join(a) for a in calls), ["--version --json", "harness list --json"])
        self.assertIsNone(detect_ori(None, runner))
        self.assertEqual(detect_ori("ori", lambda _e, _a: RunResult(1, "not json", "")), {"path": "ori", "version": "", "agents": []})


class TerminalRoutingTest(unittest.TestCase):
    def test_tab_routing_caller_opens_a_terminal_callers_tab_in_its_own_window_even_when_an_ide_has_the_project(self) -> None:
        s = Setup(self, env={"PATH": "", "IDE_AGENT_TABS_ID": "term-1"})
        ide = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        caller = s.service.open_tab({"path": s.other, "ide": "fake-term"})
        self.assertEqual(caller["id"], "term-1")

        self.assertEqual(s.service.open_tab({"path": s.work, "prompt": "p"})["ide"], "jetbrains-1", "the default keeps project routing")

        write(os.path.join(s.home, "config.json"), {"terminal": "fake-term", "tabRouting": "caller", "terminalWindow": "dedicated"})
        by_caller = s.service.open_tab({"path": s.work, "prompt": "c"})
        self.assertEqual((by_caller["ide"], by_caller["reason"]), ("fake-term", "tabRouting is caller; the caller's terminal window"))
        options = s.terminal.opened[-1][2]
        assert options is not None and options.near is not None
        self.assertEqual((options.window, options.near["id"]), ("dedicated", "term-1"))

        named = s.service.open_tab({"path": s.work, "prompt": "n", "ide": "jetbrains-1"})
        self.assertEqual(named["ide"], "jetbrains-1", "a named ide wins over tabRouting")

    def test_open_tab_passes_a_model_and_via_to_the_ide_and_builds_the_model_flag_into_a_terminal_launch(self) -> None:
        s = Setup(self)
        ide = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        s.service.open_tab({"path": s.work, "agent": "codex", "model": "gpt-5.5", "via": "direct"})
        route, body = ide.requests[-1]
        self.assertEqual(route, "open")
        self.assertEqual(body, {"path": s.work, "agent": "codex", "model": "gpt-5.5", "via": "direct", "focus": False})

        s.service.open_tab({"path": s.work, "agent": "claude", "model": "opus", "ide": "fake-term"})
        self.assertEqual(s.terminal.opened[-1][0].args[:2], ["--model", "opus"])
        with self.assertRaisesRegex(ToolError, "claude can't launch through Ori: Ori isn't installed"):
            s.service.open_tab({"path": s.work, "agent": "claude", "via": "ori", "ide": "fake-term"})
        with self.assertRaisesRegex(ToolError, "model must match"):
            s.service.open_tab({"path": s.work, "model": "two words"})

    def test_an_ori_agent_name_opens_the_base_agent_through_ori_whatever_show_ori_agents_says(self) -> None:
        s = Setup(self)
        ori = {"path": "/usr/bin/ori", "version": "0.14.3", "agents": ["claude", "qwen"]}
        write(
            os.path.join(s.home, "detected.json"),
            {"version": 1, "detectedAt": iso(now_ms()), "platform": "linux", "terminals": [], "shells": [], "ori": ori},
        )
        opened = s.service.open_tab({"path": s.work, "agent": "ori:claude", "ide": "fake-term"})
        self.assertEqual((opened["agent"], opened["via"]), ("claude", "ori"))
        spec = s.terminal.opened[-1][0]
        self.assertEqual((spec.agent, spec.command, spec.args[0]), ("claude", "ori", "claude"))
        with self.assertRaisesRegex(ToolError, '^agent ori:claude opens through Ori, so via must be "ori" or left out$'):
            s.service.open_tab({"path": s.work, "agent": "ori:claude", "via": "direct", "ide": "fake-term"})
        with self.assertRaisesRegex(ToolError, "^qwen can't launch through Ori: Ori has no qwen launcher$"):
            s.service.open_tab({"path": s.work, "agent": "ori:qwen", "ide": "fake-term"})
        with self.assertRaisesRegex(ToolError, "^unknown agent: nobody$"):
            s.service.open_tab({"path": s.work, "agent": "ori:nobody", "ide": "fake-term"})

        ide = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        s.service.open_tab({"path": s.work, "agent": "ori:codex"})
        self.assertEqual(ide.requests[-1], ("open", {"path": s.work, "agent": "codex", "via": "ori", "focus": False}))

        write(
            os.path.join(s.home, "detected.json"),
            {"version": 1, "detectedAt": iso(now_ms()), "platform": "linux", "terminals": [], "shells": []},
        )
        with self.assertRaisesRegex(ToolError, "^claude can't launch through Ori: Ori isn't installed$"):
            s.service.open_tab({"path": s.work, "agent": "ori:claude", "ide": "fake-term"})

    def test_the_local_codex_rows_and_the_codex_local_alias_open_whatever_the_toggles_say(self) -> None:
        s = Setup(self)
        for agent, opens, provider in (
            ("codex-lmstudio", "codex-lmstudio", "lmstudio"),
            ("codex-ollama", "codex-ollama", "ollama"),
            ("codex-local", "codex-ollama", "ollama"),
        ):
            with self.subTest(agent=agent):
                opened = s.service.open_tab({"path": s.work, "agent": agent, "ide": "fake-term"})
                self.assertEqual(opened["agent"], opens)
                spec = s.terminal.opened[-1][0]
                self.assertEqual((spec.agent, spec.command), (opens, "codex"))
                self.assertEqual(spec.args[-3:], ["--oss", "--local-provider", provider])

    def test_a_tab_opened_without_a_prompt_counts_as_idle_once_it_has_had_time_to_start(self) -> None:
        s = Setup(self)
        ide = fake_ide(self, product="Fake Studio", projects=[{"name": "proj", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        prompted = s.service.open_tab({"path": s.work, "prompt": "go", "model": "claude-opus-5-5"})
        self.assertEqual(
            s.presence.files[prompted["id"]],
            {"id": prompted["id"], "via": "direct", "project": "app", "model": "claude-opus-5-5", "product": "Fake Studio"},
            "a tab with a prompt reports its state itself and keeps the model and IDE product it opened with",
        )
        before = now_ms()
        fresh = s.service.open_tab({"path": s.work})
        presence = s.presence.files[fresh["id"]]
        self.assertEqual((presence["state"], presence["host"]), ("idle", "jetbrains-1"))
        self.assertNotIn("model", presence)
        self.assertGreaterEqual(parse_iso(presence["stateAt"]) or 0, before + FRESH_TAB_START_MS)


class OriSideBySideTest(unittest.TestCase):
    def test_a_claude_tab_and_an_ori_claude_tab_for_one_folder_are_two_listed_sessions(self) -> None:
        home = temp_home(self)
        work = temp_home(self, "iat-work-")
        ori = {"path": "/usr/bin/ori", "version": "0.14.3", "agents": ["claude"]}
        write(
            os.path.join(home, "detected.json"),
            {"version": 1, "detectedAt": iso(now_ms()), "platform": "linux", "terminals": [], "shells": [], "ori": ori},
        )
        ids = iter(["tab-direct", "tab-ori"])
        service = Service(
            ServiceDeps(
                home=home,
                scripts_dir=home,
                platform="linux",
                env={"PATH": ""},
                call_ide=lambda *_a: {},
                drivers=[FakeTerminal()],
                new_id=lambda: next(ids),
                presence=SessionPresence(),
            )
        )
        direct = service.open_tab({"path": work, "agent": "claude", "ide": "fake-term"})
        through_ori = service.open_tab({"path": work, "agent": "ori:claude", "ide": "fake-term"})
        self.assertEqual((direct["id"], through_ori["id"]), ("tab-direct", "tab-ori"))
        first = session(self, home, direct["id"], "claude", 1)
        session(self, home, through_ori["id"], "claude", 2)
        rows = first.list_sessions()["sessions"]
        self.assertEqual(
            sorted((r["id"], r["agent"], r["via"]) for r in rows), [("tab-direct", "claude", "direct"), ("tab-ori", "claude", "ori")]
        )


class NamedTerminal(FakeTerminal):
    def __init__(self, name: str, ok: bool = True) -> None:
        super().__init__(ok)
        self.name = name


def terminal_service(test: unittest.TestCase, config: dict[str, Any], drivers: Sequence[TerminalDriver], env: dict[str, str]) -> Service:
    home = temp_home(test)
    write(os.path.join(home, "config.json"), config)
    ids = iter(f"tab-{i}" for i in range(1, 100))
    return Service(
        ServiceDeps(
            home=home,
            scripts_dir=home,
            platform="linux",
            env=env,
            call_ide=lambda *_a: {},
            drivers=drivers,
            new_id=lambda: next(ids),
            presence=SessionPresence(),
        )
    )


class TerminalFallbackTest(unittest.TestCase):
    def test_a_configured_terminal_the_server_cannot_drive_falls_back_to_the_platform_default_and_says_so(self) -> None:
        work = temp_home(self, "iat-work-")
        tmux = NamedTerminal("tmux")
        service = terminal_service(self, {"terminal": "windows-terminal"}, [tmux], {"PATH": ""})
        opened = service.open_tab({"path": work})
        self.assertEqual(opened["ide"], "tmux")
        self.assertEqual(
            opened["reason"], 'config.json names terminal "windows-terminal", which isn\'t available here; platform default terminal'
        )
        self.assertEqual(len(tmux.opened), 1)

    def test_a_configured_terminal_that_is_installed_but_unavailable_falls_back_too(self) -> None:
        work = temp_home(self, "iat-work-")
        tmux, wezterm = NamedTerminal("tmux"), NamedTerminal("wezterm", ok=False)
        service = terminal_service(self, {"terminal": "wezterm"}, [wezterm, tmux], {"PATH": ""})
        opened = service.open_tab({"path": work})
        self.assertEqual(opened["ide"], "tmux")
        self.assertIn('names terminal "wezterm"', opened["reason"])
        self.assertEqual(wezterm.opened, [])

    def test_a_configured_terminal_that_is_available_opens_without_a_fallback_reason(self) -> None:
        work = temp_home(self, "iat-work-")
        service = terminal_service(self, {"terminal": "tmux"}, [NamedTerminal("tmux")], {"PATH": ""})
        self.assertEqual(service.open_tab({"path": work})["reason"], "no IDE is running; preferred terminal from config.json")

    def test_with_no_terminal_available_the_configured_name_is_still_an_error(self) -> None:
        work = temp_home(self, "iat-work-")
        service = terminal_service(self, {"terminal": "windows-terminal"}, [NamedTerminal("tmux", ok=False)], {"PATH": ""})
        with self.assertRaisesRegex(
            ToolError, 'config.json names terminal "windows-terminal", which this server can\'t drive on this OS; supported: none'
        ):
            service.open_tab({"path": work})

    def test_under_wsl_the_default_is_windows_terminal_then_tmux(self) -> None:
        work = temp_home(self, "iat-work-")
        env = {"PATH": "", "WSL_DISTRO_NAME": "Ubuntu"}
        both = [NamedTerminal("ghostty"), NamedTerminal("tmux"), NamedTerminal("windows-terminal")]
        self.assertEqual(terminal_service(self, {}, both, env).open_tab({"path": work})["ide"], "windows-terminal")
        without = [NamedTerminal("ghostty"), NamedTerminal("tmux"), NamedTerminal("windows-terminal", ok=False)]
        self.assertEqual(terminal_service(self, {}, without, env).open_tab({"path": work})["ide"], "tmux")
        linux = [NamedTerminal("ghostty"), NamedTerminal("tmux")]
        self.assertEqual(terminal_service(self, {}, linux, {"PATH": ""}).open_tab({"path": work})["ide"], "ghostty")

    def test_windows_terminal_profile_reaches_the_driver_options(self) -> None:
        work = temp_home(self, "iat-work-")
        driver = NamedTerminal("windows-terminal")
        service = terminal_service(self, {"terminal": "windows-terminal", "windowsTerminalProfile": "Ubuntu"}, [driver], {"PATH": ""})
        service.open_tab({"path": work})
        options = driver.opened[0][2]
        assert options is not None
        self.assertEqual(options.windows_terminal_profile, "Ubuntu")


class RexRegistrationTest(unittest.TestCase):
    def test_rex_is_last_in_every_default_order(self) -> None:
        for platform, order in terminals._DEFAULT_ORDER.items():
            with self.subTest(platform=platform):
                self.assertEqual(order[-1], "rex")
                self.assertEqual(order.count("rex"), 1)

    def test_the_default_terminal_is_rex_only_when_nothing_before_it_is_available(self) -> None:
        for platform in terminals._DEFAULT_ORDER:
            with self.subTest(platform=platform):
                self.assertEqual(terminals.default_terminal_name(platform, ["rex"]), "rex")
                self.assertNotEqual(terminals.default_terminal_name(platform, ["rex", *terminals._DEFAULT_ORDER[platform][:-1]]), "rex")

    def test_the_real_driver_list_ends_with_rex_on_every_platform(self) -> None:
        for wsl in (False, True):
            self.assertIsInstance(terminals.drivers_for(wsl)[-1], Rex)

    def test_a_config_naming_rex_selects_it_when_it_is_available(self) -> None:
        work = temp_home(self, "iat-work-")
        rex, tmux = NamedTerminal("rex"), NamedTerminal("tmux")
        opened = terminal_service(self, {"terminal": "rex"}, [tmux, rex], {"PATH": ""}).open_tab({"path": work})
        self.assertEqual(opened["ide"], "rex")
        self.assertEqual(opened["reason"], "no IDE is running; preferred terminal from config.json")
        self.assertEqual((len(rex.opened), len(tmux.opened)), (1, 0))

    def test_a_config_naming_rex_falls_back_when_it_is_not_available(self) -> None:
        work = temp_home(self, "iat-work-")
        rex, tmux = NamedTerminal("rex", ok=False), NamedTerminal("tmux")
        opened = terminal_service(self, {"terminal": "rex"}, [tmux, rex], {"PATH": ""}).open_tab({"path": work})
        self.assertEqual(opened["ide"], "tmux")
        self.assertIn('names terminal "rex"', opened["reason"])

    def test_a_named_terminal_that_is_not_available_raises_with_the_reason(self) -> None:
        work = temp_home(self, "iat-work-")
        service = terminal_service(self, {}, [NamedTerminal("rex", ok=False)], {"PATH": ""})
        with self.assertRaisesRegex(
            ToolError, r"terminal rex is not available on this machine: Fake Terminal was not found on this machine"
        ):
            service.open_tab({"path": work, "ide": "rex"})


if __name__ == "__main__":
    unittest.main()


NOTE_UNAVAILABLE = "tabHost {host} isn't available here, so the tab opened by the usual order."


class FixedTabHostTest(unittest.TestCase):
    def fixed(self, host: str, **deps: Any) -> Setup:
        return Setup(self, config={"tabRouting": "fixed", "tabHost": host, "terminal": "rex"}, **deps)

    def test_a_fixed_terminal_host_takes_the_tab_even_when_an_ide_has_the_project(self) -> None:
        s = self.fixed("rex", terminal=FakeRex())
        ide = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        opened = s.service.open_tab({"path": s.work, "prompt": "p"})
        self.assertEqual((opened["ide"], opened["reason"]), ("rex", "tabRouting is fixed; tabHost rex"))
        self.assertEqual(opened["note"], "hello")
        self.assertEqual([route for route, _ in ide.requests if route == "open"], [])

    def test_a_fixed_host_comes_before_the_caller_terminal(self) -> None:
        s = self.fixed("rex", terminal=FakeRex(), env={"PATH": "", "IDE_AGENT_TABS_ID": "term-1"})
        s.service.open_tab({"path": s.other, "ide": "rex"})
        opened = s.service.open_tab({"path": s.work, "prompt": "p"})
        self.assertEqual(opened["reason"], "tabRouting is fixed; tabHost rex")
        options = s.terminal.opened[-1][2]
        assert options is not None
        self.assertIsNone(options.near)

    def test_tab_host_is_ignored_unless_tab_routing_is_fixed(self) -> None:
        s = Setup(self, config={"tabHost": "rex", "terminal": "rex"}, terminal=FakeRex())
        ide = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        self.assertEqual(s.service.open_tab({"path": s.work, "prompt": "p"})["ide"], "jetbrains-1")

    def test_a_named_ide_wins_over_a_fixed_host(self) -> None:
        s = self.fixed("rex", terminal=FakeRex())
        ide = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        self.assertEqual(s.service.open_tab({"path": s.work, "prompt": "p", "ide": "jetbrains-1"})["ide"], "jetbrains-1")

    def test_a_fixed_ide_host_that_runs_takes_the_tab_over_the_project_ide(self) -> None:
        s = self.fixed("vscode")
        project = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        project.register(s.home, "jetbrains-1")
        editor = fake_ide(self, product="Visual Studio Code", projects=[{"name": "other", "path": s.other, "focused": True}])
        editor.register(s.home, "vscode-1", ide="vscode")
        opened = s.service.open_tab({"path": s.work, "prompt": "p"})
        self.assertEqual(opened["ide"], "vscode-1")
        self.assertTrue(opened["reason"].startswith("tabRouting is fixed; "), opened["reason"])
        self.assertNotIn("note", opened)
        self.assertEqual([route for route, _ in project.requests if route == "open"], [])

    def test_a_fixed_terminal_host_that_is_unavailable_falls_back_to_the_usual_order_with_a_note(self) -> None:
        s = self.fixed("rex", terminal=FakeRex(ok=False))
        ide = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        opened = s.service.open_tab({"path": s.work, "prompt": "p"})
        self.assertEqual(opened["ide"], "jetbrains-1")
        self.assertEqual(opened["note"], NOTE_UNAVAILABLE.format(host="rex"))
        self.assertNotIn("tabRouting is fixed", opened["reason"])

    def test_a_fixed_host_note_joins_the_note_of_the_tab_that_opened(self) -> None:
        s = self.fixed("vscode", terminal=FakeRex())
        opened = s.service.open_tab({"path": s.work, "prompt": "p"}, start_ide=False)
        self.assertEqual(opened["ide"], "rex")
        self.assertEqual(opened["note"], f"{NOTE_UNAVAILABLE.format(host='vscode')} hello")

    def test_a_fixed_ide_host_that_is_not_running_starts_when_the_open_may_start_it(self) -> None:
        holder: dict[str, Setup] = {}

        def register_later(folder: str) -> None:
            def later() -> None:
                time.sleep(0.05)
                ide = FakeIde("Android Studio", [{"name": "w", "path": folder, "focused": True}])
                self.addCleanup(ide.close)
                ide.register(holder["s"].home, "jetbrains-9")

            threading.Thread(target=later, daemon=True).start()

        launcher = FakeLauncher([STUDIO], register_later)
        s = Setup(self, config={"tabRouting": "fixed", "tabHost": "android-studio", "ideStartTimeoutSec": 5}, ides=launcher)
        holder["s"] = s
        opened = s.service.open_tab({"path": s.work, "prompt": "p"})
        self.assertEqual(opened["ide"], "jetbrains-9")
        self.assertEqual(opened["reason"], "tabRouting is fixed; started Android Studio")
        self.assertEqual(launcher.launches[0][1], s.work)

    def test_a_fixed_ide_host_that_is_not_running_is_not_started_when_the_open_may_not_start_it(self) -> None:
        launcher = FakeLauncher([STUDIO])
        s = Setup(self, config={"tabRouting": "fixed", "tabHost": "android-studio", "terminal": "fake-term"}, ides=launcher)
        opened = s.service.open_tab({"path": s.work, "prompt": "p"}, start_ide=False)
        self.assertEqual(launcher.launches, [])
        self.assertEqual(opened["ide"], "fake-term")
        self.assertEqual(opened["note"], f"{NOTE_UNAVAILABLE.format(host='android-studio')} hello")

    def test_a_fixed_ide_host_that_is_not_installed_still_opens_through_the_fallback(self) -> None:
        s = Setup(self, config={"tabRouting": "fixed", "tabHost": "android-studio", "terminal": "fake-term"})
        opened = s.service.open_tab({"path": s.work, "prompt": "p"})
        self.assertEqual(opened["ide"], "fake-term")
        self.assertIn("Android Studio isn't installed, so the tab opened in Fake Terminal instead.", opened["note"])
        self.assertIn(NOTE_UNAVAILABLE.format(host="android-studio"), opened["note"])

    def test_a_fixed_routing_with_no_host_follows_the_project_order_and_reports_a_warning(self) -> None:
        s = Setup(self, config={"tabRouting": "fixed", "terminal": "fake-term"})
        ide = fake_ide(self, projects=[{"name": "app", "path": s.work, "focused": True}])
        ide.register(s.home, "jetbrains-1")
        opened = s.service.open_tab({"path": s.work, "prompt": "p"})
        self.assertEqual(opened["ide"], "jetbrains-1")
        self.assertNotIn("note", opened)
        self.assertEqual(
            s.service.settings().warnings,
            ['tabRouting is "fixed" in config.json but tabHost is not set; new tabs follow the project order'],
        )
