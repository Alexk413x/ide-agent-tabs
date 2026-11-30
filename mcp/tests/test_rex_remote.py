from __future__ import annotations

import json
import os
import threading
import unittest
from typing import Any
from unittest import mock

from ide_agent_tabs.mcp_tools import REX_HINT, Call, ToolDeps, Tools
from ide_agent_tabs.messaging.sessions import is_session_id
from ide_agent_tabs.net.origin import REMOTE_ORIGIN_REFUSAL
from ide_agent_tabs.net.outbound import NETWORK_OFF, RATE_LIMIT, RATE_REFUSAL, SessionNet
from ide_agent_tabs.net.remote_launch import REMOTE_ALLOWED_TOOLS, plan_remote_open
from ide_agent_tabs.processes import RunResult
from ide_agent_tabs.profiles import resolve_settings, rex_host_name
from ide_agent_tabs.service import Service, ServiceDeps
from ide_agent_tabs.terminals import rex
from ide_agent_tabs.terminals.rex_remote import REX_NOTE, parse_rex_open
from outbound_support import NetCase, peer_grant, write_policy

EXE = "/usr/local/bin/rex"
HOST = "Marbles Pc"
OTHER_HOST = "Dev Box"
SESSION = "session:01a21f97-1c06-7c1c-be35-c8037c63d3ec"
OTHER_SESSION = "session:01a21f97-1c06-7c1c-be35-c8037c63d3ed"
BLOCK = "block:01a224cc-d586-7de2-af42-cb093933d97b"
OTHER_BLOCK = "block:01a22457-346a-7af0-96ce-f69281272111"
WINDOW = "window:01a224cc-d5a4-7070-810b-187ac8bdb5ad"
ALLOWED = "--allowedTools=" + ",".join(REMOTE_ALLOWED_TOOLS)
MANUAL_HELP = '  --permission-mode <mode>   Permission mode (choices: "acceptEdits", "manual", "plan")\n  -p, --print   Print\n'
DEFAULT_HELP = '  --permission-mode <mode>   Permission mode (choices: "acceptEdits", "default", "plan")\n  -p, --print   Print\n'
NO_ARGS = ("args", "env", "ide", "via", "newWindow")


def ok(value: Any = None) -> RunResult:
    return RunResult(0, "" if value is None else json.dumps(value), "")


def ids() -> Any:
    count = iter(range(1, 1000))
    return lambda: f"00000000-0000-4000-8000-{next(count):012d}"


class Servers:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, list[str]]] = []
        self.sessions: dict[str, list[tuple[str, str]]] = {HOST: [(SESSION, "restless-mesa")], OTHER_HOST: [(OTHER_SESSION, "work")]}
        self.blocks: dict[str, dict[str, set[str]]] = {HOST: {SESSION: set()}, OTHER_HOST: {OTHER_SESSION: set()}}
        self.down: set[str] = set()
        self.slow: set[str] = set()
        self.created: list[str] = []

    def __call__(self, command: str, args: Any = (), **options: Any) -> RunResult:
        argv = list(args)
        assert command == EXE and argv[0] == "--autostart=false"
        rest = argv[1:]
        server = None
        if rest[:1] == ["-S"]:
            server, rest = rest[1], rest[2:]
        if rest[:1] == ["--timeout"]:
            rest = rest[2:]
        self.calls.append((server, rest))
        if server in self.slow:
            raise TimeoutError("rex did not finish")
        if server in self.down:
            return RunResult(4, "", "Error: connecting to Rex server: refused")
        if server is None:
            return ok({"blocks": [{"block_id": OTHER_BLOCK}]})
        return self.answer(server, rest)

    def answer(self, server: str, rest: list[str]) -> RunResult:
        if rest[:1] == ["ls"]:
            return ok({"sessions": [{"session_id": s, "label": label} for s, label in self.sessions[server]]})
        if rest[:1] == ["new"]:
            self.created.append(server)
            self.sessions[server] = [(OTHER_SESSION, rest[1])]
            self.blocks[server][OTHER_SESSION] = set()
            return ok({"session_id": OTHER_SESSION})
        if rest[:2] == ["window", "new"]:
            session = rest[rest.index("-s") + 1]
            self.blocks[server].setdefault(session, set()).add(BLOCK)
            return ok({"window_id": WINDOW, "block_ids": [BLOCK], "revision": 4})
        if rest[:2] == ["block", "ls"]:
            session = rest[rest.index("-s") + 1]
            if session not in self.blocks[server]:
                return RunResult(3, "", "session target not found")
            return ok({"blocks": [{"block_id": b} for b in sorted(self.blocks[server][session])]})
        if rest[:2] == ["block", "close"]:
            for blocks in self.blocks[server].values():
                if rest[2] in blocks:
                    blocks.discard(rest[2])
                    return ok()
            return RunResult(3, "", "block target not found")
        return ok()

    def sent(self, *words: str, server: str | None = HOST) -> list[list[str]]:
        return [rest for host, rest in self.calls if host == server and rest[: len(words)] == list(words)]


