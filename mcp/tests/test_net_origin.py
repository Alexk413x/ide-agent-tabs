from __future__ import annotations

import json
import os
import unittest
from collections.abc import Collection
from typing import Any

from ide_agent_tabs.messaging import store as mail
from ide_agent_tabs.messaging.sessions import update_presence
from ide_agent_tabs.net.origin import REMOTE_ORIGIN_REFUSAL, REMOTE_REPLY_REFUSAL, Caller, OriginChecker
from ide_agent_tabs.net.outbound import OutboundError, SessionNet
from ide_agent_tabs.net.store import NetStore, NetStoreError, db_path
from ide_agent_tabs.shared.ancestry import Lookup, ProcessInfo
from ide_agent_tabs.shared.socket_owner import connection_owner
from outbound_support import OTHER, PEER, NetCase, peer_grant, write_config, write_policy

PRESENCE_START = "2027-01-15T07:00:00.000Z"


def lookup_of(chain: Collection[ProcessInfo]) -> Lookup:
    table = {p.pid: p for p in chain}
    return lambda pid: table.get(pid)


class OriginTest(NetCase):
    def checker(self, chain: Collection[ProcessInfo] = (), **over: Any) -> OriginChecker:
        fields: dict[str, Any] = {"lookup": lambda: lookup_of(chain)}
        fields.update(over)
        checker = OriginChecker(self.home, self.clock, **fields)
        self.addCleanup(checker.close)
        return checker

    def presence(self, session_id: str, **fields: Any) -> None:
        value = {
            "id": session_id,
            "agent": "claude",
            "path": self.folder,
            "pid": 900,
            "startedAt": PRESENCE_START,
            "state": "idle",
            **fields,
        }
        update_presence(self.home, session_id, lambda _: value)

    def test_a_session_is_local_while_no_network_database_exists(self) -> None:
        self.assertFalse(os.path.exists(db_path(self.home)))
        self.assertFalse(self.checker().is_remote(Caller("tab-a", self.folder, "tab-a")))
        self.assertFalse(os.path.exists(db_path(self.home)), "the check creates nothing")

    def test_a_tab_in_remote_tabs_is_remote_origin(self) -> None:
        self.record_remote_tab("tab-a")
        checker = self.checker()
        self.assertTrue(checker.is_remote(Caller("tab-a", self.folder)))
        self.assertFalse(checker.is_remote(Caller("tab-z", self.folder)))

    def test_a_completed_remote_open_in_the_launch_record_is_remote_origin(self) -> None:
        store = self.store()
        store.reserve_open(PEER, "r1", "digest", store.generation(), self.clock(), 3, 4, 10, [])
        store.dispatch_handoff(PEER, "r1", store.generation(), lambda: True)
        store.complete(PEER, "r1", "tab-launched")
        self.assertTrue(self.checker().is_remote(Caller("tab-launched", self.folder)))

    def test_a_session_that_inherited_the_tab_id_of_a_remote_tab_is_remote_origin(self) -> None:
        self.record_remote_tab("tab-r")
        nested = Caller("s-0123456789ab", self.folder, "tab-r")
        self.assertTrue(self.checker().is_remote(nested))
        self.assertFalse(self.checker().is_remote(Caller("s-0123456789ab", self.folder, "tab-local")))

    def test_a_session_descended_from_the_process_of_a_remote_tab_is_remote_origin(self) -> None:
        self.record_remote_tab("tab-r")
        self.presence("tab-r", agentPid=200, agentPidStart=5_000)
        chain = [ProcessInfo(100, 150, "node", 6_000), ProcessInfo(150, 200, "bash", 5_500), ProcessInfo(200, 1, "claude", 5_000)]
        caller = Caller("s-0123456789ab", self.folder, None, 100)
        self.assertTrue(self.checker(chain).is_remote(caller))

    def test_the_descent_also_follows_the_pid_a_shared_server_records_for_a_tab(self) -> None:
        self.record_remote_tab("tab-r")
        self.presence("tab-r", pid=200, pidStart=5_000)
        chain = [ProcessInfo(100, 200, "bash", 5_500), ProcessInfo(200, 1, "claude", 5_000)]
        self.assertTrue(self.checker(chain).is_remote(Caller("s-0123456789ab", self.folder, None, 100)))

    def test_a_reused_pid_that_started_at_another_time_is_not_an_ancestor(self) -> None:
        self.record_remote_tab("tab-r")
        self.presence("tab-r", agentPid=200, agentPidStart=5_000)
        chain = [ProcessInfo(100, 200, "bash", 90_000), ProcessInfo(200, 1, "claude", 80_000)]
        self.assertFalse(self.checker(chain).is_remote(Caller("s-0123456789ab", self.folder, None, 100)))

    def test_descent_from_a_local_tab_is_not_remote(self) -> None:
        self.record_remote_tab("tab-r")
        self.presence("tab-l", agentPid=300, agentPidStart=5_000)
        chain = [ProcessInfo(100, 300, "bash", 5_500), ProcessInfo(300, 1, "claude", 5_000)]
        self.assertFalse(self.checker(chain).is_remote(Caller("s-0123456789ab", self.folder, None, 100)))

    # A remote tab whose agent is pid 200, a process 100 started inside it, a local tab whose agent is pid 300, and
    # the shared server at pid 50, which is the pid a session that names no process of its own is bound to.
    def owners(self) -> list[ProcessInfo]:
        self.record_remote_tab("tab-r")
        self.presence("tab-r", agentPid=200, agentPidStart=5_000)
        self.presence("tab-l", agentPid=300, agentPidStart=5_000)
        return [
            ProcessInfo(100, 150, "curl", 6_000),
            ProcessInfo(150, 200, "bash", 5_500),
            ProcessInfo(200, 1, "claude", 5_000),
            ProcessInfo(300, 1, "claude", 5_000),
            ProcessInfo(310, 300, "node", 5_200),
            ProcessInfo(50, 1, "python3", 1_000),
        ]

    def test_a_caller_that_names_no_process_is_remote_when_its_connection_comes_from_inside_a_remote_tab(self) -> None:
        checker = self.checker(self.owners())
        self.assertTrue(checker.is_remote(Caller("s-0123456789ab", self.folder, None, None, None, 100)))
        self.assertTrue(checker.is_remote(Caller("s-0123456789cd", self.folder, None, 50, None, 100)), "bound to the server's pid")
        self.assertFalse(checker.is_remote(Caller("s-0123456789ef", self.folder, None, 50)), "no owner found: the headers decide")

    def test_a_caller_that_claims_a_local_tab_or_process_is_remote_when_its_connection_comes_from_a_remote_tab(self) -> None:
        checker = self.checker(self.owners())
        self.assertTrue(checker.is_remote(Caller("tab-l", self.folder, "tab-l", 300, 5_000, 100)))
        self.assertTrue(checker.is_remote(Caller("s-0123456789ab", self.folder, None, 310, None, 150)))

    def test_either_the_headers_or_the_connection_owner_can_make_a_caller_remote(self) -> None:
        checker = self.checker(self.owners())
        self.assertTrue(checker.is_remote(Caller("s-0123456789ab", self.folder, None, 100, None, 310)))
        self.assertTrue(checker.is_remote(Caller("s-0123456789cd", self.folder, "tab-r", None, None, 310)))

    def test_a_connection_from_a_local_tab_or_its_child_leaves_a_local_caller_local(self) -> None:
        checker = self.checker(self.owners())
        for caller in (
            Caller("s-0123456789ab", self.folder, None, 300, 5_000, 300),
            Caller("s-0123456789cd", self.folder, None, 300, 5_000, 310),
            Caller("s-0123456789ef", self.folder, None, 50, None, 310),
            Caller("tab-l", self.folder, "tab-l", 300, None, 310),
            Caller("s-012345678901", self.folder, None, None, None, 50),
        ):
            with self.subTest(caller=caller):
                self.assertFalse(checker.is_remote(caller))

    def test_a_remote_verdict_holds_for_that_connection_owner_only(self) -> None:
        checker = self.checker(self.owners())
        self.assertTrue(checker.is_remote(Caller("tab-l", self.folder, "tab-l", 300, None, 100)))
        self.assertFalse(checker.is_remote(Caller("tab-l", self.folder, "tab-l", 300, None, 310)))
        self.assertFalse(checker.is_remote(Caller("tab-l", self.folder, "tab-l", 300)))

    def test_an_unreadable_launch_record_counts_as_remote(self) -> None:
        self.record_remote_tab("tab-r")

        def broken(_home: str) -> NetStore:
            raise NetStoreError("busy")

        self.assertTrue(self.checker(open_store=broken).is_remote(Caller("tab-a", self.folder)))

    def test_a_local_verdict_is_checked_again_at_once(self) -> None:
        checker = self.checker()
        caller = Caller("tab-a", self.folder)
        self.store()
        self.assertFalse(checker.is_remote(caller))
        self.record_remote_tab("tab-a")
        self.assertTrue(checker.is_remote(caller))

    def test_the_opener_of_a_recorded_remote_tab_is_the_peer_that_opened_it(self) -> None:
        self.record_remote_tab("tab-a", OTHER)
        self.assertEqual(self.checker().opener(Caller("tab-a", self.folder)), OTHER)

    def test_the_opener_is_found_through_the_launch_record(self) -> None:
        store = self.store()
        store.reserve_open(PEER, "r1", "digest", store.generation(), self.clock(), 3, 4, 10, [])
        store.dispatch_handoff(PEER, "r1", store.generation(), lambda: True)
        store.complete(PEER, "r1", "tab-launched")
        self.assertEqual(self.checker().opener(Caller("tab-launched", self.folder)), PEER)

    def test_the_opener_of_a_session_that_inherited_the_tab_id_is_the_opener_of_that_tab(self) -> None:
        self.record_remote_tab("tab-r")
        self.assertEqual(self.checker().opener(Caller("s-0123456789ab", self.folder, "tab-r")), PEER)

    def test_the_opener_of_a_descendant_session_is_the_opener_of_its_ancestor_tab(self) -> None:
        self.record_remote_tab("tab-r")
        self.presence("tab-r", agentPid=200, agentPidStart=5_000)
        chain = [ProcessInfo(100, 150, "node", 6_000), ProcessInfo(150, 200, "bash", 5_500), ProcessInfo(200, 1, "claude", 5_000)]
        self.assertEqual(self.checker(chain).opener(Caller("s-0123456789ab", self.folder, None, 100)), PEER)

    def test_the_connection_owner_names_the_opener_and_headers_that_name_another_leave_none(self) -> None:
        checker = self.checker(self.owners())
        self.record_remote_tab("tab-o", OTHER)
        self.assertEqual(checker.opener(Caller("s-0123456789ab", self.folder, None, None, None, 100)), PEER)
        self.assertEqual(checker.opener(Caller("tab-l", self.folder, "tab-l", 300, None, 100)), PEER, "a local claim")
        self.assertEqual(checker.opener(Caller("tab-r", self.folder, "tab-r", None, None, 100)), PEER, "the same opener")
        self.assertIsNone(checker.opener(Caller("tab-o", self.folder, "tab-o", None, None, 100)))
        self.assertIsNone(checker.opener(Caller("s-0123456789cd", self.folder, "tab-o", 200, 5_000, 100)))
        self.assertEqual(checker.opener(Caller("tab-o", self.folder, "tab-o", None, None, 310)), OTHER, "a local owner")
        self.assertEqual(checker.opener(Caller("tab-o", self.folder, "tab-o")), OTHER, "no owner found")

    def test_a_local_session_has_no_opener(self) -> None:
        self.record_remote_tab("tab-r")
        checker = self.checker()
        self.assertIsNone(checker.opener(Caller("tab-z", self.folder)))
        self.assertIsNone(checker.opener(Caller("s-0123456789ab", self.folder, "tab-local")))
        self.presence("tab-l", agentPid=300, agentPidStart=5_000)
        chain = [ProcessInfo(100, 300, "bash", 5_500), ProcessInfo(300, 1, "claude", 5_000)]
        self.assertIsNone(self.checker(chain).opener(Caller("s-0123456789ab", self.folder, None, 100)))

    def test_a_session_in_an_inflight_launch_folder_has_no_known_opener(self) -> None:
        self.store().begin_launch(PEER, "r1", self.folder, self.clock())
        caller = Caller("s-0123456789ab", self.folder)
        checker = self.checker()
        self.assertTrue(checker.is_remote(caller))
        self.assertIsNone(checker.opener(caller))

    def test_the_opener_is_none_when_the_launch_record_cannot_be_read(self) -> None:
        self.record_remote_tab("tab-r")

        def broken(_home: str) -> NetStore:
            raise NetStoreError("busy")

        self.assertIsNone(self.checker(open_store=broken).opener(Caller("tab-r", self.folder)))

    def launching(self, folder: str, request_id: str = "r1") -> None:
        self.store().begin_launch(PEER, request_id, folder, self.clock())

    def test_a_session_in_the_folder_of_an_inflight_launch_is_remote_origin(self) -> None:
        self.launching(self.folder)
        checker = self.checker()
        self.assertTrue(checker.is_remote(Caller("s-0123456789ab", self.folder)))
        self.assertTrue(checker.is_remote(Caller("s-0123456789cd", os.path.join(self.folder, "sub", "deeper"))))

    def test_a_session_beside_or_above_the_launch_folder_is_local(self) -> None:
        self.launching(os.path.join(self.folder, "proj"))
        checker = self.checker()
        self.assertFalse(checker.is_remote(Caller("s-0123456789ab", self.folder)))
        self.assertFalse(checker.is_remote(Caller("s-0123456789cd", os.path.join(self.folder, "proj2"))))
        self.assertFalse(checker.is_remote(Caller("s-0123456789ef", os.path.join(self.home, "elsewhere"))))

    def test_a_session_stays_remote_by_its_tab_record_after_the_launch_ends(self) -> None:
        self.launching(self.folder)
        caller = Caller("tab-a", self.folder)
        self.assertTrue(self.checker().is_remote(caller))
        self.record_remote_tab("tab-a")
        self.store().end_launch(PEER, "r1")
        self.assertTrue(self.checker().is_remote(caller))
        self.assertFalse(self.checker().is_remote(Caller("tab-z", self.folder)))

    def test_an_inflight_launch_older_than_two_minutes_is_ignored(self) -> None:
        self.launching(self.folder)
        caller = Caller("s-0123456789ab", self.folder)
        self.clock.at += 120_000
        self.assertTrue(self.checker().is_remote(caller))
        self.clock.at += 1
        self.assertFalse(self.checker().is_remote(caller))

    def test_a_session_without_a_known_folder_is_not_matched_to_a_launch(self) -> None:
        self.launching(self.folder)
        self.assertFalse(self.checker().is_remote(Caller("s-0123456789ab", "")))

    @unittest.skipUnless(os.name == "nt", "path case is only ignored on Windows")
    def test_the_folder_match_ignores_case_on_windows(self) -> None:
        self.launching(self.folder.upper())
        self.assertTrue(self.checker().is_remote(Caller("s-0123456789ab", self.folder.lower())))


