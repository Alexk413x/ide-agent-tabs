from __future__ import annotations

import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

from ..messaging.db import MailError
from .policy import PeerGrant, PolicyError, load_network_config, load_policy
from .rexlink import is_rex_peer
from .transport import network_enabled

LINK_VERSION = 1
LINK_PREFIX = "link:"
HOST_PEER = "link:host"
POLL_WAIT_S = 25.0
CONNECTED_S = 45.0
MAX_QUEUED = 64
MAX_GUESTS = 8
CALL_TIMEOUT_S = 30.0
FORWARDED_OPS = ("send", "open", "close", "inventory")
MEMBER_TABS = 4
MEMBER_OPENS_PER_HOUR = 30
MEMBER_MESSAGES_PER_MINUTE = 60
_LABEL = re.compile(r"[a-z0-9-]{1,32}")
_SESSION = re.compile(r"[0-9a-f]{16}")

Dispatch = Callable[[str, object], "dict[str, Any]"]
Forward = Callable[..., "dict[str, Any]"]


class LinkError(Exception):
    pass


class LinkUnanswered(LinkError):
    """The guest took the request and sent no reply, so it may have acted on it."""


def guest_peer_id(label: str) -> str:
    return LINK_PREFIX + label


def is_link_peer(peer: str) -> bool:
    return peer.startswith(LINK_PREFIX)


def member_grant(device_id: str, label: str, limits: Mapping[str, Any] | None = None) -> PeerGrant:
    def limit(key: str, default: int) -> int:
        value = (limits or {}).get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default

    return PeerGrant(
        device_id=device_id,
        label=label,
        address="",
        max_tabs=limit("maxTabs", MEMBER_TABS),
        opens_per_hour=limit("opensPerHour", MEMBER_OPENS_PER_HOUR),
        messages_per_minute=limit("messagesPerMinute", MEMBER_MESSAGES_PER_MINUTE),
        member=True,
    )


class _Call:
    def __init__(self, call_id: str, peer: str, request: object, rex_label: str | None = None) -> None:
        self.id = call_id
        self.peer = peer
        self.request = request
        self.rex_label = rex_label
        self.done = threading.Event()
        self.reply: dict[str, Any] | None = None
        self.taken = False

    def wire(self) -> dict[str, Any]:
        sent = {"id": self.id, "peer": self.peer, "request": self.request}
        return sent if self.rex_label is None else {**sent, "rex": self.rex_label}


class _Guest:
    def __init__(self, label: str) -> None:
        self.label = label
        self.session = ""
        self.version = ""
        self.seen = 0.0
        self.queue: deque[_Call] = deque()
        self.pending: dict[str, _Call] = {}
        self.ready = threading.Condition()


