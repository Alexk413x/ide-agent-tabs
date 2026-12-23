from __future__ import annotations

import contextlib
import json
import ntpath
import os
import threading
import unittest
from collections.abc import Callable
from typing import Any
from unittest import mock

from ide_agent_tabs.messaging.db import query
from ide_agent_tabs.messaging.store import MAX_UNREAD, mail_to, send_message
from ide_agent_tabs.net import dispatch as dispatch_module
from ide_agent_tabs.net import rex_inbox, rexlink, wire
from ide_agent_tabs.net import rex_transport as rex_transport_module
from ide_agent_tabs.net.client import NetClientError
from ide_agent_tabs.net.dispatch import NetDispatcher
from ide_agent_tabs.net.link_host import LINK_VERSION, LinkHub
from ide_agent_tabs.net.rex_transport import (
    ACTIVE_MS,
    FAILED_PULL_MS,
    FAST_PULL_MS,
    NO_INBOX_MS,
    NOT_DELIVERED_AFTER_MS,
    QUIET_MS,
    SEEN_LIMIT,
    SLOW_PULL_MS,
    CopyResult,
    NoInbox,
    PullLoop,
    configured_hosts,
    host_label_for_peer,
    rex_copier,
    start_pull_loop,
    tell_sender_not_delivered,
)
from ide_agent_tabs.processes import RunResult
from ide_agent_tabs.tab_store import TabStore
from ide_agent_tabs.terminals import rex as rex_driver
from ide_agent_tabs.terminals.driver import TerminalContext
from outbound_support import REX_EXE, REX_LABEL, REX_NAME, RexNetCase, reply_ok, write_config
from support import temp_home
from test_net_dispatch import HELP, FakeService, write_presence

REMOTE_ID = "00000000-0000-4000-8000-000000000042"


