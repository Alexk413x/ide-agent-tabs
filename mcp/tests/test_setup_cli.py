from __future__ import annotations

import json
import os
import unittest
from typing import Any, Callable
from unittest import mock

from ide_agent_tabs import cli, setup_cli
from ide_agent_tabs.ide_installs import IdeInstall
from ide_agent_tabs.setup_cli import SetupDeps
from ide_agent_tabs.spec import LaunchSpec
from ide_agent_tabs.terminals.driver import OpenOptions, TerminalContext, TerminalDriver, TerminalTab, caps
from ide_agent_tabs.terminals.rex import RexHost
from support import temp_home

ANTIGRAVITY = IdeInstall("antigravity", "Antigravity IDE", "vscode-wsl", "/mnt/c/Antigravity/bin/antigravity-ide")
CODE = IdeInstall("vscode", "VS Code", "vscode", "/mnt/c/Code/bin/code")
IDEA = IdeInstall("idea", "IntelliJ IDEA", "jetbrains", "/opt/idea/bin/idea.sh")


class Fake(TerminalDriver):
    capabilities = caps("tab", "yes", "yes")

    def __init__(self, name: str, label: str, found: bool, reason: str | None = None, notes: list[str] | None = None, typed: bool = True):
        self.name = name
        self.label = label
        self.found = found
        self.reason = reason
        self.extra = notes or []
        self.can_input = typed
        self.calls: list[str] = []

    def available(self, ctx: TerminalContext) -> bool:
        self.calls.append("available")
        return self.found

    def unavailable_reason(self, ctx: TerminalContext) -> str | None:
        return None if self.found else self.reason or f"{self.label} was not found on this machine"

    def notes(self, ctx: TerminalContext) -> list[str]:
        return self.extra

    def open(self, ctx: TerminalContext, spec: LaunchSpec, title: str, options: OpenOptions | None = None) -> TerminalTab:
        raise AssertionError("setup opened a tab")

    def alive(self, ctx: TerminalContext, tabs: list[TerminalTab]) -> set[str]:
        raise AssertionError("setup listed tabs")

    def close(self, ctx: TerminalContext, tab: TerminalTab) -> None:
        raise AssertionError("setup closed a tab")

    def input(self, ctx: TerminalContext, tab: TerminalTab, text: str) -> None:
        raise AssertionError("setup typed into a tab")


def wsl_drivers() -> list[Fake]:
    return [
        Fake("windows-terminal", "Windows Terminal", True, notes=["cannot be typed into"], typed=False),
        Fake("ghostty", "Ghostty", False, "ghostty was not found; install it from ghostty.org"),
        Fake("tmux", "tmux", True, notes=["tmux note"]),
        Fake("rex", "Rex", False, "the rex command was not found; install Rex"),
    ]


class Setup:
    def __init__(
        self,
        test: unittest.TestCase,
        drivers: list[Fake] | None = None,
        installs: list[IdeInstall] | None = None,
        config: dict[str, Any] | str | None = None,
        wsl: bool = True,
        platform: str = "linux",
        discover: Callable[[], list[IdeInstall]] | None = None,
        alive: Callable[[int], bool] = lambda _pid: True,
        interop: bool = True,
        rex_hosts: list[RexHost] | None = None,
    ) -> None:
        self.home = temp_home(test, "iat-setup-")
        if config is not None:
            with open(os.path.join(self.home, "config.json"), "w", encoding="utf-8") as f:
                f.write(config if isinstance(config, str) else json.dumps(config))
        self.drivers = wsl_drivers() if drivers is None else drivers
        env = {"WSL_DISTRO_NAME": "Ubuntu-24.04", "PATH": ""} if wsl else {"PATH": ""}
        self.deps = SetupDeps(
            env=env,
            platform=platform,
            home=self.home,
            scripts_dir="/plugin/launch",
            drivers=self.drivers,
            discover=discover or (lambda: list(installs or [])),
            wsl=wsl,
            interop=lambda: interop,
            is_alive=alive,
            rex_hosts=(lambda _ctx: rex_hosts) if rex_hosts is not None else (lambda _ctx: None),
        )

    def endpoint(self, name: str, product: str, pid: int = 10, version: str = "1.0") -> None:
        folder = os.path.join(self.home, "endpoints")
        os.makedirs(folder, exist_ok=True)
        body = {
            "protocol": 1,
            "ide": "vscode",
            "product": product,
            "version": version,
            "pid": pid,
            "url": "http://127.0.0.1:9",
            "token": "t",
        }
        with open(os.path.join(folder, f"{name}.json"), "w", encoding="utf-8") as f:
            json.dump(body, f)

    def run(self, *args: str) -> tuple[int, str]:
        out: list[str] = []
        code = setup_cli.main(list(args), deps=self.deps, out=out.append)
        return code, "".join(out)

    def report(self) -> dict[str, Any]:
        code, text = self.run("--json")
        assert code == 0
        return json.loads(text)


