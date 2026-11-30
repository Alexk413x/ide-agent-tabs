from __future__ import annotations

import json
import os
import threading
import unittest
from typing import Any

from ide_agent_tabs.mcp_tools import REX_HINT, Call, ToolDeps, Tools
from ide_agent_tabs.messaging.sessions import is_session_id
from ide_agent_tabs.net import wire
from ide_agent_tabs.net.origin import REMOTE_ORIGIN_REFUSAL
from ide_agent_tabs.net.outbound import FOLDER_NOT_ALLOWED, NETWORK_OFF, PEER_REFUSED, RATE_LIMIT, RATE_REFUSAL, SessionNet
from ide_agent_tabs.net.remote_launch import REMOTE_ALLOWED_TOOLS, remote_args
from ide_agent_tabs.net.rex_transport import INVENTORY_TTL_MS, NO_INBOX_MS
from ide_agent_tabs.processes import RunResult
from ide_agent_tabs.profiles import resolve_settings, rex_host_name
from ide_agent_tabs.service import Service, ServiceDeps
from ide_agent_tabs.terminals import rex
from ide_agent_tabs.terminals.rex_remote import REX_NOTE, parse_rex_open
from outbound_support import MESSAGE_ID, REX_EXE, RexNetCase, peer_grant, reply_ok, write_policy

EXE = REX_EXE
HOST = "Office Pc"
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


class RexRemoteCase(RexNetCase):
    def setUp(self) -> None:
        super().setUp()
        self.servers = Servers()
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
                rex_link=self.rex_link,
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
        given: dict[str, Any] = {"host": "office-pc", "path": "/work/app", "agent": "claude", "prompt": "fix the build"}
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
        self.assertEqual(self.hosts(["Office Pc", "devbox"]), (("Office Pc", "devbox"), []))

    def test_a_value_that_is_not_a_list_warns_and_turns_the_feature_off(self) -> None:
        for value in ("Office Pc", 3, {"a": 1}, True):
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
        hosts, warnings = self.hosts(["Office Pc", "office_pc", "Other"])
        self.assertEqual(hosts, ("Office Pc", "Other"))
        self.assertEqual(warnings, ['Ignoring "office_pc" in rexHosts in config.json: it names the same host as "Office Pc"'])

    def test_a_host_name_is_lowercase_with_each_run_of_other_characters_as_one_dash(self) -> None:
        self.assertEqual(rex_host_name("Office Pc"), "office-pc")
        self.assertEqual(rex_host_name("  My__Dev.Box!! 2 "), "my-dev-box-2")
        self.assertEqual(rex_host_name("ssh://dev"), "ssh-dev")
        self.assertEqual(rex_host_name("---"), "")


