from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import unittest
from typing import Any

from ide_agent_tabs.profiles import cwd_header
from ide_agent_tabs.shared import local
from ide_agent_tabs.shared.server import SharedServer
from shared_support import serve
from store_host import StoreHost
from support import ROOT, temp_home
from test_shared_local import pipe_home

LAUNCHER = os.path.join(ROOT, "claude-plugin", "mcp", "launch", "bridge.py")
TIMEOUT_S = 60.0


def clean_env(home: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IDE_AGENT_TABS", "CLAUDE_PLUGIN", "CLAUDE_CODE_MCP"))}
    env["IDE_AGENT_TABS_HOME"] = home
    return env


class BridgeProcess:
    def __init__(
        self,
        test: unittest.TestCase,
        home: str,
        port: int,
        command: str | list[str] | None = None,
        env: dict[str, str] | None = None,
        extra: list[str] | None = None,
    ) -> None:
        argv = [sys.executable, "-I", "-S", LAUNCHER, "--tab", "tab-e2e", "--agent", "codex", "--port", str(port), "--home", home]
        self.child = subprocess.Popen(
            command or [*argv, *(extra or [])],
            env=env or clean_env(home),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=os.path.expanduser("~"),
        )
        self.lines: queue.Queue[bytes] = queue.Queue()
        self.stderr = b""
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._drain, daemon=True).start()
        test.addCleanup(self.stop)

    def _pump(self) -> None:
        assert self.child.stdout is not None
        for line in self.child.stdout:
            self.lines.put(line)

    def _drain(self) -> None:
        assert self.child.stderr is not None
        self.stderr = self.child.stderr.read()

    def send(self, message: dict[str, Any]) -> None:
        assert self.child.stdin is not None
        self.child.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self.child.stdin.flush()

    def reply(self) -> dict[str, Any]:
        line = self.lines.get(timeout=TIMEOUT_S)
        assert line.endswith(b"\n") and line.count(b"\n") == 1
        return json.loads(line)

    def stop(self) -> None:
        if self.child.stdin is not None:
            self.child.stdin.close()
        try:
            self.child.wait(10)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()
        for stream in (self.child.stdout, self.child.stderr):
            if stream is not None:
                stream.close()


class BridgeExchange:
    home: str
    server: SharedServer

    def run_exchange(self, test: unittest.TestCase) -> None:
        bridge = BridgeProcess(test, self.home, self.server.port)
        bridge.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "bridge-test", "version": "1"}},
            }
        )
        initialized = bridge.reply()
        test.assertEqual(initialized["id"], 1, bridge.stderr)
        test.assertEqual(initialized["result"]["protocolVersion"], "2025-06-18")
        test.assertIn("tools", initialized["result"]["capabilities"])
        bridge.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        listed = bridge.reply()
        test.assertEqual(listed["id"], 2)
        test.assertIn("list_sessions", [tool["name"] for tool in listed["result"]["tools"]])
        bridge.send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}})
        called = bridge.reply()
        test.assertEqual(called["id"], 3)
        sessions = json.loads(called["result"]["content"][0]["text"])["sessions"]
        test.assertEqual([s["self"] for s in sessions].count(True), 1)
        bridge.send({"jsonrpc": "2.0", "id": 4, "method": "ping"})
        test.assertEqual(bridge.reply(), {"jsonrpc": "2.0", "id": 4, "result": {}})


class BridgeOverLoopbackTest(unittest.TestCase, BridgeExchange):
    def setUp(self) -> None:
        self.home = temp_home(self, "iat-bridge-e2e-")
        self.server = serve(self, self.home, StoreHost(self.home), version="99.0.0")

    def test_the_bridge_relays_an_exchange_over_loopback(self) -> None:
        self.run_exchange(self)

    def test_closing_stdin_ends_the_bridge(self) -> None:
        bridge = BridgeProcess(self, self.home, self.server.port)
        bridge.send({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        bridge.reply()
        assert bridge.child.stdin is not None
        bridge.child.stdin.close()
        self.assertEqual(bridge.child.wait(10), 0)


def local_endpoint_of(home: str, port: int) -> str | None:
    try:
        from ide_agent_tabs.shared.peer import read_endpoint
    except ImportError:
        return None
    return read_endpoint(home, port)


class BridgeOverLocalEndpointTest(unittest.TestCase, BridgeExchange):
    def test_the_bridge_relays_an_exchange_over_the_local_endpoint(self) -> None:
        self.home = pipe_home(self, "iat-bridge-e2e-")
        self.server = serve(self, self.home, StoreHost(self.home), version="99.0.0")
        if local_endpoint_of(self.home, self.server.port) is None:
            self.skipTest("the server opens no local endpoint here")
        served: list[str] = []
        original = local.LocalHandler.read_request

        def counted(handler: local.LocalHandler) -> bool:
            found = original(handler)
            if found:
                served.append(handler.path)
            return found

        local.LocalHandler.read_request = counted  # type: ignore[method-assign]
        self.addCleanup(setattr, local.LocalHandler, "read_request", original)
        self.run_exchange(self)
        self.assertIn("/health", served)
        self.assertGreaterEqual(served.count("/mcp"), 5)


class BridgeCwdFromTest(unittest.TestCase):
    def self_path(self, env_value: str | None, flags: list[str]) -> str:
        home = temp_home(self, "iat-bridge-cwd-")
        server = serve(self, home, StoreHost(home), version="99.0.0")
        env = clean_env(home)
        if env_value is not None:
            env["IDE_AGENT_TABS_CWD"] = env_value
        bridge = BridgeProcess(self, home, server.port, env=env, extra=flags)
        bridge.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
        bridge.reply()
        bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}})
        called = bridge.reply()
        sessions = json.loads(called["result"]["content"][0]["text"])["sessions"]
        return next(s["path"] for s in sessions if s["self"])

    def test_the_folder_comes_from_the_named_variable(self) -> None:
        folder = temp_home(self, "iat-bridge-folder-")
        value = cwd_header(folder)
        self.assertEqual(os.path.realpath(self.self_path(value, ["--cwd-from", "IDE_AGENT_TABS_CWD"])), os.path.realpath(folder))

    def test_an_unexpanded_placeholder_falls_back_to_the_working_folder(self) -> None:
        path = self.self_path("${IDE_AGENT_TABS_CWD}", ["--cwd-from", "IDE_AGENT_TABS_CWD"])
        self.assertEqual(os.path.realpath(path), os.path.realpath(os.path.expanduser("~")))


class BridgeWithTheSettingOffTest(unittest.TestCase, BridgeExchange):
    def test_the_bridge_falls_back_to_loopback_when_the_server_opens_no_endpoint(self) -> None:
        self.home = pipe_home(self, "iat-bridge-e2e-", transport="http")
        self.server = serve(self, self.home, StoreHost(self.home), version="99.0.0")
        self.assertIsNone(local_endpoint_of(self.home, self.server.port))
        self.run_exchange(self)


if __name__ == "__main__":
    unittest.main()
