from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from ide_agent_tabs.messaging.sessions import read_presence
from ide_agent_tabs.server_copy import bridge_copy_path, plugin_source, refresh_server_copy
from ide_agent_tabs.shared.bridge import FALLBACK_FLAG, Relay, fallback_from
from ide_agent_tabs.shared.client import stop_server
from ide_agent_tabs.shared.engine import Engine
from ide_agent_tabs.shared.state import read_state
from shared_support import free_port, serve
from support import ROOT, clean_env, temp_home, wait_until
from test_bridge_e2e import LAUNCHER, BridgeProcess
from test_shared_bridge import Lines

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "pi", "version": "1"}},
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST_SESSIONS = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {}}}
STANDALONE = os.path.join(ROOT, "claude-plugin", "mcp", "launch", "mcp_server.py")


class RecordingStandalone:
    def __init__(self) -> None:
        self.started: list[list[bytes]] = []
        self.fed: list[Any] = []
        self.stopped = 0

    def start(self, replay: Sequence[bytes]) -> None:
        self.started.append(list(replay))

    def feed(self, line: bytes) -> None:
        self.fed.append(json.loads(line))

    def stop(self) -> None:
        self.stopped += 1


def send(relay: Relay, message: Any) -> None:
    relay.receive((json.dumps(message) + "\n").encode("utf-8"))


def relay_without_a_server(standalone: RecordingStandalone | None, token: str | None = None, begin: bool = True) -> tuple[Relay, Lines]:
    lines = Lines()

    def refuse(_token: str) -> Any:
        raise OSError("refused")

    relay = Relay(free_port(), refuse, lambda: None, lines.write, lambda _m: None, standalone)
    if begin:
        relay.begin({}, token)
    return relay, lines


class FallbackFlagTest(unittest.TestCase):
    def test_only_the_stdio_value_turns_the_fallback_on(self) -> None:
        self.assertTrue(fallback_from(["--agent", "pi", FALLBACK_FLAG, "stdio"]))
        self.assertFalse(fallback_from(["--agent", "pi"]))
        self.assertFalse(fallback_from([FALLBACK_FLAG, "http"]))
        self.assertFalse(fallback_from([FALLBACK_FLAG, "stdio", FALLBACK_FLAG, "none"]))


class RelayFallbackTest(unittest.TestCase):
    def test_a_start_without_a_server_hands_the_greeting_and_every_later_line_to_the_standalone_server(self) -> None:
        standalone = RecordingStandalone()
        relay, lines = relay_without_a_server(standalone)
        send(relay, INITIALIZE)
        self.assertTrue(wait_until(lambda: len(standalone.fed) == 1))
        self.assertEqual(standalone.started, [[json.dumps(INITIALIZE).encode("utf-8")]])
        send(relay, INITIALIZED)
        send(relay, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertTrue(wait_until(lambda: len(standalone.fed) == 3))
        self.assertEqual(sorted(m.get("method") for m in standalone.fed), ["initialize", "notifications/initialized", "tools/list"])
        self.assertEqual(lines.items, [], "the bridge itself writes no error")
        relay.finish()
        self.assertEqual((len(standalone.started), standalone.stopped), (1, 1))

    def test_a_line_after_the_switch_goes_straight_to_the_standalone_server(self) -> None:
        standalone = RecordingStandalone()
        relay, _ = relay_without_a_server(standalone)
        send(relay, INITIALIZE)
        self.assertTrue(wait_until(lambda: len(standalone.fed) == 1))
        send(relay, {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 5}})
        self.assertEqual([m.get("method") for m in standalone.fed], ["initialize", "notifications/cancelled"])

    def test_a_server_that_cannot_be_reached_after_the_greeting_gets_the_greeting_replayed_to_the_standalone_server(self) -> None:
        standalone = RecordingStandalone()
        relay, _ = relay_without_a_server(standalone, begin=False)
        send(relay, INITIALIZE)
        send(relay, INITIALIZED)
        relay.begin({}, "t" * 64)
        self.assertTrue(wait_until(lambda: len(standalone.fed) == 2))
        self.assertEqual(len(standalone.started), 1)
        self.assertEqual([json.loads(line)["method"] for line in standalone.started[0]], ["initialize", "notifications/initialized"])

    def test_without_a_standalone_server_a_missing_server_is_an_error_as_before(self) -> None:
        relay, lines = relay_without_a_server(None)
        send(relay, INITIALIZE)
        (reply,) = lines.wait(1)
        self.assertEqual((reply["id"], reply["error"]["code"]), (1, -32603))