class RexRemoteCase(NetCase):
    def setUp(self) -> None:
        super().setUp()
        self.servers = Servers()
        for patch in (mock.patch.object(rex, "_find_rex", lambda _ctx: EXE), mock.patch.object(rex, "is_wsl", lambda *_a, **_k: False)):
            patch.start()
            self.addCleanup(patch.stop)
        self.help = MANUAL_HELP
        self.service = self.make_service()
        self.config(rexHosts=[HOST])

    def make_service(self, new_id: Any = None) -> Service:
        return Service(
            ServiceDeps(
                home=self.home,
                scripts_dir="/p",
                platform="linux",
                env={"PATH": ""},
                call_ide=lambda *_a: {},
                drivers=[rex.Rex(self.servers)],
                new_id=new_id if new_id is not None else ids(),
                claude_help=lambda: self.help,
            )
        )

    def config(self, **keys: Any) -> None:
        path = os.path.join(self.home, "config.json")
        with open(path, encoding="utf-8") as f:
            found = json.load(f)
        found.update(keys)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(found, f)

    def tools(self, with_net: bool = True) -> Tools:
        net = SessionNet(self.net, self.messaging.caller) if with_net else None
        deps = ToolDeps(self.service, None, self.messaging, self.handoffs, self.resumes, net)
        return Tools(lambda: deps, False)

    def run_tool(self, name: str, arguments: dict[str, Any], with_net: bool = True) -> tuple[bool, str]:
        result = self.tools(with_net).call("claude-code", name, arguments, Call({}, threading.Event(), lambda *_a: None))
        return bool(result.get("isError")), str(result["content"][0]["text"])

    def open(self, with_net: bool = True, **over: Any) -> dict[str, Any]:
        given: dict[str, Any] = {"host": "marbles-pc", "path": "/work/app", "agent": "claude", "prompt": "fix the build"}
        merged = {k: v for k, v in {**given, **over}.items() if v is not None}
        failed, text = self.run_tool("open_tab", merged, with_net)
        self.assertFalse(failed, text)
        return json.loads(text)

    def refused(self, name: str, arguments: dict[str, Any], with_net: bool = True) -> str:
        failed, text = self.run_tool(name, arguments, with_net)
        self.assertTrue(failed, text)
        return text

    def close(self, with_net: bool = True, **given: Any) -> dict[str, Any]:
        failed, text = self.run_tool("close_tab", given, with_net)
        self.assertFalse(failed, text)
        return json.loads(text)

    def listed(self, ide: str | None = None) -> dict[str, Any]:
        failed, text = self.run_tool("list_tabs", {} if ide is None else {"ide": ide})
        self.assertFalse(failed, text)
        return json.loads(text)

    def records(self) -> list[dict[str, Any]]:
        return self.service.store.read()


