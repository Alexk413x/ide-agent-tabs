from __future__ import annotations

import json
import os
import shutil
import threading
import unittest
from collections.abc import Callable, Collection, Mapping
from typing import Any
from unittest import mock

from ide_agent_tabs.mcp_tools import Call, ToolDeps, Tools
from ide_agent_tabs.messaging.messaging import Messaging
from ide_agent_tabs.net import rexlink, wire
from ide_agent_tabs.net.origin import OriginChecker
from ide_agent_tabs.net.outbound import Outbound, SessionNet, close_all
from ide_agent_tabs.net.policy import Hub, PeerGrant, Policy, save_policy
from ide_agent_tabs.net.rex_transport import RexTransport, rex_copier
from ide_agent_tabs.net.store import NetStore
from ide_agent_tabs.processes import RunResult
from ide_agent_tabs.terminals import rex as rex_driver
from ide_agent_tabs.terminals.driver import TerminalContext
from support import session, temp_home

PEER = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"
OTHER = "BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH-AAAAAAA"
MESSAGE_ID = "m-0123456789abcdef"
START = 1_800_000_000_000


class Ticks:
    def __init__(self) -> None:
        self.at = START

    def __call__(self) -> int:
        return self.at


class FakeRequest:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reply: dict[str, Any] = {"re": "r", "ok": True, "body": {"id": MESSAGE_ID}}
        self.replies: list[dict[str, Any]] = []
        self.error: Exception | None = None

    def __call__(self, home: str, peer: str, op: str, body: Mapping[str, Any], **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"home": home, "peer": peer, "op": op, "body": dict(body), **kwargs})
        if self.error is not None:
            raise self.error
        return self.replies.pop(0) if self.replies else self.reply


class FakeService:
    def __init__(self) -> None:
        self.opened: list[dict[str, Any]] = []
        self.closed: list[str | None] = []

    def open_tab(self, given: Mapping[str, Any], wait: str = "full", on_progress: Any = None) -> dict[str, Any]:
        self.opened.append(dict(given))
        return {"id": "tab-new"}

    def close_tab(self, tab_id: str | None = None, close_window: bool = False) -> dict[str, Any]:
        self.closed.append(tab_id)
        return {"id": tab_id, "closed": True}

    def rex_host(self, host: str) -> str | None:
        return None

    def rex_tab(self, tab_id: str | None) -> dict[str, Any] | None:
        return None


class FakeHandoffs:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []

    def start(self, given: Mapping[str, Any]) -> dict[str, Any]:
        self.started.append(dict(given))
        return {"id": "handoff-1"}

    def check_close(self, target: str | None, caller_id: str) -> None:
        return None


class FakeResumes:
    def __init__(self) -> None:
        self.resumed: list[dict[str, Any]] = []

    def resume(self, given: Mapping[str, Any]) -> dict[str, Any]:
        self.resumed.append(dict(given))
        return {"resumed": True}

    def list(self) -> dict[str, Any]:
        return {"sessions": []}


def write_config(home: str, **network: Any) -> None:
    with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
        json.dump({"network": network} if network else {}, f)


def write_policy(home: str, peers: Collection[PeerGrant], generation: int = 0) -> None:
    save_policy(home, Policy(tuple(peers), generation))


def write_member_policy(home: str, peers: Collection[PeerGrant]) -> None:
    save_policy(home, Policy(tuple(peers), 0, Hub("0123456789abcdef0123456789abcdef", "home")))


def peer_grant(device_id: str = PEER, label: str = "laptop", address: str = "192.168.1.9", member: bool = False) -> PeerGrant:
    return PeerGrant(device_id=device_id, label=label, address=address, member=member)


class NetCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)
        self.addCleanup(close_all)
        self.folder = os.path.join(self.home, "work")
        os.makedirs(self.folder)
        self.enable()
        write_policy(self.home, [peer_grant()])
        self.clock = Ticks()
        self.request = FakeRequest()
        self.nudges: list[tuple[str, str]] = []
        self.net = self.make_outbound()
        self.messaging = self.make_session("tab-a")
        self.service = FakeService()
        self.handoffs = FakeHandoffs()
        self.resumes = FakeResumes()

    def enable(self, **over: Any) -> None:
        fields: dict[str, Any] = {"network": "lan", "bind": "192.168.1.5", "outboundFolders": [self.folder]}
        fields.update(over)
        write_config(self.home, **fields)

    def make_outbound(self, **over: Any) -> Outbound:
        fields: dict[str, Any] = {
            "now_ms": self.clock,
            "request": self.request,
            "nudge": lambda home, peer: self.nudges.append((home, peer)),
            "origin": OriginChecker(self.home, self.clock),
        }
        fields.update(over)
        outbound = Outbound(self.home, **fields)
        self.addCleanup(outbound.close)
        return outbound

    def make_session(self, tab: str, pid: int = 1, **over: Any) -> Messaging:
        return session(self, self.home, tab, "claude", pid, cwd=self.folder, **over)

    def store(self) -> NetStore:
        store = NetStore(self.home)
        self.addCleanup(store.close)
        return store

    def record_remote_tab(self, tab: str, peer: str = PEER) -> None:
        self.store().record_remote_tab(tab, peer, self.clock())

    def call(self, name: str, arguments: dict[str, Any] | None = None, messaging: Messaging | None = None) -> tuple[bool, str]:
        caller = messaging or self.messaging
        deps = ToolDeps(self.service, None, caller, self.handoffs, self.resumes, SessionNet(self.net, caller.caller))
        result = Tools(lambda: deps, False).call("claude-code", name, arguments, Call({}, threading.Event(), lambda *_a: None))
        return bool(result.get("isError")), str(result["content"][0]["text"])


