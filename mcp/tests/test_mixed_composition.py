"""Mixed CLI-and-agent composition: several agent CLIs share one Agent Tabs server through their own manifests.

Each actor is one agent CLI profile (Claude Code, Grok Build, Copilot CLI, Antigravity CLI, Codex) whose MCP
bridge starts the way that client's manifest or tab flags start it, from a working directory outside the plugin.
The actors share one isolated Agent Tabs home and one shared server on a free loopback port, and a fake IDE
endpoint records the tabs they open, so no real IDE, terminal or agent CLI starts.

Gates:
1. Every actor's bridge starts from a foreign working directory and lists the Agent Tabs tools.
2. Actors open tabs for each other's CLI profiles, and the IDE receives each launch with that profile's agent.
3. A message from one actor reaches another through the portable hook on PostToolUse and Stop, the receiver reads
   it with read_messages, and the reply travels back the same way, with no reminder repeated after it is read.
4. The portable hooks of ide-agent-tabs and codebase-kg run on the same event in both orders without changing
   each other's output.
5. Cross-CLI messaging round trips (Claude and Grok, Grok and Copilot, Copilot and Codex) over send_message and
   read_messages, with the unread reminder delivered once by the hook in each direction.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from typing import Any, NamedTuple

from fake_ide import FakeIde, fake_ide
from ide_agent_tabs.messaging import store
from ide_agent_tabs.profiles import CODEX_TAB_ARGS
from ide_agent_tabs.shared.engine import Engine
from ide_agent_tabs.shared.server import SharedServer
from shared_support import serve
from support import ROOT, clean_env, temp_home
from test_bridge_e2e import BridgeProcess

PLUGIN = os.path.join(ROOT, "claude-plugin")
HOOK = os.path.join(PLUGIN, "hooks", "iat-agent-plugins")
BRIDGE = os.path.join(PLUGIN, "mcp", "launch", "agent-bridge")
KG_HOOK = os.path.join(os.path.dirname(ROOT), "codebase-kg", "hooks", "kg-agent-plugins")

SPEC_VERSION = "1.1.0"
# Newer than any released package, so a bridge never treats the test server as stale and starts another one.
SERVER_VERSION = "99.0.0"
IDE_ID = "jetbrains-mixed"
CORE_TOOLS = frozenset({"list_agents", "open_tab", "list_tabs", "list_sessions", "send_message", "read_messages"})
HOOK_TIMEOUT_S = 90

# Each bridge is a child of the test runner, and the server keys a session by the nearest ancestor process that is
# not a shell. Without a parent of its own, every bridge would land in one session. This parent process stands in
# for the actor's own agent CLI process and passes stdio through to the bridge.
PARENT = "import subprocess, sys; sys.exit(subprocess.Popen(sys.argv[1:]).wait())"


class CLIProfile(NamedTuple):
    agent: str
    mode: str
    manifest: tuple[str, ...]


CLI_PROFILES: tuple[CLIProfile, ...] = (
    CLIProfile("claude", "claude_native", ("mcp", "claude.mcp.json")),
    CLIProfile("grok", "grok_shim", (".mcp.json",)),
    CLIProfile("copilot", "portable_11", ("mcp.json",)),
    CLIProfile("agy", "portable_11", ("mcp.json",)),
    CLIProfile("codex", "codex_tab_flags", ()),
)


class CompositionScenario(NamedTuple):
    caller: str
    callee: str


TAB_LAUNCHES: tuple[CompositionScenario, ...] = (
    CompositionScenario("claude", "grok"),
    CompositionScenario("grok", "copilot"),
    CompositionScenario("copilot", "agy"),
    CompositionScenario("agy", "codex"),
    CompositionScenario("codex", "claude"),
)
HANDOFFS: tuple[CompositionScenario, ...] = (
    CompositionScenario("claude", "grok"),
    CompositionScenario("copilot", "agy"),
)
MESSAGE_ROUND_TRIPS: tuple[CompositionScenario, ...] = (
    CompositionScenario("claude", "grok"),
    CompositionScenario("grok", "copilot"),
    CompositionScenario("copilot", "codex"),
)


def tab_of(agent: str) -> str:
    return f"tab-mixed-{agent}"


def read_json(*parts: str) -> Any:
    with open(os.path.join(PLUGIN, *parts), encoding="utf-8") as f:
        return json.load(f)


def launch_of(profile: CLIProfile, port: int, home: str) -> tuple[list[str], str]:
    """The bridge command and the manifest source a client uses to start this profile's MCP server."""
    if profile.mode == "codex_tab_flags":
        # Codex tabs get their MCP server from the -c flags the tab starts with, and pass the tab identity as
        # arguments because Codex hands its MCP child a stripped environment.
        assert CODEX_TAB_ARGS[0] == "--no-daemon"
        flags = ["--tab", tab_of(profile.agent), "--agent", profile.agent, "--port", str(port), "--home", home]
        return [BRIDGE, *flags], "codex tab flags"
    server = read_json(*profile.manifest)["mcpServers"]["ide-agent-tabs"]
    command = str(server["command"]).replace("${CLAUDE_PLUGIN_ROOT}", PLUGIN)
    if command.startswith("./"):
        command = os.path.join(PLUGIN, command[2:])
    args = [str(a).replace("${user_config.server_port}", str(port)) for a in server["args"]]
    resolved = [command, *args]
    assert not any("${" in part for part in resolved), resolved
    return resolved, "/".join(profile.manifest)