class ConfigTest(unittest.TestCase):
    def hosts(self, value: Any) -> tuple[tuple[str, ...], list[str]]:
        settings = resolve_settings(None, json.dumps({"rexHosts": value}))
        return settings.terminal.rex_hosts, settings.warnings

    def test_the_feature_is_off_when_the_key_is_absent_or_empty(self) -> None:
        self.assertEqual(resolve_settings(None, "{}").terminal.rex_hosts, ())
        self.assertEqual(resolve_settings(None, None).terminal.rex_hosts, ())
        self.assertEqual(self.hosts([]), ((), []))
        self.assertEqual(self.hosts(None), ((), []))

    def test_labels_are_kept_in_order_and_unchanged(self) -> None:
        self.assertEqual(self.hosts(["Marbles Pc", "devbox"]), (("Marbles Pc", "devbox"), []))

    def test_a_value_that_is_not_a_list_warns_and_turns_the_feature_off(self) -> None:
        for value in ("Marbles Pc", 3, {"a": 1}, True):
            hosts, warnings = self.hosts(value)
            self.assertEqual(hosts, ())
            self.assertEqual(warnings, ["Ignoring rexHosts in config.json: it must be a list of Rex host labels"])

    def test_an_entry_that_is_no_usable_label_warns_and_the_others_stay(self) -> None:
        hosts, warnings = self.hosts(["ok", 5, "", "---", "a\nb", "x" * 33, "fine host"])
        self.assertEqual(hosts, ("ok", "fine host"))
        self.assertEqual(
            warnings,
            [
                "Ignoring 5 in rexHosts in config.json: a Rex host label is a string",
                'Ignoring "" in rexHosts in config.json: it holds no letter or digit',
                'Ignoring "---" in rexHosts in config.json: it holds no letter or digit',
                'Ignoring "a\\nb" in rexHosts in config.json: it holds a control character',
                f'Ignoring "{"x" * 33}" in rexHosts in config.json: its host name {"x" * 33} is longer than 32 characters',
            ],
        )

    def test_two_labels_with_one_host_name_warn_and_keep_the_first(self) -> None:
        hosts, warnings = self.hosts(["Marbles Pc", "marbles_pc", "Other"])
        self.assertEqual(hosts, ("Marbles Pc", "Other"))
        self.assertEqual(warnings, ['Ignoring "marbles_pc" in rexHosts in config.json: it names the same host as "Marbles Pc"'])

    def test_a_host_name_is_lowercase_with_each_run_of_other_characters_as_one_dash(self) -> None:
        self.assertEqual(rex_host_name("Marbles Pc"), "marbles-pc")
        self.assertEqual(rex_host_name("  My__Dev.Box!! 2 "), "my-dev-box-2")
        self.assertEqual(rex_host_name("ssh://dev"), "ssh-dev")
        self.assertEqual(rex_host_name("---"), "")


class ResolutionTest(RexRemoteCase):
    def test_a_rex_host_opens_through_rex_by_its_normalized_label(self) -> None:
        result = self.open()
        self.assertEqual((result["remote"], result["via"]), ("marbles-pc", "rex"))
        self.assertEqual(self.request.calls, [])

    def test_a_trusted_peer_with_the_same_label_wins_over_the_rex_host(self) -> None:
        write_policy(self.home, [peer_grant(label="marbles-pc")])
        self.request.reply = {"re": "r", "ok": True, "body": {"tab": "tab-r"}}
        failed, text = self.run_tool("open_tab", {"host": "marbles-pc", "path": "proj", "agent": "claude", "prompt": "go"})
        self.assertFalse(failed, text)
        self.assertEqual(json.loads(text), {"remote": "marbles-pc", "tab": "tab-r"})
        self.assertEqual(self.servers.calls, [])

    def test_a_peer_label_wins_for_close_too(self) -> None:
        write_policy(self.home, [peer_grant(label="marbles-pc")])
        self.request.reply = {"re": "r", "ok": True, "body": {}}
        failed, _text = self.run_tool("close_tab", {"host": "marbles-pc", "id": "tab-77"})
        self.assertFalse(failed)
        self.assertEqual(self.request.calls[0]["op"], "close")
        self.assertEqual(self.servers.calls, [])

    def test_a_rex_host_works_while_the_network_is_off_and_with_no_network_at_all(self) -> None:
        self.config(network={"network": "off"})
        self.assertEqual(self.open()["via"], "rex")
        self.assertEqual(self.open(with_net=False)["via"], "rex")

    def test_a_label_that_is_neither_peer_nor_rex_host_keeps_the_peer_error_and_adds_the_rex_hint(self) -> None:
        text = self.refused("open_tab", {"host": "desk", "path": "/work/app", "agent": "claude", "prompt": "go"})
        self.assertEqual(text, f"no trusted peer is labeled desk. {REX_HINT}")
        text = self.refused("close_tab", {"host": "desk", "id": "tab-77"})
        self.assertEqual(text, f"no trusted peer is labeled desk. {REX_HINT}")

    def test_the_hint_follows_the_network_off_refusal_and_the_missing_network(self) -> None:
        self.config(network={"network": "off"})
        text = self.refused("open_tab", {"host": "desk", "path": "/work/app", "agent": "claude", "prompt": "go"})
        self.assertEqual(text, f"{NETWORK_OFF}. {REX_HINT}")
        text = self.refused("open_tab", {"host": "desk", "path": "/work/app", "agent": "claude", "prompt": "go"}, with_net=False)
        self.assertIn(REX_HINT, text)

    def test_a_rex_host_is_not_used_unless_it_is_listed(self) -> None:
        self.config(rexHosts=[])
        self.assertIn(REX_HINT, self.refused("open_tab", {"host": "marbles-pc", "path": "/w", "agent": "claude", "prompt": "go"}))
        self.assertEqual(self.servers.calls, [])