class ResolutionTest(RexRemoteCase):
    def test_a_rex_host_opens_through_rex_by_its_normalized_label(self) -> None:
        result = self.open()
        self.assertEqual((result["remote"], result["via"]), ("office-pc", "rex"))
        self.assertEqual(self.request.calls, [])

    def test_a_trusted_peer_with_the_same_label_wins_over_the_rex_host(self) -> None:
        write_policy(self.home, [peer_grant(label="office-pc")])
        self.request.reply = {"re": "r", "ok": True, "body": {"tab": "tab-r"}}
        failed, text = self.run_tool("open_tab", {"host": "office-pc", "path": "proj", "agent": "claude", "prompt": "go"})
        self.assertFalse(failed, text)
        self.assertEqual(json.loads(text), {"remote": "office-pc", "tab": "tab-r"})
        self.assertEqual(self.servers.calls, [])

    def test_a_peer_label_wins_for_close_too(self) -> None:
        write_policy(self.home, [peer_grant(label="office-pc")])
        self.request.reply = {"re": "r", "ok": True, "body": {}}
        failed, _text = self.run_tool("close_tab", {"host": "office-pc", "id": "tab-77"})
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
        self.assertIn(REX_HINT, self.refused("open_tab", {"host": "office-pc", "path": "/w", "agent": "claude", "prompt": "go"}))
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
            pinned = remote_args(agent, "/work/app", lambda: MANUAL_HELP)
            sent = argv[argv.index("--") + 2 : -1]
            self.assertEqual(sent, [a for a in pinned if not a.startswith("--allowedTools")])

    def test_a_claude_tab_gets_no_allowed_tools_so_its_message_tools_ask_for_permission(self) -> None:
        self.open()
        argv = self.servers.sent("window", "new")[0]
        self.assertFalse(any("allowedTools" in a for a in argv))
        self.assertIn(ALLOWED, remote_args("claude", "/work/app", lambda: MANUAL_HELP))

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
        return {"host": "office-pc", "path": "/work/app", "agent": "claude", "prompt": "go", **over}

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
            {"remote": "office-pc", "tab": "00000000-0000-4000-8000-000000000001", "via": "rex", "agent": "claude", "note": REX_NOTE},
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
        self.assertIn("Rex: rex ls on Office Pc failed", text)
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
        failed, text = self.run_tool("open_tab", {"host": "office-pc", "path": "/work/app", "prompt": "go"})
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
    def row(self, tab: str, host: str = "office-pc", **extra: Any) -> dict[str, Any]:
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
        self.assertEqual([(t["id"], t.get("remote")) for t in tabs], [("local-1", None), (remote, "office-pc")])
        self.assertEqual(self.servers.sent("block", "ls", server=None), [["block", "ls", "--json", "-s", SESSION]])
        self.assertEqual(len(self.servers.sent("block", "ls")), 1)

    def test_the_rex_filter_lists_the_remote_rows(self) -> None:
        tab = self.open()["tab"]
        self.assertEqual([t["id"] for t in self.listed("rex")["tabs"]], [tab])


class CloseTest(RexRemoteCase):
    def test_an_id_alone_closes_the_tab_on_its_host_and_forgets_it(self) -> None:
        tab = self.open()["tab"]
        self.servers.calls.clear()
        self.assertEqual(self.close(id=tab), {"id": tab, "remote": "office-pc", "via": "rex", "closed": True})
        self.assertEqual(self.servers.calls, [(HOST, ["block", "close", BLOCK])])
        self.assertEqual(self.records(), [])

    def test_a_matching_host_closes_it_too(self) -> None:
        tab = self.open()["tab"]
        self.assertEqual(self.close(id=tab, host="office-pc")["closed"], True)
        self.assertEqual(self.servers.sent("block", "close"), [["block", "close", BLOCK]])

    def test_a_mismatched_host_closes_nothing(self) -> None:
        self.config(rexHosts=[HOST, OTHER_HOST])
        tab = self.open()["tab"]
        self.servers.calls.clear()
        self.assertEqual(self.refused("close_tab", {"id": tab, "host": "dev-box"}), f"tab {tab} is on office-pc, not dev-box")
        self.assertEqual(self.servers.calls, [])
        self.assertEqual(len(self.records()), 1)

    def test_a_rex_host_with_no_record_for_the_id_is_refused(self) -> None:
        text = self.refused("close_tab", {"id": "tab-unknown", "host": "office-pc"})
        self.assertIn("id must be a tab that this machine opened on office-pc through Rex", text)
        self.assertNotIn(REX_HINT, text)
        self.assertIn("id must be", self.refused("close_tab", {"host": "office-pc"}))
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
        self.assertIn("Office Pc has no pane", self.refused("close_tab", {"id": tab}))
        self.assertEqual(len(self.records()), 1)

    def test_a_host_that_does_not_answer_keeps_the_record(self) -> None:
        tab = self.open()["tab"]
        self.servers.down.add(HOST)
        self.assertIn("Rex: rex block close on Office Pc failed", self.refused("close_tab", {"id": tab}))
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
        self.assertEqual(self.refused("close_tab", {"id": tab, "host": "office-pc"}), REMOTE_ORIGIN_REFUSAL)
        self.assertEqual(self.servers.calls, [])
        self.assertEqual(len(self.records()), 1)

    def opening(self) -> dict[str, Any]:
        return {"host": "office-pc", "path": "/work/app", "agent": "claude", "prompt": "go"}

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
        self.assertEqual(self.close(with_net=False, id=tab, host="office-pc")["closed"], True)
        self.assertEqual(self.records(), [])

    def test_a_plain_close_with_no_network_object_still_reaches_the_local_service(self) -> None:
        text = self.refused("close_tab", {"id": "tab-unknown"}, with_net=False)
        self.assertIn("no open agent tab", text)


