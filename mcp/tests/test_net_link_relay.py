from __future__ import annotations

import io
import json
import os
import threading
import time
import unittest
from collections import deque
from collections.abc import Callable, Mapping
from typing import IO, Any

from ide_agent_tabs.net import link_relay
from ide_agent_tabs.net.link_host import LINK_VERSION, POLL_WAIT_S
from ide_agent_tabs.net.link_relay import Relay
from ide_agent_tabs.version import PACKAGE_VERSION

GUEST = "wsl-ubuntu"
HELLO_OK = {"ok": True, "link": LINK_VERSION, "guest": GUEST}


def wait_for(test: unittest.TestCase, condition: Callable[[], bool], what: str, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            test.fail(f"timed out waiting for {what}")
        time.sleep(0.005)


class FakePost:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: list[tuple[str, dict[str, Any], float]] = []
        self.hello: dict[str, Any] | None = dict(HELLO_OK)
        self.polls: deque[dict[str, Any] | None] = deque()
        self.answers: dict[str, dict[str, Any] | None] = {}
        self.idle = threading.Event()

    def __call__(self, path: str, payload: Mapping[str, Any], timeout_ms: float) -> dict[str, Any] | None:
        sent = json.loads(json.dumps(payload))
        with self.lock:
            self.calls.append((path, sent, timeout_ms))
        op = sent.get("op")
        if op == "hello":
            return self.hello
        if op == "poll":
            with self.lock:
                if self.polls:
                    return self.polls.popleft()
            self.idle.wait(2)
            return {"requests": []}
        return self.answers.get(str(op), {"ok": True})

    def ops(self, op: str) -> list[dict[str, Any]]:
        with self.lock:
            return [payload for _path, payload, _timeout in self.calls if payload.get("op") == op]


class Sink(io.BytesIO):
    def __init__(self) -> None:
        super().__init__()
        self.lock = threading.Lock()

    def write(self, data: Any) -> int:
        with self.lock:
            return super().write(data)

    def lines(self) -> list[dict[str, Any]]:
        with self.lock:
            text = self.getvalue().decode("utf-8")
        return [json.loads(line) for line in text.splitlines()]


class BrokenSink(io.RawIOBase):
    def write(self, data: Any) -> int:
        raise BrokenPipeError

    def writable(self) -> bool:
        return True


class Ends:
    def __init__(self) -> None:
        self.codes: list[int] = []

    def __call__(self, code: int) -> None:
        self.codes.append(code)


class FakeClock:
    def __init__(self) -> None:
        self.at = 1000.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.at += seconds


class RelayCase(unittest.TestCase):
    def setUp(self) -> None:
        self.post = FakePost()
        self.sink = Sink()
        self.ends = Ends()
        self.clock = FakeClock()
        self.addCleanup(self.post.idle.set)

    def relay(self, source: IO[bytes]) -> Relay:
        return Relay(GUEST, "0.15.0", self.post, source, self.sink, self.clock.now, self.clock.sleep, self.ends)

    def lines_of(self, *messages: object) -> io.BytesIO:
        return io.BytesIO(b"".join(json.dumps(m).encode("utf-8") + b"\n" for m in messages))

    def pipe(self) -> tuple[IO[bytes], IO[bytes]]:
        read, write = os.pipe()
        reader, writer = os.fdopen(read, "rb"), os.fdopen(write, "wb")
        self.addCleanup(reader.close)
        self.addCleanup(lambda: writer.closed or writer.close())
        return reader, writer

    def start(self, relay: Relay) -> tuple[threading.Thread, list[int]]:
        result: list[int] = []
        thread = threading.Thread(target=lambda: result.append(relay.run()), daemon=True)
        thread.start()
        return thread, result


class HelloTest(RelayCase):
    def test_no_answer_writes_an_error_and_returns_one(self) -> None:
        self.post.hello = None
        self.assertEqual(self.relay(io.BytesIO()).run(), 1)
        lines = self.sink.lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["t"], "error")
        self.assertIn("did not answer", lines[0]["reason"])
        self.assertEqual([c[1]["op"] for c in self.post.calls], ["hello"])

    def test_a_host_older_than_the_link_writes_an_error_and_returns_one(self) -> None:
        self.post.hello = {"error": "host-older"}
        self.assertEqual(self.relay(io.BytesIO()).run(), 1)
        lines = self.sink.lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["t"], "error")
        self.assertIn("older than 0.14.7", lines[0]["reason"])

    def test_a_refusal_passes_its_reason_to_the_guest(self) -> None:
        self.post.hello = {"error": "another Agent Tabs server in this distribution already holds the link as wsl-ubuntu"}
        self.assertEqual(self.relay(io.BytesIO()).run(), 1)
        self.assertEqual(self.sink.lines(), [{"t": "error", "reason": self.post.hello["error"]}])

    def test_a_reply_without_ok_or_error_is_a_generic_refusal(self) -> None:
        for reply in ({}, {"ok": False}, {"ok": "yes"}):
            with self.subTest(reply=reply):
                self.post.hello = reply
                self.sink = Sink()
                self.assertEqual(self.relay(io.BytesIO()).run(), 1)
                self.assertEqual(self.sink.lines(), [{"t": "error", "reason": "the Windows host refused the link"}])

    def test_a_failed_hello_starts_no_poll_and_posts_no_bye(self) -> None:
        self.post.hello = {"error": "no"}
        self.relay(io.BytesIO()).run()
        self.assertEqual([c[1]["op"] for c in self.post.calls], ["hello"])
        self.assertEqual(self.ends.codes, [])

    def test_the_hello_carries_the_guest_session_version_and_link(self) -> None:
        relay = self.relay(io.BytesIO())
        relay.run()
        _path, hello, _timeout = self.post.calls[0]
        self.assertEqual(hello, {"op": "hello", "guest": GUEST, "session": relay.session, "version": "0.15.0", "link": LINK_VERSION})
        self.assertRegex(relay.session, r"[0-9a-f]{16}")

    def test_a_hello_that_succeeds_tells_the_guest(self) -> None:
        self.relay(io.BytesIO()).run()
        self.assertEqual(self.sink.lines()[0], {"t": "hello", "link": LINK_VERSION, "version": PACKAGE_VERSION})