class OpenTest(RexRemoteCase):
    def test_a_claude_open_sends_the_pinned_permissions_and_the_prompt_as_one_argument(self) -> None:
        prompt = 'fix the "build"\nthen $HOME `ls` ; echo %PATH%'
        self.open(model="opus", prompt=prompt)
        self.assertEqual(self.servers.sent("ls"), [["ls", "--json"]])
        expected = [
            "window",
            "new",
            "Claude Code",
            "--json",
            "-s",
            SESSION,
            "-c",
            "/work/app",
            "--focus=false",
            "--",
            "claude",
            "--model",
            "opus",
            "--permission-mode",
            "manual",
            prompt,
        ]
        self.assertEqual(self.servers.sent("window", "new"), [expected])
        self.assertEqual(self.servers.calls[-1][0], HOST)

    def test_the_pinned_flags_are_the_ones_a_receiving_machine_builds(self) -> None:
        for agent in ("claude", "codex"):
            self.servers.calls.clear()
            self.open(agent=agent)
            argv = self.servers.sent("window", "new")[0]
            pinned = plan_remote_open(agent, "/work/app", lambda: MANUAL_HELP, "laptop")["args"]
            sent = argv[argv.index("--") + 2 : -1]
            self.assertEqual(sent, [a for a in pinned if not a.startswith("--allowedTools")])

    def test_a_claude_tab_gets_no_allowed_tools_so_its_message_tools_ask_for_permission(self) -> None:
        self.open()
        argv = self.servers.sent("window", "new")[0]
        self.assertFalse(any("allowedTools" in a for a in argv))
        self.assertIn(ALLOWED, plan_remote_open("claude", "/work/app", lambda: MANUAL_HELP, "laptop")["args"])

    def test_the_command_line_goes_to_rex_as_separate_arguments_without_a_shell_string(self) -> None:
        self.open(prompt="two words")
        argv = next(a for h, a in self.servers.calls if a[:2] == ["window", "new"])
        self.assertNotIn("--shell", argv)
        self.assertEqual(argv[argv.index("--") + 1 :][-1], "two words")

    def test_a_codex_open_pins_the_sandbox_the_approval_mode_and_the_folder(self) -> None:
        self.open(agent="codex", model="gpt-5")
        argv = self.servers.sent("window", "new")[0]
        self.assertEqual(
            argv[argv.index("--") + 1 :],
            [
                "codex",
                "-m",
                "gpt-5",
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "-c",
                "approvals_reviewer='user'",
                "-C",
                "/work/app",
                "fix the build",
            ],
        )

    def test_the_claude_permission_mode_follows_the_local_probe(self) -> None:
        self.help = DEFAULT_HELP
        self.open()
        argv = self.servers.sent("window", "new")[0]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")
        self.help = "no permission option here"
        self.assertIn("can't pin the permissions of Claude Code", self.refused("open_tab", self.given()))

    def given(self, **over: Any) -> dict[str, Any]:
        return {"host": "marbles-pc", "path": "/work/app", "agent": "claude", "prompt": "go", **over}

    def test_codex_needs_no_claude_probe(self) -> None:
        self.help = "no permission option here"
        self.assertEqual(self.open(agent="codex")["via"], "rex")

    def test_a_windows_drive_path_passes_unchanged(self) -> None:
        self.open(path="C:\\Users\\a\\app")
        argv = self.servers.sent("window", "new")[0]
        self.assertEqual(argv[argv.index("-c") + 1], "C:\\Users\\a\\app")

    def test_a_prompt_is_optional_and_a_blank_one_counts_as_none(self) -> None:
        for prompt in (None, "  \n "):
            self.servers.calls.clear()
            self.open(prompt=prompt)
            argv = self.servers.sent("window", "new")[0]
            self.assertEqual(argv[-2:], ["--permission-mode", "manual"])

    def test_focus_true_leaves_the_new_tab_in_front(self) -> None:
        self.open(focus=True)
        self.assertNotIn("--focus=false", self.servers.sent("window", "new")[0])

    def test_the_result_names_the_host_and_an_agent_tabs_tab_id_not_the_block(self) -> None:
        result = self.open()
        self.assertEqual(
            result,
            {"remote": "marbles-pc", "tab": "00000000-0000-4000-8000-000000000001", "via": "rex", "agent": "claude", "note": REX_NOTE},
        )
        self.assertNotIn(BLOCK, json.dumps(result))
        self.service = Service(self.service.deps._replace(new_id=None))
        self.assertTrue(is_session_id(self.open()["tab"]))

    def test_the_open_is_stored_with_its_host_block_and_session(self) -> None:
        tab = self.open()["tab"]
        (record,) = self.records()
        self.assertEqual(
            {k: v for k, v in record.items() if k != "createdAt"},
            {
                "id": tab,
                "terminal": "rex",
                "agent": "claude",
                "path": "/work/app",
                "terminalId": BLOCK,
                "session": SESSION,
                "window": WINDOW,
                "rexHost": HOST,
            },
        )

    def test_without_a_session_on_the_host_one_is_made(self) -> None:
        self.servers.sessions[HOST] = []
        self.open()
        self.assertEqual(self.servers.sent("new"), [["new", "agent-tabs", "--json"]])
        self.assertEqual(self.records()[0]["session"], OTHER_SESSION)

    def test_a_dedicated_terminal_window_uses_the_agent_tabs_session(self) -> None:
        self.config(terminalWindow="dedicated")
        self.servers.sessions[HOST] = [(SESSION, "other"), (OTHER_SESSION, "agent-tabs")]
        self.open()
        self.assertEqual(self.servers.sent("new"), [])
        self.assertEqual(self.records()[0]["session"], OTHER_SESSION)

    def test_a_failed_open_stores_nothing_and_names_the_host(self) -> None:
        self.servers.down.add(HOST)
        text = self.refused("open_tab", self.given())
        self.assertIn("Rex: rex ls on Marbles Pc failed", text)
        self.assertEqual(self.records(), [])

    def test_args_env_ide_via_and_new_window_are_refused_with_the_network_texts(self) -> None:
        values = {"args": ["--x"], "env": {"A": "1"}, "ide": "vscode", "via": "ori", "newWindow": True}
        for key in NO_ARGS:
            self.assertEqual(
                self.refused("open_tab", self.given(**{key: values[key]})),
                f"{key} can't be set when host is given; the peer builds the launch itself",
            )
        self.assertEqual(self.servers.calls, [])

    def test_other_agents_and_a_missing_agent_are_refused(self) -> None:
        for agent in ("agy", "copilot", "ori:claude", "codex-ollama"):
            self.assertIn("agent must be one of claude, codex", self.refused("open_tab", self.given(agent=agent)))
        failed, text = self.run_tool("open_tab", {"host": "marbles-pc", "path": "/work/app", "prompt": "go"})
        self.assertTrue(failed)
        self.assertIn("agent must be one of claude, codex", text)
        self.assertEqual(self.servers.calls, [])

    def test_a_relative_path_and_an_unusable_path_are_refused_without_a_local_check(self) -> None:
        for path in ("work/app", "~/app", "./app", "//server/share", "/a\nb", '/a"b', "/" + "x" * 1100):
            self.assertIn("path must be an absolute folder path on the other machine", self.refused("open_tab", self.given(path=path)))
        self.assertEqual(self.servers.calls, [])
        self.assertEqual(self.open()["via"], "rex")

    def test_a_prompt_with_a_control_character_is_refused(self) -> None:
        for prompt in ("a\0b", "a\x1bb", "a\x7fb", "a\x85b"):
            self.assertIn("control character", self.refused("open_tab", self.given(prompt=prompt)))
        self.assertEqual(self.servers.calls, [])

    def test_line_breaks_and_tabs_are_allowed_in_a_prompt(self) -> None:
        self.open(prompt="a\r\nb\tc")
        self.assertEqual(self.servers.sent("window", "new")[0][-1], "a\r\nb\tc")

    def test_a_prompt_that_starts_with_a_dash_or_exceeds_the_limit_is_refused(self) -> None:
        self.assertIn("can't start with -", self.refused("open_tab", self.given(prompt="--help")))
        self.assertIn("Invalid arguments", self.refused("open_tab", self.given(prompt="x" * 30001)))
        with self.assertRaisesRegex(ValueError, "at most 30000 characters"):
            parse_rex_open({"agent": "claude", "path": "/w", "prompt": "x" * 30001})
        self.assertEqual(self.open(prompt="x" * 30000)["via"], "rex")

    def test_a_model_outside_the_pattern_is_refused(self) -> None:
        self.assertIn("Invalid arguments", self.refused("open_tab", self.given(model="a b")))
        with self.assertRaisesRegex(ValueError, "model must match"):
            parse_rex_open({"agent": "claude", "path": "/w", "model": "a b"})
        self.assertEqual(self.servers.calls, [])