class SessionActor:
    def __init__(self, test: unittest.TestCase, profile: CLIProfile, home: str, port: int, cwd: str) -> None:
        self.profile = profile
        self.agent = profile.agent
        self.tab_id = tab_of(profile.agent)
        self.cwd = cwd
        command, self.source = launch_of(profile, port, home)
        self.command = command
        env = clean_env(
            home,
            CLAUDE_PLUGIN_OPTION_SERVER_PORT=str(port),
            IDE_AGENT_TABS_ID=self.tab_id,
            IDE_AGENT_TABS_AGENT=self.agent,
            CLAUDE_PLUGIN_ROOT=PLUGIN,
            PLUGIN_ROOT=PLUGIN,
        )
        launcher = command if sys.platform != "win32" else ["sh", *command]
        parent = [sys.executable, "-I", "-S", "-c", PARENT, *launcher]
        self.bridge = BridgeProcess(test, home, port, command=parent, env=env, cwd=cwd)
        self.next_id = 0

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.next_id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.bridge.send(message)
        reply = self.bridge.reply()
        assert reply.get("id") == self.next_id, (reply, self.bridge.stderr)
        return reply

    def initialize(self) -> dict[str, Any]:
        reply = self.request(
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": f"mixed-{self.agent}", "version": "0"}},
        )
        self.bridge.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply

    def tools(self) -> list[str]:
        return [tool["name"] for tool in self.request("tools/list")["result"]["tools"]]

    def call(self, name: str, args: dict[str, Any] | None = None) -> tuple[bool, Any]:
        result = self.request("tools/call", {"name": name, "arguments": args or {}})["result"]
        text = result["content"][0]["text"]
        is_error = result.get("isError") is True
        return is_error, text if is_error else json.loads(text)


def process_cwd(pid: int) -> str:
    """The working directory of a live process, read from the OS rather than from how it was started."""
    if sys.platform.startswith("linux"):
        return os.readlink(f"/proc/{pid}/cwd")
    out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, check=True, timeout=30)
    names = [line[1:] for line in out.stdout.decode("utf-8").splitlines() if line.startswith("n")]
    assert len(names) == 1, out.stdout
    return names[0]


def run_hook(hook: str, home: str, cwd: str, agent: str | None, event: str, port: int, **extra: Any) -> tuple[int, str, str]:
    env = clean_env(home, PLUGIN_ROOT=PLUGIN, CLAUDE_PLUGIN_OPTION_SERVER_PORT=str(port))
    if agent is not None:
        env["IDE_AGENT_TABS_ID"] = tab_of(agent)
        env["IDE_AGENT_TABS_AGENT"] = agent
    payload = {"hook_event_name": event, "session_id": f"mixed-{agent or 'none'}", "cwd": cwd, **extra}
    proc = subprocess.run(
        ["sh", hook],
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        env=env,
        cwd=cwd,
        timeout=HOOK_TIMEOUT_S,
        check=False,
    )
    return proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")