REMOTE_TAB = "tab-remote-9"
REMOTE_NAMED = "tab-remote-1"
SENDER = {"id": "tab-a"}


class Brain:
    """Answers the requests of machine A the way the receiving machine would."""

    def __init__(self) -> None:
        self.sessions = [
            wire.RemoteSession(REMOTE_NAMED, "restless-mesa", "claude", "idle"),
            wire.RemoteSession(REMOTE_TAB, "new-tab", "codex", "busy"),
        ]
        self.refusing = False
        self.reason: str | None = None
        self.seen: list[dict[str, Any]] = []

    def __call__(self, _sender: str, request: dict[str, Any]) -> dict[str, Any]:
        self.seen.append(request)
        if self.refusing:
            return wire.refused_reply(request["id"], self.reason)
        bodies: dict[str, dict[str, Any]] = {
            "open": {"tab": REMOTE_TAB},
            "close": {"closed": True},
            "send": {"id": MESSAGE_ID},
            "inventory": wire.inventory_body(self.sessions),
        }
        return wire.ok_reply(request["id"], bodies[request["op"]])

    def refuse_with(self, reason: str | None) -> None:
        self.refusing, self.reason = True, reason

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [r for r in self.seen if r["op"] == op]


class LinkCase(RexRemoteCase):
    def setUp(self) -> None:
        super().setUp()
        self.brain = Brain()
        self.rex_b.enable()
        self.rex_b.responder = self.brain

    def linked(self, **over: Any) -> dict[str, Any]:
        return self.open(**over)

    def given(self, **over: Any) -> dict[str, Any]:
        return {"host": "office-pc", "path": "/work/app", "agent": "claude", "prompt": "go", **over}

    def send(self, to: str, text: str = "hi", with_net: bool = True, **extra: Any) -> tuple[bool, str]:
        return self.run_tool("send_message", {"to": to, "text": text, **extra}, with_net)

    def sessions(self) -> dict[str, Any]:
        failed, text = self.run_tool("list_sessions", {})
        self.assertFalse(failed, text)
        return json.loads(text)

    def remote_rows(self) -> list[dict[str, Any]]:
        return [r for r in self.sessions()["sessions"] if r.get("route") == "remote"]


