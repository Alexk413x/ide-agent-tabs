from __future__ import annotations

import json
import os
import threading
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest import mock

from ide_agent_tabs.mcp_tools import Call, ToolDeps, Tools
from ide_agent_tabs.messaging.store import mail_to
from ide_agent_tabs.net import rex_inbox, rex_transport, rexlink, wire, wsl
from ide_agent_tabs.net.link_host import HOST_PEER
from ide_agent_tabs.net.origin import Caller, OriginChecker
from ide_agent_tabs.net.outbound import Outbound, SessionNet
from ide_agent_tabs.net.rex_transport import PullLoop, RexTransport, configured_hosts, rex_copier
from ide_agent_tabs.profiles import rex_host_name
from ide_agent_tabs.terminals import rex as rex_driver
from ide_agent_tabs.terminals.driver import TerminalContext
from outbound_support import REX_EXE, REX_LABEL, REX_NAME, FakeRexB
from support import temp_home
from test_net_dispatch import write_presence
from test_net_link import LABEL, LinkCase, member_peer, wait_for

INBOX_ID = "a" * 32
RECEIVED = "m-00000000000000aa"


class Stopped(BaseException):
    pass


class RexGuestCase(LinkCase):
    """The host and the guest share a link; machine A is a folder that both reach with a fake `rex cp`."""

    def setUp(self) -> None:
        super().setUp()
        self.a = FakeRexB(os.path.join(temp_home(self, "iat-a-"), "home"))
        self.a.enable()
        self.a_got: list[tuple[str, dict[str, Any]]] = []
        self.a.responder = self.a_answers
        self.transports: dict[str, RexTransport] = {}
        self.clock_lock = threading.Lock()
        self.count = 0
        for target, name, value in (
            (rex_driver, "_find_rex", lambda _ctx: REX_EXE),
            (rex_driver, "is_wsl", lambda *_a, **_k: False),
            (rex_transport, "transport_for", self.transport),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.configure(self.host, rexHosts=[REX_LABEL])
        self.host_loop = self.pull_loop()
        self.transport(self.host).mark_active(REX_LABEL)

    def a_answers(self, sender: str, request: dict[str, Any]) -> dict[str, Any]:
        if request["op"] == "inventory":
            return wire.ok_reply(request["id"], wire.inventory_body([]))
        self.a_got.append((sender, request))
        return wire.ok_reply(request["id"], {"id": "m-00000000000000ff"})

    def configure(self, home: str, **values: Any) -> None:
        path = os.path.join(home, "config.json")
        with open(path, encoding="utf-8") as f:
            found = json.load(f)
        found.update(values)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(found, f)

    def transport(self, home: str) -> RexTransport:
        key = os.path.abspath(home)
        if key not in self.transports:
            ctx = TerminalContext(home, "/p", "", {})

            def sleep(seconds: float) -> None:
                self.clock.at += int(seconds * 1000)

            self.transports[key] = RexTransport(home, rex_copier(rex_driver.Rex(self.a), ctx), now_ms=self.clock, sleep=sleep)
        return self.transports[key]

    def pull_loop(self) -> PullLoop:
        return PullLoop(self.transport(self.host), lambda: configured_hosts(self.host), self.host_dispatcher.handle, self.logs.append)

    def stop_before_the_seen_list_and_start_again(self) -> None:
        with mock.patch.object(PullLoop, "_remember", side_effect=Stopped), self.assertRaises(Stopped):
            self.pull()
        # A new process holds no replay cache.
        self.host_dispatcher, self.host_store = self.dispatcher(self.host, self.host_service)
        self.host_loop = self.pull_loop()

    def from_a(self, to: str = "g1", text: str = "hi", sender: Mapping[str, str] | None = None) -> str:
        self.count += 1
        rid = f"m-{self.count:016x}"
        body = {"to": to, "text": text, "from": dict(sender or {"id": "tab-b", "name": "work"})}
        self.a.put_message(rexlink.own_id(self.host), {"id": rid, "op": "send", "body": body}, self.clock.at + self.count)
        return rid

    def pull(self, after_ms: int = 3_000) -> None:
        self.clock.at += after_ms
        self.host_loop.tick()

    def inbox_peer(self, name: str = "laptop-a") -> str:
        self.configure(self.host, rexInbox=True)
        self.assertIsNotNone(rex_inbox.assign_label(self.host, INBOX_ID, name))
        return rexlink.peer_id(INBOX_ID)

    def push(self, peer: str, to: str = "g1", text: str = "pushed", rid: str = "0" * 32) -> dict[str, Any]:
        return self.host_dispatcher.handle(peer, {"id": rid, "op": "send", "body": {"to": to, "text": text, "from": {"id": "tab-b"}}})

    def guest_mail(self) -> list[tuple[str, str]]:
        return [(m["from"]["id"], m["text"]) for m in mail_to(self.guest, "g1")]

    def acked(self) -> list[str]:
        path = self.a.path("ack", f"{rexlink.own_id(self.host)}.json")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return rexlink.decode_ack(f.read())

    def notices(self) -> list[str]:
        texts = [str(r["body"]["text"]) for _sender, r in self.a_got]
        return [t for t in texts if t.startswith(("Not delivered:", "Delivery unconfirmed:"))]

    def queued_for_inbox_peer(self) -> list[dict[str, Any]]:
        folder = os.path.join(self.host, "rex", "to", INBOX_ID)
        found: list[dict[str, Any]] = []
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                found.append(rexlink.decode_message(f.read()))
        return found

    def guest_outbound(self) -> Outbound:
        outbound = Outbound(
            self.guest,
            now_ms=self.clock,
            nudge=lambda _home, _peer: None,
            origin=OriginChecker(self.guest, self.clock),
            rex_link=self.transport(self.guest),
        )
        self.addCleanup(outbound.close)
        return outbound

    def guest_sends(self, to: str, text: str = "back", reply_to: str | None = None, session: str = "g1") -> tuple[bool, str]:
        hosts = configured_hosts(self.guest)

        class Service:
            def rex_host(self, name: str) -> str | None:
                return next((label for label in hosts if rex_host_name(label) == name), None)

        class Local:
            def send(self, _given: Mapping[str, Any]) -> Any:
                raise ValueError("handled as a local message")

            def note_thread(self, _extra: Any) -> None:
                return None

            def settle_reads(self) -> None:
                return None

        net = SessionNet(self.guest_outbound(), lambda: Caller(session, self.gfolder))
        deps = ToolDeps(Service(), None, Local(), None, None, net)
        given: dict[str, Any] = {"to": to, "text": text}
        if reply_to is not None:
            given["replyTo"] = reply_to
        result = Tools(lambda: deps, False).call("claude-code", "send_message", given, Call({}, threading.Event(), lambda *_a: None))
        return bool(result.get("isError")), str(result["content"][0]["text"])

    def replies_at_a(self) -> list[tuple[str, str, str]]:
        return [(sender, r["body"]["from"]["id"], r["body"]["text"]) for sender, r in self.a_got]


class GuestDeliveryTest(RexGuestCase):
    def test_a_message_from_a_pulled_host_reaches_a_guest_that_does_not_list_it(self) -> None:
        self.link_up()
        rid = self.from_a()
        self.pull()
        self.assertEqual(self.guest_mail(), [("tab-b@office-pc", "hi")])
        self.assertEqual([m["id"] for m in mail_to(self.guest, "g1")], [rid])
        self.assertEqual(len(self.acked()), 1)
        self.assertEqual(self.notices(), [])
        self.assertEqual(configured_hosts(self.guest), ())

    def test_a_message_from_a_pulled_host_reaches_a_guest_that_lists_it(self) -> None:
        self.configure(self.guest, rexHosts=[REX_LABEL])
        self.link_up()
        self.from_a()
        self.pull()
        self.assertEqual(self.guest_mail(), [("tab-b@office-pc", "hi")])

    def test_a_pushed_message_reaches_a_guest_that_knows_nothing_of_the_machine(self) -> None:
        peer = self.inbox_peer()
        self.link_up()
        reply = self.push(peer)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self.guest_mail(), [("tab-b@laptop-a", "pushed")])
        self.assertFalse(os.path.exists(os.path.join(self.guest, "rex", "peers.json")))

    def test_the_guest_itself_still_refuses_a_machine_it_does_not_list(self) -> None:
        self.link_up()
        request = {"id": "r1", "op": "send", "body": {"to": "g1", "text": "x", "from": {"id": "tab-b"}}}
        for peer in (rexlink.peer_id(REX_NAME), rexlink.peer_id(INBOX_ID)):
            with self.subTest(peer=peer):
                reply = self.guest_dispatcher.handle(peer, request)
                self.assertFalse(reply["ok"])
                self.assertEqual(self.last_audit(self.guest)["reason"], "unknown-peer")
        self.assertEqual(self.guest_mail(), [])

    def test_the_trust_of_a_forwarded_message_covers_no_other_operation(self) -> None:
        self.link_up()
        peer = rexlink.peer_id(REX_NAME)
        for op, body in (
            ("open", {"agent": "claude", "path": self.gfolder, "task": "do it"}),
            ("close", {"tab": "tab-1"}),
            ("inventory", {}),
        ):
            with self.subTest(op=op):
                reply = self.guest_dispatcher.handle(peer, {"id": "r-" + op, "op": op, "body": body}, REX_NAME)
                self.assertFalse(reply["ok"], reply)
                self.assertEqual(self.last_audit(self.guest)["reason"], "unknown-peer")
        self.assertEqual((self.guest_service.opened, self.guest_service.closed), ([], []))

    def test_an_open_from_a_machine_over_rex_opens_nothing_in_a_guest_that_does_not_list_it(self) -> None:
        peer = self.inbox_peer()
        self.link_up()
        reply = self.host_dispatcher.handle(
            peer, {"id": "r2", "op": "open", "body": {"agent": "claude", "path": self.gfolder, "task": "do it"}}
        )
        self.assertFalse(reply["ok"], reply)
        self.assertEqual(self.guest_service.opened, [])

    def test_a_host_side_that_is_no_rex_machine_gets_no_forwarded_trust(self) -> None:
        self.link_up()
        request = {"id": "r1", "op": "send", "body": {"to": "g1", "text": "x", "from": {"id": "tab-b"}}}
        for peer, label in (("link:elsewhere", REX_NAME), ("stranger", REX_NAME), (rexlink.peer_id(REX_NAME), "Not A Label")):
            with self.subTest(peer=peer, label=label):
                self.assertFalse(self.guest_dispatcher.handle(peer, request, label)["ok"])
        self.assertEqual(self.guest_mail(), [])

    def test_a_forwarded_label_means_nothing_outside_a_guest(self) -> None:
        request = {"id": "r1", "op": "send", "body": {"to": "h1", "text": "x", "from": {"id": "tab-b"}}}
        reply = self.host_dispatcher.handle(rexlink.peer_id("unlisted"), request, "unlisted")
        self.assertFalse(reply["ok"])
        self.assertEqual(mail_to(self.host, "h1"), [])

    def test_the_local_link_endpoint_cannot_claim_the_trust(self) -> None:
        self.link_up()
        request = {"id": "r1", "op": "send", "body": {"to": "g1", "text": "x", "from": {"id": "tab-b"}}}
        payload = {"op": "guest-call", "guest": LABEL, "request": request, "peer": rexlink.peer_id(REX_NAME), "rex": REX_NAME}
        self.post(payload, 0)
        self.assertEqual(self.guest_mail(), [("tab-b@windows", "x")])

    def test_a_machine_that_names_itself_windows_does_not_pose_as_the_host(self) -> None:
        peer = self.inbox_peer("windows")
        self.link_up()
        self.assertTrue(self.push(peer)["ok"])
        self.assertEqual(self.guest_mail(), [(f"tab-b@windows-{INBOX_ID[:4]}", "pushed")])
        error, text = self.guest_sends(f"tab-b@windows-{INBOX_ID[:4]}")
        self.assertFalse(error, text)
        self.assertEqual([r["body"]["to"] for r in self.queued_for_inbox_peer()], ["tab-b"])


