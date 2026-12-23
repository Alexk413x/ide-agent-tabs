from __future__ import annotations

import json
import os
import sys
import time
import unittest
from collections.abc import Callable, Mapping
from typing import Any
from unittest import mock

from ide_agent_tabs.clock import now_ms
from ide_agent_tabs.messaging.db import MailError
from ide_agent_tabs.messaging.store import mail_to
from ide_agent_tabs.net import policy, rex_inbox, rexlink, wire
from ide_agent_tabs.net.audit import LISTINGS_FILE, audit_path
from ide_agent_tabs.net.dispatch import NetDispatcher
from ide_agent_tabs.net.origin import Caller
from ide_agent_tabs.net.outbound import FOLDER_REFUSAL, REMOTE_REPLY_REFUSAL, OutboundError
from ide_agent_tabs.net.policy import PeerGrant, Policy
from ide_agent_tabs.net.rex_inbox import RexInbox, RexInboxService
from ide_agent_tabs.net.store import NetStore
from ide_agent_tabs.profiles import TAB_ID_ENV, resolve_settings
from ide_agent_tabs.shared.server import SharedServer
from outbound_support import PEER, NetCase
from shared_support import free_port
from store_host import StoreHost
from support import temp_home
from test_net_dispatch import HELP, TASK, FakeService, write_presence

ID_A = "a" * 32
ID_B = "b" * 32
RID = "0123456789abcdef0123456789abcdef"
MINUTE = 60_000
HOUR = 60 * MINUTE


def write_config(home: str, inbox: bool | None = True, folders: list[str] | None = None, **network: Any) -> None:
    config: dict[str, Any] = {}
    if inbox is not None:
        config["rexInbox"] = inbox
    if folders is not None:
        network["memberFolders"] = folders
    if network:
        config["network"] = network
    with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as handle:
        json.dump(config, handle)


def envelope(request: Mapping[str, Any], sender: str = ID_A, name: str = "desk") -> str:
    return rexlink.encode_request(sender, name, request)


def inventory(rid: str = RID) -> dict[str, Any]:
    return {"id": rid, "op": "inventory", "body": {}}


def age(path: str, milliseconds: float) -> None:
    moved = time.time() - milliseconds / 1000
    os.utime(path, (moved, moved))


class RexCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)
        self.base = os.path.join(self.home, "members")
        self.inside = os.path.join(self.base, "proj")
        os.makedirs(self.inside)
        write_config(self.home, folders=[self.base])
        self.service = FakeService()
        self.logs: list[str] = []
        self.dispatcher = NetDispatcher(
            self.home, lambda: self.service, now_ms, self.logs.append, claude_help=lambda: HELP, alive=lambda _pid: True
        )
        self.addCleanup(self.close_store)
        self.inbox = RexInbox(self.home, self.dispatcher.handle, self.logs.append)
        self.addCleanup(self.inbox.close)
        self.assertTrue(self.inbox.prepare())

    def close_store(self) -> None:
        store = self.dispatcher._store  # pyright: ignore[reportPrivateUsage]
        if store is not None:
            store.close()

    def path(self, *parts: str) -> str:
        return os.path.join(self.home, "rex", *parts)

    def put(self, request: Mapping[str, Any], sender: str = ID_A, name: str = "desk") -> str:
        path = self.path("in", f"{request['id']}.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(envelope(request, sender, name))
        return path

    def run_inbox(self) -> None:
        self.inbox.tick()
        self.assertTrue(self.inbox.wait(10))

    def answer(self, request: Mapping[str, Any], sender: str = ID_A, name: str = "desk") -> dict[str, Any]:
        self.put(request, sender, name)
        self.run_inbox()
        with open(self.path("out", sender, f"{request['id']}.json"), encoding="utf-8") as handle:
            return rexlink.decode_reply(handle.read())

    def open_request(self, rid: str, *, path: str | None = None, **body: Any) -> dict[str, Any]:
        fields: dict[str, Any] = {"agent": "claude", "path": path or self.inside, "task": TASK}
        fields.update(body)
        return {"id": rid, "op": "open", "body": fields}

    def audit(self) -> list[dict[str, Any]]:
        return self._lines(audit_path(self.home))

    def listings(self) -> list[dict[str, Any]]:
        return self._lines(os.path.join(os.path.dirname(audit_path(self.home)), LISTINGS_FILE))

    def _lines(self, path: str) -> list[dict[str, Any]]:
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle.read().splitlines()]