class LinkOpenTest(LinkCase):
    def test_an_open_goes_through_the_link_and_returns_the_other_machines_tab_id(self) -> None:
        self.assertEqual(self.linked(), {"remote": "office-pc", "tab": REMOTE_TAB, "via": "rex-link"})
        (request,) = self.brain.ops("open")
        self.assertEqual(request["body"], {"agent": "claude", "path": "/work/app", "task": "fix the build", "from": SENDER})
        self.assertEqual(self.servers.calls, [])

    def test_the_model_and_the_sender_name_pass_through(self) -> None:
        self.linked(model="opus")
        body = self.brain.ops("open")[0]["body"]
        self.assertEqual((body["model"], body["from"]["id"]), ("opus", "tab-a"))

    def test_the_open_is_stored_as_a_link_record_with_its_host(self) -> None:
        self.linked()
        (record,) = self.records()
        self.assertEqual(
            {k: v for k, v in record.items() if k != "createdAt"},
            {"id": REMOTE_TAB, "terminal": "rex", "agent": "claude", "path": "/work/app", "rexHost": HOST, "rexLink": True},
        )

    def test_a_refusal_from_the_other_machine_is_final_and_the_direct_route_is_not_tried(self) -> None:
        self.brain.refuse_with("folder-not-allowed")
        text = self.refused("open_tab", self.given())
        self.assertEqual(text, FOLDER_NOT_ALLOWED.format(label="office-pc", path="/work/app"))
        self.assertEqual((self.servers.calls, self.records()), ([], []))

    def test_a_refusal_with_no_reason_is_final_too(self) -> None:
        self.brain.refuse_with(None)
        self.assertEqual(self.refused("open_tab", self.given()), PEER_REFUSED)
        self.assertEqual(self.servers.calls, [])

    def test_a_host_with_no_inbox_takes_the_direct_route(self) -> None:
        self.rex_b.responder = None
        self.rex_b.down = False
        os_remove_inbox(self.rex_b)
        result = self.open()
        self.assertEqual((result["via"], result["remote"]), ("rex", "office-pc"))
        self.assertEqual(len(self.servers.sent("window", "new")), 1)

    def test_a_host_that_never_answers_takes_the_direct_route_after_the_timeout_and_then_fails_fast(self) -> None:
        self.rex_b.responder = None
        started = self.clock.at
        self.assertEqual(self.open()["via"], "rex")
        self.assertGreaterEqual(self.clock.at - started, 30_000)
        calls = len(self.rex_b.calls)
        started = self.clock.at
        self.assertEqual(self.open()["via"], "rex")
        self.assertEqual((len(self.rex_b.calls), self.clock.at), (calls, started))
        self.clock.at += NO_INBOX_MS
        self.rex_b.responder = self.brain
        self.assertEqual(self.open()["via"], "rex-link")

    def test_an_open_without_a_prompt_or_with_focus_takes_the_direct_route_without_asking_the_other_machine(self) -> None:
        self.assertEqual(self.open(prompt=None)["via"], "rex")
        self.assertEqual(self.open(focus=True)["via"], "rex")
        self.assertEqual(self.brain.seen, [])

    def test_the_guards_run_before_the_link(self) -> None:
        self.record_remote_tab("tab-a")
        self.assertEqual(self.refused("open_tab", self.given()), REMOTE_ORIGIN_REFUSAL)
        self.assertEqual(self.brain.seen, [])

    def test_an_open_counts_against_the_rate_limit_once(self) -> None:
        for _ in range(RATE_LIMIT):
            self.open()
        self.assertEqual(self.refused("open_tab", self.given()), RATE_REFUSAL)
        self.assertEqual(len(self.brain.ops("open")), RATE_LIMIT)

    def test_a_trusted_peer_with_the_label_still_wins(self) -> None:
        write_policy(self.home, [peer_grant(label="office-pc")])
        self.request.reply = {"re": "r", "ok": True, "body": {"tab": "tab-r"}}
        failed, text = self.run_tool("open_tab", {"host": "office-pc", "path": "proj", "agent": "claude", "prompt": "go"})
        self.assertFalse(failed, text)
        self.assertEqual(json.loads(text), {"remote": "office-pc", "tab": "tab-r"})
        self.assertEqual(self.brain.seen, [])

    def test_the_link_works_while_the_network_is_off_and_with_no_network_object(self) -> None:
        self.config(network={"network": "off"})
        self.assertEqual(self.open()["via"], "rex-link")
        self.assertEqual(self.open(with_net=False)["via"], "rex-link")
        self.assertEqual(self.brain.ops("open")[1]["body"].get("from"), None)

    def test_a_bad_reply_body_stores_nothing(self) -> None:
        self.rex_b.responder = reply_ok({"tab": "a b"})
        self.assertIn("reply was not valid", self.refused("open_tab", self.given()))
        self.assertEqual(self.records(), [])


def os_remove_inbox(b: Any) -> None:
    import shutil

    shutil.rmtree(b.rex, ignore_errors=True)