class ListTest(RexRemoteCase):
    def row(self, tab: str, host: str = "marbles-pc", **extra: Any) -> dict[str, Any]:
        return {"id": tab, "agent": "claude", "path": "/work/app", "ide": "rex", "remote": host, "via": "rex", **extra}

    def test_an_open_tab_on_a_host_that_answers_is_listed_with_its_host(self) -> None:
        tab = self.open()["tab"]
        self.servers.calls.clear()
        self.assertEqual(self.listed(), {"tabs": [self.row(tab)]})
        self.assertEqual(self.servers.calls, [(HOST, ["block", "ls", "--json", "-s", SESSION])])

    def test_one_listing_runs_per_host_and_session_with_a_short_timeout(self) -> None:
        self.config(rexHosts=[HOST, OTHER_HOST])
        self.open()
        self.open(host="dev-box")
        self.open()
        calls: list[list[str]] = []
        original = self.servers.__call__

        def record(command: str, args: Any = (), **options: Any) -> RunResult:
            calls.append(list(args))
            return original(command, args, **options)

        self.service = Service(self.service.deps._replace(drivers=[rex.Rex(record)]))
        self.assertEqual(len(self.listed()["tabs"]), 3)
        self.assertEqual(len(calls), 2)
        for argv in calls:
            self.assertIn("--timeout", argv)
            self.assertEqual(argv[argv.index("--timeout") + 1], "5s")

    def test_a_block_that_is_gone_drops_the_row_and_the_record(self) -> None:
        gone, kept = self.open()["tab"], self.open()["tab"]
        self.servers.blocks[HOST][SESSION] = {BLOCK}
        self.service.store.update(lambda tabs: [{**t, "terminalId": OTHER_BLOCK} if t["id"] == gone else t for t in tabs])
        self.assertEqual([t["id"] for t in self.listed()["tabs"]], [kept])
        self.assertEqual([r["id"] for r in self.records()], [kept])

    def test_a_session_that_is_gone_on_a_host_that_answers_drops_the_rows(self) -> None:
        self.open()
        self.servers.blocks[HOST].clear()
        self.assertEqual(self.listed(), {"tabs": []})
        self.assertEqual(self.records(), [])

    def test_a_host_that_times_out_keeps_its_rows_as_offline(self) -> None:
        tab = self.open()["tab"]
        self.servers.slow.add(HOST)
        self.assertEqual(self.listed(), {"tabs": [self.row(tab, offline=True)]})
        self.assertEqual(len(self.records()), 1)

    def test_a_host_that_refuses_the_connection_keeps_its_rows_as_offline(self) -> None:
        tab = self.open()["tab"]
        self.servers.down.add(HOST)
        self.assertEqual(self.listed(), {"tabs": [self.row(tab, offline=True)]})

    def test_a_down_host_does_not_hide_the_rows_of_a_host_that_answers(self) -> None:
        self.config(rexHosts=[HOST, OTHER_HOST])
        first = self.open()["tab"]
        second = self.open(host="dev-box")["tab"]
        self.servers.slow.add(OTHER_HOST)
        tabs = {t["id"]: t for t in self.listed()["tabs"]}
        self.assertEqual(tabs[first], self.row(first))
        self.assertEqual(tabs[second], self.row(second, "dev-box", offline=True))

    def test_a_host_removed_from_rex_hosts_is_neither_listed_nor_asked(self) -> None:
        self.open()
        self.config(rexHosts=[])
        self.servers.calls.clear()
        self.assertEqual(self.listed(), {"tabs": []})
        self.assertEqual(self.servers.calls, [])
        self.assertEqual(len(self.records()), 1)

    def test_the_local_rex_driver_never_sees_a_remote_tab(self) -> None:
        local = {
            "id": "local-1",
            "terminal": "rex",
            "agent": "claude",
            "path": "/here",
            "createdAt": 1,
            "terminalId": OTHER_BLOCK,
            "session": SESSION,
        }
        self.service.store.add(local)
        remote = self.open()["tab"]
        self.servers.calls.clear()
        tabs = self.listed()["tabs"]
        self.assertEqual([(t["id"], t.get("remote")) for t in tabs], [("local-1", None), (remote, "marbles-pc")])
        self.assertEqual(self.servers.sent("block", "ls", server=None), [["block", "ls", "--json", "-s", SESSION]])
        self.assertEqual(len(self.servers.sent("block", "ls")), 1)

    def test_the_rex_filter_lists_the_remote_rows(self) -> None:
        tab = self.open()["tab"]
        self.assertEqual([t["id"] for t in self.listed("rex")["tabs"]], [tab])


