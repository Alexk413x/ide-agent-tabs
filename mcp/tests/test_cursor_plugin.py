"""What Cursor reads from the plugin folder, and how the cursor messaging hook answers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from typing import Any

from ide_agent_tabs.agent_config import HOOK_AGENTS
from ide_agent_tabs.messaging.hook import HOOK_EVENTS, run_hook
from ide_agent_tabs.messaging.sessions import read_presence
from support import ROOT, temp_home
from test_hook import ID, REMINDER, mail

PLUGIN = os.path.join(ROOT, "claude-plugin")
HOOK_SCRIPT = os.path.join(PLUGIN, "mcp", "launch", "agent_hook.py")


def read_json(*parts: str) -> Any:
    with open(os.path.join(PLUGIN, *parts), encoding="utf-8") as f:
        return json.load(f)


class CursorManifestTest(unittest.TestCase):
    def test_it_tracks_the_claude_manifest(self) -> None:
        claude = read_json(".claude-plugin", "plugin.json")
        cursor = read_json(".cursor-plugin", "plugin.json")
        for key in ("name", "version", "description", "license", "repository"):
            self.assertEqual(cursor[key], claude[key], key)
        self.assertNotIn("userConfig", cursor)
        self.assertNotIn("types", cursor)

    def test_it_names_skills_hooks_and_the_stdio_bridge(self) -> None:
        cursor = read_json(".cursor-plugin", "plugin.json")
        self.assertEqual(cursor["skills"], "./skills/")
        self.assertEqual(cursor["hooks"], "./hooks/cursor-hooks.json")
        self.assertEqual(cursor["mcpServers"], "./mcp/cursor.mcp.json")
        self.assertTrue(os.path.isfile(os.path.join(PLUGIN, "skills", "new-tab", "SKILL.md")))
        mcp = read_json("mcp", "cursor.mcp.json")
        server = mcp["mcpServers"]["ide-agent-tabs"]
        self.assertEqual(server["command"], "./mcp/launch/agent-bridge")
        self.assertNotIn("CURSOR_PLUGIN_ROOT", json.dumps(mcp))
        self.assertNotIn("CLAUDE_PLUGIN_ROOT", json.dumps(mcp))
        self.assertEqual(server["args"], [])

    def test_hooks_use_relative_paths_and_skip_the_claude_mod(self) -> None:
        hooks = read_json("hooks", "cursor-hooks.json")
        self.assertEqual(hooks["version"], 1)
        blob = json.dumps(hooks)
        self.assertNotIn("register.tsx", blob)
        self.assertNotIn("CLAUDE_PLUGIN_ROOT", blob)
        self.assertNotIn("CURSOR_PLUGIN_ROOT", blob)
        events = hooks["hooks"]
        self.assertEqual(
            sorted(events),
            ["beforeSubmitPrompt", "postToolUse", "postToolUseFailure", "preToolUse", "sessionEnd", "sessionStart", "stop"],
        )
        start = " ".join(item["command"] for item in events["sessionStart"])
        self.assertIn("./mcp/launch/server_hook.py server SessionStart", start)
        self.assertIn("./mcp/launch/agent_tabs.py sync-ides --hook", start)
        self.assertIn("./mcp/launch/agent_hook.py cursor sessionStart", start)
        end = " ".join(item["command"] for item in events["sessionEnd"])
        self.assertIn("./mcp/launch/server_hook.py server SessionEnd", end)
        self.assertIn("./mcp/launch/agent_hook.py cursor sessionEnd", end)
        for event in HOOK_EVENTS["cursor"]:
            commands = " ".join(item["command"] for item in events[event])
            self.assertIn(f"./mcp/launch/agent_hook.py cursor {event}", commands)

    def test_cursor_is_not_registered_into_another_cli_hook_file(self) -> None:
        self.assertNotIn("cursor", HOOK_AGENTS)
        self.assertIn("cursor", HOOK_EVENTS)


class CursorHookTest(unittest.TestCase):
    def test_cursor_events_track_presence(self) -> None:
        home = temp_home(self, "iat-cursor-")
        cases = [
            ("sessionStart", "idle"),
            ("beforeSubmitPrompt", "busy"),
            ("preToolUse", "busy"),
            ("postToolUse", "busy"),
            ("stop", "idle"),
            ("sessionEnd", "idle"),
        ]
        for event, want in cases:
            self.assertIsNone(run_hook("cursor", event, {"session_id": "cursor-session"}, home, ID))
            self.assertEqual((read_presence(home, ID) or {}).get("state"), want, event)

    def test_cursor_reminders_use_additional_context(self) -> None:
        home = temp_home(self, "iat-cursor-")
        mail(home)
        got = run_hook("cursor", "postToolUse", {"tool_name": "Shell"}, home, ID)
        self.assertEqual(got, {"additional_context": REMINDER})
        self.assertNotIn("secret text", json.dumps(got or {}))

    def test_cursor_stop_asks_for_a_followup_when_mail_is_unread(self) -> None:
        home = temp_home(self, "iat-cursor-")
        mail(home)
        run_hook("cursor", "beforeSubmitPrompt", {}, home, ID)
        got = run_hook("cursor", "stop", {"status": "completed", "loop_count": 0}, home, ID)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertIn("followup_message", got)
        self.assertIn("unread message", str(got["followup_message"]))
        self.assertNotIn("decision", got)

    def test_the_hook_script_prints_cursor_json_and_exits_0(self) -> None:
        home = temp_home(self, "iat-cursor-")
        mail(home)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("IDE_AGENT_TABS")}
        env = {**clean, "IDE_AGENT_TABS_HOME": home, "IDE_AGENT_TABS_ID": ID}
        out = subprocess.run(
            [sys.executable, "-I", "-S", HOOK_SCRIPT, "cursor", "postToolUse"],
            input=b'{"session_id":"cursor-session","tool_name":"Shell"}',
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(out.returncode, 0)
        self.assertEqual(json.loads(out.stdout), {"additional_context": REMINDER})
        bad = subprocess.run(
            [sys.executable, "-I", "-S", HOOK_SCRIPT, "cursor", "sessionStart"],
            input=b"not json",
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