class RequestFileTest(RexCase):
    def test_a_request_file_is_consumed_and_answered(self) -> None:
        path = self.put(inventory())
        self.run_inbox()
        self.assertFalse(os.path.exists(path))
        with open(self.path("out", ID_A, f"{RID}.json"), encoding="utf-8") as handle:
            reply = rexlink.decode_reply(handle.read())
        self.assertEqual(reply, {"re": RID, "ok": True, "body": {"sessions": [], "folders": [self.base]}})

    def test_the_inbox_works_while_the_network_is_off(self) -> None:
        self.assertEqual(policy.load_network_config(self.home)[0].network, "off")
        self.assertTrue(self.answer(inventory())["ok"])

    def test_an_invalid_old_envelope_is_deleted_with_no_reply(self) -> None:
        path = self.path("in", f"{RID}.json")
        for text in ("not json", json.dumps({"v": 1, "from": {"id": ID_A, "name": "desk"}, "request": {"id": RID}}), "{}"):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
            age(path, 10_000)
            self.run_inbox()
            self.assertFalse(os.path.exists(path), text)
        self.assertEqual(os.listdir(self.path("out")), [])
        self.assertEqual(self.audit() if os.path.exists(audit_path(self.home)) else [], [])

    def test_a_file_with_bytes_that_are_not_utf_8_gets_no_reply(self) -> None:
        path = self.path("in", f"{RID}.json")
        good = envelope(inventory()).encode("utf-8")
        with open(path, "wb") as handle:
            handle.write(good.replace(b'"op":"inventory"', b'"op":"inventor\xff"'))
        age(path, 10_000)
        self.run_inbox()
        self.assertFalse(os.path.exists(path))
        self.assertEqual(os.listdir(self.path("out")), [])

    def test_an_invalid_envelope_that_was_just_written_is_left_for_the_copy_to_finish(self) -> None:
        path = self.path("in", f"{RID}.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('{"v":1,"from"')
        self.run_inbox()
        self.assertTrue(os.path.exists(path))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(envelope(inventory()))
        self.run_inbox()
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(self.path("out", ID_A, f"{RID}.json")))

    def test_an_envelope_whose_request_id_differs_from_the_file_name_gets_no_reply(self) -> None:
        path = self.path("in", f"{'c' * 32}.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(envelope(inventory()))
        self.run_inbox()
        self.assertFalse(os.path.exists(path))
        self.assertEqual(os.listdir(self.path("out")), [])

    def test_a_hub_operation_is_never_carried(self) -> None:
        path = self.path("in", f"{RID}.json")
        request = {"id": RID, "op": "rekey", "body": {"hub": "0123456789abcdef0123456789abcdef", "epoch": 1, "key": "0" * 64}}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"v": 1, "from": {"id": ID_A, "name": "desk"}, "request": request}, handle)
        age(path, 10_000)
        self.run_inbox()
        self.assertFalse(os.path.exists(path))
        self.assertEqual(os.listdir(self.path("out")), [])

    def test_names_outside_the_file_pattern_are_left_alone(self) -> None:
        stray = [self.path("in", name) for name in ("notes.txt", f"{RID}.json.tmp", f"{RID}.JSON", ".hidden.json")]
        for path in stray:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(envelope(inventory()))
        self.run_inbox()
        self.assertTrue(all(os.path.exists(path) for path in stray))
        self.assertEqual(os.listdir(self.path("out")), [])

    @unittest.skipIf(sys.platform == "win32", "creating a symbolic link needs a privilege on Windows")
    def test_a_symbolic_link_in_the_folder_is_removed_and_never_read(self) -> None:
        target = os.path.join(self.home, "outside.json")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(envelope(inventory()))
        link = self.path("in", f"{RID}.json")
        os.symlink(target, link)
        self.run_inbox()
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.exists(target))
        self.assertEqual(os.listdir(self.path("out")), [])

    @unittest.skipIf(sys.platform == "win32", "creating a symbolic link needs a privilege on Windows")
    def test_a_folder_that_is_a_symbolic_link_is_not_followed(self) -> None:
        outside = os.path.join(self.home, "elsewhere")
        os.makedirs(outside)
        with open(os.path.join(outside, f"{RID}.json"), "w", encoding="utf-8") as handle:
            handle.write(envelope(inventory()))
        os.rmdir(self.path("in"))
        os.symlink(outside, self.path("in"))
        self.run_inbox()
        self.assertTrue(os.path.exists(os.path.join(outside, f"{RID}.json")))
        self.assertEqual(os.listdir(self.path("out")), [])
        self.assertTrue(os.path.islink(self.path("in")))

    @unittest.skipIf(sys.platform == "win32", "creating a symbolic link needs a privilege on Windows")
    def test_a_reply_folder_that_is_a_symbolic_link_gets_no_reply_file(self) -> None:
        outside = os.path.join(self.home, "elsewhere")
        os.makedirs(outside)
        os.symlink(outside, self.path("out", ID_A))
        self.put(inventory())
        self.run_inbox()
        self.assertEqual(os.listdir(outside), [])

    def test_every_request_is_audited_under_the_rex_peer(self) -> None:
        self.answer(inventory())
        self.assertEqual([(row["peer"], row["op"], row["decision"]) for row in self.listings()], [(f"rex:{ID_A}", "inventory", "admitted")])

    def test_a_request_from_a_known_id_never_changes_its_label(self) -> None:
        self.answer(inventory("r1"), name="desk")
        self.answer(inventory("r2"), name="renamed")
        self.assertEqual(rex_inbox.known_peers(self.home), {ID_A: "desk"})

    def test_many_requests_in_one_tick_are_all_answered(self) -> None:
        rids = [f"{n:032x}" for n in range(20)]
        for rid in rids:
            self.put(inventory(rid))
        for _ in range(5):
            self.run_inbox()
        self.assertEqual(sorted(os.listdir(self.path("out", ID_A))), sorted(f"{rid}.json" for rid in rids))

    def test_a_failing_dispatcher_gives_the_generic_refusal(self) -> None:
        def broken(peer: str, request: object) -> dict[str, Any]:
            raise RuntimeError("boom")

        inbox = RexInbox(self.home, broken, self.logs.append)
        self.addCleanup(inbox.close)
        self.put(inventory())
        inbox.tick()
        self.assertTrue(inbox.wait(10))
        with open(self.path("out", ID_A, f"{RID}.json"), encoding="utf-8") as handle:
            self.assertEqual(rexlink.decode_reply(handle.read()), wire.refused_reply(RID))


