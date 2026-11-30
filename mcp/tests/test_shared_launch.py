from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest

from ide_agent_tabs.shared.client import probe, stop_server
from ide_agent_tabs.shared.state import read_token
from shared_support import free_port, reset_store_mode, serve
from store_host import StoreHost
from support import ROOT, temp_home
from test_bridge_e2e import BridgeProcess
from test_hook import git_bash

PLUGIN = os.path.join(ROOT, "claude-plugin")
PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")


def mcp_entry() -> dict[str, object]:
    with open(os.path.join(PLUGIN, "mcp", "claude.mcp.json"), encoding="utf-8") as f:
        return json.load(f)["mcpServers"]["ide-agent-tabs"]


def clean_env(home: str, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IDE_AGENT_TABS", "CLAUDE_PLUGIN", "CLAUDE_CODE_MCP"))}
    env["IDE_AGENT_TABS_HOME"] = home
    env.update(extra)
    return env


LAUNCH = os.path.join(PLUGIN, "mcp", "launch")


class McpJsonTest(unittest.TestCase):
    def test_the_entry_runs_the_bridge_launcher_as_a_stdio_server(self) -> None:
        entry = mcp_entry()
        self.assertEqual(
            entry,
            {
                "command": "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-bridge",
                "args": ["--port", "${user_config.server_port}"],
                "timeout": 300000,
            },
        )
        text = json.dumps(entry)
        self.assertEqual(set(PLACEHOLDER.findall(text)), {"CLAUDE_PLUGIN_ROOT", "user_config.server_port"})
        self.assertNotIn("node", text)
        for key in ("type", "url", "headersHelper"):
            self.assertNotIn(key, entry)

    def test_both_launchers_exist_and_have_the_line_endings_of_their_shell(self) -> None:
        with open(os.path.join(LAUNCH, "agent-bridge"), "rb") as f:
            sh = f.read()
        with open(os.path.join(LAUNCH, "agent-bridge.cmd"), "rb") as f:
            cmd = f.read()
        self.assertTrue(sh.startswith(b"#!/bin/sh\n"))
        self.assertNotIn(b"\r", sh)
        self.assertTrue(cmd.startswith(b"@echo off\r\n"))
        self.assertEqual(cmd.count(b"\n"), cmd.count(b"\r\n"))
        if sys.platform != "win32":
            self.assertTrue(os.access(os.path.join(LAUNCH, "agent-bridge"), os.X_OK))


def launcher_command(port: int) -> str | list[str]:
    if sys.platform == "win32":
        path = os.path.join(LAUNCH, "agent-bridge.cmd")
        # Claude Code hands cmd.exe the command line as is, which list2cmdline's quoting would change.
        return f'cmd.exe /d /s /c ""{path}" --port {port}"'
    return [os.path.join(LAUNCH, "agent-bridge"), "--port", str(port)]


class BridgeLauncherTest(unittest.TestCase):
    def test_the_launcher_starts_the_bridge_and_relays_an_initialize_to_the_server(self) -> None:
        home = temp_home(self, "iat-launch-")
        server = serve(self, home, StoreHost(home), version="99.0.0")
        bridge = BridgeProcess(self, home, server.port, command=launcher_command(server.port), env=clean_env(home))
        bridge.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "launch-test", "version": "1"}},
            }
        )
        reply = bridge.reply()
        self.assertEqual(reply["id"], 1, bridge.stderr)
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        assert bridge.child.stdin is not None
        bridge.child.stdin.close()
        self.assertEqual(bridge.child.wait(10), 0, bridge.stderr)


def server_hook_commands() -> dict[str, str]:
    with open(os.path.join(PLUGIN, "hooks", "hooks.json"), encoding="utf-8") as f:
        hooks = json.load(f)["hooks"]
    return {event: hooks[event][0]["hooks"][0]["command"] for event in ("SessionStart", "SessionEnd")}


def shells() -> list[tuple[str, list[str]]]:
    found: list[tuple[str, list[str]]] = []
    posix = git_bash() if sys.platform == "win32" else "/bin/sh"
    if posix is not None:
        found.append(("sh", [posix, "-c"]))
    if sys.platform == "win32":
        for name in ("powershell", "pwsh"):
            path = shutil.which(name)
            if path is not None:
                found.append((name, [path, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command"]))
    return found


class ServerHookShellTest(unittest.TestCase):
    def test_the_server_hooks_come_first_and_run_the_python_hook(self) -> None:
        commands = server_hook_commands()
        self.assertEqual(commands["SessionStart"], 'set -- server SessionStart; . "${CLAUDE_PLUGIN_ROOT}/mcp/launch/server-hook.ps1"')
        self.assertEqual(commands["SessionEnd"], 'set -- server SessionEnd; . "${CLAUDE_PLUGIN_ROOT}/mcp/launch/server-hook.ps1"')

    def test_the_hook_commands_start_the_server_and_end_a_session_in_every_shell(self) -> None:
        root = PLUGIN.replace("\\", "/")
        commands = {event: command.replace("${CLAUDE_PLUGIN_ROOT}", root) for event, command in server_hook_commands().items()}
        found = shells()
        if not found:
            self.skipTest("no shell")
        self._warm_up(found[0][1], commands["SessionStart"])
        for name, shell in found:
            with self.subTest(shell=name):
                home = temp_home(self, "iat-launch-")
                port = free_port()
                self.addCleanup(lambda home=home, port=port: stop_server(home, port))
                env = clean_env(home, CLAUDE_PLUGIN_ROOT=PLUGIN.replace("\\", "/"), CLAUDE_PLUGIN_OPTION_SERVER_PORT=str(port))
                done = subprocess.run(
                    [*shell, commands["SessionStart"]], input=b"{}", env=env, capture_output=True, timeout=60, check=False
                )
                self.assertEqual((done.returncode, done.stdout), (0, b""), done.stderr)
                self.assertEqual(probe(port).kind, "ours")
                self.assertIsNotNone(read_token(home))
                env["CLAUDE_PID"] = "1"
                end = commands["SessionEnd"]
                done = subprocess.run([*shell, end], input=b'{"reason":"other"}', env=env, capture_output=True, timeout=60, check=False)
                self.assertEqual((done.returncode, done.stdout), (0, b""), done.stderr)

    # On a Windows CI runner the first server start in a fresh checkout can take longer than the hook's 3 s wait,
    # and the hook then prints that the server did not start. This start runs first, so the timed ones start warm.
    def _warm_up(self, shell: list[str], start: str) -> None:
        home = temp_home(self, "iat-warm-")
        port = free_port()
        self.addCleanup(lambda: stop_server(home, port))
        env = clean_env(home, CLAUDE_PLUGIN_ROOT=PLUGIN.replace("\\", "/"), CLAUDE_PLUGIN_OPTION_SERVER_PORT=str(port))
        subprocess.run([*shell, start], input=b"{}", env=env, capture_output=True, timeout=60, check=False)
        stop_server(home, port)


def tearDownModule() -> None:
    reset_store_mode()


if __name__ == "__main__":
    unittest.main()