class LinkCloseTest(LinkCase):
    def test_an_id_alone_closes_the_tab_through_the_link_and_forgets_it(self) -> None:
        tab = self.linked()["tab"]
        self.assertEqual(self.close(id=tab), {"id": tab, "remote": "office-pc", "via": "rex-link", "closed": True})
        self.assertEqual(self.brain.ops("close")[0]["body"], {"tab": REMOTE_TAB})
        self.assertEqual((self.records(), self.servers.calls), ([], []))

    def test_a_matching_host_closes_it_too_and_a_mismatched_host_closes_nothing(self) -> None:
        self.config(rexHosts=[HOST, OTHER_HOST])
        tab = self.linked()["tab"]
        self.assertEqual(self.refused("close_tab", {"id": tab, "host": "dev-box"}), f"tab {tab} is on office-pc, not dev-box")
        self.assertEqual(self.close(id=tab, host="office-pc")["via"], "rex-link")

    def test_a_refusal_keeps_the_record(self) -> None:
        tab = self.linked()["tab"]
        self.brain.refuse_with(None)
        self.assertEqual(self.refused("close_tab", {"id": tab}), PEER_REFUSED)
        self.assertEqual(len(self.records()), 1)

    def test_a_host_that_no_longer_answers_keeps_the_record_and_says_where_to_close_the_tab(self) -> None:
        tab = self.linked()["tab"]
        self.rex_b.responder = None
        text = self.refused("close_tab", {"id": tab})
        self.assertIn("has no Agent Tabs inbox", text)
        self.assertIn(f"Close tab {tab} on that machine", text)
        self.assertEqual(len(self.records()), 1)

    def test_a_direct_route_tab_closes_through_rex_even_when_the_other_machine_has_an_inbox(self) -> None:
        self.rex_b.responder = None
        os_remove_inbox(self.rex_b)
        tab = self.open()["tab"]
        self.rex_b.enable()
        self.rex_b.responder = self.brain
        self.clock.at += NO_INBOX_MS
        self.assertEqual(self.close(id=tab)["via"], "rex")
        self.assertEqual(self.brain.seen, [])

    def test_the_guards_and_close_window_apply_to_a_link_tab(self) -> None:
        tab = self.linked()["tab"]
        self.assertIn("closeWindow can't be set", self.refused("close_tab", {"id": tab, "closeWindow": True}))
        self.record_remote_tab("tab-a")
        self.assertEqual(self.refused("close_tab", {"id": tab}), REMOTE_ORIGIN_REFUSAL)
        self.assertEqual(self.brain.ops("close"), [])

    def test_a_tab_on_a_host_removed_from_rex_hosts_is_not_closed(self) -> None:
        tab = self.linked()["tab"]
        self.config(rexHosts=[])
        self.assertIn("is not in rexHosts", self.refused("close_tab", {"id": tab}))

    def test_the_service_closes_a_link_record_too(self) -> None:
        tab = self.linked()["tab"]
        self.assertEqual(self.service.close_tab(tab)["via"], "rex-link")

    def test_close_works_with_no_network_object(self) -> None:
        tab = self.linked()["tab"]
        self.assertEqual(self.close(with_net=False, id=tab)["closed"], True)