class LinkHub:
    def __init__(
        self,
        home: str,
        dispatch: Dispatch,
        log: Callable[[str], None] = lambda _m: None,
        clock: Callable[[], float] = time.monotonic,
        forward: Forward | None = None,
        on_connect: Callable[[str], None] | None = None,
    ) -> None:
        self.home = home
        self._dispatch = dispatch
        self._log = log
        self._clock = clock
        self._forward = forward
        self._on_connect = on_connect
        self._lock = threading.Lock()
        self._guests: dict[str, _Guest] = {}
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            guests = list(self._guests.values())
            self._guests.clear()
        for guest in guests:
            self._drop_calls(guest)

    def _drop_calls(self, guest: _Guest) -> None:
        with guest.ready:
            calls = [*guest.queue, *guest.pending.values()]
            guest.queue.clear()
            guest.pending.clear()
            guest.ready.notify_all()
        for call in calls:
            call.done.set()

    def enabled(self) -> bool:
        config, _ = load_network_config(self.home)
        return network_enabled(config) and config.wsl_link

    def _taken_labels(self) -> set[str]:
        try:
            return {peer.label for peer in load_policy(self.home).peers}
        except PolicyError:
            return set()

    def connected(self) -> list[str]:
        now = self._clock()
        with self._lock:
            return sorted(label for label, guest in self._guests.items() if now - guest.seen <= CONNECTED_S)

    def guest_versions(self) -> dict[str, str]:
        now = self._clock()
        with self._lock:
            return {label: guest.version for label, guest in self._guests.items() if now - guest.seen <= CONNECTED_S}

    def _guest(self, payload: Mapping[str, Any]) -> _Guest:
        label = payload.get("guest")
        if not isinstance(label, str) or _LABEL.fullmatch(label) is None:
            raise LinkError("guest must be a label")
        with self._lock:
            found = self._guests.get(label)
        if found is None:
            raise LinkError("this guest sent no hello")
        return found

    # Every op but hello comes from the relay that holds the guest's current session.
    def _linked(self, payload: Mapping[str, Any]) -> _Guest:
        guest = self._guest(payload)
        with guest.ready:
            if guest.session == "" or payload.get("session") != guest.session:
                raise LinkError("this guest's link session ended; send hello again")
        return guest

    def handle(self, payload: object) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"error": "send a JSON object"}
        op = payload.get("op")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        try:
            if not self.enabled():
                raise LinkError("the network or the WSL link is off on the Windows host")
            if op == "hello":
                return self._hello(payload)  # pyright: ignore[reportUnknownArgumentType]
            if op == "bye":
                return self._bye(payload)  # pyright: ignore[reportUnknownArgumentType]
            if op == "poll":
                return self._poll(payload)  # pyright: ignore[reportUnknownArgumentType]
            if op == "reply":
                return self._reply(payload)  # pyright: ignore[reportUnknownArgumentType]
            if op == "peers":
                return self._peers(payload)  # pyright: ignore[reportUnknownArgumentType]
            if op == "request":
                return self._request(payload)  # pyright: ignore[reportUnknownArgumentType]
        except LinkError as error:
            return {"error": str(error)}
        return {"error": "unknown op"}

    def _hello(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        label, session, version = payload.get("guest"), payload.get("session"), payload.get("version")
        if not isinstance(label, str) or _LABEL.fullmatch(label) is None:
            raise LinkError("guest must be a label")
        if not isinstance(session, str) or _SESSION.fullmatch(session) is None:
            raise LinkError("session must be 16 hex characters")
        if payload.get("link") != LINK_VERSION:
            raise LinkError(f"this host speaks WSL link version {LINK_VERSION}")
        if label in self._taken_labels():
            raise LinkError(f"a hub member is already labeled {label}; rename it with agent-tabs net rename")
        with self._lock:
            if self._closed:
                raise LinkError("the server is stopping")
            guest = self._guests.get(label)
            gone: list[_Guest] = []
            if guest is None:
                if len(self._guests) >= MAX_GUESTS:
                    # A guest that said goodbye or stopped polling gives its place to a new one.
                    now = self._clock()
                    gone = [g for g in self._guests.values() if now - g.seen > CONNECTED_S]
                    for old in gone:
                        del self._guests[old.label]
                if len(self._guests) >= MAX_GUESTS:
                    raise LinkError("too many WSL guests are linked")
                guest = self._guests[label] = _Guest(label)
        for old in gone:
            self._drop_calls(old)
        with guest.ready:
            # Two servers can run for one home in a distribution. The first one keeps the link, or they would take it from
            # each other in turn; the other one links once the first one says goodbye or stops polling.
            if guest.session not in ("", session) and self._clock() - guest.seen <= CONNECTED_S:
                raise LinkError(f"another Agent Tabs server in this distribution already holds the link as {label}")
        self._drop_calls(guest)
        with guest.ready:
            guest.session = session
            guest.version = version if isinstance(version, str) else ""
            guest.seen = self._clock()
            guest.ready.notify_all()
        self._log(f"net: WSL guest {label} linked")
        if self._on_connect is not None:
            self._on_connect(guest_peer_id(label))
        return {"ok": True, "link": LINK_VERSION, "guest": label}

    def _bye(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        guest = self._guest(payload)
        with guest.ready:
            if guest.session != payload.get("session"):
                return {"ok": False}
            guest.session = ""
            guest.seen = self._clock() - CONNECTED_S - 1
            guest.ready.notify_all()
        self._drop_calls(guest)
        self._log(f"net: WSL guest {guest.label} unlinked")
        return {"ok": True}

    def _poll(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        guest = self._guest(payload)
        session = payload.get("session")
        wait = payload.get("wait")
        wait_s = (
            min(POLL_WAIT_S, float(wait)) if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait >= 0 else POLL_WAIT_S
        )
        deadline = self._clock() + wait_s
        with guest.ready:
            while True:
                if guest.session != session:
                    return {"gone": True}
                guest.seen = self._clock()
                if guest.queue:
                    calls = list(guest.queue)
                    guest.queue.clear()
                    for call in calls:
                        guest.pending[call.id] = call
                        call.taken = True
                    return {"requests": [c.wire() for c in calls]}
                left = deadline - self._clock()
                if left <= 0:
                    return {"requests": []}
                guest.ready.wait(min(left, 1.0))

    def _reply(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        guest = self._linked(payload)
        reply = payload.get("reply")
        with guest.ready:
            call = guest.pending.pop(str(payload.get("id")), None)
        if call is None:
            return {"ok": False}
        call.reply = reply if isinstance(reply, dict) else None  # pyright: ignore[reportUnknownMemberType]
        call.done.set()
        return {"ok": call.reply is not None}

    def _peers(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._linked(payload)
        config, _ = load_network_config(self.home)
        try:
            policy = load_policy(self.home)
        except PolicyError:
            raise LinkError("the host's peer policy can't be read") from None
        peers = [
            {
                "id": peer.device_id,
                "label": peer.label,
                "maxTabs": peer.max_tabs,
                "opensPerHour": peer.opens_per_hour,
                "messagesPerMinute": peer.messages_per_minute,
            }
            for peer in policy.peers
            if peer.member
        ]
        return {
            "network": config.network,
            "generation": policy.generation,
            "outboundFolders": list(config.outbound_folders),
            "memberFolders": list(config.member_folders),
            "peers": peers,
        }

    def _request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        guest = self._linked(payload)
        peer, request = payload.get("peer"), payload.get("request")
        if not isinstance(peer, str) or not isinstance(request, dict):
            raise LinkError("send {peer, request}")
        if peer == HOST_PEER:
            return {"reply": self._dispatch(guest_peer_id(guest.label), request)}
        op, body, request_id = request.get("op"), request.get("body"), request.get("id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if op not in FORWARDED_OPS or not isinstance(body, dict) or not isinstance(request_id, str):
            raise LinkError("a guest forwards only send, open, close and inventory")
        timeout = payload.get("timeout")
        timeout_s = (
            float(timeout) if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and 0 < timeout <= 120 else CALL_TIMEOUT_S
        )
        if is_rex_peer(peer):
            if op != "send":
                raise LinkError("a guest reaches a Rex machine only to send a message")
            return {"reply": self._send_to_rex(peer, body, request_id)}  # pyright: ignore[reportUnknownArgumentType]
        from .client import NetClientError, send_request

        try:
            return {"reply": (self._forward or send_request)(self.home, peer, op, body, timeout=timeout_s, request_id=request_id)}
        except NetClientError as error:
            raise LinkError(str(error)) from error

    def _send_to_rex(self, peer: str, body: Mapping[str, Any], request_id: str) -> dict[str, Any]:
        from .client import NetClientError
        from .outbound import OutboundError
        from .rex_inbox import send_for_guest

        try:
            return send_for_guest(self.home, peer, body, request_id)
        except (NetClientError, OutboundError, MailError, OSError) as error:
            raise LinkError(str(error)) from error

    # The guest trusts this label and admits the message without its own rexHosts entry, so it comes only from this
    # host's consent for the peer, never from anything in the request.
    def _rex_label(self, peer: str, request: object) -> str | None:
        if not is_rex_peer(peer) or not isinstance(request, dict) or request.get("op") != "send":  # pyright: ignore[reportUnknownMemberType]
            return None
        from .rex_inbox import forwarded_label

        return forwarded_label(self.home, peer)

    def call_guest(self, label: str, peer: str, request: object, timeout_s: float = CALL_TIMEOUT_S) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            guest = self._guests.get(label)
        if guest is None or now - guest.seen > CONNECTED_S:
            raise LinkError(f"the WSL guest {label} is not linked")
        call = _Call(secrets.token_hex(8), peer, request, self._rex_label(peer, request))
        with guest.ready:
            if len(guest.queue) + len(guest.pending) >= MAX_QUEUED:
                raise LinkError(f"the WSL guest {label} has too many requests waiting")
            guest.queue.append(call)
            guest.ready.notify_all()
        if not call.done.wait(timeout_s) or call.reply is None:
            with guest.ready:
                guest.pending.pop(call.id, None)
                if call in guest.queue:
                    guest.queue.remove(call)
            failure = LinkUnanswered if call.taken else LinkError
            raise failure(f"the WSL guest {label} did not answer")
        return call.reply