def parse_hook_output(hook: str, code: int, out: str, err: str) -> dict[str, Any] | None:
    if code != 0:
        raise AssertionError(f"{hook} exited {code}: {err!r}")
    text = out.strip()
    if not text:
        return None
    parsed = json.loads(text)
    if not isinstance(parsed, dict) or parsed == {}:
        raise AssertionError(f"{hook} printed {out!r}")
    return parsed


class MixedCompositionTest(unittest.TestCase):
    home: str
    outside: str
    ide: FakeIde
    server: SharedServer
    actors: dict[str, SessionActor]

    def setUp(self) -> None:
        self.home = temp_home(self, "iat-mixed-home-")
        self.outside = temp_home(self, "iat-mixed-cwd-")
        self.assertFalse(os.path.realpath(self.outside).startswith(os.path.realpath(PLUGIN) + os.sep))
        self.ide = fake_ide(self, projects=[{"name": "app", "path": self.outside, "focused": True}])
        self.ide.register(self.home, IDE_ID)
        engine = Engine(self.home, lambda _m: None, env=clean_env(self.home), detect=False)
        self.addCleanup(engine.scheduler.stop)
        self.server = serve(self, self.home, engine, version=SERVER_VERSION)
        self.actors = {}
        for profile in CLI_PROFILES:
            actor = SessionActor(self, profile, self.home, self.server.port, self.outside)
            self.actors[profile.agent] = actor
            actor.initialize()
        # A session registers on its first tool call, and only a live session can receive messages.
        for actor in self.actors.values():
            is_error, _ = actor.call("list_sessions")
            self.assertFalse(is_error, actor.agent)

    def hook(self, agent: str, event: str, **extra: Any) -> dict[str, Any] | None:
        return parse_hook_output(HOOK, *run_hook(HOOK, self.home, self.outside, agent, event, self.server.port, **extra))

    def send(self, sender: str, recipient: str, text: str) -> str:
        is_error, body = self.actors[sender].call("send_message", {"to": tab_of(recipient), "text": text})
        self.assertFalse(is_error, body)
        self.assertEqual(body["to"], tab_of(recipient))
        return str(body["id"])

    def read(self, reader: str) -> list[dict[str, Any]]:
        is_error, body = self.actors[reader].call("read_messages")
        self.assertFalse(is_error, body)
        messages: list[dict[str, Any]] = body["messages"]
        return messages

    def assert_reminder_once(self, receiver: str, sender: str) -> None:
        """The receiver's PostToolUse hook announces the unread message once, and a repeat announces nothing."""
        if receiver == "agy":
            # Antigravity's PostToolUse only marks the tab busy; its unread mail is announced at Stop.
            self.assertIsNone(self.hook(receiver, "PostToolUse", tool_name="Bash"))
            return
        first = self.hook(receiver, "PostToolUse", tool_name="Bash")
        self.assertIsNotNone(first, receiver)
        assert first is not None
        self.assertEqual(set(first), {"additional_context"}, first)
        self.assertIn("1 unread message", first["additional_context"])
        self.assertIn(f"from {sender} ", first["additional_context"])
        self.assertIsNone(self.hook(receiver, "PostToolUse", tool_name="Bash"), "PostToolUse reminded twice")

    def assert_stop_holds_turn(self, receiver: str) -> None:
        stop = self.hook(receiver, "Stop", continuation_active=False)
        self.assertIsNotNone(stop, receiver)
        assert stop is not None
        self.assertEqual(set(stop), {"decision", "reason"}, stop)
        self.assertEqual(stop["decision"], "continue")
        self.assertIn("unread message", stop["reason"])

    def assert_quiet_after_read(self, receiver: str) -> None:
        for event in ("PostToolUse", "Stop"):
            self.assertIsNone(self.hook(receiver, event, tool_name="mcp__ide-agent-tabs__read_messages"), f"{receiver} {event}")
            self.assertIsNone(self.hook(receiver, event), f"{receiver} {event}")

    def deliver(self, sender: str, receiver: str, text: str) -> None:
        """sender posts text; receiver's hook announces it; receiver reads it back through read_messages."""
        message_id = self.send(sender, receiver, text)
        self.assert_reminder_once(receiver, sender)
        self.assert_stop_holds_turn(receiver)
        messages = self.read(receiver)
        self.assertEqual([m["id"] for m in messages], [message_id])
        self.assertEqual(messages[0]["text"], text)
        self.assertEqual(messages[0]["from"]["id"], tab_of(sender))
        self.assertEqual(messages[0]["from"]["agent"], sender)
        self.assert_quiet_after_read(receiver)
        self.assertEqual(self.read(receiver), [])

    def test_gate_1_every_profile_starts_its_bridge_from_a_foreign_directory(self) -> None:
        sources = set()
        for profile in CLI_PROFILES:
            actor = self.actors[profile.agent]
            with self.subTest(agent=profile.agent, source=actor.source):
                self.assertTrue(os.path.isfile(actor.command[0]), actor.command)
                if sys.platform != "win32":
                    # Windows offers no lsof or /proc; there the session path below is the bridge's own folder.
                    self.assertEqual(os.path.realpath(process_cwd(actor.bridge.child.pid)), os.path.realpath(self.outside))
                is_error, sessions = actor.call("list_sessions")
                self.assertFalse(is_error, sessions)
                own = next(s for s in sessions["sessions"] if s["self"])
                self.assertEqual(own["id"], actor.tab_id)
                self.assertEqual(os.path.realpath(own["path"]), os.path.realpath(self.outside))
                self.assertIsNone(actor.bridge.child.poll(), actor.bridge.stderr)
                tools = set(actor.tools())
                self.assertLessEqual(CORE_TOOLS, tools, tools)
                self.assertEqual("agent_tabs_mod" in tools, profile.agent == "claude", tools)
                self.assertEqual("agent_tabs_hook" in tools, profile.agent == "codex", tools)
                sources.add(actor.source)
        self.assertEqual(sources, {"mcp/claude.mcp.json", ".mcp.json", "mcp.json", "codex tab flags"})
        self.assertEqual(read_json("mcp.json")["$schema"], f"https://agent-plugins.org/schemas/{SPEC_VERSION}/mcp.schema.json")

    def test_gate_1_initialize_names_the_shared_server(self) -> None:
        for profile in CLI_PROFILES:
            actor = SessionActor(self, profile, self.home, self.server.port, self.outside)
            reply = actor.initialize()
            self.assertEqual(reply["result"]["serverInfo"], {"name": "ide-agent-tabs", "version": SERVER_VERSION}, profile.agent)

    def test_gate_2_actors_open_tabs_for_each_others_cli_profiles(self) -> None:
        opened: list[tuple[str, str]] = []
        for scenario in TAB_LAUNCHES:
            with self.subTest(caller=scenario.caller, callee=scenario.callee):
                before = len([r for r in self.ide.requests if r[0] == "open"])
                is_error, body = self.actors[scenario.caller].call(
                    "open_tab", {"path": self.outside, "agent": scenario.callee, "ide": IDE_ID}
                )
                self.assertFalse(is_error, body)
                self.assertEqual(body["agent"], scenario.callee)
                self.assertEqual(body["ide"], IDE_ID)
                opens = [r for r in self.ide.requests if r[0] == "open"]
                self.assertEqual(len(opens), before + 1)
                self.assertEqual(opens[-1][1]["agent"], scenario.callee)
                self.assertEqual(os.path.realpath(opens[-1][1]["path"]), os.path.realpath(self.outside))
                opened.append((body["id"], scenario.callee))
        is_error, tabs = self.actors["claude"].call("list_tabs")
        self.assertFalse(is_error, tabs)
        self.assertEqual([(t["id"], t["agent"]) for t in tabs["tabs"]], opened)
        self.assertEqual({t["ide"] for t in tabs["tabs"]}, {IDE_ID})

    def test_gate_2_list_agents_and_list_sessions_see_the_mixed_bag(self) -> None:
        for profile in CLI_PROFILES:
            is_error, body = self.actors[profile.agent].call("list_agents")
            self.assertFalse(is_error, body)
            names = {a["name"] for a in body["agents"]}
            self.assertLessEqual({p.agent for p in CLI_PROFILES}, names, profile.agent)
        expected = {tab_of(p.agent): p.agent for p in CLI_PROFILES}
        for profile in CLI_PROFILES:
            is_error, body = self.actors[profile.agent].call("list_sessions")
            self.assertFalse(is_error, body)
            seen = {s["id"]: s["agent"] for s in body["sessions"]}
            self.assertEqual({k: seen.get(k) for k in expected}, expected, profile.agent)

    def test_gate_3_bidirectional_handoff_through_the_portable_hook(self) -> None:
        for scenario in HANDOFFS:
            a, b = scenario.caller, scenario.callee
            with self.subTest(caller=a, callee=b):
                self.deliver(a, b, f"handoff from {a} to {b}")
                self.deliver(b, a, f"reply from {b} to {a}")

    def test_gate_5_cross_cli_messaging_round_trips(self) -> None:
        for scenario in MESSAGE_ROUND_TRIPS:
            a, b = scenario.caller, scenario.callee
            with self.subTest(sender=a, receiver=b):
                self.deliver(a, b, f"{a} asks {b}")
                self.deliver(b, a, f"{b} answers {a}")