class LinkSendTest(LinkCase):
    def test_a_message_to_an_id_and_the_host_goes_through_the_link_with_the_sender(self) -> None:
        failed, text = self.send(f"{REMOTE_NAMED}@office-pc")
        self.assertFalse(failed, text)
        self.assertEqual(json.loads(text), {"id": MESSAGE_ID, "delivery": "remote"})
        (request,) = self.brain.ops("send")
        self.assertEqual(request["body"], {"to": REMOTE_NAMED, "text": "hi", "from": SENDER})
        self.assertEqual(self.request.calls, [])

    def test_the_reply_to_id_is_passed_on(self) -> None:
        self.send(f"{REMOTE_NAMED}@office-pc", replyTo="m-aaaaaaaaaaaaaaaa")
        self.assertEqual(self.brain.ops("send")[0]["body"]["replyTo"], "m-aaaaaaaaaaaaaaaa")

    def test_the_name_a_row_shows_resolves_through_the_inventory(self) -> None:
        failed, text = self.send("restless-mesa@office-pc")
        self.assertFalse(failed, text)
        self.assertEqual(self.brain.ops("send")[0]["body"]["to"], REMOTE_NAMED)

    def test_an_unknown_name_and_an_ambiguous_name_are_refused(self) -> None:
        self.brain.sessions.append(wire.RemoteSession("tab-remote-2", "restless-mesa", "claude", "idle"))
        self.assertIn("2 sessions on office-pc are named restless-mesa", self.send("restless-mesa@office-pc")[1])
        self.assertIn("no session on office-pc is named other name", self.send("other name@office-pc")[1])
        self.assertEqual(self.brain.ops("send"), [])

    def test_a_reply_grant_lets_the_other_machine_answer_the_message(self) -> None:
        self.send(f"{REMOTE_NAMED}@office-pc")
        grant = self.store().find_reply_grant("rex:office-pc", "tab-a", self.session_generation(), MESSAGE_ID, self.clock())
        self.assertEqual(grant, REMOTE_NAMED)

    def session_generation(self) -> str:
        from ide_agent_tabs.messaging.sessions import read_presence
        from ide_agent_tabs.net.dispatch import session_generation

        presence = read_presence(self.home, "tab-a")
        assert presence is not None
        found = session_generation(presence)
        assert found is not None
        return found

    def test_a_trusted_peer_with_the_label_wins_over_the_rex_host(self) -> None:
        write_policy(self.home, [peer_grant(label="office-pc")])
        failed, text = self.send("tab-r@office-pc")
        self.assertFalse(failed, text)
        self.assertEqual(self.request.calls[0]["op"], "send")
        self.assertEqual(self.brain.seen, [])

    def test_a_label_that_is_no_rex_host_keeps_the_existing_error(self) -> None:
        failed, text = self.send("tab-r@desk")
        self.assertTrue(failed)
        self.assertEqual(text, "no trusted peer is labeled desk")
        self.assertEqual(self.brain.seen, [])

    def test_a_session_another_machine_opened_may_not_send_through_the_link(self) -> None:
        self.record_remote_tab("tab-a")
        self.assertEqual(self.send(f"{REMOTE_NAMED}@office-pc")[1], REMOTE_ORIGIN_REFUSAL)
        self.assertEqual(self.brain.seen, [])

    def test_the_rate_limit_is_ten_requests_a_minute_and_counts_only_checked_sends(self) -> None:
        self.assertIn("text is empty", self.send(f"{REMOTE_NAMED}@office-pc", "  ")[1])
        for _ in range(RATE_LIMIT):
            self.assertFalse(self.send(f"{REMOTE_NAMED}@office-pc")[0])
        self.assertEqual(self.send(f"{REMOTE_NAMED}@office-pc")[1], RATE_REFUSAL)
        self.assertEqual(len(self.brain.ops("send")), RATE_LIMIT)
        self.clock.at += 61_000
        self.assertFalse(self.send(f"{REMOTE_NAMED}@office-pc")[0])

    def test_the_text_limit_is_the_wire_limit(self) -> None:
        failed, text = self.run_tool("send_message", {"to": f"{REMOTE_NAMED}@office-pc", "text": "x" * 32001})
        self.assertTrue(failed)
        self.assertIn("Invalid arguments", text)
        self.assertEqual(self.brain.seen, [])
        self.assertFalse(self.send(f"{REMOTE_NAMED}@office-pc", "x" * 32000)[0])

    def test_a_refusal_from_the_other_machine_is_reported(self) -> None:
        self.brain.refuse_with(None)
        self.assertEqual(self.send(f"{REMOTE_NAMED}@office-pc")[1], PEER_REFUSED)

    def test_a_host_with_no_inbox_reports_it_and_sends_nothing_by_another_route(self) -> None:
        self.rex_b.responder = None
        failed, text = self.send(f"{REMOTE_NAMED}@office-pc")
        self.assertTrue(failed)
        self.assertIn("has no Agent Tabs inbox", text)
        self.assertEqual(self.servers.calls, [])

    def test_a_send_works_while_the_network_is_off(self) -> None:
        self.config(network={"network": "off"})
        failed, text = self.send(f"{REMOTE_NAMED}@office-pc")
        self.assertFalse(failed, text)

    def test_a_send_with_no_network_object_takes_the_local_path_and_is_refused_there(self) -> None:
        failed, _text = self.send(f"{REMOTE_NAMED}@office-pc", with_net=False)
        self.assertTrue(failed)
        self.assertEqual(self.brain.seen, [])

    def test_a_host_outside_rex_hosts_is_not_asked(self) -> None:
        self.config(rexHosts=[])
        self.assertTrue(self.send(f"{REMOTE_NAMED}@office-pc")[0])
        self.assertEqual(self.brain.seen, [])


