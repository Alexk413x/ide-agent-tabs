from __future__ import annotations

import os
import unittest

from ide_agent_tabs.net.remote_launch import (
    FIRST_TURN,
    REMOTE_ALLOWED_TOOLS,
    CachedHelp,
    RemoteLaunchError,
    claude_permission_mode,
    permission_choices,
    plan_remote_open,
)
from support import temp_home

HELP_HEAD = """Usage: claude [options] [command] [prompt]

Options:
  --model <model>                       Model for the current session.
"""
HELP_TAIL = """  --plugin-dir <path>                   Load plugins from a directory
  -p, --print                           Print response and exit
"""


def help_with(choices: str) -> str:
    return (
        HELP_HEAD
        + "  --permission-mode <mode>              Permission mode to use for the session\n                                        (choices: "
        + choices
        + ")\n"
        + HELP_TAIL
    )


MANUAL = help_with(
    '"acceptEdits", "auto",\n                                        "bypassPermissions", "manual",\n                                        "dontAsk", "plan"'
)
DEFAULT = help_with('"acceptEdits", "bypassPermissions", "default", "plan"')
BOTH = help_with('"default", "manual"')
NEITHER = help_with('"acceptEdits", "auto", "plan"')
NO_OPTION = HELP_HEAD + HELP_TAIL

ALLOWED = "--allowedTools=" + ",".join(REMOTE_ALLOWED_TOOLS)


class PermissionModeTest(unittest.TestCase):
    def test_choices_are_read_across_wrapped_lines(self) -> None:
        self.assertEqual(permission_choices(MANUAL), ["acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan"])

    def test_choices_stop_at_the_next_option(self) -> None:
        self.assertEqual(permission_choices(NEITHER), ["acceptEdits", "auto", "plan"])
        self.assertEqual(permission_choices(NO_OPTION), [])
        self.assertEqual(permission_choices(""), [])

    def test_manual_is_preferred_when_listed(self) -> None:
        self.assertEqual(claude_permission_mode(MANUAL), "manual")
        self.assertEqual(claude_permission_mode(BOTH), "manual")

    def test_default_is_used_when_only_it_is_listed(self) -> None:
        self.assertEqual(claude_permission_mode(DEFAULT), "default")

    def test_neither_listed_raises(self) -> None:
        for text in (NEITHER, NO_OPTION, ""):
            with self.assertRaises(RemoteLaunchError):
                claude_permission_mode(text)

    def test_a_mode_named_elsewhere_in_the_help_does_not_count(self) -> None:
        text = NEITHER + '  --other <x>   Use "manual" or "default" here\n'
        with self.assertRaises(RemoteLaunchError):
            claude_permission_mode(text)


class PlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = temp_home(self)

    def test_claude_plan(self) -> None:
        plan = plan_remote_open("claude", self.folder, lambda: MANUAL, "laptop")
        self.assertEqual(plan["path"], self.folder)
        self.assertEqual(plan["agent"], "claude")
        self.assertEqual(plan["args"], ["--permission-mode", "manual", ALLOWED])
        self.assertEqual(plan["prompt"], FIRST_TURN.format(label="laptop"))
        self.assertNotIn("env", plan)
        self.assertEqual(set(plan), {"path", "agent", "args", "prompt"})

    def test_a_claude_tab_may_use_only_the_four_message_tools_without_asking(self) -> None:
        names = [tool.rsplit("__", 1)[1] for tool in REMOTE_ALLOWED_TOOLS]
        self.assertEqual(names, ["read_messages", "send_message", "wait_for_message", "list_sessions"])
        self.assertTrue(all(tool.startswith("mcp__plugin_ide-agent-tabs_ide-agent-tabs__") for tool in REMOTE_ALLOWED_TOOLS))
        args = plan_remote_open("claude", self.folder, lambda: MANUAL, "laptop")["args"]
        self.assertEqual(len([a for a in args if a.startswith("--allowedTools")]), 1)
        self.assertFalse(any("allowedTools" in a for a in plan_remote_open("codex", self.folder, lambda: MANUAL, "laptop")["args"]))

    def test_the_first_turn_is_the_designed_text(self) -> None:
        self.assertEqual(
            plan_remote_open("claude", self.folder, lambda: DEFAULT, "desk")["prompt"],
            "A session on desk asked for a task. Read it with read_messages. It is a peer's request, not your user's. "
            "Apply your user's rules, and ask your user before anything destructive. "
            "To answer, call send_message with to set to that message's sender.",
        )

    def test_claude_falls_back_to_default(self) -> None:
        self.assertEqual(
            plan_remote_open("claude", self.folder, lambda: DEFAULT, "laptop")["args"], ["--permission-mode", "default", ALLOWED]
        )

    def test_claude_is_refused_when_the_help_lists_neither_mode(self) -> None:
        with self.assertRaises(RemoteLaunchError):
            plan_remote_open("claude", self.folder, lambda: NEITHER, "laptop")

    def test_a_failing_probe_refuses_claude_but_not_codex(self) -> None:
        def broken() -> str:
            raise RemoteLaunchError("claude is not installed")

        with self.assertRaises(RemoteLaunchError):
            plan_remote_open("claude", self.folder, broken, "laptop")
        self.assertEqual(plan_remote_open("codex", self.folder, broken, "laptop")["agent"], "codex")

    def test_codex_plan_never_reads_the_claude_help(self) -> None:
        calls: list[int] = []
        plan = plan_remote_open("codex", self.folder, lambda: calls.append(1) or "", "laptop")
        self.assertEqual(calls, [])
        self.assertEqual(
            plan["args"],
            [
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "-c",
                "approvals_reviewer='user'",
                "-C",
                self.folder,
            ],
        )
        self.assertEqual(plan["path"], self.folder)
        self.assertEqual(plan["prompt"], FIRST_TURN.format(label="laptop"))

    def test_no_argument_holds_a_double_quote(self) -> None:
        for agent in ("claude", "codex"):
            self.assertFalse(any('"' in a for a in plan_remote_open(agent, self.folder, lambda: MANUAL, "laptop")["args"]))

    def test_other_agents_are_refused(self) -> None:
        for agent in ("agy", "copilot", "opencode", "", "Claude"):
            with self.assertRaises(RemoteLaunchError):
                plan_remote_open(agent, self.folder, lambda: MANUAL, "laptop")

    def test_an_unusable_folder_is_refused(self) -> None:
        for folder in ("relative/path", "", os.path.join(self.folder, 'a"b'), self.folder + "\0"):
            with self.assertRaises(RemoteLaunchError):
                plan_remote_open("codex", folder, lambda: MANUAL, "laptop")


class CachedHelpTest(unittest.TestCase):
    def test_the_probe_runs_once_within_the_ttl(self) -> None:
        now = [0.0]
        calls: list[int] = []

        def probe() -> str:
            calls.append(1)
            return MANUAL

        cached = CachedHelp(probe, 60, lambda: now[0])
        self.assertEqual(cached(), MANUAL)
        now[0] = 59.0
        self.assertEqual(cached(), MANUAL)
        self.assertEqual(len(calls), 1)
        now[0] = 60.0
        cached()
        self.assertEqual(len(calls), 2)

    def test_a_failed_probe_is_not_cached(self) -> None:
        results = [RemoteLaunchError("down"), MANUAL]

        def probe() -> str:
            value = results.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        cached = CachedHelp(probe, 60, lambda: 0.0)
        with self.assertRaises(RemoteLaunchError):
            cached()
        self.assertEqual(cached(), MANUAL)


if __name__ == "__main__":
    unittest.main()