class JsonReportTest(unittest.TestCase):
    def test_the_report_has_one_object_with_every_section(self) -> None:
        report = Setup(self, installs=[ANTIGRAVITY]).report()
        self.assertEqual(list(report), ["environment", "terminals", "open", "ides", "rexHosts", "settings", "network"])

    def test_the_wsl_environment_names_the_distribution_the_interop_and_the_windows_side(self) -> None:
        env = Setup(self).report()["environment"]
        self.assertEqual((env["platform"], env["wsl"], env["distribution"], env["interop"]), ("linux", True, "Ubuntu-24.04", True))
        self.assertIn("belong on the Windows side", env["note"])
        self.assertIs(Setup(self, interop=False).report()["environment"]["interop"], False)

    def test_a_machine_outside_wsl_has_no_wsl_fields(self) -> None:
        env = Setup(self, wsl=False, platform="darwin").report()["environment"]
        self.assertEqual(env, {"platform": "darwin", "wsl": False})

    def test_every_driver_reports_its_state_reason_notes_and_markers(self) -> None:
        rows = {row["name"]: row for row in Setup(self, config={"terminal": "tmux"}).report()["terminals"]}
        self.assertEqual(list(rows), ["windows-terminal", "ghostty", "tmux", "rex"])
        self.assertEqual(
            rows["windows-terminal"],
            {
                "name": "windows-terminal",
                "label": "Windows Terminal",
                "available": True,
                "canInput": False,
                "reason": None,
                "notes": ["cannot be typed into"],
                "configured": False,
                "default": True,
            },
        )
        self.assertEqual(
            (rows["ghostty"]["available"], rows["ghostty"]["reason"]), (False, "ghostty was not found; install it from ghostty.org")
        )
        self.assertEqual((rows["tmux"]["configured"], rows["tmux"]["default"], rows["tmux"]["canInput"]), (True, False, True))
        self.assertEqual([name for name, row in rows.items() if row["default"]], ["windows-terminal"])

    def test_a_driver_that_raises_is_reported_unavailable(self) -> None:
        class Broken(Fake):
            def available(self, ctx: TerminalContext) -> bool:
                raise OSError("denied")

        row = Setup(self, drivers=[Broken("rex", "Rex", False)]).report()["terminals"][0]
        self.assertEqual((row["available"], row["reason"]), (False, "the availability check failed: denied"))

    def test_the_open_section_gives_the_default_terminal_when_none_is_configured(self) -> None:
        found = Setup(self).report()["open"]
        self.assertEqual(found, {"terminal": "windows-terminal", "reason": "no IDE is running; platform default terminal"})

    def test_the_open_section_gives_the_configured_terminal(self) -> None:
        found = Setup(self, config={"terminal": "tmux"}).report()["open"]
        self.assertEqual(found, {"terminal": "tmux", "reason": "no IDE is running; preferred terminal from config.json"})

    def test_the_open_section_gives_the_fallback_reason_when_the_configured_terminal_is_unavailable(self) -> None:
        found = Setup(self, config={"terminal": "rex"}).report()["open"]
        self.assertEqual(
            found,
            {
                "terminal": "windows-terminal",
                "reason": 'config.json names terminal "rex", which isn\'t available here; platform default terminal',
            },
        )

    def test_the_open_section_gives_an_error_when_no_terminal_is_available(self) -> None:
        found = Setup(self, drivers=[Fake("tmux", "tmux", False)]).report()["open"]
        self.assertEqual(found, {"error": "no IDE is running and no supported terminal is available on this OS"})

    def test_the_open_section_names_start_ide_and_whether_it_is_installed(self) -> None:
        installed = Setup(self, installs=[ANTIGRAVITY], config={"startIde": "antigravity"}).report()["open"]
        self.assertEqual(installed["startIde"], {"name": "antigravity", "installed": True})
        missing = Setup(self, installs=[CODE], config={"startIde": "antigravity"}).report()["open"]
        self.assertEqual(missing["startIde"], {"name": "antigravity", "installed": False})
        self.assertNotIn("startIde", Setup(self, installs=[CODE]).report()["open"])