class LinkSessionsTest(LinkCase):
    def activate(self) -> None:
        self.rex_link.mark_active(HOST)

    def test_a_host_nobody_uses_is_not_asked_and_adds_no_rows(self) -> None:
        self.assertEqual(self.remote_rows(), [])
        self.assertEqual(self.brain.seen, [])

    def test_an_active_host_adds_its_sessions_as_remote_rows(self) -> None:
        self.activate()
        rows = self.remote_rows()
        self.assertEqual([r["id"] for r in rows], [f"{REMOTE_NAMED}@office-pc", f"{REMOTE_TAB}@office-pc"])
        row = rows[0]
        self.assertEqual(
            (row["name"], row["route"], row["state"], row["agent"], row["path"], row["tab"]),
            ("restless-mesa@office-pc", "remote", "idle", "claude", None, None),
        )
        self.assertEqual(row["remote"], {"label": "office-pc", "ageMs": 0, "offline": False, "via": "rex-link"})

    def test_the_inventory_is_cached_for_thirty_seconds(self) -> None:
        self.activate()
        self.remote_rows()
        self.remote_rows()
        self.assertEqual(len(self.brain.ops("inventory")), 1)
        self.clock.at += INVENTORY_TTL_MS + 1
        rows = self.remote_rows()
        self.assertEqual(len(self.brain.ops("inventory")), 2)
        self.assertEqual(rows[0]["remote"]["ageMs"], 0)

    def test_a_host_that_stops_answering_keeps_its_cached_rows_as_offline(self) -> None:
        self.activate()
        self.remote_rows()
        self.rex_b.responder = None
        self.rex_b.down = True
        self.clock.at += INVENTORY_TTL_MS + 5000
        rows = self.remote_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["remote"]["offline"], rows[0]["remote"]["ageMs"]), (True, INVENTORY_TTL_MS + 5000))

    def test_a_host_that_never_answered_adds_no_rows_and_no_error(self) -> None:
        self.activate()
        self.rex_b.down = True
        self.assertEqual(self.remote_rows(), [])

    def test_a_host_stays_active_for_thirty_minutes_after_its_last_request(self) -> None:
        self.activate()
        self.clock.at += 29 * 60_000
        self.assertEqual(len(self.remote_rows()), 2)

    def test_a_host_that_nobody_asked_for_thirty_minutes_is_not_asked_again(self) -> None:
        self.activate()
        self.clock.at += 31 * 60_000
        self.assertEqual(self.remote_rows(), [])
        self.assertEqual(self.brain.seen, [])

    def test_an_open_link_tab_keeps_the_host_active(self) -> None:
        self.linked()
        self.clock.at += 31 * 60_000
        self.assertEqual(len(self.remote_rows()), 2)

    def test_a_session_another_machine_opened_sees_no_rex_rows(self) -> None:
        self.activate()
        self.record_remote_tab("tab-a")
        self.assertEqual([r for r in self.sessions()["sessions"] if r.get("route") == "remote"], [])

    def test_a_trusted_peer_with_the_label_hides_the_rex_rows(self) -> None:
        self.activate()
        write_policy(self.home, [peer_grant(label="office-pc")])
        self.assertEqual(self.remote_rows(), [])
        self.assertEqual(self.brain.seen, [])

    def test_the_rows_do_not_need_the_network_and_no_network_object_lists_the_local_sessions_only(self) -> None:
        self.activate()
        self.config(network={"network": "off"})
        self.assertEqual(len(self.remote_rows()), 2)
        failed, text = self.run_tool("list_sessions", {}, with_net=False)
        self.assertFalse(failed, text)
        self.assertEqual([r for r in json.loads(text)["sessions"] if r.get("route") == "remote"], [])