class ToolRefusalTest(NetCase):
    def setUp(self) -> None:
        super().setUp()
        self.local = self.make_session("tab-b", 2)

    def refused(self, name: str, arguments: dict[str, Any], messaging: Any = None, text: str = REMOTE_ORIGIN_REFUSAL) -> None:
        failed, reply = self.call(name, arguments, messaging)
        self.assertTrue(failed, reply)
        self.assertEqual(reply, text)

    def test_a_local_session_may_use_every_tool(self) -> None:
        failed, text = self.call("open_tab", {"path": self.folder})
        self.assertFalse(failed, text)
        failed, text = self.call("handoff", {"path": self.folder, "brief": "carry on"})
        self.assertFalse(failed, text)
        failed, text = self.call("resume_tab", {"id": "closed-1"})
        self.assertFalse(failed, text)
        self.assertEqual((len(self.service.opened), len(self.handoffs.started), len(self.resumes.resumed)), (1, 1, 1))

    def test_a_remote_origin_session_is_refused_open_tab_in_both_forms(self) -> None:
        self.record_remote_tab("tab-a")
        self.refused("open_tab", {"path": self.folder})
        self.refused("open_tab", {"host": "laptop", "path": "proj", "agent": "claude", "prompt": "go"})
        self.assertEqual((self.service.opened, self.request.calls), ([], []))

    def test_a_remote_origin_session_is_refused_resume_tab_and_handoff(self) -> None:
        self.record_remote_tab("tab-a")
        self.refused("resume_tab", {"id": "closed-1"})
        self.refused("handoff", {"path": self.folder, "brief": "carry on"})
        self.assertEqual((self.resumes.resumed, self.handoffs.started), ([], []))

    def test_a_remote_origin_session_may_send_to_its_opener_and_is_refused_another_peer_and_start_lan_listener(self) -> None:
        write_policy(self.home, [peer_grant(), peer_grant(OTHER, "desk", "192.168.1.10")])
        self.record_remote_tab("tab-a")
        failed, text = self.call("send_message", {"to": "tab-r@laptop", "text": "x"})
        self.assertFalse(failed, text)
        self.assertEqual(json.loads(text)["delivery"], "remote")
        failed, text = self.call("agent_tabs_mod", {"op": "send", "to": "tab-r@laptop", "text": "x"})
        self.assertFalse(failed, text)
        self.assertEqual([(c["peer"], c["op"]) for c in self.request.calls], [(PEER, "send")] * 2)
        self.refused("send_message", {"to": "tab-r@desk", "text": "x"}, text=REMOTE_REPLY_REFUSAL)
        self.refused("agent_tabs_mod", {"op": "send", "to": "tab-r@desk", "text": "x"}, text=REMOTE_REPLY_REFUSAL)
        self.refused("start_lan_listener", {})
        self.assertEqual(len(self.request.calls), 2)

    def test_a_remote_origin_session_may_not_message_or_list_a_local_session(self) -> None:
        self.record_remote_tab("tab-a")
        failed, text = self.call("send_message", {"to": "tab-b", "text": "local only"})
        self.assertTrue(failed)
        self.assertEqual(text, REMOTE_REPLY_REFUSAL)
        self.assertEqual(mail.peek_unread(self.home, "tab-b"), [])
        failed, text = self.call("agent_tabs_mod", {"op": "send", "to": "tab-b", "text": "local only"})
        self.assertTrue(failed)
        self.assertEqual(mail.peek_unread(self.home, "tab-b"), [])
        failed, text = self.call("list_sessions", {})
        self.assertFalse(failed, text)
        self.assertEqual([r["id"] for r in json.loads(text)["sessions"]], ["tab-a"])
        failed, text = self.call("agent_tabs_mod", {"op": "sessions"})
        self.assertFalse(failed, text)
        self.assertEqual([r["id"] for r in json.loads(text)["sessions"]], ["tab-a"])

    def test_a_local_session_still_messages_and_lists_local_sessions(self) -> None:
        failed, text = self.call("send_message", {"to": "tab-b", "text": "local only"})
        self.assertFalse(failed, text)
        self.assertEqual([m["text"] for m in mail.peek_unread(self.home, "tab-b")], ["local only"])
        failed, text = self.call("list_sessions", {})
        self.assertEqual([r["id"] for r in json.loads(text)["sessions"]], ["tab-a", "tab-b"])

    def test_the_refusal_names_no_peer_and_no_tab(self) -> None:
        self.record_remote_tab("tab-a", OTHER)
        failed, text = self.call("open_tab", {"path": self.folder})
        self.assertTrue(failed)
        self.assertEqual(text, REMOTE_ORIGIN_REFUSAL)
        self.assertNotIn(OTHER, text)
        self.assertNotIn("tab-a", text)

    def test_the_refusals_hold_after_the_network_is_turned_off(self) -> None:
        self.record_remote_tab("tab-a")
        write_config(self.home, network="off")
        self.refused("open_tab", {"path": self.folder})
        self.refused("handoff", {"path": self.folder, "brief": "x"})