class IdeReportTest(unittest.TestCase):
    def test_installed_ides_carry_the_wsl_notes(self) -> None:
        installed = Setup(self, installs=[ANTIGRAVITY, CODE, IDEA]).report()["ides"]["installed"]
        self.assertEqual(
            installed,
            [
                {
                    "key": "antigravity",
                    "product": "Antigravity IDE",
                    "kind": "vscode-wsl",
                    "launcher": ANTIGRAVITY.launcher,
                    "note": "starts as a Remote-WSL window",
                },
                {
                    "key": "vscode",
                    "product": "VS Code",
                    "kind": "vscode",
                    "launcher": CODE.launcher,
                    "note": "opens a Remote-WSL window only when its Remote-WSL extension is installed",
                },
                {"key": "idea", "product": "IntelliJ IDEA", "kind": "jetbrains", "launcher": IDEA.launcher},
            ],
        )

    def test_a_plain_vscode_outside_wsl_has_no_note(self) -> None:
        [row] = Setup(self, installs=[CODE], wsl=False).report()["ides"]["installed"]
        self.assertNotIn("note", row)

    def test_a_failed_search_is_reported_and_does_not_stop_the_report(self) -> None:
        def broken() -> list[IdeInstall]:
            raise OSError("no access")

        found = Setup(self, discover=broken).report()["ides"]
        self.assertEqual(found["installed"], [])
        self.assertEqual(found["problem"], "the search for installed IDEs failed: no access")

    def test_running_ides_come_from_the_endpoint_files_with_a_live_pid_and_none_is_removed(self) -> None:
        setup = Setup(self, alive=lambda pid: pid == 10)
        setup.endpoint("vscode-1", "Antigravity IDE", 10, "1.107.0")
        setup.endpoint("vscode-2", "VS Code", 11)
        folder = os.path.join(setup.home, "endpoints")
        with open(os.path.join(folder, "broken.json"), "w", encoding="utf-8") as f:
            f.write("not json")
        self.assertEqual(setup.report()["ides"]["running"], [{"id": "vscode-1", "product": "Antigravity IDE", "version": "1.107.0"}])
        self.assertEqual(sorted(os.listdir(folder)), ["broken.json", "vscode-1.json", "vscode-2.json"])

    def test_no_endpoint_folder_means_no_running_ide(self) -> None:
        self.assertEqual(Setup(self).report()["ides"]["running"], [])