class TransportCase(RexNetCase):
    def setUp(self) -> None:
        super().setUp()
        self.configure_rex(REX_LABEL)
        self.me = rexlink.own_id(self.home)

    def ask(self, op: str = "inventory", body: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return self.rex_link.request(REX_LABEL, op, body or {}, **kwargs)

    def elapsed(self, run: Any) -> int:
        start = self.clock.at
        try:
            run()
        except NetClientError:
            pass
        return self.clock.at - start

    def temp_files(self) -> list[str]:
        folder = os.path.join(self.home, "rex", "tmp")
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


class RoundTripTest(TransportCase):
    def test_a_request_goes_to_the_inbox_and_the_reply_comes_back_for_the_same_id(self) -> None:
        self.rex_b.enable()
        self.rex_b.responder = reply_ok({"sessions": []})
        reply = self.ask()
        (request,) = self.rex_b.requests
        self.assertEqual(reply, {"re": request["id"], "ok": True, "body": {"sessions": []}})
        self.assertEqual((request["op"], request["body"]), ("inventory", {}))
        self.assertRegex(request["id"], r"[0-9a-f]{32}")
        with open(self.rex_b.path("in", f"{request['id']}.json"), encoding="utf-8") as f:
            sender, name, again = rexlink.decode_request(f.read())
        self.assertEqual((sender, name, again), (self.me, rexlink.own_name(), request))

    def test_the_copies_use_the_host_label_the_relative_remote_path_and_a_short_timeout(self) -> None:
        self.rex_b.enable()
        self.rex_b.responder = reply_ok({"sessions": []})
        self.ask()
        rid = self.rex_b.requests[0]["id"]
        (up_host, up), (down_host, down) = self.rex_b.calls
        tmp = os.path.join(self.home, "rex", "tmp")
        self.assertEqual((up_host, down_host), (REX_LABEL, REX_LABEL))
        self.assertEqual(self.rex_b.timeouts, ["5s", "5s"])
        self.assertEqual(up, ["cp", os.path.join(tmp, f"{rid}.json"), f":.ide-agent-tabs/rex/in/{rid}.json"])
        self.assertEqual(down, ["cp", f":.ide-agent-tabs/rex/out/{self.me}/{rid}.json", os.path.join(tmp, f"{rid}.reply.json")])

    def test_the_temporary_files_are_removed_after_a_reply_and_after_a_failure(self) -> None:
        self.rex_b.enable()
        self.rex_b.responder = reply_ok({"sessions": []})
        self.ask()
        self.assertEqual(self.temp_files(), [])
        self.rex_b.responder = None
        self.elapsed(self.ask)
        self.assertEqual(self.temp_files(), [])

    def test_a_refusal_from_the_other_machine_comes_back_as_a_reply(self) -> None:
        self.rex_b.enable()
        self.rex_b.responder = lambda _sender, request: wire.refused_reply(request["id"], "folder-not-allowed")
        reply = self.ask("close", {"tab": "tab-1"})
        self.assertEqual((reply["ok"], reply["reason"]), (False, "folder-not-allowed"))

    def test_a_reply_that_answers_another_request_is_rejected(self) -> None:
        self.rex_b.enable()
        self.rex_b.responder = lambda _sender, _request: wire.ok_reply("another-request", {"sessions": []})
        with self.assertRaisesRegex(NetClientError, "answers a different request") as caught:
            self.ask()
        self.assertNotIsInstance(caught.exception, NoInbox)

    def test_a_reply_file_that_is_not_a_reply_is_rejected_without_a_no_inbox_memory(self) -> None:
        self.rex_b.enable()

        def garbage(sender: str, request: dict[str, Any]) -> None:
            os.makedirs(self.rex_b.path("out", sender), exist_ok=True)
            with open(self.rex_b.path("out", sender, f"{request['id']}.json"), "w", encoding="utf-8") as f:
                f.write("{")

        self.rex_b.responder = garbage
        with self.assertRaisesRegex(NetClientError, "reply from Office Pc is invalid"):
            self.ask()
        self.assertFalse(self.rex_link.blocked(REX_LABEL))

    def test_a_request_the_wire_refuses_is_not_sent(self) -> None:
        self.rex_b.enable()
        with self.assertRaisesRegex(NetClientError, "the request is invalid"):
            self.ask("introduce", {"x": 1})
        with self.assertRaisesRegex(NetClientError, "the request is invalid"):
            self.ask("send", {"to": "tab-1"})
        self.assertEqual(self.rex_b.calls, [])

    def test_a_successful_reply_marks_the_host_active(self) -> None:
        self.rex_b.enable()
        self.rex_b.responder = reply_ok({"sessions": []})
        self.assertFalse(self.rex_link.is_active(REX_LABEL))
        self.ask()
        self.assertTrue(self.rex_link.is_active(REX_LABEL))
        self.clock.at += ACTIVE_MS + 1
        self.assertFalse(self.rex_link.is_active(REX_LABEL))


class FailureTest(TransportCase):
    def test_no_reply_in_time_raises_no_inbox_after_the_timeout_of_the_operation(self) -> None:
        self.rex_b.enable()
        for op, body, seconds in (
            ("inventory", {}, 8),
            ("close", {"tab": "tab-1"}, 8),
            ("send", {"to": "tab-1", "text": "hi"}, 8),
            ("open", {"agent": "claude", "path": "/w", "task": "go"}, 30),
        ):
            self.clock.at += NO_INBOX_MS + 1
            started = self.clock.at
            with self.assertRaisesRegex(NoInbox, "has no Agent Tabs inbox"):
                self.ask(op, body)
            self.assertGreaterEqual(self.clock.at - started, seconds * 1000)
            self.assertLess(self.clock.at - started, (seconds + 6) * 1000, op)

    def test_the_timeout_can_be_given(self) -> None:
        self.rex_b.enable()
        started = self.clock.at
        with self.assertRaises(NoInbox):
            self.ask(timeout=2)
        self.assertLess(self.clock.at - started, 5000)

    def test_after_a_timeout_the_host_fails_fast_for_five_minutes(self) -> None:
        self.rex_b.enable()
        with self.assertRaises(NoInbox):
            self.ask()
        calls = len(self.rex_b.calls)
        self.clock.at += NO_INBOX_MS - 1
        started = self.clock.at
        with self.assertRaisesRegex(NoInbox, "short while ago"):
            self.ask()
        self.assertEqual((len(self.rex_b.calls), self.clock.at), (calls, started))
        self.clock.at += 2
        self.rex_b.responder = reply_ok({"sessions": []})
        self.assertEqual(self.ask()["ok"], True)
        self.assertFalse(self.rex_link.blocked(REX_LABEL))

    def test_the_memory_belongs_to_one_host(self) -> None:
        self.rex_b.enable()
        with self.assertRaises(NoInbox):
            self.ask()
        self.assertTrue(self.rex_link.blocked("office pc"))
        self.assertFalse(self.rex_link.blocked("Dev Box"))

    def test_an_inbox_folder_that_does_not_exist_raises_no_inbox_at_once(self) -> None:
        started = self.clock.at
        with self.assertRaisesRegex(NoInbox, "could not copy the request to Office Pc: Error: not found"):
            self.ask()
        self.assertEqual(self.clock.at, started)
        self.assertEqual(len(self.rex_b.calls), 1)
        self.assertEqual(self.temp_files(), [])

    def test_a_failed_upload_is_not_remembered(self) -> None:
        with self.assertRaises(NoInbox):
            self.ask()
        self.assertFalse(self.rex_link.blocked(REX_LABEL))
        with self.assertRaises(NoInbox):
            self.ask()
        self.assertEqual(len(self.rex_b.calls), 2)

    def test_a_host_that_refuses_the_connection_raises_no_inbox_with_the_reason(self) -> None:
        self.rex_b.down = True
        with self.assertRaisesRegex(NoInbox, "connecting to Rex server: refused"):
            self.ask()

    def test_a_missing_rex_command_is_reported_by_the_copier(self) -> None:
        with mock.patch.object(rex_driver, "_find_rex", lambda _ctx: None), self.assertRaisesRegex(NoInbox, "(?i)rex"):
            self.ask()

    def test_the_inventory_is_cached_for_thirty_seconds_and_a_failure_is_remembered_as_long(self) -> None:
        self.rex_b.enable()
        self.rex_b.responder = reply_ok({"sessions": []})
        first = self.rex_link.inventory(REX_LABEL)
        self.rex_link.inventory(REX_LABEL)
        self.assertEqual(len(self.rex_b.requests), 1)
        self.clock.at += 31_000
        self.rex_b.responder = None
        self.rex_b.down = True
        for _ in range(2):
            with self.assertRaises(NetClientError):
                self.rex_link.inventory(REX_LABEL)
        self.assertEqual(len(self.rex_b.calls), 3)
        self.assertEqual(self.rex_link.cached_inventory(REX_LABEL), first)

    def test_an_inventory_the_wire_refuses_is_an_error(self) -> None:
        self.rex_b.enable()
        self.rex_b.responder = reply_ok({"sessions": [{"id": "x"}]})
        with self.assertRaisesRegex(NetClientError, "inventory from Office Pc is invalid"):
            self.rex_link.inventory(REX_LABEL)
        self.rex_b.responder = lambda _s, request: wire.refused_reply(request["id"])
        self.clock.at += 31_000
        with self.assertRaisesRegex(NetClientError, "refused the inventory request"):
            self.rex_link.inventory(REX_LABEL)


class CopyArgumentsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[tuple[str, list[str], dict[str, Any]]] = []
        patches = (
            mock.patch.object(rex_driver, "_find_rex", lambda _ctx: REX_EXE),
            mock.patch.object(rex_driver, "is_wsl", lambda *_a, **_k: False),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.ctx = TerminalContext("/home", "/p", "", {})

    def runner(self, command: str, args: Any = (), **options: Any) -> RunResult:
        self.calls.append((command, list(args), options))
        return RunResult(0, "", "")

    def test_an_upload_puts_the_local_file_first_and_the_remote_path_after_a_colon(self) -> None:
        rex_driver.Rex(self.runner).copy(self.ctx, "Office Pc", "/h/rex/tmp/a.json", "x", upload=True, recursive=False, timeout_s=5)  # pyright: ignore[reportArgumentType]
        ((command, args, options),) = self.calls
        self.assertEqual(command, REX_EXE)
        self.assertEqual(args, ["--autostart=false", "-S", "Office Pc", "--timeout", "5s", "cp", "/h/rex/tmp/a.json", ":x"])
        self.assertEqual(options["timeout"], 10)

    def test_a_download_puts_the_remote_path_first_and_a_folder_copy_adds_the_recursive_flag(self) -> None:
        rex_driver.Rex(self.runner).copy(
            self.ctx, "Office Pc", "/h/pull/x", ".ide-agent-tabs/rex/to/a", upload=False, recursive=True, timeout_s=2.5
        )
        self.assertEqual(
            self.calls[0][1],
            ["--autostart=false", "-S", "Office Pc", "--timeout", "2.5s", "cp", "-r", ":.ide-agent-tabs/rex/to/a", "/h/pull/x"],
        )

    def test_the_copier_reports_a_missing_file_a_failure_and_a_timeout(self) -> None:
        answers = iter([RunResult(1, "", "Error: not found: C:\\x"), RunResult(1, "", "Error: refused"), RunResult(0, "", "")])
        copy = rex_copier(rex_driver.Rex(lambda *_a, **_k: next(answers)), self.ctx)
        args: dict[str, Any] = {"upload": False, "recursive": False, "timeout_s": 5}
        self.assertEqual(copy("h", "/l", "r", **args), CopyResult(False, True, "Error: not found: C:\\x"))
        self.assertEqual(copy("h", "/l", "r", **args), CopyResult(False, False, "Error: refused"))
        self.assertEqual(copy("h", "/l", "r", **args), CopyResult(True, False, ""))

        def hang(*_a: Any, **_k: Any) -> RunResult:
            raise TimeoutError("rex did not finish within 10 s")

        self.assertEqual(
            rex_copier(rex_driver.Rex(hang), self.ctx)("h", "/l", "r", **args), CopyResult(False, False, "rex did not finish within 10 s")
        )


class WslPathTest(unittest.TestCase):
    class Paths:
        def __init__(self, known: dict[str, str]) -> None:
            self.known = known
            self.asked: list[str] = []

        def to_windows(self, path: str) -> str | None:
            self.asked.append(path)
            return self.known.get(path)

    def setUp(self) -> None:
        patches = (
            mock.patch.object(rex_driver, "_find_rex", lambda _ctx: REX_EXE),
            mock.patch.object(rex_driver, "is_wsl", lambda *_a, **_k: True),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.calls: list[list[str]] = []
        self.ctx = TerminalContext("/home/me/.ide-agent-tabs", "/p", "", {})

    def runner(self, command: str, args: Any = (), **options: Any) -> RunResult:
        self.calls.append(list(args))
        return RunResult(0, "", "")

    def test_the_local_folder_goes_through_wslpath_and_the_file_name_joins_it(self) -> None:
        paths = self.Paths({"/home/me/.ide-agent-tabs/rex/tmp": r"\\wsl.localhost\Ubuntu\home\me\.ide-agent-tabs\rex\tmp"})
        rex = rex_driver.Rex(self.runner, paths)  # pyright: ignore[reportArgumentType]
        rex.copy(self.ctx, "Office Pc", "/home/me/.ide-agent-tabs/rex/tmp/a.json", "in/a.json", upload=True, recursive=False, timeout_s=5)
        self.assertEqual(self.calls[0][-2], ntpath.join(r"\\wsl.localhost\Ubuntu\home\me\.ide-agent-tabs\rex\tmp", "a.json"))
        self.assertEqual(self.calls[0][-1], ":in/a.json")

    def test_a_folder_destination_is_translated_through_its_parent(self) -> None:
        paths = self.Paths({"/home/me/.ide-agent-tabs/rex/pull": r"\\wsl.localhost\Ubuntu\pull"})
        rex = rex_driver.Rex(self.runner, paths)  # pyright: ignore[reportArgumentType]
        rex.copy(self.ctx, "Office Pc", "/home/me/.ide-agent-tabs/rex/pull/office-pc", "to/a", upload=False, recursive=True, timeout_s=5)
        self.assertEqual(self.calls[0][-2:], [":to/a", r"\\wsl.localhost\Ubuntu\pull\office-pc"])
        self.assertEqual(paths.asked, ["/home/me/.ide-agent-tabs/rex/pull"])

    def test_a_path_that_wslpath_cannot_translate_fails_without_running_rex(self) -> None:
        rex = rex_driver.Rex(self.runner, self.Paths({}))  # pyright: ignore[reportArgumentType]
        with self.assertRaisesRegex(RuntimeError, "cannot turn /home/me/x into a Windows path"):
            rex.copy(self.ctx, "h", "/home/me/x/a.json", "in/a.json", upload=True, recursive=False, timeout_s=5)
        self.assertEqual(self.calls, [])
        copy = rex_copier(rex, self.ctx)
        result = copy("h", "/home/me/x/a.json", "in/a.json", upload=True, recursive=False, timeout_s=5)
        self.assertEqual((result.ok, "Windows path" in result.detail), (False, True))


class PullCase(TransportCase):
    def setUp(self) -> None:
        super().setUp()
        self.rex_b.enable()
        self.delivered: list[tuple[str, dict[str, Any]]] = []
        self.logs: list[str] = []
        self.fail_dispatch: Exception | None = None
        self.refuse: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        self.attempts: list[str] = []
        self.notices: list[tuple[str, str, str]] = []
        self.loop = self.make_loop()
        self.rex_link.mark_active(REX_LABEL)
        self.count = 0

    def dispatch(self, peer: str, request: dict[str, Any]) -> dict[str, Any]:
        self.attempts.append(request["id"])
        if self.fail_dispatch is not None:
            raise self.fail_dispatch
        if self.refuse is not None:
            return self.refuse(request)
        self.delivered.append((peer, request))
        return wire.ok_reply(request["id"], {"id": "m-0123456789abcdef"})

    def notify(self, label: str, request: dict[str, Any], reason: str) -> bool:
        self.notices.append((label, request["id"], reason))
        return True

    def make_loop(self) -> PullLoop:
        return PullLoop(self.rex_link, lambda: configured_hosts(self.home), self.dispatch, self.logs.append, self.notify)

    def message(self, text: str = "hi") -> str:
        self.count += 1
        request = {"id": f"{self.count:032x}", "op": "send", "body": {"to": "tab-a", "text": text, "from": {"id": "tab-b", "name": "work"}}}
        return self.rex_b.put_message(self.me, request, self.clock.at + self.count)

    def pulls(self) -> int:
        return len([c for c in self.rex_b.calls if "-r" in c[1]])

    def acked(self) -> list[str]:
        with open(self.rex_b.path("ack", f"{self.me}.json"), encoding="utf-8") as f:
            return rexlink.decode_ack(f.read())

    def seen(self) -> list[str]:
        with open(os.path.join(self.home, "rex", "seen", f"{REX_NAME}.json"), encoding="utf-8") as f:
            return json.load(f)


class PullTest(PullCase):
    def test_a_message_goes_to_the_dispatcher_as_the_rex_peer_of_the_normalized_label_and_is_acknowledged(self) -> None:
        name = self.message("hello")
        self.loop.tick()
        ((peer, request),) = self.delivered
        self.assertEqual(peer, f"rex:{REX_NAME}")
        self.assertEqual(
            (request["op"], request["body"]["text"], request["body"]["from"]), ("send", "hello", {"id": "tab-b", "name": "work"})
        )
        self.assertEqual(self.acked(), [name])
        self.assertEqual(self.seen(), [name])

    def test_the_copy_asks_for_the_folder_of_this_machine_in_the_inbox(self) -> None:
        self.loop.tick()
        ((host, args),) = self.rex_b.calls
        self.assertEqual((host, args[:2], self.rex_b.timeouts), (REX_LABEL, ["cp", "-r"], ["5s"]))
        self.assertEqual(args[2], f":.ide-agent-tabs/rex/to/{self.me}")

    def test_a_host_nobody_uses_is_not_pulled(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        self.message()
        self.loop.tick()
        self.assertEqual((self.rex_b.calls, self.delivered), ([], []))

    def test_a_host_outside_rex_hosts_is_not_pulled(self) -> None:
        self.configure_rex()
        self.message()
        self.loop.tick()
        self.assertEqual(self.rex_b.calls, [])

    def test_an_open_link_tab_keeps_the_host_active_without_a_recent_request(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        TabStore(self.home).add(
            {"id": REMOTE_ID, "terminal": "rex", "agent": "claude", "path": "/w", "createdAt": 1, "rexHost": REX_LABEL, "rexLink": True}
        )
        self.message()
        self.loop.tick()
        self.assertEqual(len(self.delivered), 1)

    def test_a_direct_route_tab_does_not_make_the_host_active(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        TabStore(self.home).add({"id": REMOTE_ID, "terminal": "rex", "agent": "claude", "path": "/w", "createdAt": 1, "rexHost": REX_LABEL})
        self.loop.tick()
        self.assertEqual(self.rex_b.calls, [])

    def test_a_host_with_a_no_inbox_memory_is_not_pulled(self) -> None:
        with self.assertRaises(NoInbox):
            self.ask()
        calls = len(self.rex_b.calls)
        self.rex_link.mark_active(REX_LABEL)
        self.clock.at += 100_000
        self.loop.tick()
        self.assertEqual(len(self.rex_b.calls), calls)

    def test_a_pull_waits_three_seconds_while_there_is_news_and_fifteen_after_two_quiet_minutes(self) -> None:
        self.loop.tick()
        self.assertEqual(self.pulls(), 1)
        self.clock.at += FAST_PULL_MS - 1
        self.loop.tick()
        self.assertEqual(self.pulls(), 1)
        self.clock.at += 1
        self.loop.tick()
        self.assertEqual(self.pulls(), 2)
        self.clock.at += QUIET_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), 3)
        self.clock.at += SLOW_PULL_MS - 1
        self.loop.tick()
        self.assertEqual(self.pulls(), 3)
        self.clock.at += 1
        self.loop.tick()
        self.assertEqual(self.pulls(), 4)

    def test_a_message_brings_back_the_short_wait(self) -> None:
        self.loop.tick()
        self.clock.at += QUIET_MS + 1
        self.loop.tick()
        self.clock.at += SLOW_PULL_MS
        self.message()
        self.loop.tick()
        self.assertEqual(len(self.delivered), 1)
        before = self.pulls()
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), before + 1)

    def test_a_request_to_the_host_brings_back_the_short_wait(self) -> None:
        self.loop.tick()
        self.clock.at += QUIET_MS + 1
        self.loop.tick()
        self.rex_b.responder = reply_ok({"sessions": []})
        self.clock.at += 60_000
        self.ask()
        before = self.pulls()
        self.clock.at += SLOW_PULL_MS
        self.loop.tick()
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), before + 2)

    def test_a_message_is_processed_once_when_the_other_machine_keeps_the_file(self) -> None:
        name = self.message()
        for _ in range(3):
            self.loop.tick()
            self.clock.at += FAST_PULL_MS
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.acked(), [name])
        self.assertEqual(self.pulls(), 3)

    def test_an_ack_that_was_lost_is_written_again_for_a_file_that_is_still_there(self) -> None:
        name = self.message()
        self.loop.tick()
        os.remove(self.rex_b.path("ack", f"{self.me}.json"))
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual(self.acked(), [name])
        self.assertEqual(len(self.delivered), 1)

    def test_the_seen_names_survive_a_restart(self) -> None:
        self.message()
        self.loop.tick()
        self.loop = self.make_loop()
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual(len(self.delivered), 1)

    def test_messages_go_to_the_dispatcher_in_time_order_and_the_ack_names_them_all(self) -> None:
        names = [self.message(str(n)) for n in range(3)]
        self.loop.tick()
        self.assertEqual([r["body"]["text"] for _p, r in self.delivered], ["0", "1", "2"])
        self.assertEqual(self.acked(), names)

    def test_only_the_last_five_hundred_names_are_kept(self) -> None:
        names = [self.message(str(n)) for n in range(SEEN_LIMIT + 2)]
        self.loop.tick()
        self.assertEqual(self.seen(), names[-SEEN_LIMIT:])
        self.assertEqual(len(self.delivered), SEEN_LIMIT + 2)

    def test_a_file_that_is_no_valid_message_is_dropped_and_acknowledged_and_the_rest_goes_on(self) -> None:
        folder = self.rex_b.path("to", self.me)
        os.makedirs(folder)
        bad = f"{self.clock.at:013d}-{'0' * 32}.json"
        with open(os.path.join(folder, bad), "w", encoding="utf-8") as f:
            f.write("not json")
        with open(os.path.join(folder, "notes.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        good = self.message()
        self.loop.tick()
        self.assertEqual([r["body"]["text"] for _p, r in self.delivered], ["hi"])
        self.assertEqual(sorted(self.acked()), sorted([bad, good]))
        self.assertTrue(any("invalid message" in line for line in self.logs))

    def test_a_temporary_refusal_stays_queued_and_later_messages_to_the_same_recipient_wait(self) -> None:
        self.message("one")
        self.message("two")
        self.refuse = lambda request: {**wire.refused_reply(request["id"]), "retry": True}
        self.loop.tick()
        self.assertEqual(len(self.attempts), 1)
        self.assertFalse(os.path.exists(self.rex_b.path("ack", f"{self.me}.json")))
        self.assertEqual(self.notices, [])
        self.refuse = None
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual([request["body"]["text"] for _, request in self.delivered], ["one", "two"])
        self.assertEqual(len(self.acked()), 2)

    def test_a_permanent_refusal_is_acknowledged_and_the_sender_is_told_it_was_not_delivered(self) -> None:
        self.message("bad")
        self.refuse = lambda request: wire.refused_reply(request["id"])
        self.loop.tick()
        self.assertEqual(len(self.acked()), 1)
        self.assertEqual(self.notices, [(REX_LABEL, self.attempts[0], "refused")])

    def test_a_waiting_message_keeps_an_idle_host_pulled_until_it_becomes_not_delivered(self) -> None:
        self.message("late")
        self.refuse = lambda request: {**wire.refused_reply(request["id"]), "retry": True}
        self.loop.tick()
        start = self.clock.at
        while self.clock.at - start < NOT_DELIVERED_AFTER_MS + SLOW_PULL_MS:
            self.clock.at += SLOW_PULL_MS
            self.loop.tick()
        self.assertGreater(self.clock.at - start, ACTIVE_MS)
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(len(self.acked()), 1)

    def test_a_restart_keeps_an_idle_host_pulled_until_its_waiting_message_becomes_not_delivered(self) -> None:
        self.message("late")
        self.refuse = lambda request: {**wire.refused_reply(request["id"]), "retry": True}
        self.loop.tick()
        self.clock.at += ACTIVE_MS + 1
        restarted = self.make_loop()
        start = self.clock.at
        while self.clock.at - start < NOT_DELIVERED_AFTER_MS + SLOW_PULL_MS:
            self.clock.at += SLOW_PULL_MS
            restarted.tick()
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(len(self.acked()), 1)

    def test_a_message_still_waiting_long_after_its_hour_is_reported_once_the_host_answers_again(self) -> None:
        self.message("late")
        self.refuse = lambda request: {**wire.refused_reply(request["id"]), "retry": True}
        self.loop.tick()
        self.clock.at += NOT_DELIVERED_AFTER_MS + 2 * ACTIVE_MS
        self.loop.tick()
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(len(self.acked()), 1)
        before = self.pulls()
        for _ in range(3):
            self.clock.at += SLOW_PULL_MS
            self.loop.tick()
        self.assertEqual(self.pulls(), before)

    def test_a_host_that_stays_away_is_pulled_for_a_day_after_the_waiting_message_and_no_longer(self) -> None:
        self.message("late")
        self.refuse = lambda request: {**wire.refused_reply(request["id"]), "retry": True}
        self.loop.tick()
        self.rex_b.down = True
        self.clock.at += 23 * 60 * 60 * 1000
        before = self.pulls()
        self.loop.tick()
        self.assertEqual(self.pulls(), before + 1)
        self.clock.at += 60 * 60 * 1000 + SLOW_PULL_MS
        before = self.pulls()
        for _ in range(3):
            self.loop.tick()
            self.clock.at += FAILED_PULL_MS
        self.assertEqual(self.pulls(), before)

    def test_a_temporary_refusal_becomes_not_delivered_after_one_hour(self) -> None:
        self.message("late")
        self.refuse = lambda request: {**wire.refused_reply(request["id"]), "retry": True}
        self.loop.tick()
        self.assertEqual(self.notices, [])
        self.clock.at += NOT_DELIVERED_AFTER_MS + 1_000
        self.rex_link.mark_active(REX_LABEL)
        self.loop.tick()
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(len(self.acked()), 1)

    def test_a_refused_not_delivered_notice_is_never_answered_with_another_notice(self) -> None:
        self.rex_b.put_message(
            self.me,
            {
                "id": "m-0123456789abcdef",
                "op": "send",
                "body": {"to": "tab-a", "text": "Not delivered: x", "replyTo": "m-00000000000000aa"},
            },
            self.clock.at + 1,
        )
        self.refuse = lambda request: wire.refused_reply(request["id"])
        self.loop.tick()
        self.assertEqual((len(self.acked()), self.notices), (1, []))

    def test_a_refused_message_from_a_session_that_starts_like_a_notice_is_still_reported(self) -> None:
        self.message("Not delivered: the parcel from yesterday, please check")
        self.refuse = lambda request: wire.refused_reply(request["id"])
        self.loop.tick()
        self.assertEqual(self.notices, [(REX_LABEL, self.attempts[0], "refused")])

    def test_a_dispatch_that_raises_is_tried_again_until_it_succeeds(self) -> None:
        self.message()
        self.fail_dispatch = RuntimeError("busy")
        for _ in range(4):
            self.loop.tick()
            self.clock.at += FAST_PULL_MS
        self.assertFalse(os.path.exists(self.rex_b.path("ack", f"{self.me}.json")))
        self.fail_dispatch = None
        self.loop.tick()
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(len(self.acked()), 1)

    def test_a_dispatch_that_keeps_raising_is_reported_as_not_delivered_after_one_hour(self) -> None:
        self.message()
        self.fail_dispatch = RuntimeError("busy")
        for _ in range(5):
            self.loop.tick()
            self.clock.at += FAST_PULL_MS
        self.assertEqual(self.notices, [])
        self.clock.at += NOT_DELIVERED_AFTER_MS
        self.rex_link.mark_active(REX_LABEL)
        self.loop.tick()
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(len(self.acked()), 1)
        self.fail_dispatch = None
        self.loop.tick()
        self.assertEqual(self.delivered, [])


DAY_MS = 24 * 60 * 60 * 1000


def failing_held_writes() -> Any:
    write = rex_transport_module.write_atomically

    def fail_for_held(path: str, content: str | bytes) -> None:
        if os.path.basename(os.path.dirname(path)) == "held":
            raise OSError("the disk is full")
        write(path, content)

    return mock.patch.object(rex_transport_module, "write_atomically", fail_for_held)


class NoticeRetryTest(PullCase):
    def setUp(self) -> None:
        super().setUp()
        # Takes every request and answers none, so each notice times out.
        self.rex_b.responder = lambda _sender, _request: None

    def make_loop(self) -> PullLoop:
        tell = tell_sender_not_delivered(self.rex_link, self.logs.append)
        return PullLoop(self.rex_link, lambda: configured_hosts(self.home), self.dispatch, self.logs.append, tell)

    def message(self, text: str = "hi") -> str:
        self.count += 1
        request = {"id": f"m-{self.count:016x}", "op": "send", "body": {"to": "tab-a", "text": text, "from": {"id": "tab-b"}}}
        return self.rex_b.put_message(self.me, request, self.clock.at + self.count)

    def refuse_text(self, text: str) -> None:
        def refuse(request: dict[str, Any]) -> dict[str, Any]:
            if request["body"]["text"] == text:
                return wire.refused_reply(request["id"])
            self.delivered.append((f"rex:{REX_NAME}", request))
            return wire.ok_reply(request["id"], {"id": "m-0123456789abcdef"})

        self.refuse = refuse

    def notices_at_b(self) -> list[dict[str, Any]]:
        return [r for r in self.rex_b.requests if r["op"] == "send"]

    def run_for(self, ms: int, step: int = SLOW_PULL_MS) -> None:
        end = self.clock.at + ms
        while self.clock.at < end:
            self.clock.at += step
            self.rex_link.mark_active(REX_LABEL)
            self.loop.tick()

    def test_a_notice_that_times_out_does_not_stall_the_other_messages_of_the_host(self) -> None:
        self.refuse_text("bad")
        self.message("bad")
        self.loop.tick()
        self.message("good")
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual([r["body"]["text"] for _p, r in self.delivered], ["good"])
        self.assertFalse(self.rex_link.blocked(REX_LABEL))

    def test_a_notice_that_times_out_is_sent_again_until_the_host_takes_it(self) -> None:
        self.refuse_text("bad")
        self.message("bad")
        self.loop.tick()
        self.rex_b.responder = reply_ok({"id": "m-0123456789abcdef"})
        before = len(self.notices_at_b())
        self.run_for(20 * 60_000)
        self.assertEqual(len(self.notices_at_b()), before + 1)
        self.assertTrue(self.notices_at_b()[-1]["body"]["text"].startswith("Not delivered:"))
        self.assertEqual(len(self.attempts), 1)

    def test_a_notice_that_the_host_refuses_is_sent_again(self) -> None:
        self.refuse_text("bad")
        self.rex_b.responder = lambda _sender, request: wire.refused_reply(request["id"])
        self.message("bad")
        self.loop.tick()
        self.rex_b.responder = reply_ok({"id": "m-0123456789abcdef"})
        before = len(self.notices_at_b())
        self.run_for(20 * 60_000)
        self.assertEqual(len(self.notices_at_b()), before + 1)

    def test_a_notice_that_is_still_owed_survives_a_restart(self) -> None:
        self.refuse_text("bad")
        self.message("bad")
        self.loop.tick()
        self.clock.at += ACTIVE_MS + 1
        self.rex_b.responder = reply_ok({"id": "m-0123456789abcdef"})
        before = len(self.notices_at_b())
        self.loop = self.make_loop()
        self.loop.tick()
        self.assertEqual(len(self.notices_at_b()), before + 1)
        self.assertEqual(len(self.attempts), 1)

    def test_every_retry_of_a_notice_is_the_same_request_so_the_host_stores_it_once(self) -> None:
        self.refuse_text("bad")
        self.message("bad")
        self.loop.tick()
        self.run_for(10 * 60_000)
        self.assertGreater(len(self.notices_at_b()), 1)
        self.assertEqual(len({r["id"] for r in self.notices_at_b()}), 1)
        self.assertRegex(self.notices_at_b()[0]["id"], r"^m-[0-9a-f]{16}$")
        self.assertEqual(len({json.dumps(r, sort_keys=True) for r in self.notices_at_b()}), 1)

    def test_one_failed_notice_ends_the_notices_of_that_pull(self) -> None:
        self.refuse = lambda request: wire.refused_reply(request["id"])
        for n in range(3):
            self.message(str(n))
        self.loop.tick()
        self.assertEqual(len(self.notices_at_b()), 1)
        self.run_for(10 * 60_000)
        self.assertEqual(len({r["body"]["replyTo"] for r in self.notices_at_b()}), 3)

    def test_a_notice_whose_reply_was_lost_is_stored_once_on_the_other_machine(self) -> None:
        b_home = temp_home(self, "iat-b-")
        with open(os.path.join(b_home, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"rexInbox": True}, f)
        write_presence(b_home, "tab-b")
        other = NetDispatcher(b_home, FakeService, self.clock, self.logs.append, claude_help=lambda: HELP, alive=lambda _pid: True)
        self.addCleanup(lambda: other._store and other._store.close())
        rex_inbox.assign_label(b_home, self.me, "a-machine")
        lost: list[str] = []

        def answer(sender: str, request: dict[str, Any]) -> dict[str, Any] | None:
            reply = other.handle("rex:" + sender, request)
            if lost:
                return reply
            lost.append(request["id"])
            return None

        self.rex_b.responder = answer
        self.refuse_text("bad")
        self.message("bad")
        self.loop.tick()
        self.run_for(10 * 60_000)
        self.assertEqual(len(self.notices_at_b()), 2)
        self.assertEqual(len(mail_to(b_home, "tab-b")), 1)

    def test_a_notice_that_cannot_be_recorded_leaves_the_message_on_the_other_machine(self) -> None:
        self.refuse_text("bad")
        self.message("bad")
        with failing_held_writes():
            for _ in range(2):
                with contextlib.suppress(OSError):
                    self.loop.tick()
                self.clock.at += FAST_PULL_MS
        self.assertFalse(os.path.exists(self.rex_b.path("ack", f"{self.me}.json")))
        self.loop.tick()
        self.assertEqual(len(self.acked()), 1)
        before = len(self.notices_at_b())
        self.loop = self.make_loop()
        self.clock.at += SLOW_PULL_MS
        self.loop.tick()
        self.assertEqual(len(self.notices_at_b()), before + 1)

    def test_an_owed_notice_is_dropped_a_day_after_its_message_was_sent(self) -> None:
        self.refuse_text("bad")
        self.message("bad")
        self.loop.tick()
        self.clock.at += DAY_MS + 1
        before = (len(self.notices_at_b()), self.pulls())
        for _ in range(3):
            self.loop.tick()
            self.clock.at += SLOW_PULL_MS
        self.assertEqual((len(self.notices_at_b()), self.pulls()), before)


class GuestPullCase(PullCase):
    """This machine is a Windows host with linked WSL guests, and its own dispatcher takes the pulled messages."""

    GUESTS = ("wsl-u",)
    SESSION = "a" * 16

    def setUp(self) -> None:
        super().setUp()
        self.guest_homes: dict[str, str] = {}
        self.guests: dict[str, NetDispatcher] = {}
        self.host = self.make_dispatcher(self.home)
        self.hub = LinkHub(self.home, self.host.handle, self.logs.append)
        patch = mock.patch.object(dispatch_module.link, "hub_for", lambda home: self.hub if home == self.home else None)
        patch.start()
        self.addCleanup(patch.stop)
        for label in self.GUESTS:
            home = temp_home(self, "iat-guest-")
            write_config(home, network="lan", bind="192.168.1.10")
            with open(os.path.join(home, "config.json"), encoding="utf-8") as f:
                config = json.load(f)
            config["rexHosts"] = [REX_LABEL]
            with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
                json.dump(config, f)
            self.guest_homes[label] = home
            self.guests[label] = self.make_dispatcher(home)
            self.link(label)
        self.loop = self.make_loop()

    def make_dispatcher(self, home: str) -> NetDispatcher:
        dispatcher = NetDispatcher(home, FakeService, self.clock, self.logs.append, claude_help=lambda: HELP, alive=lambda _pid: True)
        self.addCleanup(lambda: dispatcher._store and dispatcher._store.close())
        return dispatcher

    def make_loop(self) -> PullLoop:
        dispatch = self.host.handle if hasattr(self, "host") else self.dispatch
        return PullLoop(self.rex_link, lambda: configured_hosts(self.home), dispatch, self.logs.append, self.notify)

    def link(self, label: str) -> None:
        reply = self.hub.handle({"op": "hello", "guest": label, "session": self.SESSION, "version": "x", "link": LINK_VERSION})
        self.assertEqual(reply.get("ok"), True, reply)

    def unlink(self, label: str) -> None:
        self.hub.handle({"op": "bye", "guest": label, "session": self.SESSION})

    def pull_while_the_guest_serves(self, label: str = "wsl-u", vanish: bool = False) -> None:
        def serve() -> None:
            got = self.hub.handle({"op": "poll", "guest": label, "session": self.SESSION, "wait": 10})
            for call in got.get("requests", []):
                reply = self.guests[label].handle(call["peer"], call["request"])
                if vanish:
                    self.unlink(label)
                else:
                    self.hub.handle({"op": "reply", "guest": label, "session": self.SESSION, "id": call["id"], "reply": reply})

        thread = threading.Thread(target=serve)
        thread.start()
        self.loop.tick()
        thread.join(20)
        self.assertFalse(thread.is_alive())

    def guest_message(self, text: str = "hi") -> str:
        self.count += 1
        request = {"id": f"m-{self.count:016x}", "op": "send", "body": {"to": "guest-1", "text": text, "from": {"id": "tab-b"}}}
        return self.rex_b.put_message(self.me, request, self.clock.at + self.count)

    def guest_mail(self, label: str = "wsl-u") -> list[str]:
        return [m["text"] for m in mail_to(self.guest_homes[label], "guest-1")]

    def acknowledged(self) -> bool:
        return os.path.exists(self.rex_b.path("ack", f"{self.me}.json"))

    def pass_time(self, ms: int = SLOW_PULL_MS) -> None:
        self.clock.at += ms
        self.rex_link.mark_active(REX_LABEL)


class GuestRefusalTest(GuestPullCase):
    def test_a_guest_with_a_full_unread_box_keeps_the_message_queued(self) -> None:
        home = self.guest_homes["wsl-u"]
        write_presence(home, "guest-1")
        for n in range(MAX_UNREAD):
            send_message(home, {"from": {"id": f"s{n}", "agent": "x", "path": ""}, "to": "guest-1", "text": str(n)})
        self.guest_message("waits")
        self.pull_while_the_guest_serves()
        self.assertEqual((self.notices, self.acknowledged()), ([], False))
        query(home, lambda db: db.run("UPDATE messages SET state = 'read'"))
        self.pass_time()
        self.pull_while_the_guest_serves()
        self.assertEqual((self.guest_mail()[-1], self.notices, self.acknowledged()), ("waits", [], True))


class TwoGuestRefusalTest(GuestPullCase):
    GUESTS = ("wsl-a", "wsl-b")

    def test_a_guest_that_asks_to_retry_outweighs_a_guest_that_has_no_such_session(self) -> None:
        home = self.guest_homes["wsl-a"]
        write_presence(home, "guest-1")
        for n in range(MAX_UNREAD):
            send_message(home, {"from": {"id": f"s{n}", "agent": "x", "path": ""}, "to": "guest-1", "text": str(n)})
        self.guest_message()

        def serve(label: str) -> None:
            got = self.hub.handle({"op": "poll", "guest": label, "session": self.SESSION, "wait": 10})
            for call in got.get("requests", []):
                reply = self.guests[label].handle(call["peer"], call["request"])
                self.hub.handle({"op": "reply", "guest": label, "session": self.SESSION, "id": call["id"], "reply": reply})

        threads = [threading.Thread(target=serve, args=(label,)) for label in self.GUESTS]
        for thread in threads:
            thread.start()
        self.loop.tick()
        for thread in threads:
            thread.join(20)
        self.assertEqual((self.notices, self.acknowledged()), ([], False))


class UnconfirmedGuestTest(GuestPullCase):
    def setUp(self) -> None:
        super().setUp()
        write_presence(self.guest_homes["wsl-u"], "guest-1")

    def deliver_and_vanish(self) -> None:
        self.guest_message("sent once")
        self.pull_while_the_guest_serves(vanish=True)
        self.assertEqual(self.guest_mail(), ["sent once"])
        self.pass_time()
        self.loop.tick()

    def test_a_delivery_nobody_confirmed_waits_while_the_guest_is_away(self) -> None:
        self.deliver_and_vanish()
        self.assertEqual((self.notices, self.acknowledged()), ([], False))

    def test_after_the_hour_the_delivery_is_reported_as_unconfirmed(self) -> None:
        self.deliver_and_vanish()
        self.pass_time(NOT_DELIVERED_AFTER_MS)
        self.loop.tick()
        self.assertEqual([reason for _label, _id, reason in self.notices], ["unconfirmed"])
        self.assertTrue(self.acknowledged())

    def test_a_restart_remembers_that_the_delivery_was_not_confirmed(self) -> None:
        self.deliver_and_vanish()
        self.loop = self.make_loop()
        self.pass_time()
        self.loop.tick()
        self.assertEqual((self.notices, self.acknowledged()), ([], False))
        self.pass_time(NOT_DELIVERED_AFTER_MS)
        self.loop.tick()
        self.assertEqual([reason for _label, _id, reason in self.notices], ["unconfirmed"])

    def test_a_guest_that_comes_back_confirms_the_delivery_without_a_second_copy(self) -> None:
        self.deliver_and_vanish()
        self.link("wsl-u")
        self.pass_time()
        self.pull_while_the_guest_serves()
        self.assertEqual((self.guest_mail(), self.notices, self.acknowledged()), (["sent once"], [], True))

    def test_an_unconfirmed_mark_that_cannot_be_written_is_written_on_the_next_pull(self) -> None:
        self.guest_message("sent once")
        with failing_held_writes(), contextlib.suppress(OSError):
            self.pull_while_the_guest_serves(vanish=True)
        self.pass_time()
        self.loop.tick()
        self.loop = self.make_loop()
        self.pass_time()
        self.loop.tick()
        self.assertEqual((self.notices, self.acknowledged()), ([], False))

    def test_the_dispatcher_marks_the_refusal_of_an_unanswered_guest_as_unconfirmed(self) -> None:
        self.guest_message("sent once")
        replies: list[dict[str, Any]] = []
        handle = self.host.handle

        def record(peer: str, request: object) -> dict[str, Any]:
            replies.append(handle(peer, request))
            return replies[-1]

        self.loop = PullLoop(self.rex_link, lambda: configured_hosts(self.home), record, self.logs.append, self.notify)
        self.pull_while_the_guest_serves(vanish=True)
        self.assertEqual([(r["ok"], r.get("retry"), r.get("unconfirmed")) for r in replies], [(False, True, True)])

    def test_a_guest_that_never_took_the_request_leaves_it_not_delivered(self) -> None:
        self.unlink("wsl-u")
        self.guest_message()
        self.loop.tick()
        self.assertEqual([reason for _label, _id, reason in self.notices], ["refused"])


class AwayTest(PullCase):
    def test_a_folder_that_does_not_exist_is_normal_and_logs_nothing(self) -> None:
        self.loop.tick()
        self.assertEqual((self.logs, self.delivered), ([], []))
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), 2)

    def test_a_host_that_is_away_is_tried_again_later_and_logged_once(self) -> None:
        self.message()
        self.rex_b.down = True
        self.loop.tick()
        self.assertEqual(self.delivered, [])
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), 1)
        self.clock.at += FAILED_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), 2)
        self.assertEqual(len([line for line in self.logs if "cannot copy messages" in line]), 1)
        self.rex_b.down = False
        self.clock.at += FAILED_PULL_MS
        self.loop.tick()
        self.assertEqual(len(self.delivered), 1)

    def test_an_ack_that_cannot_be_written_is_logged_and_the_message_is_not_delivered_twice(self) -> None:
        name = self.message()
        os.rmdir(self.rex_b.path("ack"))
        self.loop.tick()
        self.assertEqual(len(self.delivered), 1)
        self.assertTrue(any("cannot acknowledge" in line for line in self.logs))
        os.makedirs(self.rex_b.path("ack"))
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual((len(self.delivered), self.acked()), (1, [name]))

    def test_the_pull_folder_is_cleared_after_each_pull(self) -> None:
        self.message()
        self.loop.tick()
        self.assertFalse(os.path.exists(os.path.join(self.home, "rex", "pull", REX_NAME)))


