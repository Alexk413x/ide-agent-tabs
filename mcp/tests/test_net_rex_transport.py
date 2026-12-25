from __future__ import annotations

import json
import ntpath
import os
import threading
import unittest
from typing import Any
from unittest import mock

from ide_agent_tabs.net import rex_transport as rex_transport_module
from ide_agent_tabs.net import rexlink, wire
from ide_agent_tabs.net.audit import audit_path
from ide_agent_tabs.net.client import NetClientError
from ide_agent_tabs.net.rex_transport import (
    ACTIVE_MS,
    FAILED_PULL_MS,
    FAST_PULL_MS,
    IDLE_PULL_MS,
    NO_INBOX_MS,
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
)
from ide_agent_tabs.processes import RunResult
from ide_agent_tabs.tab_store import TabStore
from ide_agent_tabs.terminals import rex as rex_driver
from ide_agent_tabs.terminals.driver import TerminalContext
from outbound_support import REX_EXE, REX_LABEL, REX_NAME, RexNetCase, reply_ok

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
        self.loop = self.make_loop()
        self.rex_link.mark_active(REX_LABEL)
        self.count = 0

    def dispatch(self, peer: str, request: dict[str, Any]) -> dict[str, Any]:
        if self.fail_dispatch is not None:
            raise self.fail_dispatch
        self.delivered.append((peer, request))
        return wire.ok_reply(request["id"], {"id": "m-0123456789abcdef"})

    def make_loop(self) -> PullLoop:
        return PullLoop(self.rex_link, lambda: configured_hosts(self.home), self.dispatch, self.logs.append)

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

    def test_an_idle_host_is_pulled_once_a_minute_and_stays_idle(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        self.loop.tick()
        self.message()
        self.clock.at += IDLE_PULL_MS - 1
        self.loop.tick()
        self.assertEqual((self.pulls(), self.delivered), (1, []))
        self.clock.at += 1
        self.loop.tick()
        self.assertEqual((self.pulls(), len(self.delivered)), (2, 1))
        self.assertFalse(self.rex_link.is_active(REX_LABEL))

    def test_mail_from_an_idle_host_brings_back_the_short_wait(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        self.message()
        self.loop.tick()
        self.clock.at += FAST_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), 2)

    def test_a_request_to_an_idle_host_is_followed_by_a_pull_at_once(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        self.loop.tick()
        self.clock.at += 1_000
        self.rex_link.mark_active(REX_LABEL)
        self.message()
        self.loop.tick()
        self.assertEqual((self.pulls(), len(self.delivered)), (2, 1))

    def test_a_host_that_never_answered_is_not_pulled(self) -> None:
        self.configure_rex("Other Pc")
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
        self.clock.at += SLOW_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), 1)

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

    def test_a_dispatch_that_raises_is_tried_again_and_dropped_after_five_failures(self) -> None:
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

    def test_a_dispatch_that_keeps_raising_gives_up_on_the_message(self) -> None:
        self.message()
        self.fail_dispatch = RuntimeError("busy")
        for _ in range(5):
            self.loop.tick()
            self.clock.at += FAST_PULL_MS
        self.assertEqual(len(self.acked()), 1)
        self.fail_dispatch = None
        self.loop.tick()
        self.assertEqual(self.delivered, [])


