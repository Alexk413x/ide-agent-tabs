from __future__ import annotations

import os
import re
import sqlite3
import threading
from collections import deque
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from ..clock import iso
from ..clock import now_ms as current_ms
from ..jsjson import trim, utf16_len
from ..liveness import pid_alive
from ..messaging.db import MailError
from ..messaging.sessions import SESSION_ID, SESSIONS_DIR, Presence, live_session, read_presence
from ..messaging.store import MAX_TEXT_CHARS, check_message_id, log_native
from ..profiles import rex_host_name
from . import host_route, link, rex_inbox, rexlink, wire
from .link_host import is_link_peer
from .origin import REMOTE_ORIGIN_REFUSAL, REMOTE_REPLY_REFUSAL, Caller, OriginChecker
from .policy import ALIAS, DEFAULT_PORT, NetworkConfig, PeerGrant, PolicyError, load_network_config
from .remote_launch import REFUSED_FIELD
from .store import NetStore, NetStoreError
from .transport import network_enabled

if TYPE_CHECKING:
    from .rex_transport import RexTransport

RATE_LIMIT = 10
WINDOW_MS = 60_000
MAX_WINDOWS = 1024
SEND_TIMEOUT_S = 30.0
OPEN_TIMEOUT_S = 60.0
OFFLINE_AFTER_MS = 150_000
NETWORK_OFF = "refused: the network is off on this machine, so nothing goes to another machine"
FOLDER_REFUSAL = "refused: this session's folder is not in network.outboundFolders, so it can't send to another machine"
RATE_REFUSAL = f"refused: this session sent {RATE_LIMIT} requests to other machines in the last minute; try again later"
PEER_REFUSED = "the peer refused the request"
FOLDER_NOT_ALLOWED = (
    "{label} refused: {path} is not in that machine's member folders. Its user can add it there with agent-tabs net folders add."
)
OUTSIDE_OUTBOUND = (
    "this session's folder {path} is outside network.outboundFolders, so it sees and messages no session on another "
    'machine. To allow it, ask your user, then run: agent-tabs net folders add --outbound "{path}"'
)
OUTSIDE_OUTBOUND_PLAIN = (
    "this session's folder is outside network.outboundFolders, so it sees and messages no session on another machine. "
    "To allow it, ask your user to add the folder with agent-tabs net folders add --outbound."
)
PEER_REPLY_INVALID = "the peer's reply was not valid, so the outcome is unknown"
OPEN_REFUSED_FIELDS = ("args", "env", "ide", "via", "focus", "newWindow")

_TARGET = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,127})@([a-z0-9-]{1,32})")
_NAMED_TARGET = re.compile(r"(.{1,160})@([a-z0-9-]{1,32})", re.DOTALL)
_SHELL_UNSAFE = frozenset("\"'`$;|&<>%")


class OutboundError(Exception):
    pass


class NoRoute(OutboundError):
    pass


def parse_remote_target(to: object) -> tuple[str, str] | None:
    found = _TARGET.fullmatch(to) if isinstance(to, str) else None
    return None if found is None else (found.group(1), found.group(2))


def parse_remote_name(to: object) -> tuple[str, str] | None:
    found = _NAMED_TARGET.fullmatch(to) if isinstance(to, str) else None
    return None if found is None else (found.group(1), found.group(2))


def shell_safe_folder(path: str) -> bool:
    return path.isprintable() and not any(char in _SHELL_UNSAFE for char in path) and os.path.isdir(path)


def is_inside(path: str, folder: str) -> bool:
    def normal(value: str) -> str:
        return os.path.normcase(os.path.realpath(value))

    root = normal(folder)
    try:
        return os.path.commonpath([normal(path), root]) == root
    except ValueError:
        return False


