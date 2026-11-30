from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import unittest
from typing import Any

from config_support import make_source
from config_support import write as put
from ide_agent_tabs.launch_plan import LaunchRequest, plan_launch
from ide_agent_tabs.profiles import (
    BUILTIN_PROFILES,
    CODEX_TAB_ARGS,
    CodexBridge,
    codex_bridge,
    codex_bridge_arg,
    codex_http,
    codex_http_arg,
    resolve_settings,
    with_codex_bridge,
)
from ide_agent_tabs.server_copy import STUB_ENTRIES, bridge_copy_path, copy_dir, refresh_server_copy
from support import temp_home
from test_service import Setup, write

CODEX = next(p for p in BUILTIN_PROFILES if p.name == "codex")
CLAUDE = next(p for p in BUILTIN_PROFILES if p.name == "claude")
COPILOT = next(p for p in BUILTIN_PROFILES if p.name == "copilot")
WINDOWS = sys.platform == "win32"
PORT = 47831


def transport(config: str | None) -> tuple[str, list[str]]:
    settings = resolve_settings(None, config)
    return settings.terminal.shared_transport, settings.warnings


def prepare(test: unittest.TestCase, home: str, bridge_stub: bool = True, port: int | None = PORT) -> None:
    python = os.path.join(home, "python.exe")
    write(python, "")
    write(os.path.join(home, "mcp", "python.json"), {"python": python})
    if port is not None:
        write(os.path.join(home, "mcp", "port.json"), {"port": port})
    write(os.path.join(home, "mcp", "py", "launch", "headers.py"), "")
    if bridge_stub:
        write(os.path.join(home, "mcp", "py", "launch", "bridge.py"), "")


class SharedTransportSettingTest(unittest.TestCase):
    def test_the_setting_is_pipe_when_absent_or_pipe_and_http_when_set_to_http(self) -> None:
        self.assertEqual(transport(None), ("pipe", []))
        self.assertEqual(transport("{}"), ("pipe", []))
        self.assertEqual(transport('{"sharedTransport": "pipe"}'), ("pipe", []))
        self.assertEqual(transport('{"sharedTransport": "http"}'), ("http", []))

    def test_an_unknown_value_warns_and_falls_back_to_pipe(self) -> None:
        for value in ('"socket"', '"PIPE"', "true", "1", '""'):
            with self.subTest(value=value):
                got, warnings = transport(f'{{"sharedTransport": {value}}}')
                self.assertEqual(got, "pipe")
                self.assertEqual(len(warnings), 1)
                self.assertIn('Ignoring sharedTransport in config.json: it must be "http" or "pipe"', warnings[0])


class CodexBridgeArgumentTest(unittest.TestCase):
    def test_the_argument_is_a_stdio_entry_that_runs_the_bridge_stub_on_posix(self) -> None:
        bridge = CodexBridge(
            "/usr/bin/python3",
            "/home/u/.ide-agent-tabs/mcp/py/launch/bridge.py",
            47828,
            "tab-1",
            "codex",
            "/home/u/.ide-agent-tabs",
        )
        self.assertEqual(
            codex_bridge_arg(bridge),
            "mcp_servers.ide-agent-tabs={ command = '/usr/bin/python3', args = ['-I', '-S', "
            "'/home/u/.ide-agent-tabs/mcp/py/launch/bridge.py', '--tab', 'tab-1', '--agent', 'codex', '--port', '47828', "
            "'--home', '/home/u/.ide-agent-tabs'], startup_timeout_sec = 30, tool_timeout_sec = 660 }",
        )

    def test_the_argument_keeps_backslashes_in_toml_literal_strings_on_windows(self) -> None:
        bridge = CodexBridge(
            "C:\\Python312\\python.exe",
            "C:/Users/a/.ide-agent-tabs/mcp/py/launch/bridge.py",
            47828,
            "tab-2",
            "codex-ollama",
            "C:\\Users\\a\\.ide-agent-tabs",
        )
        self.assertEqual(
            codex_bridge_arg(bridge),
            "mcp_servers.ide-agent-tabs={ command = 'C:\\Python312\\python.exe', args = ['-I', '-S', "
            "'C:/Users/a/.ide-agent-tabs/mcp/py/launch/bridge.py', '--tab', 'tab-2', '--agent', 'codex-ollama', '--port', '47828', "
            "'--home', 'C:\\Users\\a\\.ide-agent-tabs'], startup_timeout_sec = 30, tool_timeout_sec = 660 }",
        )
        self.assertNotRegex(codex_bridge_arg(bridge), r"[\"%!\n]")

    def test_the_timeouts_match_the_http_entry(self) -> None:
        home = temp_home(self, "iat-bridge-")
        prepare(self, home)
        http = codex_http(home, WINDOWS, "tab-1", "codex")
        bridge = codex_bridge(http, WINDOWS)
        assert http is not None and bridge is not None
        tail = "startup_timeout_sec = 30, tool_timeout_sec = 660 }"
        self.assertTrue(codex_http_arg(http).endswith(tail))
        self.assertTrue(codex_bridge_arg(bridge).endswith(tail))

    def test_only_the_server_argument_changes(self) -> None:
        bridge = CodexBridge("/p", "/b.py", 1, "t", "codex", "/h")
        swapped = with_codex_bridge(CODEX_TAB_ARGS, bridge)
        assert swapped is not None
        self.assertEqual([a for a, b in zip(swapped, CODEX_TAB_ARGS) if a != b], [codex_bridge_arg(bridge)])
        self.assertIsNone(with_codex_bridge(CODEX_TAB_ARGS, None))
        self.assertIsNone(with_codex_bridge(("--other",), bridge))