class NoticeCase(PullCase):
    """The dispatcher refuses every message for a session named gone, and B takes the notices in its inbox."""

    def setUp(self) -> None:
        super().setUp()
        self.why = "delivery-failed"
        self.rex_b.responder = reply_ok({"id": "m-0123456789abcdef"})

    def dispatch(self, peer: str, request: dict[str, Any]) -> dict[str, Any]:
        if request["body"]["to"] != "gone":
            return super().dispatch(peer, request)
        return {**wire.refused_reply(request["id"]), "why": self.why}

    def refused(self, sender: str | None = "tab-b") -> str:
        self.count += 1
        rid = f"m-{self.count:016x}"
        body: dict[str, Any] = {"to": "gone", "text": "hi"}
        if sender is not None:
            body["from"] = {"id": sender}
        self.rex_b.put_message(self.me, {"id": rid, "op": "send", "body": body}, self.clock.at + self.count)
        return rid

    def notices(self) -> list[dict[str, Any]]:
        return [r for r in self.rex_b.requests if r["op"] == "send"]

    def run_for(self, ms: int, step: int = FAST_PULL_MS) -> None:
        end = self.clock.at + ms
        while self.clock.at < end:
            self.clock.at += step
            self.loop.tick()

    def keep_active_for(self, ms: int) -> None:
        end = self.clock.at + ms
        while self.clock.at < end:
            self.clock.at += SLOW_PULL_MS
            self.rex_link.mark_active(REX_LABEL)
            self.loop.tick()

    def told(self) -> set[str]:
        return {line.split(" message ")[1].split(" ")[0] for n in self.notices() for line in n["body"]["text"].splitlines()}

    def dropped(self) -> list[str]:
        with open(audit_path(self.home), encoding="utf-8") as f:
            return [r["id"] for r in map(json.loads, f) if r["reason"] == "notice-dropped"]


