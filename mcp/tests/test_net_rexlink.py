from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from typing import Any
from unittest import mock

from ide_agent_tabs.net import rexlink, wire

SENDER = "a" * 32
RID = "0123456789abcdef0123456789abcdef"
MESSAGE = f"m-{'0' * 16}"


def send_request(**body: Any) -> dict[str, Any]:
    return {"id": RID, "op": "send", "body": {"to": "tab-1", "text": "hello", **body}}


def inventory_request() -> dict[str, Any]:
    return {"id": RID, "op": "inventory", "body": {}}


def envelope(**changes: Any) -> str:
    value: dict[str, Any] = {"v": 1, "from": {"id": SENDER, "name": "laptop"}, "request": send_request()}
    value.update(changes)
    return json.dumps({key: item for key, item in value.items() if item is not None})


class OwnIdentityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="iat-rexlink-")
        self.addCleanup(shutil.rmtree, self.home, True)

    def test_the_id_is_created_once_and_read_back(self) -> None:
        first = rexlink.own_id(self.home)
        self.assertRegex(first, r"[0-9a-f]{32}")
        self.assertEqual(rexlink.own_id(self.home), first)
        with open(os.path.join(self.home, "rex", "id"), encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), first)

    def test_a_damaged_id_file_is_replaced(self) -> None:
        os.makedirs(os.path.join(self.home, "rex"))
        with open(os.path.join(self.home, "rex", "id"), "w", encoding="utf-8") as handle:
            handle.write("not an id")
        self.assertRegex(rexlink.own_id(self.home), r"[0-9a-f]{32}")

    def test_the_name_is_the_normalized_host_name(self) -> None:
        with mock.patch("socket.gethostname", return_value="My_Laptop.local"):
            self.assertEqual(rexlink.own_name(), "my-laptop-local")
        with mock.patch("socket.gethostname", return_value="x" * 40 + "-y"):
            self.assertEqual(rexlink.own_name(), "x" * 32)
        with mock.patch("socket.gethostname", return_value="..."):
            self.assertEqual(rexlink.own_name(), "rex-peer")


class PeerNameTest(unittest.TestCase):
    def test_a_rex_peer_id_round_trips(self) -> None:
        peer = rexlink.peer_id(SENDER)
        self.assertEqual(peer, f"rex:{SENDER}")
        self.assertTrue(rexlink.is_rex_peer(peer))
        self.assertEqual(rexlink.peer_key(peer), SENDER)

    def test_other_peer_ids_are_not_rex_peers(self) -> None:
        for peer in ("rex:", "rexx:a", "link:a", "", "REX:a"):
            self.assertFalse(rexlink.is_rex_peer(peer), peer)
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.peer_key("link:a")


class RequestFileTest(unittest.TestCase):
    def test_a_request_round_trips(self) -> None:
        text = rexlink.encode_request(SENDER, "laptop", send_request())
        self.assertEqual(rexlink.decode_request(text), (SENDER, "laptop", send_request()))

    def test_every_carried_operation_round_trips(self) -> None:
        requests = [
            inventory_request(),
            {"id": RID, "op": "close", "body": {"tab": "tab-1"}},
            {"id": RID, "op": "open", "body": {"agent": "claude", "folder": "work", "task": "do it"}},
        ]
        for request in requests:
            text = rexlink.encode_request(SENDER, "laptop", request)
            self.assertEqual(rexlink.decode_request(text)[2], request)

    def test_a_hub_operation_is_refused(self) -> None:
        request = {"id": RID, "op": "rekey", "body": {"hub": "h" * 8, "epoch": 1, "key": "0" * 64}}
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.encode_request(SENDER, "laptop", request)

    def test_a_bad_version_is_refused(self) -> None:
        for version in (0, 2, "1", True, None):
            with self.assertRaises(rexlink.RexLinkError, msg=str(version)):
                rexlink.decode_request(envelope(v=version) if version is not None else json.dumps({"from": {}}))

    def test_a_bad_sender_id_is_refused(self) -> None:
        for sender in ("A" * 32, "a" * 31, "a" * 33, "../" + "a" * 29, "g" * 32, ""):
            with self.assertRaises(rexlink.RexLinkError, msg=sender):
                rexlink.decode_request(envelope(**{"from": {"id": sender, "name": "laptop"}}))

    def test_a_bad_sender_name_is_refused(self) -> None:
        for name in ("Laptop", "lap top", "../x", "", "x" * 33, "a/b", "a.b", "é"):
            with self.assertRaises(rexlink.RexLinkError, msg=name):
                rexlink.decode_request(envelope(**{"from": {"id": SENDER, "name": name}}))

    def test_unknown_keys_are_refused(self) -> None:
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_request(envelope(extra=1))
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_request(envelope(**{"from": {"id": SENDER, "name": "laptop", "extra": 1}}))
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_request(envelope(**{"from": {"id": SENDER}}))
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_request(envelope(request=send_request(extra=1)))

    def test_a_request_that_is_not_a_wire_request_is_refused(self) -> None:
        for request in ({"id": RID, "op": "send"}, {"id": "x y", "op": "inventory", "body": {}}, [], "text", None):
            with self.assertRaises(rexlink.RexLinkError, msg=str(request)):
                rexlink.decode_request(json.dumps({"v": 1, "from": {"id": SENDER, "name": "laptop"}, "request": request}))

    def test_text_that_is_not_json_is_refused(self) -> None:
        for text in ("", "not json", "[]", "null", '{"v":1,"v":1}', "\ud800"):
            with self.assertRaises(rexlink.RexLinkError, msg=text):
                rexlink.decode_request(text)

    def test_a_file_over_the_frame_limit_is_refused(self) -> None:
        text = envelope(request=send_request(text="x" * wire.MAX_FRAME))
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_request(text)
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.encode_request(SENDER, "laptop", send_request(text="x" * wire.MAX_FRAME))

    def test_the_encoder_refuses_a_bad_sender(self) -> None:
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.encode_request("short", "laptop", send_request())
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.encode_request(SENDER, "Laptop", send_request())