class CodexBridgeBuildTest(unittest.TestCase):
    def build(self, tab: str = "tab-1", agent: str = "codex", **prepared: Any) -> CodexBridge | None:
        home = temp_home(self, "iat-bridge-")
        prepare(self, home, **prepared)
        return codex_bridge(codex_http(home, WINDOWS, tab, agent), WINDOWS)

    def test_the_bridge_builds_from_the_values_the_http_entry_uses(self) -> None:
        home = temp_home(self, "iat-bridge-")
        prepare(self, home)
        http = codex_http(home, WINDOWS, "tab-1", "codex")
        bridge = codex_bridge(http, WINDOWS)
        assert http is not None and bridge is not None
        self.assertEqual((bridge.python, bridge.port, bridge.tab, bridge.agent, bridge.home), (http.python, PORT, "tab-1", "codex", home))
        self.assertEqual(bridge.bridge, bridge_copy_path(home, "win32" if WINDOWS else "linux"))

    def test_no_bridge_builds_without_the_stub_the_port_or_a_safe_tab_agent_or_path(self) -> None:
        self.assertIsNone(self.build(bridge_stub=False))
        self.assertIsNone(self.build(port=None))
        self.assertIsNone(self.build(tab="tab 1"))
        self.assertIsNone(self.build(agent="co'dex"))
        self.assertIsNone(self.build(tab="a%b"))
        self.assertIsNone(codex_bridge(None, WINDOWS))
        spaced = temp_home(self, "iat-sp ace-")
        prepare(self, spaced)
        self.assertIsNone(codex_bridge(codex_http(spaced, WINDOWS, "tab-1", "codex"), WINDOWS))


class StubCopyTest(unittest.TestCase):
    def test_the_server_copy_holds_a_bridge_stub_that_runs_the_current_build(self) -> None:
        root = temp_home(self)
        source = make_source(root)
        put(os.path.join(source.mcp_dir, "launch", "bridge.py"), "import sys\nsys.stdout.write(repr([__file__, sys.argv[1:]]))\n")
        home = os.path.join(root, "home")
        build = refresh_server_copy(source, home)
        assert build is not None
        self.assertIn("bridge.py", STUB_ENTRIES)
        self.assertEqual(sorted(os.listdir(os.path.join(copy_dir(home), "launch"))), sorted(STUB_ENTRIES))
        self.assertTrue(os.path.isfile(os.path.join(copy_dir(home), build, "launch", "bridge.py")))
        stub = bridge_copy_path(home, sys.platform)
        self.assertEqual(os.path.normpath(stub), os.path.normpath(os.path.join(copy_dir(home), "launch", "bridge.py")))
        done = subprocess.run([sys.executable, "-I", "-S", stub, "--tab", "t"], capture_output=True, check=True)
        _file, argv = ast.literal_eval(done.stdout.decode("utf-8"))
        self.assertEqual(argv, ["--tab", "t"])


class LaunchPlanTest(unittest.TestCase):
    def requests(self) -> tuple[LaunchRequest, LaunchRequest]:
        home = temp_home(self, "iat-bridge-")
        prepare(self, home)
        http = codex_http(home, WINDOWS, "tab-1", "codex")
        bridge = codex_bridge(http, WINDOWS)
        assert http is not None and bridge is not None
        base = LaunchRequest(args=[], env={"A": "1"}, launch_via="direct", ori=None, platform="linux", prompt="hi", http=http)
        return base, base._replace(bridge=bridge)

    def test_a_codex_tab_gets_the_bridge_in_place_of_the_http_entry(self) -> None:
        plain, piped = self.requests()
        assert piped.bridge is not None
        args = plan_launch(CODEX, piped).launch.args
        self.assertIn(codex_bridge_arg(piped.bridge), args)
        self.assertFalse(any("url = 'http://" in a for a in args))
        self.assertEqual(len(args), len(plan_launch(CODEX, plain).launch.args))

    def test_without_a_bridge_the_full_command_equals_the_http_command(self) -> None:
        plain, _piped = self.requests()
        without = plan_launch(CODEX, plain)
        self.assertEqual(without, plan_launch(CODEX, plain._replace(bridge=None)))
        assert plain.http is not None
        self.assertIn(codex_http_arg(plain.http), without.launch.args)

    def test_the_bridge_replaces_nothing_where_the_http_entry_would_not_apply(self) -> None:
        plain, piped = self.requests()
        no_http = piped._replace(http=None)
        self.assertEqual(plan_launch(CODEX, no_http), plan_launch(CODEX, plain._replace(http=None)))
        for profile in (CLAUDE, COPILOT):
            with self.subTest(agent=profile.name):
                self.assertEqual(plan_launch(profile, piped), plan_launch(profile, plain))

    def test_the_local_codex_profiles_take_the_bridge_too(self) -> None:
        _plain, piped = self.requests()
        assert piped.bridge is not None
        for name in ("codex-lmstudio", "codex-ollama"):
            with self.subTest(name=name):
                profile = next(p for p in BUILTIN_PROFILES if p.name == name)
                self.assertIn(codex_bridge_arg(piped.bridge), plan_launch(profile, piped._replace(model="qwen3")).launch.args)


