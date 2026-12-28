"""The Agent Plugins 1.1 root files in claude-plugin/, and the portable hook adapter they run."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import unittest
from typing import Any

from ide_agent_tabs.messaging.hook import HOOK_EVENTS
from ide_agent_tabs.messaging.sessions import read_presence
from shared_support import serve
from store_host import StoreHost
from support import ROOT, clean_env, temp_home
from test_hook import ID, REMINDER, mail

PLUGIN = os.path.join(ROOT, "claude-plugin")
ADAPTER = os.path.join(PLUGIN, "hooks", "iat_agent_plugins.py")
WRAPPER = os.path.join(PLUGIN, "hooks", "iat-agent-plugins")
SPEC_VERSION = "1.1.0"


def schema(kind: str) -> str:
    return f"https://agent-plugins.org/schemas/{SPEC_VERSION}/{kind}.schema.json"


PORTABLE_EVENTS = ["SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]
MANIFEST_FIELDS = {
    "$schema",
    "name",
    "displayName",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "license",
    "privacyPolicyUrl",
    "termsOfServiceUrl",
    "keywords",
    "extensions",
}


def read_json(*parts: str) -> Any:
    with open(os.path.join(PLUGIN, *parts), encoding="utf-8") as f:
        return json.load(f)


class ManifestTest(unittest.TestCase):
    def test_plugin_json_is_a_closed_1_1_manifest_that_tracks_the_claude_manifest(self) -> None:
        root = read_json("plugin.json")
        claude = read_json(".claude-plugin", "plugin.json")
        self.assertEqual(root["$schema"], schema("plugin"))
        self.assertLessEqual(set(root), MANIFEST_FIELDS)
        for key in ("name", "version", "description", "author", "repository", "license"):
            self.assertEqual(root[key], claude[key], key)

    def test_mcp_json_starts_the_stdio_bridge_by_plugin_relative_path(self) -> None:
        mcp = read_json("mcp.json")
        self.assertEqual(mcp["$schema"], schema("mcp"))
        server = mcp["mcpServers"]["ide-agent-tabs"]
        self.assertEqual(server["type"], "stdio")
        self.assertEqual(server["command"], "./mcp/launch/agent-bridge")
        self.assertTrue(os.path.isfile(os.path.join(PLUGIN, server["command"])))
        blob = json.dumps(mcp)
        for placeholder in ("CURSOR_PLUGIN_ROOT", "CLAUDE_PLUGIN_ROOT", "user_config"):
            self.assertNotIn(placeholder, blob)

    def test_hooks_json_runs_the_adapter_for_the_five_portable_events(self) -> None:
        hooks = read_json("hooks.json")
        self.assertEqual(hooks["$schema"], schema("hooks"))
        self.assertEqual(set(hooks), {"$schema", "hooks"})
        self.assertEqual(list(hooks["hooks"]), PORTABLE_EVENTS)
        for event in PORTABLE_EVENTS:
            self.assertEqual(hooks["hooks"][event], [{"command": "./hooks/iat-agent-plugins"}])
        self.assertTrue(os.path.isfile(WRAPPER))
        if sys.platform != "win32":
            self.assertTrue(os.access(WRAPPER, os.X_OK))

    def test_the_grok_dot_mcp_json_shim_names_the_bridge_through_the_plugin_root(self) -> None:
        # Grok Build does not resolve a relative ./ command against the plugin root, so the shim
        # names the bridge through ${CLAUDE_PLUGIN_ROOT}, which Grok expands for plugin files.
        shim = read_json(".mcp.json")
        self.assertEqual(set(shim), {"mcpServers"})
        self.assertEqual(set(shim["mcpServers"]), {"ide-agent-tabs"})
        server = shim["mcpServers"]["ide-agent-tabs"]
        self.assertEqual(server["command"], "${CLAUDE_PLUGIN_ROOT}/mcp/launch/agent-bridge")
        self.assertEqual(server["args"], read_json("mcp.json")["mcpServers"]["ide-agent-tabs"]["args"])
        blob = json.dumps(shim)
        for placeholder in ("CURSOR_PLUGIN_ROOT", "user_config"):
            self.assertNotIn(placeholder, blob)

    def test_the_grok_shim_bridge_starts_from_a_working_directory_outside_the_plugin(self) -> None:
        server = read_json(".mcp.json")["mcpServers"]["ide-agent-tabs"]
        command = str(server["command"]).replace("${CLAUDE_PLUGIN_ROOT}", PLUGIN)
        self.assertNotIn("${", command)
        self.assertTrue(os.path.isfile(command), command)
        outside = temp_home(self, "iat-ap11-cwd-")
        self.assertFalse(os.path.realpath(outside).startswith(os.path.realpath(PLUGIN) + os.sep))
        home = temp_home(self, "iat-ap11-home-")
        server_process = serve(self, home, StoreHost(home))
        env = clean_env(home, CLAUDE_PLUGIN_OPTION_SERVER_PORT=str(server_process.port))
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "iat-ap11-test", "version": "0"},
            },
        }
        launcher = [command] if sys.platform != "win32" else ["sh", command]
        proc = subprocess.Popen(
            [*launcher, *server["args"]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=outside,
            env=env,
        )
        # The bridge exits when stdin closes, so keep stdin open until it answers initialize.
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        proc.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
        proc.stdin.flush()
        line = proc.stdout.readline()
        proc.stdin.close()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        err = proc.stderr.read()
        replies = [json.loads(line)] if line.strip() else []
        answer = next((m for m in replies if m.get("id") == 1), None)
        self.assertIsNotNone(answer, f"stdout={line!r} stderr={err!r}")
        assert answer is not None
        self.assertIn("result", answer, answer)
        self.assertEqual(answer["result"]["serverInfo"]["name"], "ide-agent-tabs")

    def test_the_copilot_hooks_shim_is_absent_so_hooks_do_not_fire_twice(self) -> None:
        # Copilot CLI loads both the root hooks.json and com.github.copilot/hooks/hooks.json,
        # so a copy there runs the portable adapter twice for every event.
        self.assertFalse(os.path.exists(os.path.join(PLUGIN, "com.github.copilot")))

    def test_the_cursor_manifest_is_dropped_and_the_codex_manifest_stays(self) -> None:
        self.assertFalse(os.path.exists(os.path.join(PLUGIN, ".cursor-plugin")))
        self.assertTrue(os.path.isfile(os.path.join(PLUGIN, ".codex-plugin", "plugin.json")))
        self.assertTrue(os.path.isfile(os.path.join(PLUGIN, ".claude-plugin", "plugin.json")))

    def test_the_claude_hooks_file_is_unchanged_in_its_own_place(self) -> None:
        claude = read_json("hooks", "hooks.json")
        self.assertEqual(claude["modules"], ["./register.tsx"])
        self.assertEqual(sorted(claude["hooks"]), ["SessionEnd", "SessionStart"])


class AdapterTest(unittest.TestCase):
    def invoke(
        self, payload: Any, home: str, agent: str | None = None, tab: str | None = None, wrapper: bool = False
    ) -> subprocess.CompletedProcess[bytes]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("IDE_AGENT_TABS") and k != "CLAUDE_PLUGIN_OPTION_SERVER_PORT"}
        env["IDE_AGENT_TABS_HOME"] = home
        env["PLUGIN_ROOT"] = PLUGIN
        # Keep SessionStart off the real shared server on 47828.
        env["CLAUDE_PLUGIN_OPTION_SERVER_PORT"] = "47991"
        if tab is not None:
            env["IDE_AGENT_TABS_ID"] = tab
        if agent is not None:
            env["IDE_AGENT_TABS_AGENT"] = agent
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        command = ["sh", WRAPPER] if wrapper else [sys.executable, "-I", "-S", ADAPTER]
        return subprocess.run(command, input=raw.encode("utf-8"), capture_output=True, env=env, cwd=PLUGIN, timeout=90, check=False)

    def event(self, name: str, **extra: Any) -> dict[str, Any]:
        return {"hook_event_name": name, "session_id": "agent-session", "cwd": PLUGIN, **extra}

    def test_outside_a_tab_every_event_but_session_start_prints_nothing(self) -> None:
        home = temp_home(self, "iat-ap11-")
        for name in PORTABLE_EVENTS[1:]:
            proc = self.invoke(self.event(name), home)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, b"", name)

    def test_session_start_prints_nothing_or_only_additional_context(self) -> None:
        home = temp_home(self, "iat-ap11-")
        proc = self.invoke(self.event("SessionStart"), home, wrapper=sys.platform != "win32")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if proc.stdout.strip():
            self.assertEqual(set(json.loads(proc.stdout)), {"additional_context"})

    def test_malformed_or_unhandled_stdin_fails_open(self) -> None:
        home = temp_home(self, "iat-ap11-")
        for raw in ("", "not json", "[]", "null", json.dumps(self.event("SessionEnd")), json.dumps(self.event("Notification"))):
            proc = self.invoke(raw, home, agent="cursor", tab=ID)
            self.assertEqual(proc.returncode, 0, raw)
            self.assertEqual(proc.stdout, b"", raw)

    def test_a_cursor_tab_gets_the_reminder_as_additional_context(self) -> None:
        home = temp_home(self, "iat-ap11-")
        mail(home)
        proc = self.invoke(self.event("PostToolUse", tool_name="Shell"), home, agent="cursor", tab=ID)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), {"additional_context": REMINDER})
        self.assertEqual((read_presence(home, ID) or {}).get("state"), "busy")

    def test_a_cursor_tab_stop_with_unread_mail_asks_to_continue(self) -> None:
        home = temp_home(self, "iat-ap11-")
        mail(home)
        self.invoke(self.event("UserPromptSubmit", prompt="hi"), home, agent="cursor", tab=ID)
        proc = self.invoke(self.event("Stop", continuation_active=False), home, agent="cursor", tab=ID)
        out = json.loads(proc.stdout)
        self.assertEqual(set(out), {"decision", "reason"})
        self.assertEqual(out["decision"], "continue")
        self.assertIn("unread message", out["reason"])

    def test_claude_shaped_reminders_become_additional_context(self) -> None:
        home = temp_home(self, "iat-ap11-")
        mail(home)
        proc = self.invoke(self.event("PostToolUse", tool_name="Bash"), home, agent="claude", tab=ID)
        self.assertEqual(json.loads(proc.stdout), {"additional_context": REMINDER})

    def test_the_event_map_only_names_events_each_agent_has(self) -> None:
        with open(ADAPTER, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        assigned = [
            node
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "MESSAGING_EVENTS"
        ]
        self.assertEqual(len(assigned), 1)
        value = assigned[0].value
        assert value is not None
        events: dict[str, dict[str, str]] = ast.literal_eval(value)
        self.assertEqual(sorted(events), sorted(HOOK_EVENTS))
        for agent, mapping in events.items():
            self.assertLessEqual(set(mapping), set(PORTABLE_EVENTS), agent)
            for portable, native in mapping.items():
                self.assertIn(native, HOOK_EVENTS[agent], f"{agent} {portable}")


if __name__ == "__main__":
    unittest.main()
