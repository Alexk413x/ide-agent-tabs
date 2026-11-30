from __future__ import annotations

import json
import os
import sys
import unittest
from typing import Any, Callable
from unittest import mock

from ide_agent_tabs.processes import RunResult, platform_name
from ide_agent_tabs.spec import LaunchSpec
from ide_agent_tabs.terminals import driver as driver_module
from ide_agent_tabs.terminals import rex
from ide_agent_tabs.terminals.driver import OpenOptions, TerminalContext
from ide_agent_tabs.terminals.shell import argv_mode_command, login_shell
from support import temp_home

SPEC = LaunchSpec("tab-1", "claude", "/work/app", "claude", ["--model", "opus"], {"A": "1"}, "hi")
EXE = "/usr/local/bin/rex"
BLOCK = "block:01a224cc-d586-7de2-af42-cb093933d97b"
OTHER_BLOCK = "block:01a22457-346a-7af0-96ce-f69281272111"
WINDOW = "window:01a224cc-d5a4-7070-810b-187ac8bdb5ad"
SESSION = "session:01a21f97-1c06-7c1c-be35-c8037c63d3ec"
NAMED = "session:01a21f97-1c06-7c1c-be35-c8037c63d3ed"
POSIX = unittest.skipIf(sys.platform == "win32", "the pane command is a POSIX shell line")


def ok(value: Any = None) -> RunResult:
    return RunResult(0, "" if value is None else json.dumps(value), "")


def sessions(*found: tuple[str, str]) -> dict[str, Any]:
    return {"sessions": [{"session_id": session, "label": label} for session, label in found]}


class Recorder:
    def __init__(self, answer: Callable[[list[str]], RunResult]) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def __call__(self, command: str, args: Any = (), **options: Any) -> RunResult:
        argv = [command, *args]
        self.calls.append({"argv": argv, **options})
        return self.answer(argv[2:])

    def sent(self, *words: str) -> list[list[str]]:
        return [call["argv"][2:] for call in self.calls if call["argv"][2 : 2 + len(words)] == list(words)]


def answers(
    new: Any = None, listed: Any = None, blocks: Any = None, inspect: Any = None, created: Any = None
) -> Callable[[list[str]], RunResult]:
    def answer(args: list[str]) -> RunResult:
        if args[:2] == ["window", "new"]:
            return ok({"window_id": WINDOW, "block_ids": [BLOCK], "revision": 4} if new is None else new)
        if args[:1] == ["ls"]:
            return ok(sessions((SESSION, "floral-grotto")) if listed is None else listed)
        if args[:1] == ["new"]:
            return ok({"session_id": NAMED} if created is None else created)
        if args[:2] == ["block", "ls"]:
            return ok({"blocks": [{"block_id": BLOCK}]} if blocks is None else blocks)
        if args[:2] == ["block", "inspect"]:
            return ok({"session_id": SESSION} if inspect is None else inspect)
        return ok()

    return answer


class RexCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)
        self.written: dict[str, Any] = {}
        patches = (
            mock.patch.object(rex, "_find_rex", lambda _ctx: EXE),
            mock.patch.object(rex, "write_new_private_file", self.written.__setitem__),
            mock.patch.object(rex, "is_wsl", lambda *_a, **_k: False),
            mock.patch.object(rex, "sleep_ms", lambda _ms: None),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def ctx(self, **env: str) -> TerminalContext:
        return TerminalContext(self.home, "/p", "", {"SHELL": "/bin/zsh", **env}, "pwsh.exe")

    def driver(self, **given: Any) -> tuple[rex.Rex, Recorder]:
        runner = Recorder(answers(**given))
        return rex.Rex(runner), runner


class OpenTest(RexCase):
    @POSIX
    def test_open_makes_a_window_in_the_first_session_and_records_the_pane(self) -> None:
        driver, runner = self.driver()
        tab = driver.open(self.ctx(), SPEC, "Claude Code", OpenOptions())
        spec_file = os.path.join(self.home, "launch", "tab-1.spec")
        argv = argv_mode_command(login_shell("/bin/zsh", platform_name()), os.path.join("/p", "agent-launch.sh"), spec_file)
        new = runner.sent("window", "new")[0]
        self.assertEqual(new, ["window", "new", "Claude Code", "--shell", "none", "--json", "-s", SESSION, "-c", "/work/app", "--", *argv])
        self.assertEqual(runner.calls[0]["argv"][:2], [EXE, "--autostart=false"])
        self.assertEqual((tab["terminal"], tab["terminalId"], tab["window"], tab["session"]), ("rex", BLOCK, WINDOW, SESSION))
        self.assertIn(spec_file, self.written)

    def test_a_caller_in_rex_gets_the_tab_in_its_own_session(self) -> None:
        driver, runner = self.driver(listed=sessions((NAMED, "other"), (SESSION, "mine")), inspect={"session_id": SESSION})
        tab = driver.open(self.ctx(REX_BLOCK=OTHER_BLOCK), SPEC, "Claude", OpenOptions())
        self.assertEqual(runner.sent("block", "inspect")[0][:3], ["block", "inspect", OTHER_BLOCK])
        self.assertIn(SESSION, runner.sent("window", "new")[0])
        self.assertEqual(tab["session"], SESSION)

    def test_a_tab_near_another_rex_tab_uses_that_tab_session_without_listing(self) -> None:
        driver, runner = self.driver()
        driver.open(self.ctx(), SPEC, "Claude", OpenOptions("dedicated", {"session": NAMED}))
        self.assertEqual(runner.sent("ls"), [])
        self.assertIn(NAMED, runner.sent("window", "new")[0])

    def test_the_dedicated_window_is_the_session_named_agent_tabs_made_when_missing(self) -> None:
        driver, runner = self.driver(listed=sessions((SESSION, "floral-grotto"), (NAMED, "agent-tabs")))
        driver.open(self.ctx(), SPEC, "Claude", OpenOptions("dedicated"))
        self.assertEqual(runner.sent("new"), [])
        self.assertIn(NAMED, runner.sent("window", "new")[0])
        driver, runner = self.driver()
        driver.open(self.ctx(), SPEC, "Claude", OpenOptions("dedicated"))
        self.assertEqual(runner.sent("new"), [["new", "agent-tabs", "--json"]])
        self.assertIn(NAMED, runner.sent("window", "new")[0])

    def test_focus_false_keeps_the_active_window(self) -> None:
        driver, runner = self.driver()
        driver.open(self.ctx(), SPEC, "Claude", OpenOptions(focus=False))
        self.assertIn("--focus=false", runner.sent("window", "new")[0])
        driver, runner = self.driver()
        driver.open(self.ctx(), SPEC, "Claude", OpenOptions())
        self.assertNotIn("--focus=false", runner.sent("window", "new")[0])

    def test_with_no_session_listed_the_session_comes_from_the_new_pane(self) -> None:
        driver, runner = self.driver(listed=sessions())
        tab = driver.open(self.ctx(), SPEC, "Claude", OpenOptions())
        self.assertNotIn("-s", runner.sent("window", "new")[0])
        self.assertEqual(tab["session"], SESSION)

    def test_a_failed_open_removes_the_spec_file_and_names_a_rex_that_is_not_running(self) -> None:
        discarded: list[str] = []

        def answer(args: list[str]) -> RunResult:
            return RunResult(1, "", "Error: cannot connect to the server") if args[:2] == ["window", "new"] else answers()(args)

        with mock.patch.object(driver_module, "discard_file", discarded.append), self.assertRaisesRegex(RuntimeError, "Rex isn't running"):
            rex.Rex(Recorder(answer)).open(self.ctx(), SPEC, "Claude", OpenOptions())
        self.assertEqual(len(discarded), 1)

    def test_an_answer_without_a_block_id_is_refused(self) -> None:
        driver, _runner = self.driver(new={"window_id": WINDOW, "block_ids": []})
        with mock.patch.object(driver_module, "discard_file", lambda _f: None), self.assertRaises(TypeError):
            driver.open(self.ctx(), SPEC, "Claude", OpenOptions())

    @POSIX
    def test_in_wsl_the_pane_runs_the_wrapper_through_wsl_exe_and_rex_starts_beside_itself(self) -> None:
        driver, runner = self.driver()
        with mock.patch.object(rex, "is_wsl", lambda *_a, **_k: True):
            driver.open(self.ctx(WSL_DISTRO_NAME="Ubuntu"), SPEC, "Claude", OpenOptions())
        new = runner.sent("window", "new")[0]
        spec_file = os.path.join(self.home, "launch", "tab-1.spec")
        expected = [
            "wsl.exe",
            "-d",
            "Ubuntu",
            "--cd",
            "~",
            "-e",
            "/bin/sh",
            "/p/agent-launch.wsl",
            "/bin/zsh",
            "/p/agent-launch.sh",
            spec_file,
        ]
        self.assertEqual(new[new.index("--") + 1 :], expected)
        self.assertNotIn("-c", new[: new.index("--")])
        self.assertEqual(runner.calls[0]["cwd"], os.path.dirname(os.path.realpath(EXE)))

    def test_wsl_refuses_a_missing_distribution_and_a_path_that_would_split_the_command_line(self) -> None:
        for distro in ("", "bad name", "a;b"):
            with self.subTest(distro=distro), self.assertRaises(ValueError):
                rex.wsl_pane_argv(distro, "/bin/bash", "/p/agent-launch.wsl", "/p/agent-launch.sh", "/h/launch/t.spec")
        for path in ("/p/has space/agent-launch.sh", '/p/q"uote/x', "/p/semi;colon/x"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                rex.wsl_pane_argv("Ubuntu", "/bin/bash", "/p/agent-launch.wsl", path, "/h/launch/t.spec")


class ListCloseInputTest(RexCase):
    def tab(self, tab_id: str = "tab-1", block: str | None = BLOCK, session: str | None = SESSION, created: int = 0) -> dict[str, Any]:
        tab: dict[str, Any] = {"id": tab_id, "terminal": "rex", "createdAt": created}
        if block is not None:
            tab["terminalId"] = block
        if session is not None:
            tab["session"] = session
        return tab

    def test_alive_lists_each_session_once_and_keeps_the_tabs_whose_panes_exist(self) -> None:
        driver, runner = self.driver(blocks={"blocks": [{"block_id": BLOCK}]})
        tabs = [self.tab("a"), self.tab("b", OTHER_BLOCK), self.tab("c", BLOCK, NAMED)]
        self.assertEqual(driver.alive(self.ctx(), tabs), {"a", "c"})
        self.assertEqual(runner.sent("block", "ls"), [["block", "ls", "--json", "-s", SESSION], ["block", "ls", "--json", "-s", NAMED]])

    def test_a_tab_without_a_pane_id_counts_as_alive_only_while_it_starts(self) -> None:
        driver, runner = self.driver()
        with mock.patch.object(rex, "now_ms", lambda: 100_000):
            self.assertEqual(driver.alive(self.ctx(), [self.tab("new", None, None, 90_000), self.tab("old", None, None, 1)]), {"new"})
        self.assertEqual(runner.calls, [])

    def test_a_listing_that_fails_marks_no_tab_alive(self) -> None:
        driver = rex.Rex(Recorder(lambda _args: RunResult(1, "", "boom")))
        self.assertEqual(driver.alive(self.ctx(), [self.tab()]), set())

    def test_close_closes_the_pane_and_says_when_it_is_already_gone(self) -> None:
        driver, runner = self.driver()
        driver.close(self.ctx(), self.tab())
        self.assertEqual(runner.sent("block", "close"), [["block", "close", BLOCK]])
        gone = rex.Rex(Recorder(lambda _args: RunResult(3, "", "not found")))
        with self.assertRaisesRegex(RuntimeError, "already closed"):
            gone.close(self.ctx(), self.tab())
        with self.assertRaisesRegex(RuntimeError, "no Rex pane id"):
            driver.close(self.ctx(), self.tab(block="12"))

    def test_input_types_the_line_and_then_presses_enter(self) -> None:
        driver, runner = self.driver()
        driver.input(self.ctx(), self.tab(), "Agent Tabs: new message. Call read_messages.")
        sent = [call["argv"][2:] for call in runner.calls]
        self.assertEqual(
            sent, [["send", "-b", BLOCK, "--", "Agent Tabs: new message. Call read_messages."], ["send-key", "-b", BLOCK, "enter"]]
        )

    def test_input_refuses_a_line_with_a_control_character(self) -> None:
        driver, runner = self.driver()
        with self.assertRaises(ValueError):
            driver.input(self.ctx(), self.tab(), "two\nlines")
        self.assertEqual(runner.calls, [])


class ParseTest(unittest.TestCase):
    def test_ids_of_another_shape_are_dropped(self) -> None:
        self.assertEqual(
            rex.parse_sessions(json.dumps({"sessions": [{"session_id": "nope", "label": "x"}, {"session_id": SESSION}]})), [(SESSION, "")]
        )
        self.assertEqual(rex.parse_new_window(json.dumps({"window_id": "w", "block_ids": [BLOCK]})), (BLOCK, None))
        self.assertIsNone(rex.parse_session_of(json.dumps({"session_id": 5})))
        with self.assertRaises(TypeError):
            rex.parse_blocks("not json")

    def test_a_session_id_of_another_shape_never_reaches_the_command_line(self) -> None:
        with self.assertRaises(ValueError):
            rex.rex_new_args("t", "session:../../x", None, None, ["a"])

    def test_a_server_label_goes_after_the_autostart_flag_as_one_argument(self) -> None:
        self.assertEqual(rex.rex_args(["ls"]), ["--autostart=false", "ls"])
        self.assertEqual(rex.rex_args(["ls"], "Marbles Pc"), ["--autostart=false", "-S", "Marbles Pc", "ls"])

    def test_a_tab_on_another_machine_runs_without_the_shell_none_option(self) -> None:
        local = rex.rex_new_args("t", SESSION, "/w", None, ["a", "b c"])
        remote = rex.rex_new_args("t", SESSION, "/w", None, ["a", "b c"], direct=False)
        self.assertEqual(local[:6], ["window", "new", "t", "--shell", "none", "--json"])
        self.assertEqual(remote, ["window", "new", "t", "--json", "-s", SESSION, "-c", "/w", "--", "a", "b c"])

    def test_the_program_is_looked_for_in_the_windows_install_folder_and_the_posix_bin_folders(self) -> None:
        self.assertEqual(rex.rex_locations("win32", {"LOCALAPPDATA": "C:\\L"}, "C:\\U"), ["C:\\L\\Superlogical\\Rex\\rex.com"])
        self.assertEqual(rex.rex_locations("win32", {}, "C:\\U"), [])
        self.assertIn("/home/me/.local/bin/rex", rex.rex_locations("linux", {}, "/home/me"))
