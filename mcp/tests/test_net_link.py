from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import unittest
from collections.abc import Callable, Mapping
from typing import Any, ClassVar
from unittest import mock

from ide_agent_tabs.messaging.store import mail_to, stored_for
from ide_agent_tabs.net import client as net_client
from ide_agent_tabs.net import dispatch, link, link_host, wire, wsl
from ide_agent_tabs.net.audit import audit_path
from ide_agent_tabs.net.client import NetClientError
from ide_agent_tabs.net.dispatch import GUEST_INVENTORY_MAX_AGE_MS, NetDispatcher
from ide_agent_tabs.net.identity import format_digest
from ide_agent_tabs.net.link_guest import LinkClient
from ide_agent_tabs.net.link_host import (
    CALL_TIMEOUT_S,
    CONNECTED_S,
    HOST_PEER,
    LINK_VERSION,
    MAX_GUESTS,
    MAX_QUEUED,
    LinkError,
    LinkHub,
    guest_peer_id,
    is_link_peer,
    member_grant,
)
from ide_agent_tabs.net.link_relay import Relay
from ide_agent_tabs.net.origin import Caller
from ide_agent_tabs.net.outbound import Outbound, OutboundError
from ide_agent_tabs.net.policy import Hub, PeerGrant, Policy, load_network_config, policy_path, save_policy
from ide_agent_tabs.net.store import NetStore
from ide_agent_tabs.shared import client as shared_client
from ide_agent_tabs.shared.state import server_dir
from outbound_support import OTHER, PEER, Ticks, write_config
from support import Clock as SecondsClock
from support import temp_home
from test_net_dispatch import HELP, FakeService, write_presence

LABEL = "wsl-ubuntu"
SESSION = "0123456789abcdef"
OTHER_SESSION = "fedcba9876543210"
HUB_ID = "0" * 32
WIRE_DEVICE = format_digest(hashlib.sha256(b"a device").digest())
FOLDER_REFUSED = {"re": "r3", "ok": False, "refused": True, "reason": "folder-not-allowed"}