class CloseTest(RexRemoteCase):
    def test_an_id_alone_closes_the_tab_on_its_host_and_forgets_it(self) -> None:
        tab = self.open()["tab"]
        self.servers.calls.clear()
        self.assertEqual(self.close(id=tab), {"id": tab, "remote": "marbles-pc", "via": "rex", "closed": True})
        self.assertEqual(self.servers.calls, [(HOST, ["block", "close", BLOCK])])
        self.assertEqual(self.records(), [])

    def test_a_matching_host_closes_it_too(self) -> None:
        tab = self.open()["tab"]
        self.assertEqual(self.close(id=tab, host="marbles-pc")["closed"], True)
        self.assertEqual(self.servers.sent("block", "close"), [["block", "close", BLOCK]])

    def test_a_mismatched_host_closes_nothing(self) -> None:
        self.config(rexHosts=[HOST, OTHER_HOST])
        tab = self.open()["tab"]
        self.servers.calls.clear()
        self.assertEqual(self.refused("close_tab", {"id": tab, "host": "dev-box"}), f"tab {tab} is on marbles-pc, not dev-box")
        self.assertEqual(self.servers.calls, [])
        self.assertEqual(len(self.records()), 1)

    def test_a_rex_host_with_no_record_for_the_id_is_refused(self) -> None:
        text = self.refused("close_tab", {"id": "tab-unknown", "host": "marbles-pc"})
        self.assertIn("id must be a tab that this machine opened on marbles-pc through Rex", text)
        self.assertNotIn(REX_HINT, text)
        self.assertIn("id must be", self.refused("close_tab", {"host": "marbles-pc"}))
        self.assertEqual(self.servers.calls, [])

    def test_close_window_is_refused_for_a_remote_tab(self) -> None:
        tab = self.open()["tab"]
        self.servers.calls.clear()
        self.assertIn("closeWindow can't be set", self.refused("close_tab", {"id": tab, "closeWindow": True}))
        self.assertEqual(self.servers.calls, [])

    def test_an_id_with_no_rex_record_takes_the_existing_path(self) -> None:
        text = self.refused("close_tab", {"id": "tab-unknown"})
        self.assertEqual(text, "no open agent tab with id tab-unknown; list_tabs shows the open ones")
        self.assertEqual(self.servers.calls, [])

    def test_a_pane_that_is_gone_reports_it_and_keeps_the_record_for_the_listing_to_prune(self) -> None:
        tab = self.open()["tab"]
        self.servers.blocks[HOST][SESSION].clear()
        self.assertIn("Marbles Pc has no pane", self.refused("close_tab", {"id": tab}))
        self.assertEqual(len(self.records()), 1)

    def test_a_host_that_does_not_answer_keeps_the_record(self) -> None:
        tab = self.open()["tab"]
        self.servers.down.add(HOST)
        self.assertIn("Rex: rex block close on Marbles Pc failed", self.refused("close_tab", {"id": tab}))
        self.assertEqual(len(self.records()), 1)

    def test_a_tab_on_a_host_removed_from_rex_hosts_is_not_closed(self) -> None:
        tab = self.open()["tab"]
        self.config(rexHosts=[])
        self.servers.calls.clear()
        self.assertIn("is not in rexHosts", self.refused("close_tab", {"id": tab}))
        self.assertEqual(self.servers.calls, [])

    def test_the_service_closes_a_remote_record_without_touching_a_local_pane(self) -> None:
        tab = self.open()["tab"]
        self.servers.calls.clear()
        self.assertEqual(self.service.close_tab(tab)["closed"], True)
        self.assertEqual(self.servers.calls, [(HOST, ["block", "close", BLOCK])])