class _Foreign(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "5")
        self.end_headers()
        self.wfile.write(b"hello")

    def log_message(self, format: str, *args: Any) -> None:
        pass


def foreign_port(test: unittest.TestCase) -> int:
    other = HTTPServer(("127.0.0.1", free_port()), _Foreign)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    test.addCleanup(other.server_close)
    test.addCleanup(other.shutdown)
    return int(other.server_address[1])


def sessions_of(bridge: BridgeProcess, request_id: int = 3) -> list[dict[str, Any]]:
    bridge.send({**LIST_SESSIONS, "id": request_id})
    called = bridge.reply()
    assert called["id"] == request_id, called
    return json.loads(called["result"]["content"][0]["text"])["sessions"]


def start_session(bridge: BridgeProcess) -> dict[str, Any]:
    bridge.send(INITIALIZE)
    initialized = bridge.reply()
    bridge.send(INITIALIZED)
    return initialized


class BridgeWithoutAServerTest(unittest.TestCase):
    def arguments(self, home: str, port: int, *extra: str) -> list[str]:
        return [sys.executable, "-I", "-S", LAUNCHER, "--port", str(port), "--home", home, "--agent", "pi", *extra]

    def test_a_port_another_program_holds_leaves_the_agent_its_tools_through_the_standalone_server(self) -> None:
        home = temp_home(self, "iat-fallback-")
        folder = temp_home(self, "iat-fallback-folder-")
        port = foreign_port(self)
        bridge = BridgeProcess(self, home, port, command=self.arguments(home, port, FALLBACK_FLAG, "stdio"), cwd=folder)
        self.assertEqual(start_session(bridge)["result"]["serverInfo"]["name"], "ide-agent-tabs")
        bridge.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertIn("list_sessions", [t["name"] for t in bridge.reply()["result"]["tools"]])
        (own,) = sessions_of(bridge)
        self.assertEqual((own["agent"], own["self"], os.path.realpath(own["path"])), ("pi", True, os.path.realpath(folder)))
        self.assertTrue(own["id"].startswith("s-") or own["id"] == own["tab"], own)
        assert bridge.child.stdin is not None
        bridge.child.stdin.close()
        self.assertEqual(bridge.child.wait(15), 0)
        self.assertIsNone(read_presence(home, own["id"]), "the standalone server removes its session when stdin closes")
        self.assertTrue(wait_until(lambda: bridge.stderr != b""))
        self.assertEqual(bridge.stderr.count(b"running the standalone server"), 1, bridge.stderr)

    def test_without_the_fallback_the_agent_gets_an_error_for_each_request(self) -> None:
        home = temp_home(self, "iat-fallback-")
        port = foreign_port(self)
        bridge = BridgeProcess(self, home, port, command=self.arguments(home, port))
        bridge.send(INITIALIZE)
        self.assertEqual(bridge.reply()["error"]["code"], -32603)
        assert bridge.child.stdin is not None
        bridge.child.stdin.close()
        bridge.child.wait(15)
        self.assertTrue(wait_until(lambda: bridge.stderr != b""))
        self.assertNotIn(b"standalone", bridge.stderr)

    def test_a_server_that_answers_keeps_the_bridge_off_the_standalone_path(self) -> None:
        home = temp_home(self, "iat-fallback-")
        engine = Engine(
            home, lambda _m: None, env={k: v for k, v in os.environ.items() if not k.startswith("IDE_AGENT_TABS")}, detect=False
        )
        server = serve(self, home, engine, version="99.0.0")
        bridge = BridgeProcess(self, home, server.port, command=self.arguments(home, server.port, FALLBACK_FLAG, "stdio"))
        start_session(bridge)
        (own,) = sessions_of(bridge)
        presence = read_presence(home, own["id"])
        assert presence is not None
        self.assertEqual(presence["pid"], os.getpid())
        assert bridge.child.stdin is not None
        bridge.child.stdin.close()
        bridge.child.wait(15)
        self.assertNotIn(b"standalone", bridge.stderr)


def listed(bridge: BridgeProcess) -> dict[str, Any]:
    start_session(bridge)
    return next(s for s in sessions_of(bridge) if s["self"])