class PeerLabelTest(RexCase):
    def test_the_label_is_the_sender_name(self) -> None:
        self.answer(inventory(), name="desk")
        with open(self.path("peers.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {ID_A: "desk"})

    def test_a_second_id_with_the_same_name_gets_the_first_four_characters_of_its_id(self) -> None:
        self.answer(inventory("r1"), ID_A, "desk")
        self.answer(inventory("r2"), ID_B, "desk")
        self.assertEqual(rex_inbox.known_peers(self.home), {ID_A: "desk", ID_B: "desk-bbbb"})

    def test_a_long_name_is_cut_to_fit_the_suffix(self) -> None:
        name = "n" * 32
        self.answer(inventory("r1"), ID_A, name)
        self.answer(inventory("r2"), ID_B, name)
        label = rex_inbox.known_peers(self.home)[ID_B]
        self.assertEqual(label, "n" * 27 + "-bbbb")
        self.assertEqual(len(label), 32)

    def test_a_label_of_a_trusted_network_peer_is_never_taken(self) -> None:
        policy.save_policy(self.home, Policy((PeerGrant(device_id=PEER, label="desk", address="192.168.1.9"),), 0))
        self.answer(inventory(), ID_A, "desk")
        self.assertEqual(rex_inbox.known_peers(self.home), {ID_A: "desk-aaaa"})

    def test_the_peer_table_is_capped(self) -> None:
        for number in range(rex_inbox.MAX_PEERS):
            rex_inbox.assign_label(self.home, f"{number:032x}", f"peer-{number}")
        self.assertIsNone(rex_inbox.assign_label(self.home, ID_A, "late"))
        self.put(inventory())
        self.run_inbox()
        self.assertFalse(os.path.exists(self.path("out", ID_A)))

    def test_a_label_resolves_to_a_member_grant(self) -> None:
        self.answer(inventory(), ID_A, "desk")
        grant = rex_inbox.rex_peer_grant(self.home, "desk")
        assert grant is not None
        self.assertEqual((grant.device_id, grant.label, grant.member), (f"rex:{ID_A}", "desk", True))
        self.assertEqual(rex_inbox.rex_peer_label(self.home, f"rex:{ID_A}"), "desk")
        self.assertIsNone(rex_inbox.rex_peer_grant(self.home, "other"))
        self.assertIsNone(rex_inbox.rex_peer_label(self.home, f"rex:{ID_B}"))
        self.assertIsNone(rex_inbox.rex_peer_label(self.home, "link:desk"))


class RightsTest(RexCase):
    def test_the_inventory_lists_every_session(self) -> None:
        write_presence(self.home, "one", name="Planner")
        write_presence(self.home, "two", agent="codex", state="busy")
        reply = self.answer(inventory())
        self.assertEqual({row["id"] for row in reply["body"]["sessions"]}, {"one", "two"})

    def test_a_send_reaches_any_session_from_the_label_of_the_peer(self) -> None:
        write_presence(self.home, "local-1")
        reply = self.answer(
            {"id": RID, "op": "send", "body": {"to": "local-1", "text": "ping", "from": {"id": "remote-1", "name": "worker"}}}
        )
        self.assertTrue(reply["ok"], reply)
        mail = mail_to(self.home, "local-1")
        self.assertEqual([m["text"] for m in mail], ["ping"])
        self.assertEqual(mail[0]["from"]["id"], "remote-1@desk")

    def test_an_open_inside_the_member_folders_starts_a_remote_origin_tab_with_the_task(self) -> None:
        sender: dict[str, Any] = {"from": {"id": "remote-1", "name": "worker"}}
        reply = self.answer(self.open_request("o1", **sender))
        self.assertEqual(reply, {"re": "o1", "ok": True, "body": {"tab": "tab-1"}})
        self.assertEqual(self.service.opened[0]["path"], self.inside)
        self.assertEqual(self.dispatcher.is_remote_origin("tab-1"), f"rex:{ID_A}")
        mail = mail_to(self.home, "tab-1")
        self.assertEqual([m["text"] for m in mail], [TASK])
        self.assertEqual(mail[0]["from"]["id"], "remote-1@desk")

    def test_an_open_outside_the_member_folders_is_refused_with_the_member_reason(self) -> None:
        outside = os.path.join(self.home, "outside")
        os.makedirs(outside)
        reply = self.answer(self.open_request("o1", path=outside))
        self.assertEqual(reply, wire.refused_reply("o1", "folder-not-allowed"))
        self.assertEqual(self.service.opened, [])
        self.assertEqual(self.audit()[-1]["reason"], "folder-not-allowed")

    def test_a_peer_closes_a_tab_it_opened(self) -> None:
        self.answer(self.open_request("o1"))
        reply = self.answer({"id": "c1", "op": "close", "body": {"tab": "tab-1"}})
        self.assertEqual(reply, {"re": "c1", "ok": True, "body": {"closed": True}})
        self.assertEqual(self.service.closed, ["tab-1"])

    def test_a_peer_cannot_close_the_tab_of_another_peer(self) -> None:
        self.answer(self.open_request("o1"), ID_A, "desk")
        reply = self.answer({"id": "c1", "op": "close", "body": {"tab": "tab-1"}}, ID_B, "other")
        self.assertEqual(reply, wire.refused_reply("c1"))
        self.assertEqual(self.audit()[-1]["reason"], "not-opened-by-peer")
        self.assertEqual(self.service.closed, [])

    def test_a_peer_cannot_close_a_local_tab(self) -> None:
        self.service.live.append("local-tab")
        reply = self.answer({"id": "c1", "op": "close", "body": {"tab": "local-tab"}})
        self.assertEqual(reply, wire.refused_reply("c1"))
        self.assertEqual(self.service.closed, [])

    def test_the_open_limits_of_a_member_apply(self) -> None:
        for number in range(4):
            self.assertTrue(self.answer(self.open_request(f"o{number}"))["ok"])
        self.assertEqual(self.answer(self.open_request("o9")), wire.refused_reply("o9"))
        self.assertEqual(self.audit()[-1]["reason"], "limit")

    def test_a_hub_operation_reaching_the_dispatcher_is_refused(self) -> None:
        self.answer(inventory())
        request = {"id": "h1", "op": "rekey", "body": {"hub": "0123456789abcdef0123456789abcdef", "epoch": 1, "key": "0" * 64}}
        self.assertEqual(self.dispatcher.handle(f"rex:{ID_A}", request), wire.refused_reply("h1"))
        self.assertEqual(self.audit()[-1]["reason"], "not-a-hub-device")

    def test_an_unknown_rex_id_is_refused_by_the_dispatcher(self) -> None:
        reply = self.dispatcher.handle(f"rex:{ID_B}", inventory())
        self.assertEqual(reply, wire.refused_reply(RID))
        self.assertEqual(self.audit()[-1]["reason"], "unknown-peer")

    def test_a_known_rex_id_is_refused_while_the_inbox_is_off(self) -> None:
        self.answer(inventory())
        write_config(self.home, inbox=False)
        self.assertEqual(self.dispatcher.handle(f"rex:{ID_A}", inventory("r2")), wire.refused_reply("r2"))
        self.assertEqual(self.audit()[-1]["reason"], "unknown-peer")


class CallerHostPeerTest(RexCase):
    def listed(self, *hosts: str, inbox: bool = False) -> None:
        with open(os.path.join(self.home, "config.json"), encoding="utf-8") as handle:
            found = json.load(handle)
        found["rexHosts"] = list(hosts)
        found["rexInbox"] = inbox
        with open(os.path.join(self.home, "config.json"), "w", encoding="utf-8") as handle:
            json.dump(found, handle)

    def pulled(self, peer: str) -> dict[str, Any]:
        request = {"id": RID, "op": "send", "body": {"to": "local-1", "text": "pong", "from": {"id": "remote-1", "name": "worker"}}}
        return self.dispatcher.handle(peer, request)

    def test_a_message_pulled_from_a_listed_host_is_delivered_under_its_label_without_an_inbox(self) -> None:
        self.listed("Office Pc")
        write_presence(self.home, "local-1")
        self.assertTrue(self.pulled(rexlink.peer_id("office-pc"))["ok"])
        mail = mail_to(self.home, "local-1")
        self.assertEqual([m["text"] for m in mail], ["pong"])
        self.assertEqual(mail[0]["from"]["id"], "remote-1@office-pc")

    def test_a_host_that_is_not_listed_is_refused(self) -> None:
        self.listed("Office Pc")
        write_presence(self.home, "local-1")
        self.assertFalse(self.pulled(rexlink.peer_id("other-host"))["ok"])
        self.assertEqual(mail_to(self.home, "local-1"), [])

    def test_a_sender_id_is_never_read_as_a_host_label(self) -> None:
        self.listed(ID_A)
        write_presence(self.home, "local-1")
        self.assertFalse(self.pulled(rexlink.peer_id(ID_A))["ok"])


class AckAndAgeTest(RexCase):
    def message_file(self, sender: str, ms: int, rid: str) -> str:
        folder = self.path("to", sender)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, rexlink.message_name(ms, rid))
        request = {"id": rid, "op": "send", "body": {"to": "tab-1", "text": "x"}}
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(rexlink.encode_message(request))
        return path

    def put_ack(self, sender: str, names: list[str]) -> str:
        path = self.path("ack", f"{sender}.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(rexlink.encode_ack(names))
        return path

    def test_an_ack_deletes_the_listed_files_and_itself(self) -> None:
        kept = self.message_file(ID_A, 3, "r3")
        gone = [self.message_file(ID_A, 1, "r1"), self.message_file(ID_A, 2, "r2")]
        ack = self.put_ack(ID_A, [os.path.basename(path) for path in gone])
        self.run_inbox()
        self.assertFalse(any(os.path.exists(path) for path in gone))
        self.assertTrue(os.path.exists(kept))
        self.assertFalse(os.path.exists(ack))

    def test_an_ack_never_deletes_files_of_another_sender(self) -> None:
        other = self.message_file(ID_B, 1, "r1")
        self.put_ack(ID_A, [os.path.basename(other)])
        self.run_inbox()
        self.assertTrue(os.path.exists(other))

    @unittest.skipIf(sys.platform == "win32", "creating a symbolic link needs a privilege on Windows")
    def test_an_ack_never_deletes_through_a_queue_folder_that_is_a_symbolic_link(self) -> None:
        outside = os.path.join(self.home, "elsewhere")
        os.makedirs(outside)
        name = rexlink.message_name(1, "r1")
        victim = os.path.join(outside, name)
        with open(victim, "w", encoding="utf-8") as handle:
            handle.write("x")
        os.symlink(outside, self.path("to", ID_A))
        ack = self.put_ack(ID_A, [name])
        self.run_inbox()
        self.assertTrue(os.path.exists(victim))
        self.assertFalse(os.path.exists(ack))

    def test_an_ack_with_a_path_in_it_is_deleted_and_deletes_nothing(self) -> None:
        victim = os.path.join(self.home, "victim.json")
        with open(victim, "w", encoding="utf-8") as handle:
            handle.write("x")
        ack = self.path("ack", f"{ID_A}.json")
        with open(ack, "w", encoding="utf-8") as handle:
            json.dump({"v": 1, "got": ["../../victim.json"]}, handle)
        age(ack, 10_000)
        self.run_inbox()
        self.assertTrue(os.path.exists(victim))
        self.assertFalse(os.path.exists(ack))

    def test_an_ack_is_read_again_after_the_ack_interval_only(self) -> None:
        path = self.message_file(ID_A, 1, "r1")
        self.run_inbox()
        self.put_ack(ID_A, [os.path.basename(path)])
        self.run_inbox()
        self.assertTrue(os.path.exists(path))

    def test_out_files_older_than_ten_minutes_are_deleted(self) -> None:
        folder = self.path("out", ID_A)
        os.makedirs(folder)
        old, young = os.path.join(folder, "old.json"), os.path.join(folder, "young.json")
        for path, ms in ((old, 11 * MINUTE), (young, 9 * MINUTE)):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{}")
            age(path, ms)
        self.inbox._last_housekeeping = 0  # pyright: ignore[reportPrivateUsage]
        self.run_inbox()
        self.assertEqual((os.path.exists(old), os.path.exists(young)), (False, True))

    def test_to_files_older_than_a_day_are_deleted(self) -> None:
        old = self.message_file(ID_A, 1, "r1")
        young = self.message_file(ID_A, 2, "r2")
        age(old, 25 * HOUR)
        age(young, 23 * HOUR)
        self.run_inbox()
        self.assertEqual((os.path.exists(old), os.path.exists(young)), (False, True))

    def test_a_stale_file_in_the_request_folder_is_deleted(self) -> None:
        stale = self.path("in", "x.tmp")
        with open(stale, "w", encoding="utf-8") as handle:
            handle.write("x")
        age(stale, 11 * MINUTE)
        self.run_inbox()
        self.assertFalse(os.path.exists(stale))

    def test_the_idle_poll_lists_one_folder_only(self) -> None:
        self.run_inbox()
        listed: list[str] = []
        real = os.scandir

        def counting(path: Any = ".") -> Any:
            listed.append(str(path))
            return real(path)

        with mock.patch("os.scandir", counting):
            self.inbox.tick()
        self.assertEqual(listed, [self.path("in")])


class OutboundToRexPeerTest(NetCase):
    def setUp(self) -> None:
        super().setUp()
        write_config(self.home, folders=[], network="off", outboundFolders=[self.folder])
        self.assertEqual(rex_inbox.assign_label(self.home, ID_A, "desk"), "desk")
        self.queue = os.path.join(self.home, "rex", "to", ID_A)

    def queued(self) -> list[dict[str, Any]]:
        names = sorted(os.listdir(self.queue)) if os.path.isdir(self.queue) else []
        found: list[dict[str, Any]] = []
        for name in names:
            with open(os.path.join(self.queue, name), encoding="utf-8") as handle:
                found.append(rexlink.decode_message(handle.read()))
        return found

    def send(self, to: str = "tab-r@desk", **extra: Any) -> dict[str, Any]:
        return self.net.send(Caller("tab-a", self.folder), {"to": to, "text": "hello", **extra})

    def test_a_message_to_a_rex_peer_is_written_to_its_queue(self) -> None:
        result = self.send()
        self.assertEqual(result["delivery"], "queued")
        self.assertRegex(result["id"], r"m-[0-9a-f]{16}")
        [request] = self.queued()
        self.assertEqual(request["id"], result["id"])
        self.assertEqual(request["body"], {"to": "tab-r", "text": "hello", "from": {"id": "tab-a"}})
        self.assertEqual(self.request.calls, [])
        [name] = os.listdir(self.queue)
        self.assertRegex(name, rf"[0-9]{{13}}-{result['id']}\.json")

    def test_the_tool_call_reports_the_queued_delivery(self) -> None:
        failed, text = self.call("send_message", {"to": "tab-r@desk", "text": "hi"})
        self.assertFalse(failed, text)
        self.assertEqual(json.loads(text)["delivery"], "queued")

    def test_the_sent_message_reaches_the_history_of_the_sender(self) -> None:
        self.assertEqual(self.send()["delivery"], "queued")
        self.assertNotIn("note", self.send())

    def test_an_ack_from_the_peer_removes_the_queued_file(self) -> None:
        self.send()
        [name] = os.listdir(self.queue)
        ack = os.path.join(self.home, "rex", "ack")
        os.makedirs(ack, exist_ok=True)
        with open(os.path.join(ack, f"{ID_A}.json"), "w", encoding="utf-8") as handle:
            handle.write(rexlink.encode_ack([name]))
        inbox = RexInbox(self.home, lambda peer, request: {}, lambda _text: None)
        self.addCleanup(inbox.close)
        inbox.tick()
        self.assertEqual(os.listdir(self.queue), [])

    def test_the_queue_holds_at_most_two_hundred_files(self) -> None:
        os.makedirs(self.queue)
        for number in range(rex_inbox.MAX_QUEUED - 1):
            with open(os.path.join(self.queue, rexlink.message_name(number, f"r{number}")), "w", encoding="utf-8") as handle:
                handle.write("{}")
        self.send()
        self.assertEqual(len(os.listdir(self.queue)), rex_inbox.MAX_QUEUED)
        with self.assertRaisesRegex(MailError, "200 queued messages"):
            self.send()
        self.assertEqual(len(os.listdir(self.queue)), rex_inbox.MAX_QUEUED)

    def test_the_outbound_folder_rule_still_applies(self) -> None:
        write_config(self.home, folders=[], network="off", outboundFolders=[])
        with self.assertRaises(OutboundError) as caught:
            self.send()
        self.assertEqual(str(caught.exception), FOLDER_REFUSAL)
        self.assertFalse(os.path.exists(self.queue))

    def test_a_session_a_rex_peer_opened_may_answer_that_peer_only(self) -> None:
        other = "c" * 32
        rex_inbox.assign_label(self.home, other, "laptop2")
        self.record_remote_tab("tab-a", f"rex:{ID_A}")
        write_config(self.home, folders=[], network="off", outboundFolders=[])
        self.assertEqual(self.send(to="remote-session@desk")["delivery"], "queued")
        with self.assertRaises(OutboundError) as caught:
            self.send(to="remote-session@laptop2")
        self.assertEqual(str(caught.exception), REMOTE_REPLY_REFUSAL)
        self.assertFalse(os.path.exists(os.path.join(self.home, "rex", "to", other)))

    def test_a_label_the_inbox_does_not_know_stays_an_unknown_peer(self) -> None:
        write_config(self.home, inbox=False, folders=[], network="off", outboundFolders=[self.folder])
        with self.assertRaises(OutboundError):
            self.send()
        self.assertFalse(os.path.exists(self.queue))

    def test_a_trusted_network_peer_with_the_same_label_wins(self) -> None:
        self.enable()
        policy.save_policy(self.home, Policy((PeerGrant(device_id=PEER, label="desk", address="192.168.1.9"),), 0))
        self.assertEqual(self.send()["delivery"], "remote")
        self.assertEqual(len(self.request.calls), 1)
        self.assertFalse(os.path.exists(self.queue))

    def test_a_rex_peer_receives_no_open_and_no_close_from_here(self) -> None:
        with self.assertRaises(OutboundError):
            self.net.open(Caller("tab-a", self.folder), {"host": "desk", "path": "/x", "agent": "claude", "prompt": "do"})
        with self.assertRaises(OutboundError):
            self.net.close_tab(Caller("tab-a", self.folder), {"host": "desk", "id": "tab-r"})


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)
        self.logs: list[str] = []
        self.calls: list[tuple[str, object]] = []

    def dispatch(self, peer: str, request: object) -> dict[str, Any]:
        self.calls.append((peer, request))
        return wire.ok_reply(str((request if isinstance(request, dict) else {}).get("id")), {"sessions": []})  # pyright: ignore[reportUnknownMemberType]

    def make(self, remote_origin: Callable[[str], bool] = lambda _home: False) -> RexInboxService:
        service = RexInboxService(self.home, self.dispatch, self.logs.append, remote_origin)
        self.addCleanup(service.close)
        return service

    def put(self) -> str:
        os.makedirs(os.path.join(self.home, "rex", "in"), exist_ok=True)
        path = os.path.join(self.home, "rex", "in", f"{RID}.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(envelope(inventory()))
        return path

    def test_nothing_runs_while_rex_inbox_is_false_or_missing(self) -> None:
        for inbox in (False, None):
            write_config(self.home, inbox=inbox)
            path = self.put()
            service = self.make()
            self.assertFalse(service.tick())
            self.assertFalse(service.running)
            self.assertTrue(os.path.exists(path))
            self.assertEqual(self.calls, [])
        self.assertFalse(os.path.exists(os.path.join(self.home, "rex", "out")))

    def test_nothing_runs_without_a_config_file(self) -> None:
        path = self.put()
        service = self.make()
        service.tick()
        self.assertFalse(service.running)
        self.assertTrue(os.path.exists(path))

    def test_turning_the_setting_on_and_off_takes_effect_without_a_restart(self) -> None:
        write_config(self.home, inbox=False)
        service = self.make()
        service.tick()
        self.assertFalse(service.running)
        write_config(self.home, inbox=True, folders=[])
        path = self.put()
        service.tick()
        self.assertTrue(service.running)
        self.assertTrue(service._inbox.wait(10))  # pyright: ignore[reportPrivateUsage, reportOptionalMemberAccess]
        self.assertFalse(os.path.exists(path))
        self.assertEqual([peer for peer, _ in self.calls], [f"rex:{ID_A}"])
        write_config(self.home, inbox=False)
        second = self.put()
        service.tick()
        self.assertFalse(service.running)
        self.assertTrue(os.path.exists(second))
        self.assertEqual(len(self.calls), 1)

    def test_the_service_does_not_start_in_a_session_a_peer_opened(self) -> None:
        write_config(self.home)
        path = self.put()
        service = self.make(lambda _home: True)
        service.tick()
        service.tick()
        self.assertFalse(service.running)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(self.calls, [])
        self.assertEqual(sum("a peer machine started this server" in line for line in self.logs), 1)

    def test_a_server_started_from_a_tab_a_peer_opened_is_remote_origin(self) -> None:
        write_config(self.home)
        store = NetStore(self.home)
        self.addCleanup(store.close)
        store.record_remote_tab("tab-9", f"rex:{ID_A}", now_ms())
        self.assertFalse(rex_inbox.started_by_peer(self.home))
        with mock.patch.dict(os.environ, {TAB_ID_ENV: "tab-9"}):
            self.assertTrue(rex_inbox.started_by_peer(self.home))
        with mock.patch.dict(os.environ, {TAB_ID_ENV: "tab-1"}):
            self.assertFalse(rex_inbox.started_by_peer(self.home))

    def test_the_setting_is_parsed_with_a_warning_for_a_bad_value(self) -> None:
        self.assertFalse(resolve_settings(None, "{}").terminal.rex_inbox)
        self.assertTrue(resolve_settings(None, '{"rexInbox": true}').terminal.rex_inbox)
        found = resolve_settings(None, '{"rexInbox": "yes"}')
        self.assertFalse(found.terminal.rex_inbox)
        self.assertEqual(found.warnings, ["Ignoring rexInbox in config.json: it must be true or false"])


class NetHost(StoreHost):
    def net_ingress(self, peer: str, request: object) -> dict[str, Any]:
        return {}


class SharedServerTest(unittest.TestCase):
    def test_the_shared_server_starts_the_service_and_stops_it(self) -> None:
        home = temp_home(self)
        server = SharedServer(home, free_port(), NetHost(home))
        server.start_rex_inbox()
        self.assertIsInstance(server.rex_inbox, RexInboxService)
        server.stop("test")
        self.assertFalse(server.rex_inbox.running)

    def test_a_host_without_a_net_dispatcher_starts_no_service(self) -> None:
        home = temp_home(self)
        server = SharedServer(home, free_port(), StoreHost(home))
        server.start_rex_inbox()
        self.assertIsNone(server.rex_inbox)
        server.stop("test")


if __name__ == "__main__":
    unittest.main()