def wait_for(test: unittest.TestCase, condition: Callable[[], bool], what: str, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            test.fail(f"timed out waiting for {what}")
        time.sleep(0.005)


class Outcome:
    def __init__(self, work: Callable[[], Any]) -> None:
        self.done = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None
        self._work = work
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            self.value = self._work()
        except BaseException as error:  # noqa: BLE001 - the test inspects the failure
            self.error = error
        finally:
            self.done.set()

    def wait(self, test: unittest.TestCase, timeout_s: float = 2.0) -> None:
        if not self.done.wait(timeout_s):
            test.fail("the call did not finish")


def member_peer(device_id: str = PEER, label: str = "pc", **changes: Any) -> PeerGrant:
    fields: dict[str, Any] = {
        "device_id": device_id,
        "label": label,
        "address": "192.168.1.9",
        "member": True,
        "max_tabs": 4,
        "opens_per_hour": 30,
        "messages_per_minute": 60,
    }
    fields.update(changes)
    return PeerGrant(**fields)


class SeamHelpersTest(unittest.TestCase):
    def test_link_peer_ids_carry_the_prefix(self) -> None:
        self.assertEqual(guest_peer_id(LABEL), "link:wsl-ubuntu")
        self.assertTrue(is_link_peer("link:wsl-ubuntu"))
        self.assertTrue(is_link_peer(HOST_PEER))
        self.assertFalse(is_link_peer(PEER))
        self.assertFalse(is_link_peer(""))

    def test_a_member_grant_uses_the_defaults(self) -> None:
        grant = member_grant(PEER, "pc")
        self.assertEqual(
            (grant.device_id, grant.label, grant.member, grant.address, grant.max_tabs, grant.opens_per_hour, grant.messages_per_minute),
            (PEER, "pc", True, "", 4, 30, 60),
        )

    def test_a_member_grant_takes_valid_limits_and_ignores_the_rest(self) -> None:
        grant = member_grant(PEER, "pc", {"maxTabs": 7, "opensPerHour": 0, "messagesPerMinute": 99})
        self.assertEqual((grant.max_tabs, grant.opens_per_hour, grant.messages_per_minute), (7, 0, 99))
        for bad in (True, -1, "9", 2.5, None):
            with self.subTest(bad=bad):
                grant = member_grant(PEER, "pc", {"maxTabs": bad, "opensPerHour": bad, "messagesPerMinute": bad})
                self.assertEqual((grant.max_tabs, grant.opens_per_hour, grant.messages_per_minute), (4, 30, 60))

    def test_the_host_label_avoids_a_taken_label(self) -> None:
        self.assertEqual(link.host_label({"pc"}), "windows")
        self.assertEqual(link.host_label({"windows", "pc"}), "windows-host")
        self.assertEqual(link.host_label({"windows", "windows-host"}), "windows-host-2")


class HubCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self, "iat-hub-")
        self.folder = temp_home(self, "iat-hubf-")
        write_config(self.home, network="lan", bind="192.168.1.5", memberFolders=[self.folder], outboundFolders=[self.folder])
        self.clock = SecondsClock(1000.0)
        self.dispatched: list[tuple[str, object]] = []
        self.forwarded: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.connected: list[str] = []
        self.forward_error: Exception | None = None
        self.hub = LinkHub(
            self.home, self.dispatch, clock=self.clock, forward=self.forward, on_connect=self.connected.append, log=lambda _message: None
        )
        self.addCleanup(self.hub.close)

    def save_policy(self, peers: list[PeerGrant], generation: int = 0) -> None:
        save_policy(self.home, Policy(tuple(peers), generation, Hub(HUB_ID, "home")))

    def dispatch(self, peer: str, request: object) -> dict[str, Any]:
        self.dispatched.append((peer, request))
        return {"re": "r1", "ok": True}

    def forward(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.forwarded.append((args, kwargs))
        if self.forward_error is not None:
            raise self.forward_error
        return {"re": "r1", "ok": True, "body": {"forwarded": True}}

    def hello(self, label: Any = LABEL, session: Any = SESSION, **changes: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": "hello", "guest": label, "session": session, "version": "0.15.0", "link": LINK_VERSION}
        payload.update(changes)
        return self.hub.handle(payload)

    def poll(self, session: str = SESSION, wait: float | None = 0, label: str = LABEL) -> dict[str, Any]:
        payload: dict[str, Any] = {"op": "poll", "guest": label, "session": session}
        if wait is not None:
            payload["wait"] = wait
        return self.hub.handle(payload)

    def bye(self, session: str = SESSION) -> dict[str, Any]:
        return self.hub.handle({"op": "bye", "guest": LABEL, "session": session})

    def link_up(self) -> None:
        self.assertEqual(self.hello(), {"ok": True, "link": LINK_VERSION, "guest": LABEL})

    def collect(self, count: int) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        deadline = time.monotonic() + 2.0
        while len(found) < count:
            self.assertLess(time.monotonic(), deadline, "the queued calls did not arrive")
            found.extend(self.poll().get("requests", []))
            time.sleep(0.002)
        return found


class HelloTest(HubCase):
    def test_a_valid_hello_links_the_guest(self) -> None:
        self.assertEqual(self.hello(), {"ok": True, "link": LINK_VERSION, "guest": LABEL})
        self.assertEqual(self.hub.connected(), [LABEL])
        self.assertEqual(self.hub.guest_versions(), {LABEL: "0.15.0"})
        self.assertEqual(self.connected, ["link:wsl-ubuntu"])

    def test_a_bad_label_is_refused(self) -> None:
        for label in ("", "WSL-Ubuntu", "wsl ubuntu", "a" * 33, "wsl_ubuntu", None, 5):
            with self.subTest(label=label):
                self.assertEqual(self.hello(label=label), {"error": "guest must be a label"})
        self.assertEqual(self.hub.connected(), [])

    def test_a_bad_session_is_refused(self) -> None:
        for session in ("", "xyz", "0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", None, 5):
            with self.subTest(session=session):
                self.assertEqual(self.hello(session=session), {"error": "session must be 16 hex characters"})

    def test_another_link_version_is_refused(self) -> None:
        for version in (0, 2, "1", None):
            with self.subTest(version=version):
                reply = self.hello(link=version)
                self.assertIn("speaks WSL link version 1", reply["error"])
        payload = {"op": "hello", "guest": LABEL, "session": SESSION, "version": "0.15.0"}
        self.assertIn("speaks WSL link version 1", self.hub.handle(payload)["error"])

    def test_a_label_held_by_a_policy_peer_is_refused(self) -> None:
        self.save_policy([member_peer(label=LABEL)])
        reply = self.hello()
        self.assertIn(f"already labeled {LABEL}", reply["error"])
        self.assertEqual(self.hub.connected(), [])

    def test_an_unreadable_policy_does_not_block_the_hello(self) -> None:
        os.makedirs(os.path.dirname(policy_path(self.home)), exist_ok=True)
        with open(policy_path(self.home), "w", encoding="utf-8") as f:
            f.write("{")
        self.link_up()

    def test_the_hello_is_refused_when_the_network_is_off(self) -> None:
        write_config(self.home, network="off")
        self.assertIn("is off on the Windows host", self.hello()["error"])
        self.assertEqual(self.hub.connected(), [])

    def test_the_hello_is_refused_when_the_link_is_off(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5", wslLink=False)
        self.assertIn("is off on the Windows host", self.hello()["error"])

    def test_every_op_is_refused_when_the_link_is_off(self) -> None:
        self.link_up()
        write_config(self.home, network="lan", bind="192.168.1.5", wslLink=False)
        for payload in ({"op": "poll", "guest": LABEL, "session": SESSION, "wait": 0}, {"op": "peers", "guest": LABEL, "session": SESSION}):
            with self.subTest(op=payload["op"]):
                self.assertIn("is off on the Windows host", self.hub.handle(payload)["error"])

    def test_the_tailscale_mode_enables_the_link(self) -> None:
        write_config(self.home, network="tailscale", bind="100.64.0.5")
        self.link_up()

    def test_payloads_that_are_not_objects_or_ops_are_refused(self) -> None:
        for payload in (None, [], "hello", 5):
            with self.subTest(payload=payload):
                self.assertEqual(self.hub.handle(payload), {"error": "send a JSON object"})
        self.assertEqual(self.hub.handle({"op": "nope"}), {"error": "unknown op"})
        self.assertEqual(self.hub.handle({}), {"error": "unknown op"})

    def test_ops_from_a_guest_that_sent_no_hello_are_refused(self) -> None:
        for op in ("poll", "bye", "reply", "peers", "request"):
            with self.subTest(op=op):
                self.assertEqual(self.hub.handle({"op": op, "guest": LABEL, "session": SESSION}), {"error": "this guest sent no hello"})
        self.assertEqual(self.hub.handle({"op": "poll", "guest": "BAD", "session": SESSION}), {"error": "guest must be a label"})

    def test_ops_with_another_session_or_none_are_refused(self) -> None:
        self.link_up()
        for session in (OTHER_SESSION, None):
            for payload in (
                {"op": "reply", "id": "c1", "reply": {"ok": True}},
                {"op": "peers"},
                {"op": "request", "peer": HOST_PEER, "request": {"id": "r1"}},
            ):
                with self.subTest(op=payload["op"], session=session):
                    sent = {**payload, "guest": LABEL, **({} if session is None else {"session": session})}
                    self.assertEqual(self.hub.handle(sent), {"error": "this guest's link session ended; send hello again"})
        self.assertEqual(self.dispatched, [])
        self.bye()
        self.assertIn("session ended", self.hub.handle({"op": "peers", "guest": LABEL, "session": SESSION})["error"])

    def test_the_same_session_can_say_hello_again(self) -> None:
        self.link_up()
        self.link_up()
        self.assertEqual(self.hub.connected(), [LABEL])

    def test_a_second_session_is_refused_while_the_first_is_live(self) -> None:
        self.link_up()
        reply = self.hello(session=OTHER_SESSION)
        self.assertIn(f"already holds the link as {LABEL}", reply["error"])
        self.assertEqual(self.poll(), {"requests": []})
        self.assertEqual(self.connected, ["link:wsl-ubuntu"])

    def test_the_second_session_is_refused_up_to_the_connected_limit(self) -> None:
        self.link_up()
        self.clock.at += CONNECTED_S
        self.assertIn("already holds the link", self.hello(session=OTHER_SESSION)["error"])

    def test_a_second_session_is_accepted_after_bye(self) -> None:
        self.link_up()
        self.assertEqual(self.bye(), {"ok": True})
        self.assertEqual(self.hello(session=OTHER_SESSION)["ok"], True)
        self.assertEqual(self.hub.connected(), [LABEL])
        self.assertEqual(self.connected, ["link:wsl-ubuntu", "link:wsl-ubuntu"])

    def test_a_second_session_is_accepted_after_the_connected_limit_passes(self) -> None:
        self.link_up()
        self.clock.at += CONNECTED_S + 1
        self.assertEqual(self.hub.connected(), [])
        self.assertEqual(self.hello(session=OTHER_SESSION)["ok"], True)
        self.assertEqual(self.poll(session=SESSION), {"gone": True})
        self.assertEqual(self.poll(session=OTHER_SESSION), {"requests": []})

    def test_at_most_max_guests_link_at_once(self) -> None:
        for number in range(MAX_GUESTS):
            self.assertEqual(self.hello(label=f"wsl-{number}")["ok"], True)
        self.assertEqual(self.hello(label="wsl-extra"), {"error": "too many WSL guests are linked"})
        self.assertEqual(self.hello(label="wsl-0")["ok"], True)

    def test_a_guest_that_left_or_stopped_polling_gives_its_slot_to_a_new_one(self) -> None:
        for number in range(MAX_GUESTS):
            self.assertEqual(self.hello(label=f"wsl-{number}")["ok"], True)
        self.assertEqual(self.hub.handle({"op": "bye", "guest": "wsl-0", "session": SESSION}), {"ok": True})
        self.assertEqual(self.hello(label="wsl-new")["ok"], True)
        self.assertEqual(self.hello(label="wsl-extra"), {"error": "too many WSL guests are linked"})
        self.clock.at += CONNECTED_S + 1
        self.assertEqual(self.hello(label="wsl-extra")["ok"], True)
        self.assertEqual(self.hub.connected(), ["wsl-extra"])

    def test_a_stopped_hub_refuses_the_hello(self) -> None:
        self.hub.close()
        self.assertEqual(self.hello(), {"error": "the server is stopping"})

    def test_a_non_string_version_is_stored_as_empty(self) -> None:
        self.hello(version=5)
        self.assertEqual(self.hub.guest_versions(), {LABEL: ""})


class ConnectionTest(HubCase):
    def test_a_guest_stays_connected_while_it_polls(self) -> None:
        self.link_up()
        self.clock.at += 40
        self.poll()
        self.clock.at += 40
        self.assertEqual(self.hub.connected(), [LABEL])
        self.clock.at += CONNECTED_S
        self.assertEqual(self.hub.connected(), [])
        self.assertEqual(self.hub.guest_versions(), {})

    def test_connected_labels_are_sorted(self) -> None:
        self.hello(label="wsl-b", session=SESSION)
        self.hello(label="wsl-a", session=OTHER_SESSION)
        self.assertEqual(self.hub.connected(), ["wsl-a", "wsl-b"])

    def test_bye_with_another_session_changes_nothing(self) -> None:
        self.link_up()
        self.assertEqual(self.bye(OTHER_SESSION), {"ok": False})
        self.assertEqual(self.hub.connected(), [LABEL])

    def test_bye_unlinks_the_guest_and_ends_its_polls(self) -> None:
        self.link_up()
        self.assertEqual(self.bye(), {"ok": True})
        self.assertEqual(self.hub.connected(), [])
        self.assertEqual(self.poll(), {"gone": True})

    def test_a_waiting_poll_ends_with_gone_when_the_guest_says_bye(self) -> None:
        self.link_up()
        outcome = Outcome(lambda: self.poll(wait=5))
        self.bye()
        outcome.wait(self)
        self.assertEqual(outcome.value, {"gone": True})

    def test_an_idle_poll_returns_no_requests(self) -> None:
        self.link_up()
        self.assertEqual(self.poll(), {"requests": []})
        self.assertEqual(self.poll(wait=-1, session=OTHER_SESSION), {"gone": True})


class CallGuestTest(HubCase):
    def test_a_call_round_trips_through_poll_and_reply(self) -> None:
        self.link_up()
        request = {"id": "r1", "op": "send", "body": {"to": "g1"}}

        def answer() -> None:
            polled = self.poll(wait=5)
            call = polled["requests"][0]
            self.assertEqual((call["peer"], call["request"]), ("link:host", request))
            self.assertEqual(
                self.hub.handle(
                    {
                        "op": "reply",
                        "guest": LABEL,
                        "session": SESSION,
                        "id": call["id"],
                        "reply": {"re": "r1", "ok": True, "body": {"id": "m-1"}},
                    }
                ),
                {"ok": True},
            )

        responder = Outcome(answer)
        reply = self.hub.call_guest(LABEL, HOST_PEER, request, 2)
        responder.wait(self)
        self.assertIsNone(responder.error)
        self.assertEqual(reply, {"re": "r1", "ok": True, "body": {"id": "m-1"}})

    def test_polled_calls_move_to_pending_and_a_reply_for_them_is_used_once(self) -> None:
        self.link_up()
        outcome = Outcome(lambda: self.hub.call_guest(LABEL, "peer-id", {"id": "r1"}, 2))
        call = self.collect(1)[0]
        self.assertEqual(self.poll(), {"requests": []})
        reply = {"re": "r1", "ok": True}
        self.assertEqual(
            self.hub.handle({"op": "reply", "guest": LABEL, "session": SESSION, "id": call["id"], "reply": reply}), {"ok": True}
        )
        self.assertEqual(
            self.hub.handle({"op": "reply", "guest": LABEL, "session": SESSION, "id": call["id"], "reply": reply}), {"ok": False}
        )
        outcome.wait(self)
        self.assertEqual(outcome.value, reply)

    def test_a_reply_for_an_unknown_call_is_refused(self) -> None:
        self.link_up()
        self.assertEqual(
            self.hub.handle({"op": "reply", "guest": LABEL, "session": SESSION, "id": "nope", "reply": {"ok": True}}), {"ok": False}
        )

    def test_a_call_that_gets_no_answer_times_out_and_leaves_no_queue(self) -> None:
        self.link_up()
        with self.assertRaises(LinkError) as caught:
            self.hub.call_guest(LABEL, HOST_PEER, {"id": "r1"}, 0.05)
        self.assertIn("did not answer", str(caught.exception))
        self.assertEqual(self.poll(), {"requests": []})

    def test_a_call_that_was_polled_but_never_answered_times_out(self) -> None:
        self.link_up()
        outcome = Outcome(lambda: self.hub.call_guest(LABEL, HOST_PEER, {"id": "r1"}, 0.2))
        call = self.collect(1)[0]
        outcome.wait(self)
        self.assertIn("did not answer", str(outcome.error))
        late = {"op": "reply", "guest": LABEL, "session": SESSION, "id": call["id"], "reply": {"ok": True}}
        self.assertEqual(self.hub.handle(late), {"ok": False})

    def test_only_a_request_the_guest_took_counts_as_unanswered(self) -> None:
        self.link_up()
        with self.assertRaises(LinkError) as never_taken:
            self.hub.call_guest(LABEL, HOST_PEER, {"id": "r1"}, 0.05)
        outcome = Outcome(lambda: self.hub.call_guest(LABEL, HOST_PEER, {"id": "r2"}, 10))
        self.collect(1)
        self.bye()
        outcome.wait(self)
        self.assertIsInstance(outcome.error, LinkError)
        self.assertNotIsInstance(never_taken.exception, link_host.LinkUnanswered)
        self.assertIsInstance(outcome.error, link_host.LinkUnanswered)

    def test_a_guest_that_never_linked_is_not_linked(self) -> None:
        with self.assertRaises(LinkError) as caught:
            self.hub.call_guest("wsl-other", HOST_PEER, {})
        self.assertIn("wsl-other is not linked", str(caught.exception))

    def test_a_guest_that_stopped_polling_is_not_linked(self) -> None:
        self.link_up()
        self.clock.at += CONNECTED_S + 1
        with self.assertRaises(LinkError) as caught:
            self.hub.call_guest(LABEL, HOST_PEER, {})
        self.assertIn("is not linked", str(caught.exception))

    def test_a_guest_that_said_bye_is_not_linked(self) -> None:
        self.link_up()
        self.bye()
        with self.assertRaises(LinkError):
            self.hub.call_guest(LABEL, HOST_PEER, {})

    def test_the_queue_holds_at_most_max_queued_calls(self) -> None:
        self.link_up()
        outcomes = [Outcome(lambda: self.hub.call_guest(LABEL, HOST_PEER, {"id": "r"}, 5)) for _ in range(MAX_QUEUED)]
        self.assertEqual(len(self.collect(MAX_QUEUED)), MAX_QUEUED)
        with self.assertRaises(LinkError) as caught:
            self.hub.call_guest(LABEL, HOST_PEER, {"id": "extra"}, 0.05)
        self.assertIn("too many requests waiting", str(caught.exception))
        self.hub.close()
        for outcome in outcomes:
            outcome.wait(self)
            self.assertIn("did not answer", str(outcome.error))

    def test_a_new_session_fails_the_calls_waiting_on_the_old_one(self) -> None:
        self.link_up()
        outcome = Outcome(lambda: self.hub.call_guest(LABEL, HOST_PEER, {"id": "r1"}, 5))
        self.collect(1)
        self.clock.at += CONNECTED_S + 1
        self.hello(session=OTHER_SESSION)
        outcome.wait(self)
        self.assertIn("did not answer", str(outcome.error))

    def test_close_fails_the_calls_that_are_waiting(self) -> None:
        self.link_up()
        queued = Outcome(lambda: self.hub.call_guest(LABEL, HOST_PEER, {"id": "r1"}, 5))
        self.collect(1)
        waiting = Outcome(lambda: self.hub.call_guest(LABEL, HOST_PEER, {"id": "r2"}, 5))
        self.collect(1)
        self.hub.close()
        queued.wait(self)
        waiting.wait(self)
        self.assertIn("did not answer", str(queued.error))
        self.assertIn("did not answer", str(waiting.error))
        self.assertEqual(self.hub.connected(), [])
        with self.assertRaises(LinkError):
            self.hub.call_guest(LABEL, HOST_PEER, {})


class PeersTest(HubCase):
    def test_peers_lists_only_members_with_their_limits(self) -> None:
        self.save_policy(
            [
                member_peer(PEER, "pc", max_tabs=7, opens_per_hour=11, messages_per_minute=13),
                member_peer(OTHER, "laptop", member=False, max_tabs=1),
            ],
            generation=5,
        )
        self.link_up()
        config = load_network_config(self.home)[0]
        self.assertEqual(
            self.hub.handle({"op": "peers", "guest": LABEL, "session": SESSION}),
            {
                "network": "lan",
                "generation": 5,
                "outboundFolders": list(config.outbound_folders),
                "memberFolders": list(config.member_folders),
                "peers": [{"id": PEER, "label": "pc", "maxTabs": 7, "opensPerHour": 11, "messagesPerMinute": 13}],
            },
        )
        self.assertEqual(config.member_folders, (self.folder,))

    def test_peers_with_no_members_is_empty(self) -> None:
        self.link_up()
        self.assertEqual(self.hub.handle({"op": "peers", "guest": LABEL, "session": SESSION})["peers"], [])

    def test_an_unreadable_policy_is_an_error(self) -> None:
        self.link_up()
        os.makedirs(os.path.dirname(policy_path(self.home)), exist_ok=True)
        with open(policy_path(self.home), "w", encoding="utf-8") as f:
            f.write("{")
        self.assertEqual(
            self.hub.handle({"op": "peers", "guest": LABEL, "session": SESSION}), {"error": "the host's peer policy can't be read"}
        )


class RequestTest(HubCase):
    def request(self, peer: object, request: object, **extra: Any) -> dict[str, Any]:
        return self.hub.handle({"op": "request", "guest": LABEL, "session": SESSION, "peer": peer, "request": request, **extra})

    def test_a_request_to_the_host_goes_to_the_dispatcher_as_the_link_peer(self) -> None:
        self.link_up()
        request = {"id": "r1", "op": "send", "body": {"to": "h1"}}
        self.assertEqual(self.request(HOST_PEER, request), {"reply": {"re": "r1", "ok": True}})
        self.assertEqual(self.dispatched, [("link:wsl-ubuntu", request)])
        self.assertEqual(self.forwarded, [])

    def test_the_host_peer_takes_any_request_shape(self) -> None:
        self.link_up()
        self.request(HOST_PEER, {"anything": 1})
        self.assertEqual(self.dispatched, [("link:wsl-ubuntu", {"anything": 1})])

    def test_a_request_to_a_device_is_forwarded_for_the_allowed_ops(self) -> None:
        self.link_up()
        for op in link_host.FORWARDED_OPS:
            with self.subTest(op=op):
                self.forwarded.clear()
                reply = self.request(PEER, {"id": "r-" + op, "op": op, "body": {"x": 1}}, timeout=12)
                self.assertEqual(reply, {"reply": {"re": "r1", "ok": True, "body": {"forwarded": True}}})
                self.assertEqual(self.forwarded, [((self.home, PEER, op, {"x": 1}), {"timeout": 12.0, "request_id": "r-" + op})])
        self.assertEqual(self.dispatched, [])

    def test_a_request_to_a_device_is_refused_for_the_other_ops(self) -> None:
        self.link_up()
        for op in ("introduce", "remove", "rekey", "poll", "", None, 5):
            with self.subTest(op=op):
                reply = self.request(PEER, {"id": "r1", "op": op, "body": {}})
                self.assertEqual(reply, {"error": "a guest forwards only send, open, close and inventory"})
        self.assertEqual(self.forwarded, [])

    def test_a_forwarded_request_needs_a_body_and_an_id(self) -> None:
        self.link_up()
        for request in (
            {"id": "r1", "op": "send"},
            {"id": "r1", "op": "send", "body": []},
            {"op": "send", "body": {}},
            {"id": 4, "op": "send", "body": {}},
        ):
            with self.subTest(request=request):
                self.assertIn("forwards only", self.request(PEER, request)["error"])
        self.assertEqual(self.forwarded, [])

    def test_a_request_needs_a_peer_and_a_request_object(self) -> None:
        self.link_up()
        for peer, request in ((None, {"id": "r"}), (5, {"id": "r"}), (HOST_PEER, "text"), (HOST_PEER, None), (PEER, [])):
            with self.subTest(peer=peer, request=request):
                self.assertEqual(self.request(peer, request), {"error": "send {peer, request}"})

    def test_the_timeout_is_limited(self) -> None:
        self.link_up()
        cases = (
            (10, 10.0),
            (0.5, 0.5),
            (120, 120.0),
            (0, CALL_TIMEOUT_S),
            (-1, CALL_TIMEOUT_S),
            (121, CALL_TIMEOUT_S),
            (True, CALL_TIMEOUT_S),
            ("5", CALL_TIMEOUT_S),
        )
        for given, expected in cases:
            with self.subTest(timeout=given):
                self.forwarded.clear()
                self.request(PEER, {"id": "r1", "op": "send", "body": {}}, timeout=given)
                self.assertEqual(self.forwarded[0][1]["timeout"], expected)
        self.forwarded.clear()
        self.request(PEER, {"id": "r1", "op": "send", "body": {}})
        self.assertEqual(self.forwarded[0][1]["timeout"], CALL_TIMEOUT_S)

    def test_a_client_error_from_the_forward_becomes_an_error_reply(self) -> None:
        self.link_up()
        self.forward_error = NetClientError("peer unreachable")
        self.assertEqual(self.request(PEER, {"id": "r1", "op": "send", "body": {}}), {"error": "peer unreachable"})

    def test_a_forward_failure_that_is_not_a_client_error_propagates(self) -> None:
        self.link_up()
        self.forward_error = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self.request(PEER, {"id": "r1", "op": "send", "body": {}})


class RunningServersTest(unittest.TestCase):
    def test_servers_are_probed_in_order_and_only_verified_ones_return(self) -> None:
        home = temp_home(self)
        os.makedirs(server_dir(home))
        for name in ("state-47831.json", "state-47832.json", "state-47833.json", "state-abc.json", "notes.txt", "state-47831.json.lock"):
            with open(os.path.join(server_dir(home), name), "w", encoding="utf-8") as f:
                f.write("{}")
        probed: list[int] = []

        def probe(port: int, *_args: Any) -> shared_client.Probe:
            probed.append(port)
            return shared_client.Probe("free") if port == 47832 else shared_client.Probe("ours", {"port": port})

        def verified(_home: str, port: int, found: shared_client.Probe) -> str | None:
            if found.kind != "ours" or found.health is None or port == 47833:
                return None
            return f"token-{found.health['port']}"

        with mock.patch.object(shared_client, "probe", probe), mock.patch.object(shared_client, "verified_token", verified):
            found = shared_client.running_servers(home, [47830, 0, 47831])
        self.assertEqual(found, [(47830, "token-47830"), (47831, "token-47831")])
        self.assertEqual(probed, [47830, 47831, 47832, 47833])

    def test_no_state_folder_and_no_ports_give_nothing(self) -> None:
        home = temp_home(self)
        with mock.patch.object(shared_client, "probe", side_effect=AssertionError("nothing to probe")):
            self.assertEqual(shared_client.running_servers(home), [])
            self.assertEqual(shared_client.running_servers(home, [0]), [])


class LinkCase(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(link.reset)
        self.host = temp_home(self, "iat-lh-")
        self.guest = temp_home(self, "iat-lg-")
        self.hfolder = temp_home(self, "iat-lhf-")
        self.gfolder = temp_home(self, "iat-lgf-")
        write_config(self.host, network="lan", bind="192.168.1.5", memberFolders=[self.hfolder], outboundFolders=[self.hfolder])
        write_config(self.guest, memberFolders=[self.gfolder], outboundFolders=[self.gfolder])
        self.write_host_policy([member_peer()])
        write_presence(self.host, "h1")
        write_presence(self.guest, "g1")
        self.logs: list[str] = []
        self.clock = Ticks()
        self.host_service, self.guest_service = FakeService(), FakeService()
        self.host_dispatcher, self.host_store = self.dispatcher(self.host, self.host_service)
        self.guest_dispatcher, self.guest_store = self.dispatcher(self.guest, self.guest_service)
        self.fake_host = wsl.Host(self.host, "C:\\h", "py", "launcher", "0.15.0", "lan", True)
        self.forwarded: list[tuple[str, str, dict[str, Any]]] = []
        self.relays: list[threading.Thread] = []
        self.client: LinkClient | None = None
        for target, name, value in (
            (link, "guest_host", lambda home: self.fake_host if os.path.abspath(home) == self.guest else None),
            (wsl, "is_wsl", lambda *a, **k: False),
            (dispatch, "_on_windows", lambda: True),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.hub = LinkHub(self.host, self.host_dispatcher.handle, self.logs.append, forward=self.forward)
        link._hubs[os.path.abspath(self.host)] = self.hub

    def dispatcher(self, home: str, service: FakeService) -> tuple[NetDispatcher, NetStore]:
        store = NetStore(home)
        self.addCleanup(store.close)
        return NetDispatcher(home, lambda: service, self.clock, self.logs.append, store=store, claude_help=lambda: HELP), store

    def write_host_policy(self, peers: list[PeerGrant]) -> None:
        save_policy(self.host, Policy(tuple(peers), 3, Hub(HUB_ID, "home")))

    def forward(self, home: str, peer: str, op: str, body: Mapping[str, Any], *, timeout: float, request_id: str) -> dict[str, Any]:
        self.forwarded.append((peer, op, dict(body)))
        return wire.ok_reply(request_id, {"id": "m-0123456789abcdef"})

    def spawn_relay(self, *_args: Any, **_kwargs: Any) -> RelayProcess:
        process = RelayProcess(self.post)
        self.relays.append(process.thread)
        return process

    def post(self, payload: Mapping[str, Any], _timeout_ms: float) -> dict[str, Any] | None:
        return link.handle_local(self.host, json.loads(json.dumps(payload)), self.host_dispatcher.handle, self.logs.append)

    def link_up(self) -> LinkClient:
        spawn: Any = self.spawn_relay
        client = LinkClient(self.guest, self.guest_dispatcher.handle, self.logs.append, lambda: self.fake_host, spawn, LABEL)
        link._clients[os.path.abspath(self.guest)] = client
        self.client = client
        self.addCleanup(self.link_down)
        client.start()
        wait_for(self, lambda: client.connected, "the link", 3.0)
        return client

    def drop_link(self) -> None:
        assert self.client is not None
        self.client.stop()

    def link_down(self) -> None:
        if self.client is not None:
            self.client.stop()
        for thread in self.relays:
            thread.join(2)

    def remote(self, request_id: str, op: str, body: Mapping[str, Any], peer: str = PEER) -> dict[str, Any]:
        return self.host_dispatcher.handle(peer, {"id": request_id, "op": op, "body": dict(body)})

    def last_audit(self, home: str) -> dict[str, Any]:
        with open(audit_path(home), encoding="utf-8") as f:
            return json.loads(f.read().splitlines()[-1])


class RelayProcess:
    def __init__(self, post: Callable[[Mapping[str, Any], float], dict[str, Any] | None]) -> None:
        to_relay, from_guest = os.pipe()
        from_relay, to_guest = os.pipe()
        self.pid = 4242
        self.stdin = os.fdopen(from_guest, "wb")
        self.stdout = os.fdopen(from_relay, "rb")
        self._sink = os.fdopen(to_guest, "wb")
        self._source = os.fdopen(to_relay, "rb")
        relay = Relay(LABEL, "0.15.0", post, self._source, self._sink, end=lambda _code: None)
        self.thread = threading.Thread(target=self._run, args=(relay,), daemon=True)
        self.thread.start()

    def _run(self, relay: Relay) -> None:
        try:
            relay.run()
        finally:
            self._source.close()
            self.terminate()

    def terminate(self) -> None:
        try:
            self._sink.close()
        except OSError:
            pass

    def wait(self, _timeout: float | None = None) -> int:
        return 0


class PolicyViewTest(LinkCase):
    def policy_rows(self, home: str) -> list[tuple[str, str, bool]]:
        return [(p.label, p.device_id, p.member) for p in link.effective_policy(home).peers]

    def test_a_guest_holds_the_host_members_and_the_host_itself(self) -> None:
        self.link_up()
        self.assertEqual(self.policy_rows(self.guest), [("pc", PEER, True), ("windows", "link:host", True)])
        policy = link.effective_policy(self.guest)
        self.assertEqual(policy.generation, 3)
        self.assertEqual(policy.peers[0].max_tabs, 4)

    def test_the_host_is_named_windows_host_when_a_peer_is_labeled_windows(self) -> None:
        self.write_host_policy([member_peer(label="windows")])
        self.link_up()
        self.assertEqual(self.policy_rows(self.guest), [("windows", PEER, True), ("windows-host", "link:host", True)])

    def test_a_guest_without_a_link_has_no_peers(self) -> None:
        self.assertEqual(self.policy_rows(self.guest), [])

    def test_a_guest_reuses_the_cached_host_view_when_the_link_drops(self) -> None:
        self.link_up()
        self.assertEqual(len(self.policy_rows(self.guest)), 2)
        self.assertIsNotNone(link.host_view(self.guest))
        self.drop_link()
        self.assertEqual(len(self.policy_rows(self.guest)), 2)

    def test_the_host_gains_the_linked_guest(self) -> None:
        self.link_up()
        self.assertEqual(self.policy_rows(self.host), [("pc", PEER, True), (LABEL, "link:wsl-ubuntu", True)])

    def test_the_host_has_no_guest_before_the_link_is_up(self) -> None:
        self.assertEqual(self.policy_rows(self.host), [("pc", PEER, True)])
        self.assertEqual(link.connected_guests(self.host), [])

    def test_a_host_peer_with_the_guest_label_hides_the_guest(self) -> None:
        self.link_up()
        self.write_host_policy([member_peer(label=LABEL)])
        self.assertEqual(self.policy_rows(self.host), [(LABEL, PEER, True)])

    def test_a_send_to_a_label_a_peer_and_a_linked_guest_share_is_refused(self) -> None:
        self.link_up()
        outbound = Outbound(self.host)
        self.addCleanup(outbound.close)
        caller = Caller("h1", self.hfolder)
        self.assertEqual(outbound.send(caller, {"to": "g1@wsl-ubuntu", "text": "first"})["delivery"], "remote")
        self.write_host_policy([member_peer(), member_peer(OTHER, label=LABEL)])
        self.assertTrue(link.guest_clash(self.host, LABEL))
        self.assertFalse(link.guest_clash(self.host, "pc"))
        with self.assertRaises(OutboundError) as caught:
            outbound.send(caller, {"to": "g1@wsl-ubuntu", "text": "second"})
        self.assertIn("both labeled wsl-ubuntu", str(caught.exception))
        self.assertEqual([m["text"] for m in mail_to(self.guest, "g1")], ["first"])

    def test_the_status_names_the_role(self) -> None:
        self.assertEqual(link.status(self.host), {"role": "host", "guests": [], "versions": {}})
        self.link_up()
        self.assertEqual(link.status(self.host), {"role": "host", "guests": [LABEL], "versions": {LABEL: "0.15.0"}})
        self.assertEqual(link.status(self.guest)["role"], "guest")
        self.assertEqual(link.status(self.guest)["connected"], True)
        self.assertEqual(link.status(self.hfolder), {"role": None})


class ConfigViewTest(LinkCase):
    def test_a_guest_takes_the_host_mode_and_the_translated_folders(self) -> None:
        self.link_up()
        translated = "/mnt/c/Users/me/work"
        seen: list[list[str]] = []

        def to_guest(folders: list[str], paths: object = None) -> list[str]:
            seen.append(list(folders))
            return [translated, self.gfolder]

        with mock.patch.object(wsl, "to_guest_folders", to_guest):
            config = link.load_config(self.guest)
        self.assertEqual(config.network, "lan")
        self.assertEqual(config.member_folders, (self.gfolder, translated))
        self.assertEqual(config.outbound_folders, (self.gfolder, translated))
        self.assertEqual(seen, [[self.hfolder], [self.hfolder]])

    def test_a_guest_with_no_host_view_keeps_its_own_folders(self) -> None:
        with mock.patch.object(wsl, "to_guest_folders", lambda folders, paths=None: ["/never" for _ in folders]):
            config = link.load_config(self.guest)
        self.assertEqual(config.network, "lan")
        self.assertEqual(config.member_folders, (self.gfolder,))

    def test_a_host_reads_its_own_config(self) -> None:
        self.link_up()
        config = link.load_config(self.host)
        self.assertEqual((config.network, config.member_folders), ("lan", (self.hfolder,)))
        self.assertEqual(link.load_config(self.host), load_network_config(self.host)[0])


class MessageTest(LinkCase):
    def test_a_guest_send_is_delivered_on_the_host_from_the_guest_label(self) -> None:
        self.link_up()
        reply = link.send_request(self.guest, HOST_PEER, "send", {"to": "h1", "text": "hello host", "from": {"id": "g1", "name": "gee"}})
        self.assertTrue(reply["ok"])
        self.assertEqual([(m["from"]["id"], m["text"]) for m in mail_to(self.host, "h1")], [("g1@wsl-ubuntu", "hello host")])

    def test_a_host_send_is_delivered_in_the_guest_from_windows(self) -> None:
        self.link_up()
        reply = link.send_request(self.host, "link:wsl-ubuntu", "send", {"to": "g1", "text": "hello guest", "from": {"id": "h1"}})
        self.assertTrue(reply["ok"])
        self.assertEqual([(m["from"]["id"], m["text"]) for m in mail_to(self.guest, "g1")], [("h1@windows", "hello guest")])

    def test_a_host_send_to_the_guest_renames_the_host_when_a_peer_is_labeled_windows(self) -> None:
        self.write_host_policy([member_peer(label="windows")])
        self.link_up()
        link.send_request(self.host, "link:wsl-ubuntu", "send", {"to": "g1", "text": "hi", "from": {"id": "h1"}})
        self.assertEqual([m["from"]["id"] for m in mail_to(self.guest, "g1")], ["h1@windows-host"])

    def test_a_remote_send_to_a_guest_session_is_forwarded_into_the_guest(self) -> None:
        self.link_up()
        reply = self.remote("r1", "send", {"to": "g1", "text": "from remote", "from": {"id": "r9", "name": "arr"}})
        self.assertEqual(reply["ok"], True)
        self.assertEqual([(m["from"]["id"], m["text"]) for m in mail_to(self.guest, "g1")], [("r9@pc", "from remote")])
        self.assertEqual(mail_to(self.host, "g1"), [])

    def test_a_remote_send_to_an_unknown_session_is_refused_with_a_guest_linked(self) -> None:
        self.link_up()
        reply = self.remote("r1", "send", {"to": "nobody", "text": "x", "from": {"id": "r9"}})
        self.assertEqual(reply, {"re": "r1", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "no-session")

    def test_a_remote_send_to_a_guest_session_is_refused_without_a_link(self) -> None:
        reply = self.remote("r1", "send", {"to": "g1", "text": "x", "from": {"id": "r9"}})
        self.assertEqual(reply, {"re": "r1", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "no-session")

    def test_a_guest_send_to_a_remote_member_reaches_the_forward_with_the_device_id(self) -> None:
        self.link_up()
        reply = link.send_request(self.guest, PEER, "send", {"to": "r9", "text": "to remote", "from": {"id": "g1"}})
        self.assertEqual(reply["body"], {"id": "m-0123456789abcdef"})
        self.assertEqual(self.forwarded, [(PEER, "send", {"to": "r9", "text": "to remote", "from": {"id": "g1"}})])

    def test_a_guest_cannot_forward_a_hub_operation(self) -> None:
        self.link_up()
        with self.assertRaises(NetClientError) as caught:
            link.send_request(self.guest, PEER, "remove", {"hub": HUB_ID, "device": PEER, "rotate": False})
        self.assertIn("forwards only", str(caught.exception))
        self.assertEqual(self.forwarded, [])

    def test_a_request_to_an_ordinary_peer_on_a_host_dials_directly(self) -> None:
        calls: list[tuple[Any, ...]] = []

        def dial(home: str, peer: str, op: str, body: Mapping[str, Any], **kwargs: Any) -> dict[str, Any]:
            calls.append((home, peer, op, dict(body), kwargs))
            return {"re": "r", "ok": True}

        with mock.patch.object(net_client, "send_request", dial):
            reply = link.send_request(self.host, PEER, "send", {"to": "r9"}, timeout=7, request_id="rid")
        self.assertEqual(reply, {"re": "r", "ok": True})
        self.assertEqual(calls, [(self.host, PEER, "send", {"to": "r9"}, {"timeout": 7, "port": 47829, "request_id": "rid"})])


class LinkDownTest(LinkCase):
    def test_a_host_send_to_a_guest_that_never_linked_raises_a_client_error(self) -> None:
        with self.assertRaises(NetClientError) as caught:
            link.send_request(self.host, "link:wsl-ubuntu", "send", {"to": "g1", "text": "x", "from": {"id": "h1"}})
        self.assertIn("is not linked", str(caught.exception))

    def test_a_host_send_raises_a_client_error_after_the_guest_leaves(self) -> None:
        self.link_up()
        self.drop_link()
        wait_for(self, lambda: self.hub.connected() == [], "the guest to leave")
        with self.assertRaises(NetClientError) as caught:
            link.send_request(self.host, "link:wsl-ubuntu", "send", {"to": "g1", "text": "x", "from": {"id": "h1"}})
        self.assertIn("is not linked", str(caught.exception))
        self.assertEqual(mail_to(self.guest, "g1"), [])

    def test_a_guest_send_raises_a_client_error_when_the_link_is_down(self) -> None:
        self.link_up()
        self.drop_link()
        with self.assertRaises(NetClientError):
            link.send_request(self.guest, HOST_PEER, "send", {"to": "h1", "text": "x", "from": {"id": "g1"}})

    def test_a_remote_send_to_the_guest_is_refused_after_the_guest_leaves(self) -> None:
        self.link_up()
        self.drop_link()
        wait_for(self, lambda: self.hub.connected() == [], "the guest to leave")
        reply = self.remote("r1", "send", {"to": "g1", "text": "x", "from": {"id": "r9"}})
        self.assertEqual(reply, {"re": "r1", "ok": False, "refused": True})
        self.assertEqual(mail_to(self.guest, "g1"), [])

    def test_a_reply_that_is_not_an_object_is_a_client_error(self) -> None:
        self.link_up()
        with mock.patch.object(self.hub, "call_guest", lambda *a, **k: None), self.assertRaises(NetClientError) as caught:
            link.send_request(self.host, "link:wsl-ubuntu", "send", {})
        self.assertIn("not valid", str(caught.exception))


class InventoryTest(LinkCase):
    def cache_guest_inventory(self) -> dict[str, Any]:
        reply = link.send_request(self.host, "link:wsl-ubuntu", "inventory", {})
        self.assertTrue(reply["ok"])
        self.host_store.put_inventory("link:wsl-ubuntu", json.dumps(reply["body"]), self.clock.at)
        return reply["body"]

    def remote_inventory(self) -> dict[str, Any]:
        reply = self.remote("r2", "inventory", {})
        self.assertTrue(reply["ok"], reply)
        return reply["body"]

    def test_the_guest_reports_its_own_sessions_and_folders(self) -> None:
        self.link_up()
        body = self.cache_guest_inventory()
        self.assertEqual([s["id"] for s in body["sessions"]], ["g1"])
        self.assertEqual(body["folders"], [self.gfolder])

    def test_a_remote_member_sees_guest_sessions_and_folders_once_the_inventory_is_cached(self) -> None:
        self.link_up()
        self.assertEqual([s["id"] for s in self.remote_inventory()["sessions"]], ["h1"])
        self.cache_guest_inventory()
        body = self.remote_inventory()
        self.assertEqual([s["id"] for s in body["sessions"]], ["h1", "g1"])
        self.assertEqual(body["folders"], [self.hfolder, self.gfolder])

    def test_a_guest_inventory_older_than_the_limit_is_skipped(self) -> None:
        self.link_up()
        self.cache_guest_inventory()
        self.clock.at += GUEST_INVENTORY_MAX_AGE_MS
        self.assertEqual([s["id"] for s in self.remote_inventory()["sessions"]], ["h1", "g1"])
        self.clock.at += 1
        body = self.remote_inventory()
        self.assertEqual([s["id"] for s in body["sessions"]], ["h1"])
        self.assertEqual(body["folders"], [self.hfolder])

    def test_a_guest_inventory_is_skipped_when_the_guest_is_not_linked(self) -> None:
        self.link_up()
        self.cache_guest_inventory()
        self.drop_link()
        wait_for(self, lambda: self.hub.connected() == [], "the guest to leave")
        self.assertEqual([s["id"] for s in self.remote_inventory()["sessions"]], ["h1"])

    def test_a_cached_inventory_that_is_not_valid_is_skipped(self) -> None:
        self.link_up()
        self.host_store.put_inventory("link:wsl-ubuntu", "{not json", self.clock.at)
        self.assertEqual([s["id"] for s in self.remote_inventory()["sessions"]], ["h1"])
        self.host_store.put_inventory("link:wsl-ubuntu", json.dumps({"sessions": "no"}), self.clock.at)
        self.assertEqual([s["id"] for s in self.remote_inventory()["sessions"]], ["h1"])

    def test_the_guest_sees_the_host_inventory_through_the_link(self) -> None:
        self.link_up()
        reply = link.send_request(self.guest, HOST_PEER, "inventory", {})
        self.assertEqual([s["id"] for s in reply["body"]["sessions"]], ["h1"])
        self.assertEqual(reply["body"]["folders"], [self.hfolder])

    def test_a_link_peer_gets_no_guest_rows_in_the_host_inventory(self) -> None:
        self.link_up()
        self.cache_guest_inventory()
        reply = link.send_request(self.guest, HOST_PEER, "inventory", {})
        self.assertEqual([s["id"] for s in reply["body"]["sessions"]], ["h1"])


@unittest.skipIf(os.name == "nt", "a folder in a guest has a POSIX path, which a temporary folder on Windows lacks")
class OpenAndCloseTest(LinkCase):
    def test_a_remote_open_with_a_guest_path_opens_in_the_guest(self) -> None:
        self.link_up()
        reply = self.remote("r3", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["body"], {"tab": "tab-1"})
        self.assertEqual([opened["path"] for opened in self.guest_service.opened], [self.gfolder])
        self.assertEqual(self.host_service.opened, [])

    def test_the_host_tab_limit_counts_a_member_tab_on_the_host_before_an_open_in_the_guest(self) -> None:
        self.write_host_policy([member_peer(max_tabs=1)])
        self.assertTrue(self.remote("r1", "open", {"agent": "claude", "path": self.hfolder, "task": "x"})["ok"])
        self.link_up()
        reply = self.remote("r3", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})
        self.assertEqual(reply, {"re": "r3", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "limit")
        self.assertEqual(self.guest_service.opened, [])

    def test_the_host_open_rate_counts_opens_in_the_guest_and_a_repeat_still_answers(self) -> None:
        self.write_host_policy([member_peer(opens_per_hour=1)])
        self.link_up()
        first = self.remote("r3", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})
        self.assertTrue(first["ok"], first)
        second = self.remote("r4", "open", {"agent": "claude", "path": self.gfolder, "task": "again"})
        self.assertEqual(second, {"re": "r4", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "limit")
        self.assertEqual(self.remote("r3", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})["body"], first["body"])
        self.assertEqual(len(self.guest_service.opened), 1)

    def test_a_guest_tab_counts_toward_the_host_tab_limit_while_the_guest_lists_it(self) -> None:
        self.write_host_policy([member_peer(max_tabs=1)])
        self.link_up()
        opened = self.remote("r3", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})
        self.assertTrue(opened["ok"], opened)
        write_presence(self.guest, opened["body"]["tab"])
        reply = link.send_request(self.host, "link:wsl-ubuntu", "inventory", {})
        self.host_store.put_inventory("link:wsl-ubuntu", json.dumps(reply["body"]), self.clock.at)
        refused = self.remote("r4", "open", {"agent": "claude", "path": self.gfolder, "task": "again"})
        self.assertEqual(refused, {"re": "r4", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "limit")
        self.assertEqual(len(self.guest_service.opened), 1)

    def test_a_host_open_in_the_guest_delivers_the_task_from_the_opener_on_windows(self) -> None:
        self.link_up()
        body = {"agent": "claude", "path": self.gfolder, "task": "do it", "from": {"id": "h1", "name": "hosty"}}
        reply = link.send_request(self.host, "link:wsl-ubuntu", "open", body)
        self.assertTrue(reply["ok"], reply)
        (message,) = mail_to(self.guest, reply["body"]["tab"])
        self.assertEqual((message["from"]["id"], message["text"]), ("h1@windows", "do it"))
        self.assertEqual(stored_for(self.guest, reply["body"]["tab"], [])[0]["from"]["name"], "hosty@windows")

    def test_a_host_open_in_the_guest_without_a_sender_comes_from_windows_remote(self) -> None:
        self.link_up()
        reply = link.send_request(self.host, "link:wsl-ubuntu", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})
        self.assertTrue(reply["ok"], reply)
        (message,) = mail_to(self.guest, reply["body"]["tab"])
        self.assertEqual(message["from"]["id"], "windows-remote")

    def test_a_guest_open_on_the_host_delivers_the_task_from_the_guest_label(self) -> None:
        self.link_up()
        body = {"agent": "claude", "path": self.hfolder, "task": "do it", "from": {"id": "g1"}}
        reply = link.send_request(self.guest, HOST_PEER, "open", body)
        self.assertTrue(reply["ok"], reply)
        (message,) = mail_to(self.host, reply["body"]["tab"])
        self.assertEqual(message["from"]["id"], "g1@wsl-ubuntu")

    def test_a_remote_close_is_forwarded_to_the_guest_that_owns_the_tab(self) -> None:
        self.link_up()
        tab = self.remote("r3", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})["body"]["tab"]
        reply = self.remote("r4", "close", {"tab": tab})
        self.assertEqual(reply, {"re": "r4", "ok": True, "body": {"closed": True}})
        self.assertEqual(self.guest_service.closed, [tab])
        self.assertEqual(self.host_service.closed, [])

    def test_a_close_of_a_tab_no_guest_owns_is_refused(self) -> None:
        self.link_up()
        reply = self.remote("r4", "close", {"tab": "tab-77"})
        self.assertEqual(reply, {"re": "r4", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "not-opened-by-peer")
        self.assertEqual(self.guest_service.closed, [])

    def test_a_remote_open_with_a_posix_path_no_guest_accepts_is_refused(self) -> None:
        self.link_up()
        reply = self.remote("r3", "open", {"agent": "claude", "path": self.hfolder, "task": "do it"})
        self.assertEqual(reply, FOLDER_REFUSED)
        self.assertEqual(self.guest_service.opened, [])
        self.assertEqual(self.host_service.opened, [])
        self.assertEqual(self.last_audit(self.host)["reason"], "folder-not-allowed")

    def test_a_remote_open_with_a_posix_path_falls_through_to_the_host_when_no_guest_is_linked(self) -> None:
        reply = self.remote("r3", "open", {"agent": "claude", "path": self.hfolder, "task": "do it"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual([opened["path"] for opened in self.host_service.opened], [self.hfolder])

    def test_a_remote_open_with_a_windows_path_stays_on_the_host(self) -> None:
        self.link_up()
        reply = self.remote("r3", "open", {"agent": "claude", "path": "C:\\work", "task": "do it"})
        self.assertFalse(reply["ok"])
        self.assertEqual(self.guest_service.opened, [])

    def test_a_guest_refusal_other_than_the_folder_reason_is_reported_as_guest_refused(self) -> None:
        self.link_up()
        reply = self.remote("r3", "open", {"agent": "claude", "path": self.gfolder + "/missing", "task": "do it"})
        self.assertEqual(reply, {"re": "r3", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "guest-refused")
        self.assertEqual(self.guest_service.opened, [])

    def test_a_guest_that_does_not_answer_an_open_is_reported_as_unreachable(self) -> None:
        self.link_up()
        with mock.patch.object(self.hub, "call_guest", side_effect=LinkError("gone")):
            reply = self.remote("r3", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})
        self.assertEqual(reply, {"re": "r3", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "guest-unreachable")

    def test_an_open_asks_the_guest_that_holds_the_folder_in_its_inventory(self) -> None:
        self.link_up()
        link.send_request(self.host, "link:wsl-ubuntu", "inventory", {})
        calls: list[str] = []
        real = self.hub.call_guest

        def spy(label: str, peer: str, request: object, timeout_s: float = CALL_TIMEOUT_S) -> dict[str, Any]:
            calls.append(label)
            return real(label, peer, request, timeout_s)

        reply = None
        with mock.patch.object(self.hub, "call_guest", spy):
            reply = self.remote("r3", "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(calls, [LABEL])

    def test_a_link_peer_cannot_ask_the_host_to_open_in_a_guest(self) -> None:
        self.link_up()
        reply = link.send_request(self.guest, HOST_PEER, "open", {"agent": "claude", "path": self.gfolder, "task": "do it"})
        self.assertFalse(reply["ok"])
        self.assertEqual(self.guest_service.opened, [])


class HubOperationTest(LinkCase):
    remove: ClassVar[dict[str, Any]] = {"hub": HUB_ID, "device": WIRE_DEVICE, "rotate": False}

    def test_a_link_peer_cannot_run_a_hub_operation_on_the_host(self) -> None:
        self.link_up()
        reply = self.remote("r6", "remove", self.remove, peer="link:wsl-ubuntu")
        self.assertEqual(reply, {"re": "r6", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "not-a-hub-device")

    def test_a_guest_refuses_hub_operations_from_every_peer(self) -> None:
        self.link_up()
        reply = self.guest_dispatcher.handle(PEER, {"id": "r6", "op": "remove", "body": self.remove})
        self.assertEqual(reply, {"re": "r6", "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.guest)["reason"], "not-a-hub-device")

    def test_the_host_reaches_the_hub_gate_for_an_ordinary_peer(self) -> None:
        self.link_up()
        self.remote("r6", "remove", self.remove)
        self.assertNotEqual(self.last_audit(self.host)["reason"], "not-a-hub-device")

    def test_a_guest_cannot_reach_the_host_hub_through_the_dispatcher(self) -> None:
        self.link_up()
        reply = link.send_request(self.guest, HOST_PEER, "remove", self.remove)
        self.assertEqual(reply, {"re": reply["re"], "ok": False, "refused": True})
        self.assertEqual(self.last_audit(self.host)["reason"], "not-a-hub-device")


class HandleLocalTest(LinkCase):
    def local(self, payload: object, home: str | None = None) -> dict[str, Any]:
        return link.handle_local(home or self.host, payload, self.host_dispatcher.handle, self.logs.append)

    def test_a_payload_that_is_not_an_object_is_refused(self) -> None:
        for payload in (None, [], "status"):
            with self.subTest(payload=payload):
                self.assertEqual(self.local(payload), {"error": "send a JSON object"})

    def test_status_reports_the_role(self) -> None:
        self.assertEqual(self.local({"op": "status"}), {"role": "host", "guests": [], "versions": {}})

    def test_every_op_is_refused_for_a_caller_a_peer_started(self) -> None:
        asked: list[bool] = []

        def from_peer() -> bool:
            asked.append(True)
            return True

        for payload in ({"op": "status"}, {"op": "guests"}, {"op": "hello", "guest": LABEL, "session": SESSION, "link": LINK_VERSION}):
            with self.subTest(op=payload["op"]):
                reply = link.handle_local(self.host, payload, self.host_dispatcher.handle, self.logs.append, from_peer)
                self.assertEqual(reply, {"error": link.LINK_ORIGIN_REFUSAL})
        self.assertEqual(len(asked), 3)
        self.assertEqual(self.hub.connected(), [])

    def test_guests_lists_the_linked_guests_and_versions(self) -> None:
        self.assertEqual(self.local({"op": "guests"}), {"guests": [], "versions": {}})
        self.link_up()
        self.assertEqual(self.local({"op": "guests"}), {"guests": [LABEL], "versions": {LABEL: "0.15.0"}})

    def test_a_host_call_to_a_guest_goes_through_the_hub(self) -> None:
        self.link_up()
        request = {"id": "r1", "op": "send", "body": {"to": "g1", "text": "via local", "from": {"id": "h1"}}}
        reply = self.local({"op": "guest-call", "guest": LABEL, "request": request, "timeout": 5})
        self.assertTrue(reply["reply"]["ok"])
        self.assertEqual([m["text"] for m in mail_to(self.guest, "g1")], ["via local"])

    def test_a_guest_call_needs_a_guest_and_a_request(self) -> None:
        for payload in ({"op": "guest-call"}, {"op": "guest-call", "guest": LABEL}, {"op": "guest-call", "guest": 5, "request": {}}):
            with self.subTest(payload=payload):
                self.assertEqual(self.local(payload), {"error": "send {guest, request}"})

    def test_a_guest_call_to_an_unlinked_guest_is_an_error(self) -> None:
        self.assertIn("is not linked", self.local({"op": "guest-call", "guest": LABEL, "request": {"id": "r"}})["error"])

    def test_a_proxy_call_without_a_client_is_refused(self) -> None:
        self.assertIn("holds no WSL link", self.local({"op": "proxy", "call": "peers", "args": {}})["error"])

    def test_a_proxy_call_runs_on_the_guests_client(self) -> None:
        self.link_up()
        reply = self.local({"op": "proxy", "call": "peers", "args": {}}, home=self.guest)
        self.assertEqual([p["id"] for p in reply["peers"]], [PEER])

    def test_a_proxy_call_allows_only_peers_and_request(self) -> None:
        self.link_up()
        for call in ("hello", "bye", "poll", None):
            with self.subTest(call=call):
                self.assertIn("holds no WSL link", self.local({"op": "proxy", "call": call, "args": {}}, home=self.guest)["error"])
        self.assertIn("holds no WSL link", self.local({"op": "proxy", "call": "peers", "args": []}, home=self.guest)["error"])

    def test_a_guest_serves_no_guests(self) -> None:
        for op in ("guests", "hello", "guest-call"):
            with self.subTest(op=op):
                self.assertIn("serves no guests", self.local({"op": op}, home=self.guest)["error"])

    def test_a_wsl_distribution_serves_no_guests(self) -> None:
        with mock.patch.object(wsl, "is_wsl", lambda *a, **k: True):
            self.assertIn("serves no guests", self.local({"op": "guests"})["error"])

    def test_the_hub_ops_go_to_the_hub(self) -> None:
        reply = self.local({"op": "hello", "guest": LABEL, "session": SESSION, "version": "0.15.0", "link": LINK_VERSION})
        self.assertEqual(reply, {"ok": True, "link": LINK_VERSION, "guest": LABEL})
        self.assertEqual(self.hub.connected(), [LABEL])

    def test_a_hub_is_created_on_the_first_op(self) -> None:
        link.reset()
        self.assertIsNone(link.hub_for(self.host))
        self.assertEqual(self.local({"op": "guests"}), {"guests": [], "versions": {}})
        self.assertIsNotNone(link.hub_for(self.host))

    def test_close_removes_the_hub_and_the_client(self) -> None:
        self.link_up()
        link.close(self.guest)
        self.assertIsNone(link.client_for(self.guest))
        for thread in self.relays:
            thread.join(2)
        link.close(self.host)
        self.assertIsNone(link.hub_for(self.host))
        self.assertEqual(link.status(self.host), {"role": None})


class GuestHostTest(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(link.reset)
        self.home = temp_home(self)
        self.default_home = self.home
        self.found: wsl.Host | None = wsl.Host("/h", "C:\\h", "py", "launcher", "0.15.0", "lan", True)
        self.interop = True
        self.looked = 0
        patches = (
            mock.patch.object(wsl, "is_wsl", lambda *a, **k: True),
            mock.patch.object(wsl, "interop_enabled", lambda: self.interop),
            mock.patch.object(wsl, "find_host", self.find_host),
            mock.patch.object(link, "agent_tabs_home", lambda env=None: self.default_home),
            mock.patch.dict(os.environ),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop(wsl.HOST_HOME_ENV, None)

    def find_host(self, *_args: Any, **_kwargs: Any) -> wsl.Host | None:
        self.looked += 1
        return self.found

    def test_the_default_home_links_to_the_host(self) -> None:
        self.assertEqual(link.guest_host(self.home), self.found)
        self.assertTrue(link.is_guest(self.home))

    def test_a_non_default_home_does_not_link_without_the_environment_override(self) -> None:
        self.default_home = temp_home(self)
        self.assertIsNone(link.guest_host(self.home))
        self.assertEqual(self.looked, 0)

    def test_a_non_default_home_links_with_the_environment_override(self) -> None:
        self.default_home = temp_home(self)
        os.environ[wsl.HOST_HOME_ENV] = "/mnt/c/Users/me/.ide-agent-tabs"
        self.assertEqual(link.guest_host(self.home), self.found)

    def test_a_machine_that_is_not_wsl_never_links(self) -> None:
        with mock.patch.object(wsl, "is_wsl", lambda *a, **k: False):
            self.assertIsNone(link.guest_host(self.home))

    def test_the_guest_with_its_own_network_does_not_link(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5")
        self.assertIsNone(link.guest_host(self.home))

    def test_the_guest_with_its_link_turned_off_does_not_link(self) -> None:
        write_config(self.home, wslLink=False)
        self.assertIsNone(link.guest_host(self.home))

    def test_missing_interop_does_not_link(self) -> None:
        self.interop = False
        self.assertIsNone(link.guest_host(self.home))

    def test_a_host_with_the_network_off_or_the_link_off_does_not_link(self) -> None:
        for host in (
            wsl.Host("/h", "C:\\h", "py", "launcher", "0.15.0", "off", True),
            wsl.Host("/h", "C:\\h", "py", "launcher", "0.15.0", "lan", False),
            None,
        ):
            with self.subTest(host=host):
                link.reset()
                self.found = host
                self.assertIsNone(link.guest_host(self.home))

    def test_the_answer_is_cached_for_a_few_seconds(self) -> None:
        link.guest_host(self.home)
        link.guest_host(self.home)
        self.assertEqual(self.looked, 1)
        link.reset()
        link.guest_host(self.home)
        self.assertEqual(self.looked, 2)


if __name__ == "__main__":
    unittest.main()