class NotDeliveredTest(unittest.TestCase):
    def test_the_notice_goes_to_the_sender_session_with_the_original_id_over_the_same_route_as_a_send(self) -> None:
        request = {"id": "m-0123456789abcdef", "op": "send", "body": {"to": "tab-a", "text": "hi", "from": {"id": "tab-b"}}}
        transport = mock.Mock()
        transport.request.return_value = {"ok": True}
        tell_sender_not_delivered(transport, lambda _line: None)(REX_LABEL, request, "rate-limit")
        ((label, op, body), options) = transport.request.call_args
        self.assertEqual(transport.request.call_count, 1)
        self.assertEqual(
            (label, op, body),
            (
                REX_LABEL,
                "send",
                {
                    "to": "tab-b",
                    "text": "Not delivered: message m-0123456789abcdef to tab-a was refused (rate-limit).",
                    "replyTo": "m-0123456789abcdef",
                },
            ),
        )
        self.assertEqual(sorted(options), ["remember_timeout", "request_id"])
        self.assertIs(options["remember_timeout"], False)
        self.assertRegex(options["request_id"], r"^m-[0-9a-f]{16}$")

    def test_an_unconfirmed_delivery_never_claims_that_the_message_was_not_delivered(self) -> None:
        request = {"id": "m-0123456789abcdef", "op": "send", "body": {"to": "tab-a", "from": {"id": "tab-b"}}}
        transport = mock.Mock()
        transport.request.return_value = {"ok": True}
        tell_sender_not_delivered(transport, lambda _line: None)(REX_LABEL, request, "unconfirmed")
        text = transport.request.call_args.args[2]["text"]
        self.assertTrue(text.startswith("Delivery unconfirmed: message m-0123456789abcdef to tab-a"), text)
        self.assertNotIn("Not delivered", text)

    def test_a_notice_that_cannot_be_sent_is_logged_and_does_not_raise(self) -> None:
        request = {"id": "m-0123456789abcdef", "op": "send", "body": {"to": "tab-a", "text": "hi", "from": {"id": "tab-b"}}}
        transport = mock.Mock()
        transport.request.side_effect = RuntimeError("no inbox")
        logs: list[str] = []
        self.assertIs(tell_sender_not_delivered(transport, logs.append)(REX_LABEL, request, "refused"), False)
        self.assertEqual(len(logs), 1)