# A session the shared server bound for a caller that sent no process of its own, or claimed a local tab, while the
# connection its tool calls arrive on is held by a process inside a tab a peer opened.
class ConnectionOwnerTest(NetCase):
    def setUp(self) -> None:
        super().setUp()
        self.record_remote_tab("tab-r")
        value = {"id": "tab-r", "agent": "claude", "path": self.folder, "pid": 900, "startedAt": PRESENCE_START, "state": "idle"}
        update_presence(self.home, "tab-r", lambda _: {**value, "agentPid": 200, "agentPidStart": 5_000})
        chain = [ProcessInfo(100, 200, "curl", 6_000), ProcessInfo(200, 1, "claude", 5_000), ProcessInfo(400, 1, "claude", 5_000)]
        self.net = self.make_outbound(origin=OriginChecker(self.home, self.clock, lookup=lambda: lookup_of(chain)))

    def test_the_caller_carries_the_owner_of_the_connection_the_tool_call_came_in_on(self) -> None:
        self.assertIsNone(self.messaging.caller().socket_pid)
        with connection_owner(lambda: 100):
            self.assertEqual(self.messaging.caller().socket_pid, 100)
        self.assertIsNone(self.messaging.caller().socket_pid)

    def test_a_send_over_a_connection_from_inside_a_remote_tab_reaches_only_the_peer_that_opened_the_tab(self) -> None:
        write_policy(self.home, [peer_grant(), peer_grant(OTHER, "desk", "192.168.1.10")])
        with connection_owner(lambda: 100), self.assertRaises(OutboundError) as caught:
            self.net.send(self.messaging.caller(), {"to": "tab-r@desk", "text": "x"})
        self.assertEqual(str(caught.exception), REMOTE_REPLY_REFUSAL)
        with connection_owner(lambda: 100):
            failed, text = self.call("send_message", {"to": "tab-r@desk", "text": "x"})
        self.assertEqual((failed, text), (True, REMOTE_REPLY_REFUSAL))
        self.assertEqual(self.request.calls, [])
        with connection_owner(lambda: 100):
            self.assertEqual(self.net.send(self.messaging.caller(), {"to": "tab-r@laptop", "text": "x"})["delivery"], "remote")
        self.assertEqual(len(self.request.calls), 1)

    def test_an_open_over_a_connection_from_inside_a_remote_tab_is_refused(self) -> None:
        with connection_owner(lambda: 100):
            failed, text = self.call("open_tab", {"path": self.folder, "host": "laptop", "agent": "claude", "prompt": "x"})
        self.assertEqual((failed, text), (True, REMOTE_ORIGIN_REFUSAL))
        self.assertEqual(self.request.calls, [])

    def test_the_same_session_over_a_local_connection_or_none_may_send(self) -> None:
        with connection_owner(lambda: 400):
            self.assertEqual(self.net.send(self.messaging.caller(), {"to": "tab-r@laptop", "text": "x"})["delivery"], "remote")
        with connection_owner(lambda: None):
            self.assertEqual(self.net.send(self.messaging.caller(), {"to": "tab-r@laptop", "text": "y"})["delivery"], "remote")
        self.assertEqual(len(self.request.calls), 2)


class NoLaunchRecordsTest(NetCase):
    def test_a_home_where_no_peer_started_a_tab_answers_without_looking_up_the_caller(self) -> None:
        self.assertFalse(os.path.exists(db_path(self.home)))
        asked: list[int] = []

        def caller() -> Caller:
            asked.append(1)
            return self.messaging.caller()

        net = SessionNet(self.net, caller)
        self.assertFalse(net.is_remote_origin())
        net.refuse_local_message()
        self.assertEqual(asked, [])
        NetStore(self.home).close()
        self.assertTrue(os.path.exists(db_path(self.home)))
        self.assertFalse(net.is_remote_origin())
        self.assertEqual(asked, [])
        self.record_remote_tab("tab-a")
        self.assertTrue(net.is_remote_origin())
        self.assertEqual(asked, [1])


if __name__ == "__main__":
    unittest.main()