class ReplyFileTest(unittest.TestCase):
    def test_an_answer_and_a_refusal_round_trip(self) -> None:
        for reply in (wire.ok_reply(RID, {"sessions": []}), wire.refused_reply(RID), wire.refused_reply(RID, "folder-not-allowed")):
            self.assertEqual(rexlink.decode_reply(rexlink.encode_reply(reply)), reply)

    def test_a_malformed_reply_is_refused(self) -> None:
        for reply in ({"re": RID}, {"re": RID, "ok": True}, {"re": "a b", "ok": True, "body": {}}, "reply", None):
            with self.assertRaises(rexlink.RexLinkError, msg=str(reply)):
                rexlink.decode_reply(json.dumps({"v": 1, "reply": reply}))
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.encode_reply({"re": RID})

    def test_unknown_keys_and_versions_are_refused(self) -> None:
        reply = wire.ok_reply(RID, {})
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_reply(json.dumps({"v": 1, "reply": reply, "extra": 1}))
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_reply(json.dumps({"v": 2, "reply": reply}))


class MessageFileTest(unittest.TestCase):
    def test_a_send_request_round_trips(self) -> None:
        request = send_request(**{"from": {"id": "tab-2", "name": "worker"}, "replyTo": MESSAGE})
        self.assertEqual(rexlink.decode_message(rexlink.encode_message(request)), request)

    def test_a_request_that_is_not_a_send_is_refused(self) -> None:
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.encode_message(inventory_request())
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_message(json.dumps({"v": 1, "request": inventory_request()}))

    def test_extra_keys_are_refused(self) -> None:
        with self.assertRaises(rexlink.RexLinkError):
            rexlink.decode_message(json.dumps({"v": 1, "request": send_request(), "from": {}}))

    def test_a_message_name_sorts_by_time(self) -> None:
        early = rexlink.message_name(5, RID)
        late = rexlink.message_name(1_700_000_000_000, "b" * 32)
        self.assertEqual(early, f"0000000000005-{RID}.json")
        self.assertEqual(late, f"1700000000000-{'b' * 32}.json")
        self.assertLess(early, late)

    def test_a_message_name_refuses_bad_input(self) -> None:
        for now, rid in ((-1, RID), (10**13, RID), (1, "a/b"), (1, ""), (1, "a.b")):
            with self.assertRaises(rexlink.RexLinkError, msg=f"{now} {rid}"):
                rexlink.message_name(now, rid)


class AckFileTest(unittest.TestCase):
    def test_names_round_trip(self) -> None:
        names = [rexlink.message_name(1, RID), rexlink.message_name(2, "c" * 32)]
        self.assertEqual(rexlink.decode_ack(rexlink.encode_ack(names)), names)
        self.assertEqual(rexlink.decode_ack(rexlink.encode_ack([])), [])

    def test_a_name_outside_the_message_pattern_is_refused(self) -> None:
        for name in ("../0000000000001-a.json", "0000000000001-a", "1-a.json", "0000000000001-a/b.json", "x.json", 5):
            with self.assertRaises(rexlink.RexLinkError, msg=str(name)):
                rexlink.decode_ack(json.dumps({"v": 1, "got": [name]}))
            with self.assertRaises(rexlink.RexLinkError, msg=str(name)):
                rexlink.encode_ack([name])  # pyright: ignore[reportArgumentType]

    def test_a_malformed_ack_is_refused(self) -> None:
        for text in ('{"v":1}', '{"v":1,"got":"x"}', '{"v":1,"got":[],"extra":1}', '{"v":2,"got":[]}', "[]"):
            with self.assertRaises(rexlink.RexLinkError, msg=text):
                rexlink.decode_ack(text)


if __name__ == "__main__":
    unittest.main()