class StartTest(TransportCase):
    def test_a_thread_starts_while_rex_hosts_is_empty_so_a_host_added_later_is_pulled(self) -> None:
        self.configure_rex()
        stop = threading.Event()
        stop.set()
        thread = start_pull_loop(self.home, stop, lambda _p, _r: {}, lambda _t: None)
        assert thread is not None
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_a_thread_starts_for_rex_hosts_and_ends_when_the_event_is_set(self) -> None:
        stop = threading.Event()
        stop.set()
        thread = start_pull_loop(self.home, stop, lambda _p, _r: {}, lambda _t: None)
        assert thread is not None
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_a_server_that_a_peer_machine_started_runs_no_pull_loop(self) -> None:
        logs: list[str] = []
        with mock.patch("ide_agent_tabs.net.rex_inbox.started_by_peer", lambda _home: True):
            self.assertIsNone(start_pull_loop(self.home, threading.Event(), lambda _p, _r: {}, logs.append))
        self.assertEqual(logs, ["rex link: not started, because a peer machine started this server"])

    def test_the_peer_of_a_rex_host_is_named_by_its_normalized_label(self) -> None:
        self.assertEqual(host_label_for_peer(self.home, f"rex:{REX_NAME}"), REX_NAME)
        self.assertIsNone(host_label_for_peer(self.home, "rex:dev-box"))
        self.assertIsNone(host_label_for_peer(self.home, REX_NAME))
        self.configure_rex()
        self.assertIsNone(host_label_for_peer(self.home, f"rex:{REX_NAME}"))

    def test_configured_hosts_reads_config_json(self) -> None:
        self.assertEqual(configured_hosts(self.home), (REX_LABEL,))
        self.configure_rex()
        self.assertEqual(configured_hosts(self.home), ())


if __name__ == "__main__":
    unittest.main()