# The service fixture runs as Linux, where the HTTP entry needs a POSIX path to the recorded interpreter.
POSIX_HOME = unittest.skipIf(sys.platform == "win32", "the service fixture runs as Linux and needs a POSIX temp folder")


class ServiceTest(unittest.TestCase):
    def setup(self, config: dict[str, Any] | None, **prepared: Any) -> Setup:
        s = Setup(self, config={"terminal": "fake-term", **(config or {})})
        prepare(self, s.home, **prepared)
        return s

    def opened_args(self, s: Setup, agent: str = "codex") -> list[str]:
        s.service.open_tab({"path": s.work, "agent": agent, "prompt": "hi", "ide": "fake-term"})
        return s.terminal.opened[-1][0].args

    def server_entries(self, args: list[str]) -> list[str]:
        return [a for a in args if a.startswith("mcp_servers.ide-agent-tabs=")]

    @POSIX_HOME
    def test_pipe_gives_a_codex_terminal_tab_the_bridge_entry(self) -> None:
        s = self.setup({"sharedTransport": "pipe"})
        entries = self.server_entries(self.opened_args(s))
        self.assertEqual(len(entries), 1)
        self.assertRegex(entries[0], r"^mcp_servers\.ide-agent-tabs=\{ command = '[^']+', args = \['-I', '-S', '[^']+/bridge\.py', ")
        self.assertIn(f"'--port', '{PORT}', '--home', '{s.home}']", entries[0])
        self.assertRegex(entries[0], r"'--tab', 'term-\d+', '--agent', 'codex'")

    @POSIX_HOME
    def test_an_absent_or_unknown_setting_gives_the_bridge_entry_like_pipe(self) -> None:
        commands = []
        for config in ({"sharedTransport": "pipe"}, None, {"sharedTransport": "bogus"}):
            s = self.setup(config)
            args = self.opened_args(s)
            (entry,) = self.server_entries(args)
            self.assertIn("command = ", entry)
            self.assertIn("/bridge.py", entry)
            commands.append(re.sub(r"term-\d+", "ID", json.dumps([s.terminal.opened[-1][0].command, args]).replace(s.home, "H")))
        self.assertEqual(commands[0], commands[1])
        self.assertEqual(commands[0], commands[2])

    @POSIX_HOME
    def test_http_leaves_the_http_entry_in_place(self) -> None:
        s = self.setup({"sharedTransport": "http"})
        (entry,) = self.server_entries(self.opened_args(s))
        self.assertIn("url = 'http://127.0.0.1:", entry)
        self.assertNotIn("bridge.py", entry)

    @POSIX_HOME
    def test_pipe_changes_only_the_server_entry(self) -> None:
        http_args = self.opened_args(self.setup({"sharedTransport": "http"}))
        pipe_args = self.opened_args(self.setup({"sharedTransport": "pipe"}))
        self.assertEqual(len(http_args), len(pipe_args))
        changed = [a for a, b in zip(http_args, pipe_args) if a != b]
        self.assertEqual([a.split("=", 1)[0] for a in changed], ["mcp_servers.ide-agent-tabs"])

    @POSIX_HOME
    def test_pipe_falls_back_to_the_http_entry_without_the_bridge_stub(self) -> None:
        s = self.setup({"sharedTransport": "pipe"}, bridge_stub=False)
        (entry,) = self.server_entries(self.opened_args(s))
        self.assertIn("url = 'http://127.0.0.1:", entry)

    def test_pipe_falls_back_to_the_stdio_server_where_the_http_entry_does_not_build(self) -> None:
        s = self.setup({"sharedTransport": "pipe"}, port=None)
        (entry,) = self.server_entries(self.opened_args(s))
        self.assertNotIn("bridge.py", entry)
        self.assertNotIn("url = ", entry)

    def test_pipe_leaves_a_claude_tab_alone(self) -> None:
        s = self.setup({"sharedTransport": "pipe"})
        args = self.opened_args(s, "claude")
        self.assertEqual(self.server_entries(args), [])
        self.assertFalse(any("bridge.py" in a for a in args))


if __name__ == "__main__":
    unittest.main()