class SettingsReportTest(unittest.TestCase):
    def test_unset_settings_show_their_defaults(self) -> None:
        self.assertEqual(
            Setup(self).report()["settings"],
            {
                "terminal": None,
                "startIde": None,
                "windowsTerminalProfile": None,
                "tabHost": None,
                "tabRouting": "project",
                "rexHosts": [],
                "rexInbox": False,
                "terminalWindow": "last",
                "warnings": [],
            },
        )

    def test_configured_values_and_warnings_come_through(self) -> None:
        config = {
            "terminal": "rex",
            "startIde": "antigravity",
            "windowsTerminalProfile": "Ubuntu",
            "tabHost": "rex",
            "tabRouting": "fixed",
            "terminalWindow": "sideways",
        }
        settings = Setup(self, config=config).report()["settings"]
        self.assertEqual(
            {k: settings[k] for k in ("terminal", "startIde", "windowsTerminalProfile", "tabHost", "tabRouting", "terminalWindow")},
            {
                "terminal": "rex",
                "startIde": "antigravity",
                "windowsTerminalProfile": "Ubuntu",
                "tabHost": "rex",
                "tabRouting": "fixed",
                "terminalWindow": "last",
            },
        )
        self.assertEqual(len(settings["warnings"]), 1)
        self.assertIn("terminalWindow", settings["warnings"][0])

    def test_the_settings_list_tab_host_directly_above_tab_routing(self) -> None:
        keys = list(Setup(self).report()["settings"])
        self.assertEqual(keys.index("tabHost") + 1, keys.index("tabRouting"))

    def test_the_settings_list_rex_hosts_directly_below_tab_routing(self) -> None:
        setup = Setup(self, config={"rexHosts": ["Office Pc", "devbox"]})
        settings = setup.report()["settings"]
        keys = list(settings)
        self.assertEqual(keys.index("tabRouting") + 1, keys.index("rexHosts"))
        self.assertEqual(settings["rexHosts"], ["Office Pc", "devbox"])
        _code, text = setup.run()
        lines = [line for line in text.splitlines() if line.startswith("  rexHosts")]
        self.assertEqual([line.split(None, 1)[1] for line in lines], ["Office Pc, devbox"])

    def test_the_settings_list_rex_inbox_directly_below_rex_hosts(self) -> None:
        setup = Setup(self, config={"rexInbox": True})
        settings = setup.report()["settings"]
        keys = list(settings)
        self.assertEqual(keys.index("rexHosts") + 1, keys.index("rexInbox"))
        self.assertIs(settings["rexInbox"], True)
        _code, text = setup.run()
        lines = [line for line in text.splitlines() if line.startswith("  rexInbox")]
        self.assertEqual([line.split(None, 1)[1] for line in lines], ["true"])

    def test_a_rex_inbox_that_is_not_true_or_false_warns_and_stays_off(self) -> None:
        settings = Setup(self, config={"rexInbox": "yes"}).report()["settings"]
        self.assertIs(settings["rexInbox"], False)
        self.assertEqual(settings["warnings"], ["Ignoring rexInbox in config.json: it must be true or false"])

    def test_a_fixed_tab_routing_with_no_tab_host_warns(self) -> None:
        settings = Setup(self, config={"tabRouting": "fixed"}).report()["settings"]
        self.assertEqual(
            settings["warnings"], ['tabRouting is "fixed" in config.json but tabHost is not set; new tabs follow the project order']
        )

    def test_a_config_that_is_not_json_warns_and_keeps_the_defaults(self) -> None:
        settings = Setup(self, config="{nope").report()["settings"]
        self.assertEqual(settings["tabRouting"], "project")
        self.assertEqual(len(settings["warnings"]), 1)


OFFICE = RexHost("Office Pc", "office-pc")
HOME_PC = RexHost("Home Pc", "home-pc")


class RexHostsReportTest(unittest.TestCase):
    def test_a_detected_host_reports_its_label_host_value_and_whether_rex_hosts_lists_it(self) -> None:
        report = Setup(self, config={"rexHosts": ["office pc"]}, rex_hosts=[OFFICE, HOME_PC]).report()["rexHosts"]
        self.assertEqual(
            report,
            {
                "installed": True,
                "hosts": [
                    {"label": "Office Pc", "host": "office-pc", "listed": True, "found": True},
                    {"label": "Home Pc", "host": "home-pc", "listed": False, "found": True},
                ],
            },
        )

    def test_a_listed_label_that_rex_hosts_does_not_find_is_reported_as_not_found(self) -> None:
        report = Setup(self, config={"rexHosts": ["Gone Pc"]}, rex_hosts=[OFFICE]).report()["rexHosts"]
        self.assertEqual(report["hosts"][1], {"label": "Gone Pc", "host": "gone-pc", "listed": True, "found": False})
        self.assertEqual(len(report["hosts"]), 2)

    def test_a_missing_rex_reports_not_installed_with_no_hosts(self) -> None:
        self.assertEqual(Setup(self, config={"rexHosts": ["Office Pc"]}).report()["rexHosts"], {"installed": False, "hosts": []})

    def test_a_failing_host_lookup_does_not_stop_the_report(self) -> None:
        setup = Setup(self, config={"rexHosts": ["Office Pc"]})

        def fail(_ctx: TerminalContext) -> list[RexHost] | None:
            raise OSError("rex failed")

        setup.deps = setup.deps._replace(rex_hosts=fail)
        self.assertEqual(setup.report()["rexHosts"]["hosts"], [{"label": "Office Pc", "host": "office-pc", "listed": True, "found": False}])

    def test_the_text_lists_each_host_in_one_of_three_states(self) -> None:
        _code, text = Setup(self, config={"rexHosts": ["Office Pc", "Gone Pc"]}, rex_hosts=[OFFICE, HOME_PC]).run()
        lines = text.splitlines()
        block = lines[lines.index("Rex hosts") + 1 : lines.index("Settings (config.json)") - 1]
        self.assertEqual(
            block,
            [
                "  Office Pc  office-pc  listed",
                "  Home Pc    home-pc    not listed",
                "  Gone Pc    gone-pc    listed, not found by rex hosts",
            ],
        )

    def test_the_text_says_so_when_rex_is_not_installed_or_lists_no_host(self) -> None:
        lines = Setup(self).run()[1].splitlines()
        self.assertEqual(lines[lines.index("Rex hosts") + 1], "  Rex is not installed")
        lines = Setup(self, rex_hosts=[]).run()[1].splitlines()
        self.assertEqual(lines[lines.index("Rex hosts") + 1], "  none found")