class GuestRequestTest(RelayCase):
    def test_a_req_line_posts_the_call_and_writes_a_res_line(self) -> None:
        self.post.answers["peers"] = {"peers": [], "generation": 3}
        relay = self.relay(self.lines_of({"t": "req", "id": 7, "op": "peers", "args": {"x": 1}}))
        self.assertEqual(relay.run(), 0)
        wait_for(self, lambda: len(self.sink.lines()) >= 2, "the res line")
        self.assertEqual(self.sink.lines()[1], {"t": "res", "id": 7, "body": {"peers": [], "generation": 3}})
        self.assertEqual(self.post.ops("peers"), [{"op": "peers", "guest": GUEST, "session": relay.session, "x": 1}])

    def test_the_relay_sets_op_guest_and_session_over_anything_in_the_args(self) -> None:
        args = {"guest": "someone-else", "op": "bye", "session": "0" * 16}
        relay = self.relay(self.lines_of({"t": "req", "id": 1, "op": "request", "args": args}))
        relay.run()
        wait_for(self, lambda: len(self.sink.lines()) >= 2, "the res line")
        self.assertEqual(self.post.ops("request"), [{"op": "request", "guest": GUEST, "session": relay.session}])
        self.assertEqual(self.post.ops("bye")[0]["guest"], GUEST)

    def test_a_req_without_args_posts_only_op_guest_and_session(self) -> None:
        relay = self.relay(self.lines_of({"t": "req", "id": 1, "op": "peers", "args": [1]}))
        relay.run()
        wait_for(self, lambda: bool(self.post.ops("peers")), "the call")
        self.assertEqual(self.post.ops("peers"), [{"op": "peers", "guest": GUEST, "session": relay.session}])

    def test_a_host_that_does_not_answer_gives_an_error_body(self) -> None:
        self.post.answers["peers"] = None
        self.relay(self.lines_of({"t": "req", "id": 2, "op": "peers", "args": {}})).run()
        wait_for(self, lambda: len(self.sink.lines()) >= 2, "the res line")
        self.assertEqual(self.sink.lines()[1], {"t": "res", "id": 2, "body": {"error": "the Windows host did not answer"}})

    def test_a_res_line_posts_a_reply(self) -> None:
        reply = {"re": "r1", "ok": True, "body": {"id": "m-1"}}
        relay = self.relay(self.lines_of({"t": "res", "id": "c9", "reply": reply}))
        relay.run()
        wait_for(self, lambda: bool(self.post.ops("reply")), "the reply")
        self.assertEqual(self.post.ops("reply"), [{"op": "reply", "guest": GUEST, "session": relay.session, "id": "c9", "reply": reply}])
        self.assertEqual(len(self.sink.lines()), 1)

    def test_lines_that_are_not_requests_or_replies_are_ignored(self) -> None:
        source = io.BytesIO(
            b"not json\n\xff\xfe\n[1]\n" + json.dumps({"t": "other"}).encode() + b"\n" + json.dumps({"x": 1}).encode() + b"\n"
        )
        self.assertEqual(self.relay(source).run(), 0)
        self.assertEqual([c[1]["op"] for c in self.post.calls if c[1]["op"] != "poll"], ["hello", "bye"])
        self.assertEqual(len(self.sink.lines()), 1)

    def test_calls_use_the_long_timeout(self) -> None:
        self.relay(self.lines_of({"t": "req", "id": 1, "op": "peers", "args": {}})).run()
        wait_for(self, lambda: bool(self.post.ops("peers")), "the call")
        timeouts = {payload["op"]: timeout for _path, payload, timeout in self.post.calls}
        self.assertEqual(timeouts["peers"], link_relay.CALL_TIMEOUT_MS)
        self.assertEqual(timeouts["hello"], link_relay.CALL_TIMEOUT_MS)
        self.assertEqual(timeouts["bye"], link_relay.BYE_TIMEOUT_MS)

    def test_every_post_goes_to_the_link_path(self) -> None:
        self.relay(self.lines_of({"t": "req", "id": 1, "op": "peers", "args": {}})).run()
        wait_for(self, lambda: bool(self.post.ops("peers")), "the call")
        self.assertEqual({path for path, _payload, _timeout in self.post.calls}, {"/net/link"})