REX_EXE = "/usr/local/bin/rex"
REX_LABEL = "Office Pc"
REX_NAME = "office-pc"
REMOTE_SESSION = "tab-remote-1"


class FakeRexB:
    """Plays machine B: a folder stands for B's home, and the runner answers `rex cp` against it."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.calls: list[tuple[str, list[str]]] = []
        self.timeouts: list[str] = []
        self.down = False
        self.responder: Callable[[str, dict[str, Any]], dict[str, Any] | None] | None = None
        self.requests: list[dict[str, Any]] = []
        os.makedirs(root, exist_ok=True)

    @property
    def rex(self) -> str:
        return os.path.join(self.root, *rexlink.REMOTE_PREFIX.split("/"))

    def enable(self) -> None:
        for name in ("in", "out", "to", "ack"):
            os.makedirs(os.path.join(self.rex, name), exist_ok=True)

    def path(self, *parts: str) -> str:
        return os.path.join(self.rex, *parts)

    def put_message(self, sender: str, request: Mapping[str, Any], at: int, name: str | None = None) -> str:
        folder = self.path("to", sender)
        os.makedirs(folder, exist_ok=True)
        file = name or rexlink.message_name(at, str(request["id"]))
        with open(os.path.join(folder, file), "w", encoding="utf-8") as f:
            f.write(rexlink.encode_message(request))
        return file

    def sent(self) -> list[str]:
        return [rest[0] for _host, rest in self.calls]

    def __call__(self, command: str, args: Any = (), **options: Any) -> RunResult:
        argv = list(args)
        assert command == REX_EXE and argv[0] == "--autostart=false"
        assert argv[1] == "-S"
        host, rest = argv[2], argv[3:]
        if rest[:1] == ["--timeout"]:
            self.timeouts.append(rest[1])
            rest = rest[2:]
        self.calls.append((host, rest))
        if self.down:
            return RunResult(4, "", "Error: connecting to Rex server: refused")
        assert rest[0] == "cp", rest
        rest = rest[1:]
        recursive = rest[:1] == ["-r"]
        first, second = rest[recursive:]
        if second.startswith(":"):
            return self._upload(first, second[1:])
        return self._download(first[1:], second, recursive)

    def _upload(self, local: str, remote: str) -> RunResult:
        target = os.path.join(self.root, *remote.split("/"))
        if not os.path.isdir(os.path.dirname(target)):
            return RunResult(1, "", f"Error: not found: {target}")
        shutil.copyfile(local, target)
        if os.path.dirname(target) == self.path("in") and self.responder is not None:
            self._answer(target)
        return RunResult(0, "", "")

    def _answer(self, file: str) -> None:
        with open(file, encoding="utf-8") as f:
            sender, _name, request = rexlink.decode_request(f.read())
        self.requests.append(request)
        reply = self.responder(sender, request) if self.responder is not None else None
        if reply is not None:
            folder = self.path("out", sender)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, f"{request['id']}.json"), "w", encoding="utf-8") as f:
                f.write(rexlink.encode_reply(reply))

    def _download(self, remote: str, local: str, recursive: bool) -> RunResult:
        source = os.path.join(self.root, *remote.split("/"))
        if not os.path.exists(source):
            return RunResult(1, "", f"Error: not found: {source}")
        if recursive:
            shutil.copytree(source, os.path.join(local, os.path.basename(source)), dirs_exist_ok=True)
        else:
            shutil.copyfile(source, local)
        return RunResult(0, "", "")


def reply_ok(body: Mapping[str, Any]) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    return lambda _sender, request: wire.ok_reply(request["id"], body)


def reply_refused(reason: str | None = None) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    return lambda _sender, request: wire.refused_reply(request["id"], reason)


class RexNetCase(NetCase):
    def setUp(self) -> None:
        self.rex_patches = (
            mock.patch.object(rex_driver, "_find_rex", lambda _ctx: REX_EXE),
            mock.patch.object(rex_driver, "is_wsl", lambda *_a, **_k: False),
        )
        for patch in self.rex_patches:
            patch.start()
            self.addCleanup(patch.stop)
        super().setUp()

    def make_link(self, home: str, b: FakeRexB, clock: Callable[[], int] | None = None) -> RexTransport:
        ticks = self.clock if clock is None else clock
        ctx = TerminalContext(home, "/p", "", {})

        def sleep(seconds: float) -> None:
            self.clock.at += int(seconds * 1000)

        return RexTransport(home, rex_copier(rex_driver.Rex(b), ctx), now_ms=ticks, sleep=sleep)

    def make_outbound(self, **over: Any) -> Outbound:
        if not hasattr(self, "rex_b"):
            self.rex_b = FakeRexB(os.path.join(self.home, "b-home"))
            self.rex_link = self.make_link(self.home, self.rex_b)
        return super().make_outbound(rex_link=self.rex_link, **over)

    def configure_rex(self, *hosts: str) -> None:
        with open(os.path.join(self.home, "config.json"), encoding="utf-8") as f:
            found = json.load(f)
        found["rexHosts"] = list(hosts)
        with open(os.path.join(self.home, "config.json"), "w", encoding="utf-8") as f:
            json.dump(found, f)