class GuestLabelTest(RexGuestCase):
    def test_a_machine_in_the_host_inbox_does_not_take_the_name_of_a_rex_host_of_the_guest(self) -> None:
        self.configure(self.guest, rexHosts=[REX_LABEL])
        self.configure(self.host, rexHosts=[])
        peer = self.inbox_peer(REX_NAME)
        self.link_up()
        self.assertTrue(self.push(peer)["ok"])
        self.assertEqual(self.guest_mail(), [(f"tab-b@office-pc-{INBOX_ID[:6]}", "pushed")])

    def test_a_machine_in_the_host_inbox_does_not_take_the_name_of_a_peer_in_the_guest_inbox(self) -> None:
        self.configure(self.guest, rexInbox=True)
        self.assertEqual(rex_inbox.assign_label(self.guest, "b" * 32, "desk"), "desk")
        peer = self.inbox_peer("desk")
        self.link_up()
        self.assertTrue(self.push(peer)["ok"])
        self.assertEqual(self.guest_mail(), [(f"tab-b@desk-{INBOX_ID[:6]}", "pushed")])

    def test_a_machine_in_the_host_inbox_does_not_take_the_replies_of_a_rex_host_only_the_host_lists(self) -> None:
        peer = self.inbox_peer(REX_NAME)
        self.link_up()
        real = self.from_a()
        self.pull()
        self.assertTrue(self.push(peer)["ok"])
        renamed = f"tab-b@{REX_NAME}-{INBOX_ID[:4]}"
        self.assertEqual(self.guest_mail(), [(f"tab-b@{REX_NAME}", "hi"), (renamed, "pushed")])
        error, text = self.guest_sends(f"tab-b@{REX_NAME}", reply_to=real)
        self.assertFalse(error, text)
        self.assertEqual((self.replies_at_a(), self.queued_for_inbox_peer()), ([(rexlink.own_id(self.host), "g1", "back")], []))
        error, text = self.guest_sends(renamed)
        self.assertFalse(error, text)
        self.assertEqual(([r["body"]["to"] for r in self.queued_for_inbox_peer()], len(self.a_got)), (["tab-b"], 1))