class PollTest(RelayCase):
    def test_polled_requests_become_req_lines(self) -> None:
        reader, writer = self.pipe()
        request = {"id": "r1", "op": "send", "body": {"to": "g1"}}
        self.post.polls.append({"requests": [{"id": "c1", "peer": "link:host", "request": request}, "junk", 5]})
        relay = self.relay(reader)
        thread, result = self.start(relay)
        wait_for(self, lambda: len(self.sink.lines()) >= 2, "the req line")
        self.assertEqual(self.sink.lines()[1], {"t": "req", "id": "c1", "peer": "link:host", "request": request})
        self.assertEqual(len(self.sink.lines()), 2)
        poll = self.post.ops("poll")[0]
        self.assertEqual(poll, {"op": "poll", "guest": GUEST, "session": relay.session, "wait": POLL_WAIT_S})
        writer.close()
        thread.join(2)
        self.assertEqual(result, [0])

    def test_gone_ends_the_relay_through_the_end_hook(self) -> None:
        reader, writer = self.pipe()
        self.post.polls.append({"gone": True})
        thread, result = self.start(self.relay(reader))
        wait_for(self, lambda: self.ends.codes == [0], "the end hook")
        self.assertEqual(result, [])
        writer.close()
        thread.join(2)
        self.assertEqual(result, [0])

    def test_the_poll_stops_after_gone(self) -> None:
        reader, writer = self.pipe()
        self.post.polls.extend([{"gone": True}, {"requests": []}])
        thread, _result = self.start(self.relay(reader))
        wait_for(self, lambda: self.ends.codes == [0], "the end hook")
        writer.close()
        thread.join(2)
        self.assertEqual(len(self.post.ops("poll")), 1)

    def test_failed_polls_retry_with_a_quiet_hello_and_then_give_up(self) -> None:
        reader, writer = self.pipe()
        self.post.polls.extend([None] * 100)
        self.clock.at = 0.0
        thread, _result = self.start(self.relay(reader))
        wait_for(self, lambda: self.ends.codes == [0], "the end hook")
        writer.close()
        thread.join(2)
        self.assertEqual(self.clock.slept, [link_relay.RETRY_S] * len(self.clock.slept))
        self.assertGreaterEqual(len(self.post.ops("hello")), 2)
        self.assertEqual(len(self.post.ops("hello")), len(self.post.ops("poll")))

    def test_a_poll_that_recovers_resets_the_failure_clock(self) -> None:
        reader, writer = self.pipe()
        self.post.polls.extend([None, None, {"requests": []}, None, {"gone": True}])
        thread, _result = self.start(self.relay(reader))
        wait_for(self, lambda: self.ends.codes == [0], "the end hook")
        writer.close()
        thread.join(2)
        self.assertEqual(len(self.post.ops("poll")), 5)
        self.assertEqual(len(self.clock.slept), 3)

    def test_a_reply_without_a_request_list_counts_as_a_failure(self) -> None:
        reader, writer = self.pipe()
        self.post.polls.extend([{"error": "this guest sent no hello"}, {"gone": True}])
        thread, _result = self.start(self.relay(reader))
        wait_for(self, lambda: self.ends.codes == [0], "the end hook")
        writer.close()
        thread.join(2)
        self.assertEqual(len(self.post.ops("hello")), 2)