class NoticeTest(NoticeCase):
    def test_a_refused_message_is_acknowledged_and_its_sender_is_told_once_with_the_reason(self) -> None:
        rid = self.refused()
        self.loop.tick()
        self.run_for(5 * 60_000)
        (notice,) = self.notices()
        self.assertEqual(len(self.acked()), 1)
        self.assertRegex(notice["id"], r"^m-[0-9a-f]{16}$")
        self.assertEqual(
            notice["body"],
            {"to": "tab-b", "text": f"Not delivered: message {rid} to gone was refused (delivery-failed).", "replyTo": rid},
        )

    def test_a_guest_that_did_not_answer_leaves_the_delivery_unconfirmed(self) -> None:
        self.why = "guest-unanswered"
        rid = self.refused()
        self.loop.tick()
        (notice,) = self.notices()
        self.assertEqual(
            notice["body"]["text"], f"Delivery unconfirmed: message {rid} to gone may or may not have arrived. No answer came back."
        )

    def test_the_sender_on_an_idle_host_is_told_of_a_refusal(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        self.refused()
        self.loop.tick()
        self.assertEqual(len(self.notices()), 1)
        self.assertFalse(self.rex_link.is_active(REX_LABEL))

    def test_an_idle_host_is_pulled_sooner_while_a_message_waits_for_its_guest(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        self.why = "guest-away"
        self.refused()
        self.loop.tick()
        self.clock.at += SLOW_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), 2)

    def test_an_idle_host_that_goes_away_with_a_message_held_is_tried_once_a_minute(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        self.why = "guest-away"
        self.refused()
        self.loop.tick()
        self.rex_b.down = True
        self.clock.at += SLOW_PULL_MS
        self.loop.tick()
        self.assertEqual(self.pulls(), 2)
        self.clock.at += IDLE_PULL_MS - 1
        self.loop.tick()
        self.assertEqual(self.pulls(), 2)
        self.clock.at += 1
        self.loop.tick()
        self.assertEqual(self.pulls(), 3)

    def test_a_delivered_message_and_a_refused_notice_of_the_other_machine_owe_nothing(self) -> None:
        self.message()
        self.refused(sender=None)
        self.loop.tick()
        self.run_for(5 * 60_000)
        self.assertEqual(self.notices(), [])

    def test_the_notice_goes_after_the_mail_of_the_pull(self) -> None:
        self.refused()
        self.message("after")
        delivered_when_told: list[int] = []

        def answer(_sender: str, request: dict[str, Any]) -> dict[str, Any]:
            delivered_when_told.append(len(self.delivered))
            return wire.ok_reply(request["id"], {"id": "m-0123456789abcdef"})

        self.rex_b.responder = answer
        self.loop.tick()
        self.assertEqual(delivered_when_told, [1])

    def test_a_burst_of_refusals_sends_one_combined_notice_for_one_sender_each_pull(self) -> None:
        refused = [self.refused("tab-b" if n % 3 else "tab-c") for n in range(150)]
        sent: list[int] = []
        for _ in range(12):
            before = len(self.notices())
            self.loop.tick()
            sent.append(len(self.notices()) - before)
            self.clock.at += FAST_PULL_MS
        self.assertEqual(max(sent), 1)
        self.assertEqual(self.told(), set(refused))
        self.assertLessEqual(len(self.notices()), 4)
        self.assertEqual({n["body"]["to"] for n in self.notices()}, {"tab-b", "tab-c"})

    def test_a_notice_that_keeps_timing_out_is_dropped_after_five_tries_with_an_audit_line(self) -> None:
        self.rex_b.responder = lambda _sender, _request: None
        rid = self.refused()
        self.loop.tick()
        self.keep_active_for(3 * 60 * 60_000)
        self.assertEqual(len(self.notices()), 5)
        self.assertEqual(len({n["id"] for n in self.notices()}), 1)
        self.assertEqual(self.dropped(), [rid])
        self.assertFalse(self.rex_link.blocked(REX_LABEL))

    def test_a_server_that_answers_no_notice_costs_one_backed_off_wait_however_many_are_owed(self) -> None:
        self.rex_b.responder = lambda _sender, _request: None
        for n in range(100):
            self.refused(f"tab-{n}")
        self.loop.tick()
        self.keep_active_for(10 * 60_000)
        self.assertLessEqual(len(self.notices()), 4)

    def test_a_sender_that_keeps_refusing_does_not_hold_up_the_notice_of_another(self) -> None:
        def answer(_sender: str, request: dict[str, Any]) -> dict[str, Any]:
            if request["body"]["to"] == "tab-closed":
                return wire.refused_reply(request["id"])
            return wire.ok_reply(request["id"], {"id": "m-0123456789abcdef"})

        self.rex_b.responder = answer
        self.refused("tab-closed")
        self.refused("tab-open")
        self.loop.tick()
        self.run_for(2 * 60_000)
        self.assertEqual([n["body"]["to"] for n in self.notices()][:2], ["tab-closed", "tab-open"])

    def test_a_retried_notice_keeps_its_id_when_more_refusals_from_the_sender_fail_beside_it(self) -> None:
        answers = iter([False, False, False])
        self.rex_b.responder = lambda _s, r: wire.ok_reply(r["id"], {"id": r["id"]}) if next(answers, True) else None
        first = self.refused()
        self.loop.tick()
        self.clock.at += FAST_PULL_MS
        second = self.refused()
        self.keep_active_for(20 * 60_000)
        self.assertGreater(len(self.notices()), 3)
        for rid in (first, second):
            self.assertEqual(len({n["id"] for n in self.notices() if rid in n["body"]["text"]}), 1, rid)

    def test_notices_to_one_host_are_at_least_15_seconds_apart_however_many_senders_are_owed(self) -> None:
        sent_at: list[int] = []

        def answer(_sender: str, request: dict[str, Any]) -> dict[str, Any]:
            sent_at.append(self.clock.at)
            return wire.ok_reply(request["id"], {"id": "m-0123456789abcdef"})

        self.rex_b.responder = answer
        refused = [self.refused(f"tab-{n}") for n in range(40)]
        self.loop.tick()
        self.run_for(3 * 60_000, 1_000)
        self.assertGreaterEqual(min(b - a for a, b in zip(sent_at, sent_at[1:])), 15_000)
        self.run_for(10 * 60_000)
        self.assertEqual(self.told(), set(refused))

    def test_an_owed_record_that_is_a_directory_stops_no_mail_and_no_other_host(self) -> None:
        broken = os.path.join(self.home, "rex", "owed", f"{REX_NAME}.json")
        os.makedirs(broken)
        self.configure_rex(REX_LABEL, "Other Pc")
        self.rex_link.mark_active("Other Pc")
        refusals: list[str] = []
        usual = self.dispatch

        def dispatch(peer: str, request: dict[str, Any]) -> dict[str, Any]:
            if request["body"]["to"] == "gone" and peer == rexlink.peer_id(REX_NAME):
                refusals.append(request["id"])
            return usual(peer, request)

        self.dispatch = dispatch
        self.loop = self.make_loop()
        rid = self.refused()
        self.message("after")
        after = rexlink.message_name(self.clock.at + self.count, f"{self.count:032x}")
        self.loop.tick()
        from_first = [r["body"]["text"] for p, r in self.delivered if p == rexlink.peer_id(REX_NAME)]
        self.assertEqual(from_first, ["after"])
        self.assertEqual(self.seen(), [after])
        self.assertIn("Other Pc", [host for host, rest in self.rex_b.calls if "-r" in rest])
        before = self.pulls()
        self.clock.at += 1_000
        self.loop.tick()
        self.assertEqual(self.pulls(), before)
        self.run_for(60_000)
        self.assertEqual(refusals, [rid])
        os.rmdir(broken)
        self.run_for(60_000)
        self.assertIn(rid, self.told())
        self.assertEqual(refusals, [rid])

    def test_a_seen_list_that_cannot_be_written_stops_no_later_mail(self) -> None:
        write = rex_transport_module.write_atomically

        def fail_for_seen(path: str, content: str | bytes) -> None:
            if os.path.basename(os.path.dirname(path)) == "seen":
                raise PermissionError("not the owner")
            write(path, content)

        for text in ("one", "two", "three"):
            self.message(text)
        with mock.patch.object(rex_transport_module, "write_atomically", fail_for_seen):
            self.loop.tick()
            self.run_for(60_000)
        self.assertEqual([r["body"]["text"] for _p, r in self.delivered], ["one", "two", "three"])
        self.assertEqual(len(self.acked()), 3)

    def test_owed_notices_that_cannot_be_saved_before_a_send_delay_no_pull(self) -> None:
        write = rex_transport_module.write_atomically

        def fail_for_a_batch(path: str, content: str | bytes) -> None:
            if os.path.basename(os.path.dirname(path)) == "owed" and "batch" in str(content):
                raise OSError("the disk is full")
            write(path, content)

        self.refused()
        with mock.patch.object(rex_transport_module, "write_atomically", fail_for_a_batch):
            self.loop.tick()
            before = self.pulls()
            self.clock.at += SLOW_PULL_MS
            self.loop.tick()
        self.assertEqual((self.pulls() - before, self.notices()), (1, []))

    def test_a_message_delivered_after_a_crash_owes_no_notice_for_its_earlier_refusal(self) -> None:
        write = rex_transport_module.write_atomically

        class Stopped(BaseException):
            pass

        def stop_at_seen(path: str, content: str | bytes) -> None:
            if os.path.basename(os.path.dirname(path)) == "seen":
                raise Stopped
            write(path, content)

        rid = self.refused()
        with mock.patch.object(rex_transport_module, "write_atomically", stop_at_seen), self.assertRaises(Stopped):
            self.loop.tick()
        accepted: list[str] = []

        def accept(peer: str, request: dict[str, Any]) -> dict[str, Any]:
            accepted.append(request["id"])
            return wire.ok_reply(request["id"], {"id": request["id"]})

        self.dispatch = accept
        self.loop = self.make_loop()
        self.clock.at += SLOW_PULL_MS
        self.loop.tick()
        self.run_for(5 * 60_000)
        self.assertEqual((accepted, self.notices()), ([rid], []))

    def test_a_retried_notice_does_not_read_the_reply_of_the_refusal_before_it(self) -> None:
        answers: list[dict[str, Any]] = []
        late: list[tuple[str, str]] = []

        def answer(sender: str, request: dict[str, Any]) -> dict[str, Any] | None:
            answers.append(request)
            if len(answers) == 1:
                return wire.refused_reply(request["id"])
            late.append((sender, request["id"]))
            return None

        def sleep(seconds: float) -> None:
            self.clock.at += int(seconds * 1000)
            while late:
                sender, rid = late.pop()
                with open(self.rex_b.path("out", sender, f"{rid}.json"), "w", encoding="utf-8") as f:
                    f.write(rexlink.encode_reply(wire.ok_reply(rid, {"id": rid})))

        self.rex_b.responder = answer
        self.rex_link._sleep = sleep
        self.refused()
        self.loop.tick()
        self.keep_active_for(20 * 60_000)
        self.assertEqual(len(answers), 2)

    def test_a_record_of_owed_notices_that_cannot_be_read_is_not_overwritten(self) -> None:
        self.rex_b.responder = lambda _sender, _request: None
        first = self.refused()
        self.loop.tick()
        self.loop = self.make_loop()
        read = rex_transport_module.read_text_if_exists

        def fail_for_owed(path: str) -> str | None:
            if os.path.basename(os.path.dirname(path)) == "owed":
                raise PermissionError("held by another process")
            return read(path)

        self.refused()
        self.clock.at += SLOW_PULL_MS
        with mock.patch.object(rex_transport_module, "read_text_if_exists", fail_for_owed):
            self.loop.tick()
        with open(os.path.join(self.home, "rex", "owed", f"{REX_NAME}.json"), encoding="utf-8") as f:
            self.assertEqual([e["id"] for e in json.load(f).values()], [first])

    def test_an_owed_notice_leaves_the_pulls_as_they_are_without_one(self) -> None:
        def pulls_over_an_hour() -> int:
            before = self.pulls()
            self.loop.tick()
            self.run_for(60 * 60_000)
            return self.pulls() - before

        self.message()
        usual = pulls_over_an_hour()
        # An unanswered notice costs its 8 s wait, five times at most, so up to that many pulls fit no longer in the hour.
        for responder, lost in (
            (lambda _s, _r: None, 5),
            (lambda _s, r: wire.refused_reply(r["id"]), 0),
            (reply_ok({"id": "m-0123456789abcdef"}), 0),
        ):
            self.rex_b.responder = responder
            self.rex_link.mark_active(REX_LABEL)
            self.loop = self.make_loop()
            self.refused()
            self.assertIn(usual - pulls_over_an_hour(), range(lost + 1))

    def test_an_owed_notice_is_sent_after_a_restart(self) -> None:
        self.rex_b.responder = lambda _sender, _request: None
        rid = self.refused()
        self.loop.tick()
        self.rex_b.responder = reply_ok({"id": "m-0123456789abcdef"})
        self.loop = self.make_loop()
        self.clock.at += SLOW_PULL_MS
        self.loop.tick()
        self.run_for(5 * 60_000)
        self.assertEqual((len(self.notices()), self.told()), (2, {rid}))

    def test_a_notice_that_cannot_be_recorded_leaves_the_message_on_the_other_machine(self) -> None:
        write = rex_transport_module.write_atomically

        def fail_for_owed(path: str, content: str | bytes) -> None:
            if os.path.basename(os.path.dirname(path)) == "owed":
                raise OSError("the disk is full")
            write(path, content)

        rid = self.refused()
        with mock.patch.object(rex_transport_module, "write_atomically", fail_for_owed):
            self.loop.tick()
        self.assertFalse(os.path.exists(self.rex_b.path("ack", f"{self.me}.json")))
        self.clock.at += SLOW_PULL_MS
        self.loop.tick()
        self.assertEqual((self.told(), len(self.acked())), ({rid}, 1))


class SeenUnreadableTest(NoticeCase):
    def seen_path(self) -> str:
        return os.path.join(self.home, "rex", "seen", f"{REX_NAME}.json")

    def texts(self) -> list[str]:
        return [r["body"]["text"] for _p, r in self.delivered]

    def test_a_seen_list_that_cannot_be_read_delivers_the_mail_once_and_logs_the_cause(self) -> None:
        os.makedirs(self.seen_path())
        self.message("one")
        self.loop.tick()
        self.assertEqual(self.texts(), ["one"])
        self.message("two")
        self.run_for(60_000)
        self.assertEqual(self.texts(), ["one", "two"])
        self.assertEqual(len(self.acked()), 2)
        self.assertEqual(len([line for line in self.logs if "cannot read the seen list" in line]), 1)

    def test_an_inactive_host_forgets_no_name_while_the_list_cannot_be_read(self) -> None:
        os.makedirs(self.seen_path())
        self.message("one")
        self.loop.tick()
        self.clock.at += ACTIVE_MS + 1
        self.loop.tick()
        self.rex_link.mark_active(REX_LABEL)
        self.run_for(60_000)
        self.assertEqual(self.texts(), ["one"])

    def test_a_list_that_can_be_read_again_keeps_the_names_it_held(self) -> None:
        earlier = rexlink.message_name(1, "m-0000000000000099")
        os.makedirs(os.path.dirname(self.seen_path()), exist_ok=True)
        with open(self.seen_path(), "w", encoding="utf-8") as f:
            json.dump([earlier], f)
        read = rex_transport_module.read_text_if_exists

        def fail_for_seen(path: str) -> str | None:
            if os.path.basename(os.path.dirname(path)) == "seen":
                raise PermissionError("in use")
            return read(path)

        first = self.message("one")
        with mock.patch.object(rex_transport_module, "read_text_if_exists", fail_for_seen):
            self.loop.tick()
        self.assertEqual(self.seen(), [earlier])
        second = self.message("two")
        self.run_for(30_000)
        self.assertEqual(self.seen(), [earlier, first, second])
        self.assertEqual(self.texts(), ["one", "two"])


class Stopped(BaseException):
    pass


class RedeliveryNoticeTest(NoticeCase):
    """A stop after a refusal is recorded and before the message is in the seen list delivers it again."""

    def refuse_then_stop(self, error: BaseException) -> None:
        self.refused()
        with mock.patch.object(PullLoop, "_remember", side_effect=error):
            try:
                self.loop.tick()
            except Stopped:
                pass
        self.assertEqual(self.notices(), [])
        self.loop = self.make_loop()

    def accept(self, peer: str, request: dict[str, Any]) -> dict[str, Any]:
        self.delivered.append((peer, request))
        return wire.ok_reply(request["id"], {"id": "m-0123456789abcdef"})

    def test_a_refusal_followed_by_a_delivery_tells_the_sender_nothing(self) -> None:
        for error in (OSError("the disk is full"), Stopped()):
            with self.subTest(error=type(error).__name__):
                self.dispatch = NoticeCase.dispatch.__get__(self)
                self.loop = self.make_loop()
                self.refuse_then_stop(error)
                self.dispatch = self.accept
                self.loop = self.make_loop()
                self.run_for(5 * 60_000)
                self.assertEqual(self.notices(), [])

    def test_a_redelivery_that_raises_tells_the_sender_nothing_while_it_is_tried_again(self) -> None:
        self.refuse_then_stop(Stopped())
        raised: list[str] = []

        def raise_once(peer: str, request: dict[str, Any]) -> dict[str, Any]:
            if not raised:
                raised.append(request["id"])
                raise RuntimeError("the store is busy")
            return self.accept(peer, request)

        self.dispatch = raise_once
        self.loop = self.make_loop()
        self.run_for(5 * 60_000)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.notices(), [])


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

    def test_an_idle_host_that_is_away_is_tried_once_a_minute(self) -> None:
        self.clock.at += ACTIVE_MS + 1
        self.rex_b.down = True
        self.loop.tick()
        self.clock.at += IDLE_PULL_MS - 1
        self.loop.tick()
        self.assertEqual(self.pulls(), 1)
        self.clock.at += 1
        self.loop.tick()
        self.assertEqual(self.pulls(), 2)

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