class NetworkReportTest(unittest.TestCase):
    def test_the_network_mode_comes_from_config_and_wsl_points_at_the_link_command(self) -> None:
        net = Setup(self, config={"network": {"network": "lan"}}).report()["network"]
        self.assertEqual(net["network"], "lan")
        self.assertIs(net["wslLink"], True)
        self.assertEqual(net["wslNote"], "run `agent-tabs net wsl status` for the link")

    def test_the_default_is_off_and_outside_wsl_there_is_no_link_line(self) -> None:
        self.assertEqual(Setup(self, wsl=False).report()["network"], {"network": "off"})


class TextReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.setup = Setup(self, installs=[ANTIGRAVITY, CODE], config={"terminal": "rex", "startIde": "antigravity"})
        self.setup.endpoint("vscode-1", "Antigravity IDE", 10, "1.107.0")
        code, self.text = self.setup.run()
        self.assertEqual(code, 0)
        self.lines = self.text.splitlines()

    def test_the_sections_come_in_order(self) -> None:
        heads = [line for line in self.lines if line and not line.startswith(" ")]
        self.assertEqual(
            heads,
            [
                "Environment",
                "Terminals",
                "An open_tab with no ide, when no IDE has the project",
                "IDEs",
                "Rex hosts",
                "Settings (config.json)",
                "Network",
            ],
        )

    def test_the_environment_lines(self) -> None:
        self.assertIn("  platform  linux, WSL Ubuntu-24.04", self.lines)
        self.assertIn("  interop   on", self.lines)
        self.assertTrue(any(line.startswith("  note      network and hub commands belong on the Windows side") for line in self.lines))

    def test_the_terminal_lines_align_and_carry_markers_reasons_and_notes(self) -> None:
        start = self.lines.index("Terminals") + 1
        rows = self.lines[start : start + 4]
        self.assertEqual([row.split()[0] for row in rows], ["windows-terminal", "ghostty", "tmux", "rex"])
        self.assertEqual({row.index("available") if "not available" not in row else row.index("not available") for row in rows}, {38})
        wt, _ghostty, _tmux, rex = rows
        self.assertIn("not available", rex)
        self.assertIn("named in config.json", rex)
        self.assertIn("no typed input", wt)
        self.assertIn("platform default here", wt)
        details = self.lines[start + 4 : self.lines.index("", start)]
        self.assertIn("    rex: the rex command was not found; install Rex", details)
        self.assertIn("    windows-terminal: cannot be typed into", details)
        self.assertIn("    ghostty: ghostty was not found; install it from ghostty.org", details)
        self.assertNotIn("    ghostty: cannot be typed into", details)

    def test_the_open_lines_give_start_ide_and_the_fallback_reason(self) -> None:
        self.assertIn("  startIde antigravity starts first when no running IDE has the project (installed)", self.lines)
        self.assertTrue(
            any(
                line.startswith('  terminal windows-terminal: config.json names terminal "rex", which isn\'t available here')
                for line in self.lines
            )
        )

    def test_the_ide_lines(self) -> None:
        self.assertTrue(any(line.endswith("starts as a Remote-WSL window") for line in self.lines))
        self.assertTrue(any("opens a Remote-WSL window only when its Remote-WSL extension is installed" in line for line in self.lines))
        self.assertTrue(any(line.strip().startswith("vscode-1") and "Antigravity IDE" in line and "1.107.0" in line for line in self.lines))

    def test_the_settings_and_network_lines(self) -> None:
        self.assertIn("  terminal                rex", self.lines)
        self.assertIn("  startIde                antigravity", self.lines)
        self.assertIn("  windowsTerminalProfile  unset", self.lines)
        self.assertIn("  network   off", self.lines)
        self.assertIn("  wsl link  on; run `agent-tabs net wsl status` for the link", self.lines)

    def test_the_settings_table_lists_tab_host_directly_above_tab_routing(self) -> None:
        table = [line for line in self.lines if line.startswith(("  tabHost ", "  tabRouting "))]
        self.assertEqual([line.split()[0] for line in table], ["tabHost", "tabRouting"])
        self.assertEqual(self.lines.index(table[0]) + 1, self.lines.index(table[1]))

    def test_a_warning_prints_on_its_own_line(self) -> None:
        _code, text = Setup(self, config={"tabRouting": "everywhere"}).run()
        self.assertTrue(any(line.startswith("  warning: ") and "tabRouting" in line for line in text.splitlines()))

    def test_no_installed_ide_says_none_found(self) -> None:
        _code, text = Setup(self).run()
        self.assertIn("    none found", text.splitlines())
        self.assertIn("  running: none", text.splitlines())

    def test_no_terminal_prints_the_error_line(self) -> None:
        _code, text = Setup(self, drivers=[Fake("tmux", "tmux", False)]).run()
        self.assertIn("  no terminal: no IDE is running and no supported terminal is available on this OS", text.splitlines())