class ByeTest(RelayCase):
    def test_bye_is_posted_when_the_guest_closes_its_pipe(self) -> None:
        reader, writer = self.pipe()
        relay = self.relay(reader)
        thread, result = self.start(relay)
        wait_for(self, lambda: bool(self.post.ops("poll")), "the first poll")
        self.assertEqual(self.post.ops("bye"), [])
        writer.close()
        thread.join(2)
        self.assertEqual(result, [0])
        self.assertEqual(self.post.ops("bye"), [{"op": "bye", "guest": GUEST, "session": relay.session}])

    def test_the_relay_stops_reading_after_the_poll_ends_it(self) -> None:
        reader, writer = self.pipe()
        self.post.polls.append({"gone": True})
        thread, result = self.start(self.relay(reader))
        wait_for(self, lambda: self.ends.codes == [0], "the end hook")
        writer.write(json.dumps({"t": "req", "id": 1, "op": "peers", "args": {}}).encode() + b"\n")
        writer.close()
        thread.join(2)
        self.assertEqual(result, [0])
        self.assertEqual(self.post.ops("peers"), [])

    def test_a_broken_guest_pipe_stops_the_relay_from_reading_but_still_says_bye(self) -> None:
        source = self.lines_of({"t": "req", "id": 1, "op": "peers", "args": {}})
        sink: Any = BrokenSink()
        relay = Relay(GUEST, "0.15.0", self.post, source, sink, self.clock.now, self.clock.sleep, self.ends)
        self.assertEqual(relay.run(), 0)
        wait_for(self, lambda: self.ends.codes == [0], "the end hook")
        self.assertEqual(self.post.ops("peers"), [])
        self.assertEqual(len(self.post.ops("bye")), 1)


if __name__ == "__main__":
    unittest.main()