class BridgedSessionIdentityTest(unittest.TestCase):
    def standalone_session(self, folder: str, **env: str) -> dict[str, Any]:
        home = temp_home(self, "iat-ident-standalone-")
        bridge = BridgeProcess(self, home, 0, command=[sys.executable, "-I", "-S", STANDALONE], env=clean_env(home, **env), cwd=folder)
        return listed(bridge)

    def bridged_session(self, folder: str, **env: str) -> tuple[dict[str, Any], str]:
        home = temp_home(self, "iat-ident-bridge-")
        engine = Engine(
            home, lambda _m: None, env={k: v for k, v in os.environ.items() if not k.startswith("IDE_AGENT_TABS")}, detect=False
        )
        server = serve(self, home, engine, version="99.0.0")
        command = [sys.executable, "-I", "-S", LAUNCHER, "--port", str(server.port), "--home", home, "--agent", "pi"]
        bridge = BridgeProcess(self, home, server.port, command=command, env=clean_env(home, **env), cwd=folder)
        return listed(bridge), home

    def test_a_bridged_session_has_the_agent_the_folder_and_the_id_form_of_a_standalone_session(self) -> None:
        folder = temp_home(self, "iat-ident-folder-")
        alone = self.standalone_session(folder)
        bridged, home = self.bridged_session(folder)
        for field in ("agent", "path", "self", "harness", "state"):
            self.assertEqual(bridged[field], alone[field], field)
        self.assertEqual((bridged["agent"], os.path.realpath(bridged["path"])), ("pi", os.path.realpath(folder)))
        self.assertTrue(bridged["id"].startswith("s-") and alone["id"].startswith("s-"), (bridged["id"], alone["id"]))
        presence = read_presence(home, bridged["id"])
        assert presence is not None
        self.assertEqual(presence["pid"], os.getpid(), "the session belongs to the process above the bridge, not to the bridge")

    def test_a_bridged_tab_session_takes_the_tab_id_as_a_standalone_session_does(self) -> None:
        folder = temp_home(self, "iat-ident-folder-")
        alone = self.standalone_session(folder, IDE_AGENT_TABS_ID="tab-ident")
        bridged, _ = self.bridged_session(folder, IDE_AGENT_TABS_ID="tab-ident")
        self.assertEqual((alone["id"], bridged["id"]), ("tab-ident", "tab-ident"))
        self.assertEqual(bridged["agent"], alone["agent"])


class BridgeOwnerTest(unittest.TestCase):
    def owner_pid(self, *extra: str) -> tuple[int, int]:
        home = temp_home(self, "iat-owner-")
        engine = Engine(
            home, lambda _m: None, env={k: v for k, v in os.environ.items() if not k.startswith("IDE_AGENT_TABS")}, detect=False
        )
        server = serve(self, home, engine, version="99.0.0")
        command = [sys.executable, "-I", "-S", LAUNCHER, "--port", str(server.port), "--home", home, "--agent", "codex", *extra]
        bridge = BridgeProcess(self, home, server.port, command=command, env=clean_env(home))
        own = listed(bridge)
        presence = read_presence(home, own["id"])
        assert presence is not None
        return int(presence["pid"]), bridge.child.pid

    def test_a_bridge_names_its_parent_as_owner_unless_it_is_told_to_own_the_session(self) -> None:
        parent, child = self.owner_pid()
        self.assertEqual((parent, child == parent), (os.getpid(), False))
        owner, child = self.owner_pid("--owner", "self")
        self.assertEqual(owner, child)


class BridgeFromTheServerCopyTest(unittest.TestCase):
    def test_the_copys_bridge_starts_the_shared_server_when_none_runs(self) -> None:
        home = temp_home(self, "iat-copy-")
        refresh_server_copy(plugin_source(), home)
        port = free_port()
        self.addCleanup(lambda: stop_server(home, port))
        stub = bridge_copy_path(home, sys.platform)
        command = [sys.executable, "-I", "-S", stub, "--port", str(port), "--home", home, "--agent", "pi"]
        bridge = BridgeProcess(self, home, port, command=command, env=clean_env(home))
        bridge.send(INITIALIZE)
        self.assertEqual(bridge.reply()["result"]["serverInfo"]["name"], "ide-agent-tabs", bridge.stderr)
        self.assertTrue(wait_until(lambda: read_state(home, port) is not None, 20.0))


if __name__ == "__main__":
    unittest.main()