class LinkTabsTest(LinkCase):
    def row(self, **extra: Any) -> dict[str, Any]:
        return {"id": REMOTE_TAB, "agent": "claude", "path": "/work/app", "ide": "rex", "remote": "office-pc", "via": "rex-link", **extra}

    def age(self, ms: int) -> None:
        self.service.store.update(lambda tabs: [{**t, "createdAt": t["createdAt"] - ms} for t in tabs])

    def test_a_tab_that_the_inventory_lists_is_listed_as_open(self) -> None:
        self.linked()
        self.age(10 * 60_000)
        self.assertEqual(self.listed(), {"tabs": [self.row()]})

    def test_a_fresh_tab_stays_listed_before_its_session_registers(self) -> None:
        self.linked()
        self.brain.sessions = []
        self.assertEqual(self.listed(), {"tabs": [self.row()]})

    def test_an_old_tab_that_the_inventory_no_longer_lists_is_dropped_with_its_record(self) -> None:
        self.linked()
        self.age(10 * 60_000)
        self.brain.sessions = []
        self.assertEqual(self.listed(), {"tabs": []})
        self.assertEqual(self.records(), [])

    def test_a_host_that_does_not_answer_keeps_a_young_tab_as_offline(self) -> None:
        self.linked()
        self.age(23 * 3_600_000)
        self.rex_b.responder = None
        self.rex_b.down = True
        self.assertEqual(self.listed(), {"tabs": [self.row(offline=True)]})
        self.assertEqual(len(self.records()), 1)

    def test_a_tab_older_than_a_day_is_dropped_when_the_host_does_not_answer(self) -> None:
        self.linked()
        self.age(25 * 3_600_000)
        self.rex_b.down = True
        self.assertEqual(self.listed(), {"tabs": []})
        self.assertEqual(self.records(), [])

    def test_a_link_tab_and_a_direct_tab_are_both_listed_with_their_own_via(self) -> None:
        link = self.linked()["tab"]
        self.rex_b.responder = None
        os_remove_inbox(self.rex_b)
        self.clock.at += NO_INBOX_MS
        direct = self.open()["tab"]
        self.servers.blocks[HOST][SESSION].add(BLOCK)
        vias = {t["id"]: t["via"] for t in self.listed()["tabs"]}
        self.assertEqual(vias, {link: "rex-link", direct: "rex"})

    def test_one_inventory_serves_every_tab_of_a_host(self) -> None:
        self.linked()
        self.linked()
        self.listed()
        self.assertEqual(len(self.brain.ops("inventory")), 1)

    def test_a_host_removed_from_rex_hosts_is_neither_listed_nor_asked(self) -> None:
        self.linked()
        self.config(rexHosts=[])
        self.brain.seen.clear()
        self.assertEqual(self.listed(), {"tabs": []})
        self.assertEqual(self.brain.seen, [])

    def test_the_listing_works_with_no_network_object(self) -> None:
        self.linked()
        failed, text = self.run_tool("list_tabs", {}, with_net=False)
        self.assertFalse(failed, text)
        self.assertEqual([t["id"] for t in json.loads(text)["tabs"]], [REMOTE_TAB])


if __name__ == "__main__":
    unittest.main()
