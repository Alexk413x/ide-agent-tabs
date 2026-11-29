from __future__ import annotations

import json

from ide_agent_tabs.net import wire
from ide_agent_tabs.net.outbound import parse_remote_name
from outbound_support import PEER, NetCase

REMOTE_ID = "0b7c9a52-3f1e-4f0a-9d7e-5a2b8c1d4e6f"
OTHER_ID = "7d1e2c44-8a6b-4b1f-b0c3-2e9f6a5d7c81"


class RemoteNameTest(NetCase):
    def put_inventory(self, *sessions: tuple[str, str]) -> None:
        rows = [wire.RemoteSession(session_id, name, "claude", "idle") for session_id, name in sessions]
        self.store().put_inventory(PEER, json.dumps(wire.inventory_body(rows)), self.clock())

    def sent_to(self) -> str:
        return self.request.calls[-1]["body"]["to"]

    def test_a_listed_name_with_spaces_and_brackets_resolves_to_the_session_id(self) -> None:
        self.put_inventory((REMOTE_ID, "worker-1 [3fa9c1]"), (OTHER_ID, "other [aa11bb]"))
        failed, text = self.call("send_message", {"to": "worker-1 [3fa9c1]@laptop", "text": "hello"})
        self.assertFalse(failed, text)
        self.assertEqual(self.sent_to(), REMOTE_ID)
        self.assertEqual(json.loads(text)["delivery"], "remote")

    def test_an_id_shaped_name_resolves_and_an_id_still_goes_as_it_is(self) -> None:
        self.put_inventory((REMOTE_ID, "worker-1"))
        self.assertFalse(self.call("send_message", {"to": "worker-1@laptop", "text": "hello"})[0])
        self.assertEqual(self.sent_to(), REMOTE_ID)
        self.assertFalse(self.call("send_message", {"to": f"{REMOTE_ID}@laptop", "text": "hello"})[0])
        self.assertEqual(self.sent_to(), REMOTE_ID)

    def test_an_unlisted_id_goes_to_the_peer_which_decides(self) -> None:
        self.assertFalse(self.call("send_message", {"to": "tab-unlisted@laptop", "text": "hello"})[0])
        self.assertEqual(self.sent_to(), "tab-unlisted")

    def test_a_name_that_two_sessions_share_is_refused_with_the_count(self) -> None:
        self.put_inventory((REMOTE_ID, "twin [1]"), (OTHER_ID, "twin [1]"))
        failed, text = self.call("send_message", {"to": "twin [1]@laptop", "text": "hello"})
        self.assertTrue(failed)
        self.assertIn("2 sessions on laptop are named twin [1]", text)
        self.assertEqual(self.request.calls, [])

    def test_an_unknown_name_that_is_no_id_is_refused_before_anything_is_sent(self) -> None:
        self.put_inventory((REMOTE_ID, "worker-1 [3fa9c1]"))
        failed, text = self.call("send_message", {"to": "nobody [000000]@laptop", "text": "hello"})
        self.assertTrue(failed)
        self.assertIn("no session on laptop is named nobody [000000]", text)
        self.assertEqual(self.request.calls, [])

    def test_a_name_at_a_label_that_is_no_peer_stays_a_local_send(self) -> None:
        self.assertFalse(self.net.names_peer("worker [1]@elsewhere"))
        self.assertTrue(self.net.names_peer("worker [1]@laptop"))
        failed, _text = self.call("send_message", {"to": "worker [1]@elsewhere", "text": "hello"})
        self.assertTrue(failed)
        self.assertEqual(self.request.calls, [])

    def test_the_label_is_the_part_after_the_last_at_sign(self) -> None:
        self.assertEqual(parse_remote_name("a@b [x]@laptop"), ("a@b [x]", "laptop"))
        self.assertIsNone(parse_remote_name("no-label"))
        self.assertIsNone(parse_remote_name("name@Not A Label"))
        self.assertIsNone(parse_remote_name(None))