class GuardTest(RexRemoteCase):
    def test_a_session_that_another_machine_opened_may_not_open_or_close_through_rex(self) -> None:
        tab = self.open()["tab"]
        self.servers.calls.clear()
        self.record_remote_tab("tab-a")
        self.assertEqual(self.refused("open_tab", self.opening()), REMOTE_ORIGIN_REFUSAL)
        self.assertEqual(self.refused("close_tab", {"id": tab}), REMOTE_ORIGIN_REFUSAL)
        self.assertEqual(self.refused("close_tab", {"id": tab, "host": "marbles-pc"}), REMOTE_ORIGIN_REFUSAL)
        self.assertEqual(self.servers.calls, [])
        self.assertEqual(len(self.records()), 1)

    def opening(self) -> dict[str, Any]:
        return {"host": "marbles-pc", "path": "/work/app", "agent": "claude", "prompt": "go"}

    def test_a_refused_request_takes_no_rate_limit_slot(self) -> None:
        for _ in range(RATE_LIMIT + 2):
            self.refused("open_tab", {**self.opening(), "agent": "agy"})
        self.assertEqual(self.open()["via"], "rex")

    def test_rex_opens_and_closes_count_against_the_rate_limit_of_the_session(self) -> None:
        tab = self.open()["tab"]
        self.close(id=tab)
        for _ in range(RATE_LIMIT - 2):
            self.open()
        self.assertEqual(self.refused("open_tab", self.opening()), RATE_REFUSAL)
        self.assertEqual(self.refused("close_tab", {"id": self.records()[0]["id"]}), RATE_REFUSAL)
        self.assertEqual(len(self.servers.sent("window", "new")), RATE_LIMIT - 1)
        self.clock.at += 61_000
        self.assertEqual(self.open()["via"], "rex")

    def test_network_sends_and_rex_opens_share_one_limit(self) -> None:
        caller = self.messaging.caller()
        for _ in range(RATE_LIMIT // 2):
            self.net.send(caller, {"to": "tab-r@laptop", "text": "hi"})
        for _ in range(RATE_LIMIT // 2):
            self.open()
        self.assertEqual(self.refused("open_tab", self.opening()), RATE_REFUSAL)
        self.assertEqual(len(self.request.calls), RATE_LIMIT // 2)

    def test_the_guard_does_not_need_the_network_to_be_on(self) -> None:
        self.config(network={"network": "off"})
        self.record_remote_tab("tab-a")
        self.assertEqual(self.refused("open_tab", self.opening()), REMOTE_ORIGIN_REFUSAL)


class NoNetworkTest(RexRemoteCase):
    def test_open_list_and_close_work_with_no_network_object(self) -> None:
        tab = self.open(with_net=False)["tab"]
        failed, text = self.run_tool("list_tabs", {}, with_net=False)
        self.assertFalse(failed, text)
        self.assertEqual([t["id"] for t in json.loads(text)["tabs"]], [tab])
        self.assertEqual(self.close(with_net=False, id=tab, host="marbles-pc")["closed"], True)
        self.assertEqual(self.records(), [])

    def test_a_plain_close_with_no_network_object_still_reaches_the_local_service(self) -> None:
        text = self.refused("close_tab", {"id": "tab-unknown"}, with_net=False)
        self.assertIn("no open agent tab", text)


if __name__ == "__main__":
    unittest.main()