def _field(reply: Mapping[str, Any], key: str, pattern: re.Pattern[str]) -> str:
    body = reply.get("body")
    value = body.get(key) if isinstance(body, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise OutboundError(PEER_REPLY_INVALID)
    return value


class Outbound:
    def __init__(
        self,
        home: str,
        *,
        now_ms: Callable[[], int] = current_ms,
        request: Callable[..., dict[str, Any]] | None = None,
        nudge: Callable[[str, str], None] | None = None,
        origin: OriginChecker | None = None,
        open_store: Callable[[str], NetStore] = NetStore,
        start: Callable[[Any], int] | None = None,
        server_port: int | None = None,
        alive: Callable[[int], bool] = pid_alive,
        rex_link: RexTransport | None = None,
    ) -> None:
        self.home = home
        self._rex_link = rex_link
        self._alive = alive
        self.server_port = server_port
        self._now = now_ms
        self._request = request
        self._nudge = nudge
        self._origin = origin if origin is not None else OriginChecker(home, now_ms)
        self._open_store = open_store
        self._start = start
        self._lock = threading.Lock()
        self._windows: dict[str, deque[int]] = {}
        self._store: NetStore | None = None

    def close(self) -> None:
        self._origin.close()
        with self._lock:
            store, self._store = self._store, None
        if store is not None:
            store.close()

    def _db(self) -> NetStore:
        with self._lock:
            if self._store is None:
                self._store = self._open_store(self.home)
            return self._store

    def has_launch_records(self) -> bool:
        return self._origin.has_launch_records()

    def is_remote_origin(self, caller: Caller) -> bool:
        return self._origin.is_remote(caller)

    def require_local_origin(self, caller: Caller) -> None:
        if self._origin.is_remote(caller):
            raise OutboundError(REMOTE_ORIGIN_REFUSAL)

    def _admit(self, caller: Caller) -> NetworkConfig:
        config = link.load_config(self.home)
        if not network_enabled(config):
            raise NoRoute(NETWORK_OFF)
        self.require_local_origin(caller)
        if not any(is_inside(caller.path, folder) for folder in config.outbound_folders):
            raise OutboundError(FOLDER_REFUSAL)
        return config

    def _rex_send_peer(self, caller: Caller, label: str) -> PeerGrant | None:
        grant = rex_inbox.rex_peer_grant(self.home, label)
        if grant is None or self.has_peer(label):
            return None
        if self._origin.is_remote(caller):
            if self._origin.opener(caller) != grant.device_id:
                raise OutboundError(REMOTE_REPLY_REFUSAL)
        elif not any(is_inside(caller.path, folder) for folder in link.load_config(self.home).outbound_folders):
            raise OutboundError(FOLDER_REFUSAL)
        return grant

    # A session that a peer machine started may answer that machine, and nothing else: the opener chose the tab's
    # folder, so the outbound folder list doesn't apply to it.
    def _admit_send(self, caller: Caller, label: str) -> PeerGrant:
        if not self._origin.is_remote(caller):
            self._admit(caller)
            return self._peer(label)
        if not network_enabled(link.load_config(self.home)):
            raise OutboundError(NETWORK_OFF)
        peer = self._peer(label)
        if self._origin.opener(caller) != peer.device_id:
            raise OutboundError(REMOTE_REPLY_REFUSAL)
        return peer

    def _peer(self, label: str) -> PeerGrant:
        try:
            peers = link.effective_policy(self.home).peers
        except PolicyError:
            raise OutboundError("the peer policy can't be read") from None
        found = next((p for p in peers if p.label == label), None)
        if found is None:
            raise NoRoute(f"no trusted peer is labeled {label}")
        if not is_link_peer(found.device_id) and link.guest_clash(self.home, label):
            raise OutboundError(f"a peer and a linked WSL guest are both labeled {label}; rename the peer with agent-tabs net rename")
        return found

    def has_peer(self, label: str) -> bool:
        if not network_enabled(link.load_config(self.home)):
            return False
        try:
            return any(peer.label == label for peer in link.effective_policy(self.home).peers)
        except PolicyError:
            return False

    def admit_rex(self, caller: Caller) -> dict[str, str]:
        self.require_local_origin(caller)
        self._take_slot(caller.session)
        return self._sender(caller.session)

    def _host_route(self, caller: Caller, named: str, label: str) -> host_route.HostRoute | None:
        if not link.is_guest(self.home):
            return None
        from .dispatch import session_generation

        presence = read_presence(self.home, caller.session)
        generation = None if presence is None else session_generation(presence)
        found = host_route.find(self.home, caller.session, generation or "", label, named, self._now())
        if len(found) > 1:
            raise OutboundError(f"{len(found)} sessions on {label} are named {named}; use the id from the message")
        return found[0] if found else None

    def _send_through_host(
        self, caller: Caller, route: host_route.HostRoute, label: str, text: str, reply_to: str | None
    ) -> dict[str, Any]:
        from .client import NetClientError

        pulled = rexlink.is_pulled_host(route.peer)
        if pulled:
            self.require_local_origin(caller)
        elif self._origin.is_remote(caller):
            if self._origin.opener(caller) != route.peer:
                raise OutboundError(REMOTE_REPLY_REFUSAL)
        elif not any(is_inside(caller.path, folder) for folder in link.load_config(self.home).outbound_folders):
            raise OutboundError(FOLDER_REFUSAL)
        self._take_slot(caller.session)
        sender = self._sender(caller.session)
        body: dict[str, Any] = {"to": route.remote, "text": text, "from": sender}
        if reply_to is not None:
            body["replyTo"] = reply_to
        try:
            reply = (self._request or link.send_request)(self.home, route.peer, "send", body, timeout=SEND_TIMEOUT_S, port=DEFAULT_PORT)
        except NetClientError as e:
            raise OutboundError(str(e)) from e
        if reply.get("ok") is not True:
            raise OutboundError(refusal_text(label, reply, body))
        message_id = _field(reply, "id", wire.MESSAGE_ID)
        delivery = "remote" if pulled else "queued"
        return self._sent(caller, sender, route.peer, route.remote, label, text, message_id, delivery)

    def names_peer(self, to: object) -> bool:
        target = parse_remote_name(to)
        if target is None:
            return False
        if link.is_guest(self.home) and host_route.has_label(self.home, target[1], self._now()):
            return True
        try:
            return any(peer.label == target[1] for peer in link.effective_policy(self.home).peers)
        except PolicyError:
            return False

    def _remote_id(self, peer: PeerGrant, named: str) -> str:
        cached = self._db().inventory(peer.device_id)
        sessions = [] if cached is None else cached[0]
        if any(session.id == named for session in sessions):
            return named
        matches = [session.id for session in sessions if named in (session.name, wire.escape_display(session.name))]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise OutboundError(f"{len(matches)} sessions on {peer.label} are named {named}; use an id from list_sessions")
        if SESSION_ID.fullmatch(named) is None:
            raise OutboundError(f"no session on {peer.label} is named {named}; use a name or an id from list_sessions")
        return named

    def _take_slot(self, session: str) -> None:
        now = self._now()
        with self._lock:
            if session not in self._windows and len(self._windows) >= MAX_WINDOWS:
                self._windows.clear()
            window = self._windows.setdefault(session, deque())
            while window and now - window[0] >= WINDOW_MS:
                window.popleft()
            if len(window) >= RATE_LIMIT:
                raise OutboundError(RATE_REFUSAL)
            window.append(now)

    def _sender(self, session: str) -> dict[str, str]:
        from ..messaging.messaging import session_names

        name = session_names(live_presences(self.home, self._alive, self._now())).get(session)
        return {"id": session} if name is None else {"id": session, "name": wire.clean_name(name)}

    def _reply(self, peer: PeerGrant, op: str, body: Mapping[str, Any], timeout: float) -> dict[str, Any]:
        if rexlink.is_rex_peer(peer.device_id):
            return rex_inbox.queue_send(self.home, peer, op, body, self._now)
        from .client import NetClientError

        try:
            return (self._request or link.send_request)(self.home, peer.device_id, op, body, timeout=timeout, port=DEFAULT_PORT)
        except NetClientError as e:
            raise OutboundError(str(e)) from e

    def _call(self, peer: PeerGrant, op: str, body: Mapping[str, Any], timeout: float) -> dict[str, Any]:
        reply = self._reply(peer, op, body, timeout)
        if reply.get("ok") is not True:
            raise OutboundError(refusal_text(peer.label, reply, body))
        return reply

    def _nudge_poller(self, peer: PeerGrant) -> None:
        if self._nudge is not None:
            self._nudge(self.home, peer.device_id)
            return
        from .poller import nudge

        nudge(self.home, peer.device_id)

    def _send_fields(self, given: Mapping[str, Any]) -> tuple[str, str, str, str | None]:
        target = parse_remote_target(given.get("to")) or parse_remote_name(given.get("to"))
        text = given.get("text")
        reply_to = given.get("replyTo")
        if target is None:
            raise OutboundError("to must be <session id>@<peer label> for a session on another machine")
        if not isinstance(text, str) or trim(text) == "":
            raise OutboundError("text is empty")
        if utf16_len(text) > MAX_TEXT_CHARS:
            raise OutboundError(f"text exceeds {MAX_TEXT_CHARS} characters")
        if reply_to is not None:
            try:
                check_message_id(reply_to, "replyTo")
            except MailError as e:
                raise OutboundError(str(e)) from e
        return target[0], target[1], text, reply_to

    def send(self, caller: Caller, given: Mapping[str, Any]) -> dict[str, Any]:
        named, label, text, reply_to = self._send_fields(given)
        route = self._host_route(caller, named, label)
        if route is not None:
            return self._send_through_host(caller, route, label, text, reply_to)
        peer = self._rex_send_peer(caller, label) or self._admit_send(caller, label)
        remote = self._remote_id(peer, named)
        self._take_slot(caller.session)
        body: dict[str, Any] = {"to": remote, "text": text}
        if reply_to is not None:
            body["replyTo"] = reply_to
        sender = self._sender(caller.session)
        reply = self._reply(peer, "send", {**body, "from": sender}, SEND_TIMEOUT_S)
        if reply.get("ok") is not True:
            # A peer on 0.14.3 or earlier refuses a send body that names its sender, and every refusal looks alike to the sender,
            # so a refused send goes once more in the older form. A refusal never delivers, so this can't send twice.
            reply = self._call(peer, "send", body, SEND_TIMEOUT_S)
        message_id = _field(reply, "id", wire.MESSAGE_ID)
        delivery = "queued" if rexlink.is_rex_peer(peer.device_id) else "remote"
        result = self._sent(caller, sender, peer.device_id, remote, label, text, message_id, delivery)
        self._nudge_poller(peer)
        return result

    def _sent(
        self, caller: Caller, sender: Mapping[str, str], peer: str, remote: str, label: str, text: str, message_id: str, delivery: str
    ) -> dict[str, Any]:
        from .dispatch import session_generation

        result: dict[str, Any] = {"id": message_id, "delivery": delivery}
        presence = read_presence(self.home, caller.session)
        if not self._record_sent(sender, presence, f"{remote}@{label}", text, message_id):
            result["note"] = "the message went out, but it could not be added to this session's message history"
        generation = None if presence is None else session_generation(presence)
        if generation is not None:
            try:
                self._db().add_reply_grant(caller.session, generation, peer, remote, message_id, self._now())
            except (NetStoreError, sqlite3.Error, OSError):
                result["note"] = "the message went out, but the reply grant could not be recorded, so the peer can't answer it"
        return result

    def _rex(self) -> RexTransport:
        if self._rex_link is None:
            from .rex_transport import transport_for

            self._rex_link = transport_for(self.home)
        return self._rex_link

    def _rex_host(self, name: str) -> str:
        from .rex_transport import configured_hosts

        host = next((h for h in configured_hosts(self.home) if rex_host_name(h) == name), None)
        if host is None:
            raise NoRoute(f"no Rex host is named {name}")
        return host

    def _rex_remote_id(self, link: RexTransport, host: str, named: str) -> str:
        from .client import NetClientError

        name = rex_host_name(host)
        try:
            sessions = link.inventory(host).sessions
        except NetClientError as e:
            if SESSION_ID.fullmatch(named) is not None:
                return named
            raise OutboundError(str(e)) from e
        if any(session.id == named for session in sessions):
            return named
        matches = [session.id for session in sessions if named in (session.name, wire.escape_display(session.name))]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise OutboundError(f"{len(matches)} sessions on {name} are named {named}; use an id from list_sessions")
        if SESSION_ID.fullmatch(named) is None:
            raise OutboundError(f"no session on {name} is named {named}; use a name or an id from list_sessions")
        return named

    def send_rex(self, caller: Caller, given: Mapping[str, Any]) -> dict[str, Any]:
        from .client import NetClientError

        named, name, text, reply_to = self._send_fields(given)
        route = self._host_route(caller, named, name)
        if route is not None:
            return self._send_through_host(caller, route, name, text, reply_to)
        host = self._rex_host(name)
        self.require_local_origin(caller)
        link = self._rex()
        remote = self._rex_remote_id(link, host, named)
        self._take_slot(caller.session)
        body: dict[str, Any] = {"to": remote, "text": text, "from": self._sender(caller.session)}
        if reply_to is not None:
            body["replyTo"] = reply_to
        try:
            reply = link.request(host, "send", body)
        except NetClientError as e:
            raise OutboundError(str(e)) from e
        if reply.get("ok") is not True:
            raise OutboundError(refusal_text(name, reply, body))
        message_id = _field(reply, "id", wire.MESSAGE_ID)
        return self._sent(caller, body["from"], rexlink.peer_id(name), remote, name, text, message_id, "remote")

    def rex_rows(self) -> list[dict[str, Any]]:
        from .client import NetClientError
        from .rex_transport import configured_hosts

        hosts = sorted(configured_hosts(self.home), key=rex_host_name)
        if not hosts:
            return []
        link = self._rex()
        rows: list[dict[str, Any]] = []
        for host in hosts:
            name = rex_host_name(host)
            if self.has_peer(name) or not link.is_active(host):
                continue
            offline = False
            try:
                found = link.inventory(host)
            except NetClientError:
                found, offline = link.cached_inventory(host), True
            if found is None:
                continue
            age = max(0, link.now_ms() - found.fetched_ms)
            rows.extend(_row(name, s, age, offline or age > OFFLINE_AFTER_MS, found.folders, via="rex-link") for s in found.sessions)
        return rows

    def _record_sent(self, sender: Mapping[str, str], presence: Mapping[str, Any] | None, to: str, text: str, message_id: str) -> bool:
        me: dict[str, Any] = {**sender, "agent": "", "path": ""}
        if presence is not None:
            me["agent"], me["path"] = presence.get("agent", ""), presence.get("path", "")
        record = {
            "id": message_id,
            "owner": sender["id"],
            "direction": "sent",
            "from": me,
            "to": {"id": to, "agent": "remote", "path": ""},
            "text": text,
            "sentAt": iso(self._now()),
            "delivery": "sent",
        }
        try:
            log_native(self.home, record)
        except (MailError, sqlite3.Error, OSError):
            return False
        return True

    def open(self, caller: Caller, given: Mapping[str, Any]) -> dict[str, Any]:
        label = given.get("host")
        if not isinstance(label, str) or ALIAS.fullmatch(label) is None:
            raise OutboundError("host must be a peer label")
        for key in OPEN_REFUSED_FIELDS:
            if given.get(key):
                raise OutboundError(REFUSED_FIELD.format(key=key))
        agent, folder, task, model = given.get("agent"), given.get("path"), given.get("prompt"), given.get("model")
        if agent not in wire.OPEN_AGENTS:
            raise OutboundError(f"agent must be one of {', '.join(wire.OPEN_AGENTS)} when host is given")
        if not isinstance(folder, str) or (ALIAS.fullmatch(folder) is None and not wire.valid_path(folder)):
            raise OutboundError("path must be a folder alias the peer granted when host is given")
        if not isinstance(task, str) or trim(task) == "" or len(task) > wire.MAX_TASK_CHARS:
            raise OutboundError(f"prompt is the task and must hold 1 to {wire.MAX_TASK_CHARS} characters when host is given")
        self._admit(caller)
        peer = self._peer(label)
        if peer.member:
            if not wire.valid_path(folder):
                raise OutboundError("path must be an absolute folder path on the peer when host is a hub member")
            body: dict[str, Any] = {"agent": agent, "path": folder, "task": task}
        else:
            if ALIAS.fullmatch(folder) is None:
                raise OutboundError("path must be a folder alias the peer granted when host is given")
            body = {"agent": agent, "folder": folder, "task": task}
        self._take_slot(caller.session)
        if model is not None:
            body["model"] = model
        reply = self._reply(peer, "open", {**body, "from": self._sender(caller.session)}, OPEN_TIMEOUT_S)
        if reply.get("ok") is not True:
            if reply.get("reason") is not None:
                raise OutboundError(refusal_text(peer.label, reply, body))
            # A peer on 0.14.6 or earlier drops an open body that names its sender, which the client reports as a
            # refusal with no reason. A refusal with a reason comes from a peer that read the body, so only a refusal
            # without one goes again in the older form.
            reply = self._call(peer, "open", body, OPEN_TIMEOUT_S)
        tab = _field(reply, "tab", SESSION_ID)
        self._nudge_poller(peer)
        return {"remote": label, "tab": tab}

    def close_tab(self, caller: Caller, given: Mapping[str, Any]) -> dict[str, Any]:
        label = given.get("host")
        if not isinstance(label, str) or ALIAS.fullmatch(label) is None:
            raise OutboundError("host must be a peer label")
        if given.get("closeWindow"):
            raise OutboundError("closeWindow can't be set when host is given; the peer closes its own windows")
        tab = given.get("id")
        if not isinstance(tab, str) or SESSION_ID.fullmatch(tab) is None:
            raise OutboundError("id must be the peer's tab id when host is given")
        self._admit(caller)
        peer = self._peer(label)
        self._take_slot(caller.session)
        self._call(peer, "close", {"tab": tab}, SEND_TIMEOUT_S)
        self._nudge_poller(peer)
        return {"id": tab, "remote": label, "closed": True}

    def start_listener(self, caller: Caller) -> dict[str, Any]:
        config, _ = load_network_config(self.home)
        if not network_enabled(config) or config.bind is None:
            raise OutboundError("refused: the user has not turned the network on with a bind address; this tool only restarts the listener")
        self.require_local_origin(caller)
        from .cli import Services, main

        lines: list[str] = []
        problems: list[str] = []
        kwargs: dict[str, Any] = {} if self.server_port is None else {"server_port": self.server_port}
        services = Services(home=self.home, out=lines.append, err=problems.append, **kwargs)
        code = self._start(services) if self._start is not None else main(["lan", "start"], services)
        if code != 0:
            raise OutboundError("; ".join(problems or lines) or "the listener did not start")
        return {"started": True, "status": " ".join(lines)}

    def outbound_warning(self, caller: Caller) -> str | None:
        config = link.load_config(self.home)
        if not network_enabled(config) or any(is_inside(caller.path, folder) for folder in config.outbound_folders):
            return None
        try:
            has_members = any(peer.member for peer in link.effective_policy(self.home).peers)
        except PolicyError:
            return None
        if not has_members or self._origin.is_remote(caller):
            return None
        return OUTSIDE_OUTBOUND.format(path=caller.path) if shell_safe_folder(caller.path) else OUTSIDE_OUTBOUND_PLAIN

    def remote_rows(self, caller: Caller, now_ms: int | None = None) -> list[dict[str, Any]]:
        config = link.load_config(self.home)
        if not network_enabled(config):
            return []
        opener = self._origin.opener(caller) if self._origin.is_remote(caller) else None
        if self._origin.is_remote(caller):
            if opener is None:
                return []
        elif not any(is_inside(caller.path, folder) for folder in config.outbound_folders):
            return []
        try:
            peers = sorted(link.effective_policy(self.home).peers, key=lambda p: p.label)
        except PolicyError:
            return []
        if opener is not None:
            peers = [peer for peer in peers if peer.device_id == opener]
        from . import poller

        now = self._now() if now_ms is None else now_ms
        store = self._db()
        rows: list[dict[str, Any]] = []
        for peer in peers:
            cached = store.inventory(peer.device_id)
            if cached is None:
                continue
            sessions, folders, fetched_ms = cached
            age = max(0, now - fetched_ms)
            offline = age > OFFLINE_AFTER_MS or poller.is_failed(self.home, peer.device_id)
            rows.extend(_row(peer.label, s, age, offline, folders) for s in sessions)
        return rows


def live_presences(home: str, alive: Callable[[int], bool], now: float) -> list[Presence]:
    try:
        files = sorted(n for n in os.listdir(os.path.join(home, SESSIONS_DIR)) if n.endswith(".json"))
    except OSError:
        files = []
    return [p for p in (live_session(home, n[:-5], alive, now) for n in files) if p is not None]


def refusal_text(label: str, reply: Mapping[str, Any], body: Mapping[str, Any]) -> str:
    try:
        reason = wire.parse_reply(reply).reason
    except wire.WireError:
        return PEER_REFUSED
    path = body.get("path")
    if reason == "folder-not-allowed" and wire.valid_path(path):
        return FOLDER_NOT_ALLOWED.format(label=label, path=path)
    return PEER_REFUSED


def _row(
    label: str, session: wire.RemoteSession, age_ms: int, offline: bool, folders: list[str] | None = None, via: str | None = None
) -> dict[str, Any]:
    from ..messaging.messaging import harness_of

    remote: dict[str, Any] = {"label": label, "ageMs": age_ms, "offline": offline}
    if folders is not None:
        remote["folders"] = folders
    if via is not None:
        remote["via"] = via

    name = f"{wire.escape_display(session.name) or session.id}@{label}"
    where = f"{label} (remote)"
    return {
        "name": name,
        "shortName": name,
        "id": f"{session.id}@{label}",
        "session": session.id[:8],
        "agent": session.agent,
        "route": "remote",
        "state": session.status,
        "remote": remote,
        "where": where,
        "host": where,
        "harness": harness_of(session.agent),
        "model": None,
        "effort": None,
        "path": None,
        "folder": None,
        "tab": None,
        "self": False,
    }


_instances: dict[str, Outbound] = {}
_instances_lock = threading.Lock()


def outbound_for(home: str) -> Outbound:
    key = os.path.abspath(home)
    with _instances_lock:
        if key not in _instances:
            _instances[key] = Outbound(home)
        return _instances[key]


def close_all() -> None:
    with _instances_lock:
        found = list(_instances.values())
        _instances.clear()
    for outbound in found:
        outbound.close()


class SessionNet:
    def __init__(self, outbound: Outbound, caller: Callable[[], Caller]) -> None:
        self.outbound = outbound
        self._caller = caller

    def refuse_remote_origin(self) -> None:
        self.outbound.require_local_origin(self._caller())

    # Building the caller finds the owner of its connection, which scans the system's connection table. Every
    # send_message and list_sessions asks this, so a home where no peer has started a tab answers without a caller.
    def is_remote_origin(self) -> bool:
        return self.outbound.has_launch_records() and self.outbound.is_remote_origin(self._caller())

    def refuse_local_message(self) -> None:
        if self.is_remote_origin():
            raise OutboundError(REMOTE_REPLY_REFUSAL)

    def names_peer(self, to: object) -> bool:
        return self.outbound.names_peer(to)

    def has_peer(self, label: str) -> bool:
        return self.outbound.has_peer(label)

    def admit_rex(self) -> dict[str, str]:
        return self.outbound.admit_rex(self._caller())

    def send_rex(self, given: Mapping[str, Any]) -> dict[str, Any]:
        return self.outbound.send_rex(self._caller(), given)

    def rex_rows(self) -> list[dict[str, Any]]:
        return self.outbound.rex_rows()

    def send(self, given: Mapping[str, Any]) -> dict[str, Any]:
        return self.outbound.send(self._caller(), given)

    def open(self, given: Mapping[str, Any]) -> dict[str, Any]:
        return self.outbound.open(self._caller(), given)

    def close_tab(self, given: Mapping[str, Any]) -> dict[str, Any]:
        return self.outbound.close_tab(self._caller(), given)

    def start_listener(self) -> dict[str, Any]:
        return self.outbound.start_listener(self._caller())


def remote_session_rows(home: str, caller: Caller, now_ms: int) -> list[dict[str, Any]]:
    return outbound_for(home).remote_rows(caller, now_ms)


def outbound_warning(home: str, caller: Caller) -> str | None:
    return outbound_for(home).outbound_warning(caller)