class ArgumentsAndSafetyTest(unittest.TestCase):
    def test_an_unknown_argument_prints_the_usage_and_exits_2_without_building_a_report(self) -> None:
        def refuse() -> list[IdeInstall]:
            raise AssertionError("the report was built")

        setup = Setup(self, discover=refuse)
        for args in (["--yaml"], ["--json", "--json"], ["status"], ["--json", "x"]):
            with self.subTest(args=args):
                code, text = setup.run(*args)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(text), {"error": "Usage: agent-tabs setup [--json]"})
        self.assertEqual([call for driver in setup.drivers for call in driver.calls], [])

    def test_the_report_starts_no_process_and_calls_no_driver_that_acts(self) -> None:
        setup = Setup(self, installs=[ANTIGRAVITY])
        setup.endpoint("vscode-1", "Antigravity IDE", 10)
        with (
            mock.patch("subprocess.Popen", side_effect=AssertionError("a process started")),
            mock.patch("os.system", side_effect=AssertionError("a shell started")),
        ):
            self.assertEqual(setup.run()[0], 0)
            self.assertEqual(setup.run("--json")[0], 0)
        self.assertTrue(all(set(driver.calls) <= {"available"} for driver in setup.drivers))

    def test_an_unexpected_failure_exits_1_with_an_error_object(self) -> None:
        setup = Setup(self)
        with mock.patch.object(setup_cli, "build_report", side_effect=RuntimeError("boom")):
            code, text = setup.run()
        self.assertEqual((code, json.loads(text)), (1, {"error": "boom"}))

    def test_json_output_is_one_object(self) -> None:
        _code, text = Setup(self).run("--json")
        self.assertIsInstance(json.loads(text), dict)
        self.assertTrue(text.endswith("\n"))

    def test_the_command_is_registered_and_its_usage_joins_the_usage_string(self) -> None:
        self.assertEqual(cli.COMMANDS["setup"], "ide_agent_tabs.setup_cli")
        self.assertIn("setup [--json]", cli.usage())


if __name__ == "__main__":
    unittest.main()