@unittest.skipIf(sys.platform == "win32", "the portable hook wrappers are POSIX shell scripts")
@unittest.skipUnless(os.path.isfile(KG_HOOK), "codebase-kg is not checked out beside ide-agent-tabs")
class CoexistenceTest(unittest.TestCase):
    def test_gate_4_portable_hooks_are_order_independent_on_post_tool_use_and_stop(self) -> None:
        for event in ("PostToolUse", "Stop"):
            outputs: dict[tuple[str, ...], dict[str, tuple[int, str, str]]] = {}
            for order in (("iat", "kg"), ("kg", "iat")):
                home = temp_home(self, "iat-mixed-coexist-")
                outside = temp_home(self, "iat-mixed-coexist-cwd-")
                engine = Engine(home, lambda _m: None, env=clean_env(home), detect=False)
                self.addCleanup(engine.scheduler.stop)
                server = serve(self, home, engine, version=SERVER_VERSION)
                store.send_message(
                    home,
                    {"from": {"id": tab_of("claude"), "agent": "claude", "path": outside}, "to": tab_of("grok"), "text": "coexist"},
                )
                got: dict[str, tuple[int, str, str]] = {}
                for name in order:
                    hook = HOOK if name == "iat" else KG_HOOK
                    agent = "grok" if name == "iat" else None
                    got[name] = run_hook(
                        hook, home, outside, agent, event, server.port, tool_name="Bash", tool_input={"command": "git commit -m x"}
                    )
                outputs[order] = got
            with self.subTest(event=event):
                first, second = outputs[("iat", "kg")], outputs[("kg", "iat")]
                for name in ("iat", "kg"):
                    self.assertEqual(first[name][0], 0, first[name])
                    self.assertEqual(second[name][0], 0, second[name])
                    self.assertEqual(first[name][1], second[name][1], f"{name} output depends on order for {event}")
                    text = first[name][1].strip()
                    if text:
                        self.assertIsInstance(json.loads(text), dict, text)
                        self.assertNotEqual(json.loads(text), {})
                iat = parse_hook_output(HOOK, *first["iat"])
                self.assertIsNotNone(iat, event)
                assert iat is not None
                self.assertIn("1 unread message", json.dumps(iat))


if __name__ == "__main__":
    unittest.main()