class GuestReplyTest(RexGuestCase):
    def received(self, lists_sender: bool = False, sender: Mapping[str, str] | None = None) -> str:
        if lists_sender:
            self.configure(self.guest, rexHosts=[REX_LABEL])
        self.link_up()
        rid = self.from_a(sender=sender)
        self.pull()
        self.assertEqual(len(mail_to(self.guest, "g1")), 1)
        return rid

    def assert_reply_came_from_the_host(self) -> None:
        self.assertEqual(self.replies_at_a(), [(rexlink.own_id(self.host), "g1", "back")])
        self.assertEqual(self.a_got[0][1]["body"]["to"], "tab-b")

    def test_a_reply_from_a_guest_that_does_not_list_the_sender_goes_back_through_the_host(self) -> None:
        rid = self.received()
        error, text = self.guest_sends("tab-b@office-pc", reply_to=rid)
        self.assertFalse(error, text)
        self.assert_reply_came_from_the_host()
        self.assertEqual(self.a_got[0][1]["body"]["replyTo"], rid)

    def test_a_reply_from_a_guest_that_lists_the_sender_goes_back_through_the_host(self) -> None:
        rid = self.received(lists_sender=True)
        error, text = self.guest_sends("tab-b@office-pc", reply_to=rid)
        self.assertFalse(error, text)
        self.assert_reply_came_from_the_host()

    def test_a_reply_by_the_sender_name_goes_back_through_the_host(self) -> None:
        self.received(sender={"id": "tab-b", "name": "my work"})
        error, text = self.guest_sends("my work@office-pc")
        self.assertFalse(error, text)
        self.assert_reply_came_from_the_host()

    def test_a_rex_host_that_is_also_a_hub_member_keeps_its_name_and_gets_the_reply_over_rex(self) -> None:
        self.write_host_policy([member_peer(label=REX_NAME)])
        rid = self.received()
        self.assertEqual(self.guest_mail(), [("tab-b@office-pc", "hi")])
        error, text = self.guest_sends("tab-b@office-pc", reply_to=rid)
        self.assertFalse(error, text)
        self.assert_reply_came_from_the_host()
        self.assertEqual(self.forwarded, [])

    def test_a_session_that_got_no_message_keeps_its_own_route(self) -> None:
        write_presence(self.guest, "g2")
        self.received(lists_sender=True)
        error, text = self.guest_sends("tab-b@office-pc", session="g2")
        self.assertFalse(error, text)
        self.assertEqual(self.replies_at_a(), [(rexlink.own_id(self.guest), "g2", "back")])

    def test_a_later_message_on_the_guests_own_route_takes_the_reply_back_there(self) -> None:
        self.received(lists_sender=True)
        direct = {"id": "m-00000000000000bb", "op": "send", "body": {"to": "g1", "text": "direct", "from": {"id": "tab-b"}}}
        self.assertTrue(self.guest_dispatcher.handle(rexlink.peer_id(REX_NAME), direct)["ok"])
        error, text = self.guest_sends("tab-b@office-pc")
        self.assertFalse(error, text)
        self.assertEqual(self.replies_at_a(), [(rexlink.own_id(self.guest), "g1", "back")])

    def test_a_reply_to_a_machine_that_pushed_is_queued_on_the_host(self) -> None:
        peer = self.inbox_peer()
        self.link_up()
        self.assertTrue(self.push(peer)["ok"])
        error, text = self.guest_sends("tab-b@laptop-a")
        self.assertFalse(error, text)
        self.assertIn("queued", text)
        (queued,) = self.queued_for_inbox_peer()
        self.assertEqual((queued["body"]["to"], queued["body"]["from"]["id"], queued["body"]["text"]), ("tab-b", "g1", "back"))

    def test_a_guest_session_that_another_peer_started_cannot_reply_through_the_host(self) -> None:
        self.received()
        self.guest_store.record_remote_tab("g1", "link:host", self.clock())
        error, text = self.guest_sends("tab-b@office-pc")
        self.assertTrue(error, text)
        self.assertIn("a peer machine started", text)
        self.assertEqual(self.a_got, [])

    def test_a_reply_to_a_pushed_message_needs_an_outbound_folder(self) -> None:
        peer = self.inbox_peer()
        self.link_up()
        self.assertTrue(self.push(peer)["ok"])
        self.configure(self.guest, network={"outboundFolders": []})
        with mock.patch.object(wsl, "to_guest_folders", lambda _folders, paths=None: []):
            error, text = self.guest_sends("tab-b@laptop-a")
        self.assertTrue(error, text)
        self.assertIn("outboundFolders", text)
        self.assertEqual(self.queued_for_inbox_peer(), [])

    def test_the_host_refuses_a_guest_that_names_a_machine_it_does_not_reach_or_another_operation(self) -> None:
        self.link_up()
        for peer in (rexlink.peer_id("unlisted"), rexlink.peer_id(INBOX_ID)):
            with self.subTest(peer=peer):
                payload = {"peer": peer, "request": {"id": "r1", "op": "send", "body": {"to": "tab-b", "text": "x"}}}
                with self.assertRaisesRegex(Exception, "does not reach"):
                    self.client_call(payload)
        for op in ("open", "close", "inventory"):
            with self.subTest(op=op):
                payload = {"peer": rexlink.peer_id(REX_NAME), "request": {"id": "r2", "op": op, "body": {}}}
                with self.assertRaisesRegex(Exception, "only to send"):
                    self.client_call(payload)
        self.assertEqual(self.a_got, [])

    def client_call(self, payload: Mapping[str, Any]) -> None:
        assert self.client is not None
        self.client.call("request", payload, 5)


class LateGuestTest(RexGuestCase):
    def setUp(self) -> None:
        super().setUp()
        self.configure(self.guest, rexHosts=[REX_LABEL])
        self.remember_guest_session("g1")

    def remember_guest_session(self, *ids: str, label: str = LABEL) -> None:
        rows = [wire.RemoteSession(i, i, "claude", "idle") for i in ids]
        self.host_store.put_inventory(f"link:{label}", json.dumps(wire.inventory_body(rows)), self.clock.at)

    def test_a_message_pulled_before_the_guest_links_is_held_and_then_delivered_once(self) -> None:
        self.from_a()
        self.from_a(to="h1", text="for the host")
        self.pull()
        self.assertEqual([m["text"] for m in mail_to(self.host, "h1")], ["for the host"])
        self.assertEqual(len(self.acked()), 1)
        for _ in range(5):
            self.pull()
        self.assertEqual(self.notices(), [])
        self.link_up()
        for _ in range(10):
            self.pull()
        self.assertEqual(self.guest_mail(), [("tab-b@office-pc", "hi")])
        self.assertEqual(len(self.acked()), 2)
        self.assertEqual(self.notices(), [])

    def test_a_later_message_does_not_pass_a_held_one_for_the_same_session(self) -> None:
        self.from_a(text="one")
        self.pull()
        self.link_up()
        self.from_a(text="two")
        for _ in range(10):
            self.pull()
        self.assertEqual([text for _sender, text in self.guest_mail()], ["one", "two"])

    def test_a_guest_that_links_during_a_pull_gets_the_messages_in_order(self) -> None:
        dispatch = self.host_dispatcher.handle

        def link_after_the_first(peer: str, request: object) -> dict[str, Any]:
            reply = dispatch(peer, request)
            if self.client is None:
                self.link_up()
            return reply

        self.host_loop = PullLoop(self.transport(self.host), lambda: configured_hosts(self.host), link_after_the_first, self.logs.append)
        self.from_a(text="one")
        self.from_a(text="two")
        for _ in range(10):
            self.pull()
        self.assertEqual([text for _sender, text in self.guest_mail()], ["one", "two"])

    def test_a_held_message_is_refused_after_the_time_limit_and_its_sender_is_told_once(self) -> None:
        self.from_a()
        self.pull()
        self.pull(120_000)
        self.assertEqual((self.acked(), self.notices()), ([], []))
        self.pull(120_000)
        self.assertEqual(len(self.acked()), 1)
        for _ in range(5):
            self.pull(20_000)
        (notice,) = self.notices()
        self.assertIn("guest-unreachable", notice)

    def test_a_session_that_no_guest_listed_is_refused_at_once(self) -> None:
        self.from_a(to="nobody")
        self.pull()
        (notice,) = self.notices()
        self.assertIn("no-session", notice)

    def test_a_session_of_a_linked_guest_is_not_held(self) -> None:
        self.link_up()
        self.remember_guest_session("closed")
        self.from_a(to="closed")
        self.pull()
        (notice,) = self.notices()
        self.assertIn("no-session", notice)

    def test_nothing_is_held_while_the_link_is_off(self) -> None:
        self.configure(self.host, network={"network": "lan", "bind": "192.168.1.5", "wslLink": False})
        self.from_a()
        self.pull()
        self.assertEqual(len(self.notices()), 1)

    def test_held_mail_uses_none_of_the_rate_budget_while_another_guest_is_linked(self) -> None:
        self.remember_guest_session("elsewhere", label="wsl-other")
        self.link_up()
        self.from_a(to="elsewhere")
        for _ in range(8):
            self.pull(12_000)
        self.assertEqual(self.host_dispatcher._sent, {})  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.notices(), [])

    def test_a_stop_after_the_guest_stored_a_message_owes_no_notice(self) -> None:
        self.link_up()
        self.from_a()
        self.stop_before_the_seen_list_and_start_again()
        self.assertEqual(len(self.guest_mail()), 1)
        self.drop_link()
        wait_for(self, lambda: self.hub.connected() == [], "the guest to leave")
        self.pull()
        self.assertEqual(self.notices(), [])
        self.link_up()
        for _ in range(10):
            self.pull()
        self.assertEqual((len(self.guest_mail()), len(self.acked()), self.notices()), (1, 1, []))

    def test_a_notice_owed_for_a_message_that_waits_behind_a_held_one_is_dropped(self) -> None:
        self.from_a(text="one")
        second = self.from_a(text="two")
        folder = self.a.path("to", rexlink.own_id(self.host))
        (name,) = [n for n in os.listdir(folder) if second in Path(folder, n).read_text(encoding="utf-8")]
        self.host_loop._owe(REX_NAME, name, {"id": second, "body": {"to": "g1", "from": {"id": "tab-b"}}}, "no-session")  # pyright: ignore[reportPrivateUsage]
        self.pull()
        self.link_up()
        for _ in range(10):
            self.pull()
        self.assertEqual(([text for _sender, text in self.guest_mail()], self.notices()), (["one", "two"], []))


class HostRedeliveryTest(RexGuestCase):
    def test_a_stop_after_a_delivery_owes_no_notice_when_the_session_has_closed_since(self) -> None:
        self.from_a(to="h1")
        self.stop_before_the_seen_list_and_start_again()
        self.assertEqual(len(mail_to(self.host, "h1")), 1)
        os.remove(os.path.join(self.host, "sessions", "h1.json"))
        for _ in range(3):
            self.pull()
        self.assertEqual((len(mail_to(self.host, "h1")), len(self.acked()), self.notices()), (1, 1, []))


class HostPeerTest(RexGuestCase):
    def test_the_host_itself_still_sends_into_the_guest_as_windows(self) -> None:
        self.link_up()
        reply = self.hub.call_guest(LABEL, HOST_PEER, {"id": "r1", "op": "send", "body": {"to": "g1", "text": "x", "from": {"id": "h1"}}})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self.guest_mail(), [("h1@windows", "x")])


if __name__ == "__main__":
    unittest.main()
