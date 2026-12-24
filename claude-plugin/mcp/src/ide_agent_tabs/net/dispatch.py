from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import threading
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from ..liveness import pid_alive
from ..messaging.db import MailError
from ..messaging.sessions import Presence, is_session_id, live_session
from ..messaging.store import MESSAGE_ID, MailboxFullError, holds_remote_message, send_message
from ..profiles import rex_host_name
from . import host_route, link, rex_inbox, wire, wsl
from .audit import ADMITTED, REFUSED, Audit, AuditError, AuditRecord
from .hubsync import HubRefusal, HubSync
from .link_host import HOST_PEER, LinkError, LinkUnanswered, guest_peer_id, is_link_peer, member_grant
from .outbound import is_inside, live_presences, shell_safe_folder
from .policy import (
    FolderGrant,
    NetworkConfig,
    PeerGrant,
    Policy,
    PolicyError,
    folder_grant,
    grant_for,
    model_ok,
)
from .remote_launch import RemoteLaunchError, claude_help_text, plan_remote_open
from .rexlink import MAX_NAME_CHARS, QUEUE_KEPT_MS, SENDER_NAME, is_pulled_host, is_rex_peer, peer_key
from .store import COMPLETED, ConflictError, NetStore, NetStoreError, Reservation, db_path
from .transport import network_enabled

REPARSE_POINT = 0x400
REMEMBERED_REQUESTS = 256
GUEST_SEND_TIMEOUT_S = 25.0
GUEST_OPEN_TIMEOUT_S = 55.0
GUEST_INVENTORY_MAX_AGE_MS = 150_000
MINUTE_MS = 60_000
HOUR_MS = 3_600_000
MAX_NOTICES = 256
_REASON = re.compile(r"[a-z-]{1,40}")


class TabService(Protocol):
    def open_tab(self, given: Mapping[str, Any], *, start_ide: bool = True) -> dict[str, Any]: ...

    def close_tab(self, tab_id: str | None = None) -> dict[str, Any]: ...

    def list_tabs(self, ide: str | None = None) -> dict[str, Any]: ...


class _Refusal(Exception):
    def __init__(self, reason: str, outcome: str = "refused", why: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.outcome = outcome
        self.why = why


@dataclass
class _GuestMisses:
    unanswered: bool = False
    unreachable: bool = False
    reason: str | None = None


@dataclass
class _Trace:
    peer: str
    request_id: str | None
    op: str | None = None
    generation: int | None = None
    tab: str | None = None
    outcome: str = "completed"
    admitted: bool = False
    effect: bool = False
    through_host: bool = False


def _sender_labels(grant: PeerGrant, body: wire.OpenBody | wire.SendBody) -> tuple[str, str | None]:
    sender = f"{grant.label}-remote" if body.from_id is None else f"{body.from_id}@{grant.label}"
    named = body.from_name is not None and body.from_name.strip() != ""
    return sender, f"{body.from_name}@{grant.label}" if named else None


def raw_request_id(request: object) -> str | None:
    value = request.get("id") if isinstance(request, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return value if isinstance(value, str) and wire.REQUEST_ID.fullmatch(value) is not None else None


def fallback_request_id(request: object) -> str:
    return raw_request_id(request) or "invalid"


def session_generation(presence: Mapping[str, Any]) -> str | None:
    started = presence.get("startedAt")
    return started if isinstance(started, str) and started else None


def _unsafe_component(path: str) -> bool:
    try:
        status = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(status.st_mode) or bool(getattr(status, "st_file_attributes", 0) & REPARSE_POINT)


def _ancestry(path: str) -> list[str]:
    chain = [path]
    while True:
        parent = os.path.dirname(chain[-1])
        if parent == chain[-1]:
            return chain[::-1]
        chain.append(parent)


def folder_problem(folder: FolderGrant) -> str | None:
    path = folder.path
    if path.startswith(("\\\\", "//")) or not os.path.isabs(path):
        return "not-local"
    try:
        status = os.stat(path)
    except OSError:
        return "missing"
    if not stat.S_ISDIR(status.st_mode) or (status.st_dev, status.st_ino) != (folder.dev, folder.ino):
        return "identity"
    if any(_unsafe_component(part) for part in _ancestry(path)):
        return "link"
    return None


# The host records a member's open in a guest under the guest's label, so the guest's tab id never reads as a host tab.
def _guest_tab(label: str, tab: str) -> str:
    return f"{guest_peer_id(label)}/{tab}"


def _on_windows() -> bool:
    return sys.platform == "win32"


def _digest(request: object) -> str:
    return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


class NetDispatcher:
    def __init__(
        self,
        home: str,
        service_factory: Callable[[], TabService],
        now_ms: Callable[[], int],
        log: Callable[[str], None],
        store: NetStore | None = None,
        claude_help: Callable[[], str] = claude_help_text,
        alive: Callable[[int], bool] = pid_alive,
        audit: Audit | None = None,
        hub_sync: HubSync | None = None,
    ) -> None:
        self.home = home
        self._service_factory = service_factory
        self._now_ms = now_ms
        self._log = log
        self._claude_help = claude_help
        self._alive = alive
        self._audit = audit if audit is not None else Audit(home, now_ms)
        self._store = store
        self._service: TabService | None = None
        self._lock = threading.Lock()
        self._sent: dict[str, deque[int]] = {}
        self._seen: dict[str, OrderedDict[str, tuple[str, dict[str, Any]]]] = {}
        self._noticed: OrderedDict[str, int] = OrderedDict()
        self._refused_opens: dict[str, deque[int]] = {}
        self._hub_sync = hub_sync

    # through_host is the Windows host's label for a Rex machine whose message it admitted. Only the WSL link client passes it.
    def handle(self, peer: str, request: object, through_host: str | None = None) -> dict[str, Any]:
        trace = _Trace(peer if isinstance(peer, str) else "", raw_request_id(request))  # pyright: ignore[reportUnnecessaryIsInstance]
        reply_id = fallback_request_id(request)
        try:
            self._audit.check()
        except AuditError as e:
            self._log(f"net: refusing a request: {e}")
            return wire.refused_reply(reply_id)
        reply: dict[str, Any]
        reason = "ok"
        why: str | None = None
        try:
            reply = wire.ok_reply(reply_id, self._process(trace, request, through_host))
        except _Refusal as r:
            reason, trace.outcome, why = r.reason, r.outcome, r.why
            reply = wire.refused_reply(reply_id, r.reason)
        except Exception as e:  # noqa: BLE001 - any internal failure becomes the generic refusal
            self._log(f"net: {trace.op or 'request'} failed: {type(e).__name__}")
            reason, trace.outcome = "internal", "failed"
            reply = wire.refused_reply(reply_id)
        try:
            self._audit.write(
                AuditRecord(
                    trace.peer,
                    trace.request_id,
                    trace.op,
                    ADMITTED if trace.admitted else REFUSED,
                    trace.outcome,
                    reason,
                    trace.generation,
                    trace.tab,
                )
            )
        except AuditError as e:
            self._log(f"net: {e}")
            if not trace.effect:
                return wire.refused_reply(reply_id)
        # For the pull loop's notice. A reply that goes back over the wire can't carry the key.
        if reply.get("ok") is False and is_pulled_host(trace.peer):
            reply = {**reply, "why": why or reason}
        return reply

    def is_remote_origin(self, tab_id: str) -> str | None:
        if self._store is None and not os.path.exists(db_path(self.home)):
            return None
        return self._open_store().tab_opener(tab_id)

    def _tabs(self) -> TabService:
        with self._lock:
            if self._service is None:
                self._service = self._service_factory()
            return self._service

    def _live_tab_ids(self) -> set[str]:
        rows = self._tabs().list_tabs().get("tabs")
        return {t["id"] for t in rows if isinstance(t, dict) and isinstance(t.get("id"), str)} if isinstance(rows, list) else set()  # pyright: ignore[reportUnknownVariableType]

    def _open_store(self) -> NetStore:
        with self._lock:
            if self._store is not None:
                return self._store
        store = NetStore(self.home)
        try:
            store.reconcile(self._live_tab_ids())
            store.prune(self._now_ms())
        except BaseException:
            store.close()
            raise
        with self._lock:
            if self._store is None:
                self._store = store
                return store
        store.close()
        return self._open_store()

    def _process(self, trace: _Trace, request: object, through_host: str | None) -> dict[str, Any]:
        config = link.load_config(self.home)
        if not network_enabled(config) and not is_rex_peer(trace.peer):
            raise _Refusal("network-off")
        forwarded = self._forwarded_label(trace.peer, request, through_host)
        trace.through_host = forwarded is not None
        try:
            policy = self._policy(trace.peer) if forwarded is None else Policy(peers=(member_grant(trace.peer, forwarded),))
        except PolicyError:
            raise _Refusal("policy-invalid") from None
        trace.generation = policy.generation
        grant = grant_for(policy, trace.peer)
        if grant is None:
            raise _Refusal("unknown-peer")
        try:
            parsed = wire.parse_request(request)
        except wire.WireError:
            raise _Refusal("bad-request") from None
        trace.op = parsed.op
        body = parsed.body
        if isinstance(body, (wire.IntroduceBody, wire.RemoveBody, wire.RekeyBody)):
            # Hub membership lives on the Windows host: a WSL guest holds no hub key, and a link peer is no member device.
            if is_link_peer(trace.peer) or is_rex_peer(trace.peer) or link.is_guest(self.home):
                raise _Refusal("not-a-hub-device")
            return self._hub(trace, grant, body)
        if isinstance(body, wire.OpenBody):
            return self._open(trace, policy, grant, parsed.id, request, body, config)
        if isinstance(body, wire.CloseBody):
            return self._close(trace, policy, grant, parsed.id, request, body)
        if isinstance(body, wire.SendBody):
            return self._send(trace, grant, parsed.id, request, body)
        return self._inventory(trace, grant, config.member_folders)

    def _policy(self, peer: str) -> Policy:
        rex = rex_inbox.rex_grant_for(self.home, peer)
        return link.effective_policy(self.home) if rex is None else Policy(peers=(rex,))

    def _forwarded_label(self, peer: str, request: object, through_host: str | None) -> str | None:
        # The trust a guest places in its host covers delivering one message, never another operation.
        if through_host is None or not is_rex_peer(peer) or not isinstance(request, dict) or request.get("op") != "send":  # pyright: ignore[reportUnknownMemberType]
            return None
        if SENDER_NAME.fullmatch(through_host) is None or not link.is_guest(self.home):
            return None
        # A machine that pushes to the host chooses its own name, so here it reads as no other peer. A name from the
        # host's rexHosts is the user's choice, and a hub member with that name is the same machine.
        chosen = not is_pulled_host(peer)
        peers = link.effective_policy(self.home).peers
        taken = {wsl.HOST_LABEL, *(p.label for p in peers if chosen or p.device_id == HOST_PEER)}
        if chosen:
            from .rex_transport import configured_hosts

            taken.update(rex_host_name(host) for host in configured_hosts(self.home))
            taken.update(rex_inbox.known_peers(self.home).values())
        if through_host not in taken:
            return through_host
        # Suffixed with the sender's own id, so two senders can't arrive at one label and share a reply route.
        sender = peer_key(peer) if chosen else "rex"
        for length in (6, 12, len(sender)):
            suffix = f"-{sender[:length]}"
            found = through_host[: MAX_NAME_CHARS - len(suffix)].rstrip("-") + suffix
            if found not in taken:
                return found
        return None

    def _note_route(self, trace: _Trace, label: str, to: str, body: wire.SendBody, presence: Presence | None) -> None:
        if body.from_id is None or not is_rex_peer(trace.peer) or not link.is_guest(self.home):
            return
        try:
            if trace.through_host:
                generation = None if presence is None else session_generation(presence)
                host_route.remember(self.home, to, generation or "", label, trace.peer, body.from_id, body.from_name or "", self._now_ms())
            else:
                host_route.forget(self.home, to, label, body.from_id, self._now_ms())
        except OSError as e:
            self._log(f"net: recording how to reply failed: {type(e).__name__}")

    def _guest_away(self, store: NetStore, session: str) -> bool:
        config = link.load_config(self.home)
        if link.is_guest(self.home) or not network_enabled(config) or not config.wsl_link:
            return False
        listing: list[str] = []
        for peer in store.inventory_peers(guest_peer_id("")):
            cached = store.inventory(peer)
            if cached is not None and self._now_ms() - cached[2] <= QUEUE_KEPT_MS and any(s.id == session for s in cached[0]):
                listing.append(peer)
        if not listing:
            return False
        hub = link.hub_for(self.home)
        linked = set() if hub is None else {guest_peer_id(label) for label in hub.connected()}
        return any(peer not in linked for peer in listing)

    def _guests(self, trace: _Trace, grant: PeerGrant) -> list[str]:
        if not grant.member or is_link_peer(trace.peer) or link.hub_for(self.home) is None:
            return []
        return link.connected_guests(self.home)

    def _guest_inventory(self, store: NetStore, label: str) -> tuple[list[wire.RemoteSession], list[str]]:
        cached = store.inventory(guest_peer_id(label))
        if cached is None or self._now_ms() - cached[2] > GUEST_INVENTORY_MAX_AGE_MS:
            return [], []
        return cached[0], cached[1] or []

    def _ask_guest(
        self, label: str, trace: _Trace, request: object, timeout_s: float, misses: _GuestMisses | None = None
    ) -> dict[str, Any] | None:
        hub = link.hub_for(self.home)
        if hub is None:
            return None
        try:
            reply = hub.call_guest(label, trace.peer, request, timeout_s)
        except LinkError as e:
            if misses is not None:
                misses.unanswered = misses.unanswered or isinstance(e, LinkUnanswered)
                misses.unreachable = True
            return None
        body = reply.get("body")
        if reply.get("ok") is True and isinstance(body, dict):
            return body  # pyright: ignore[reportUnknownVariableType]
        why = reply.get("why")
        if misses is not None and isinstance(why, str) and why != "no-session" and _REASON.fullmatch(why):
            misses.reason = why
        return None

    def _send_to_guest(self, trace: _Trace, grant: PeerGrant, store: NetStore, request: object, to: str) -> dict[str, Any] | None:
        guests = self._guests(trace, grant)
        listed = [label for label in guests if any(s.id == to for s in self._guest_inventory(store, label)[0])]
        misses = _GuestMisses()
        for label in listed + [label for label in guests if label not in listed]:
            found = self._ask_guest(label, trace, request, GUEST_SEND_TIMEOUT_S, misses)
            if found is not None:
                return found
        if misses.unanswered:
            # The guest may hold the message, so a failed audit write must not turn this into a plain refusal.
            trace.effect = True
            raise _Refusal("guest-unanswered")
        if misses.reason is not None:
            raise _Refusal(misses.reason)
        if misses.unreachable:
            raise _Refusal("guest-unreachable")
        return None

    def _open_in_guest(
        self, trace: _Trace, grant: PeerGrant, request_id: str, request: object, body: wire.OpenBody, max_global: int
    ) -> dict[str, Any] | None:
        # A path that starts with one slash names a folder inside a WSL distribution, never one on the Windows host.
        if not _on_windows() or body.path is None or not body.path.startswith("/"):
            return None
        guests = self._guests(trace, grant)
        if not guests:
            return None
        store = self._open_store()
        path = body.path.rstrip("/") + "/"
        inventories = {label: self._guest_inventory(store, label) for label in guests}
        holding = [label for label in guests if any(path.startswith(f.rstrip("/") + "/") for f in inventories[label][1])]
        # The host's limits count the tabs a member opens in every guest too, or each guest would add a budget of its own.
        live = self._live_tab_ids() | {_guest_tab(label, s.id) for label in guests for s in inventories[label][0]}
        generation = store.generation()
        try:
            reservation = store.reserve_open(
                trace.peer, request_id, _digest(request), generation, self._now_ms(), grant.max_tabs, max_global, grant.opens_per_hour, live
            )
        except ConflictError:
            raise _Refusal("id-conflict") from None
        if reservation is None:
            raise _Refusal("limit")
        if reservation.replayed:
            # A repeated open that went through goes to the guest again, which answers it from its own record.
            if reservation.state != COMPLETED:
                raise _Refusal(f"replay-{reservation.state}")
        elif not store.dispatch_handoff(trace.peer, request_id, generation, lambda: True):
            raise _Refusal("superseded")
        hub = link.hub_for(self.home)
        for label in holding or guests[:1]:
            try:
                reply = hub.call_guest(label, trace.peer, request, GUEST_OPEN_TIMEOUT_S) if hub is not None else {}
            except LinkError:
                continue
            opened = reply.get("body")
            if reply.get("ok") is True and isinstance(opened, dict):
                tab = opened.get("tab")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                store.complete(trace.peer, request_id, _guest_tab(label, tab if isinstance(tab, str) else ""))
                return opened  # pyright: ignore[reportUnknownVariableType]
            store.refuse(trace.peer, request_id)
            # The guest already told its own sessions about a folder it refused, so only that reason passes through.
            raise _Refusal("folder-not-allowed" if reply.get("reason") == "folder-not-allowed" else "guest-refused")
        store.refuse(trace.peer, request_id)
        raise _Refusal("guest-unreachable")

    def _granted_folder(self, grant: PeerGrant, body: wire.OpenBody) -> FolderGrant:
        if body.folder is None:
            raise _Refusal("path-not-granted")
        if body.agent not in grant.agents:
            raise _Refusal("agent-not-granted")
        folder = folder_grant(grant, body.folder)
        if folder is None:
            raise _Refusal("folder-not-granted")
        problem = folder_problem(folder)
        if problem is not None:
            raise _Refusal(f"folder-{problem}")
        if body.model is not None and body.model not in grant.models:
            raise _Refusal("model-not-granted")
        return folder

    def _member_folder(self, grant: PeerGrant, body: wire.OpenBody, member_folders: tuple[str, ...]) -> FolderGrant:
        if body.path is None:
            raise _Refusal("path-required")
        if body.model is not None and not model_ok(body.model):
            raise _Refusal("model-invalid")
        path = os.path.normpath(body.path)
        if not os.path.isabs(path):
            raise _Refusal("not-local")
        if not any(is_inside(path, folder) for folder in member_folders):
            self._notify_folder_refused(grant, path)
            raise _Refusal("folder-not-allowed")
        try:
            status = os.stat(path)
        except OSError:
            raise _Refusal("folder-missing") from None
        folder = FolderGrant("member", path, status.st_dev, status.st_ino)
        problem = folder_problem(folder)
        if problem is not None:
            raise _Refusal(f"folder-{problem}")
        return folder

    def _recent_refused_opens(self, grant: PeerGrant) -> deque[int]:
        times = self._refused_opens.setdefault(grant.device_id, deque())
        now = self._now_ms()
        while times and now - times[0] >= HOUR_MS:
            times.popleft()
        return times

    def _check_refused_open_budget(self, grant: PeerGrant) -> None:
        with self._lock:
            if len(self._recent_refused_opens(grant)) >= grant.opens_per_hour:
                raise _Refusal("limit")

    def _count_refused_open(self, grant: PeerGrant) -> None:
        with self._lock:
            self._recent_refused_opens(grant).append(self._now_ms())

    def _notify_folder_refused(self, grant: PeerGrant, path: str) -> None:
        now = self._now_ms()
        key = grant.device_id
        with self._lock:
            last = self._noticed.get(key)
            if last is not None and now - last < HOUR_MS:
                return
            self._noticed[key] = now
            self._noticed.move_to_end(key)
            while len(self._noticed) > MAX_NOTICES:
                self._noticed.popitem(last=False)
        label = wire.escape_display(grant.label)
        if shell_safe_folder(path):
            text = (
                f"{label} asked to open a tab in {path}, which is outside network.memberFolders, "
                "so this machine refused. To allow it, ask your user, then run: "
                f'agent-tabs net folders add "{path}"'
            )
        else:
            text = (
                f"{label} asked to open a tab outside network.memberFolders; this machine refused. "
                "Run agent-tabs net folders to see the list."
            )
        self._notice_sessions(text)

    def _notice_sessions(self, text: str) -> None:
        try:
            store = self._open_store()
            for session in self._live_sessions():
                if store.tab_opener(session["id"]) is None:
                    with contextlib.suppress(_Refusal):
                        self._deliver("net-notice", session["id"], text, None, "notice-failed", one_session=False)
        except Exception as e:  # noqa: BLE001 - a notice is best effort; the request outcome stands either way
            self._log(f"net: delivering a notice failed: {type(e).__name__}")

    def _hub(self, trace: _Trace, grant: PeerGrant, body: wire.HubBody) -> dict[str, Any]:
        if self._hub_sync is None:
            self._hub_sync = HubSync(self.home, self._log, self._notice_sessions, lambda: self._open_store().bump_generation())
        try:
            reply = self._hub_sync.handle(grant, body)
        except HubRefusal as refusal:
            raise _Refusal(refusal.reason) from None
        trace.admitted = True
        trace.effect = True
        return reply

    def _open(
        self, trace: _Trace, policy: Policy, grant: PeerGrant, request_id: str, request: object, body: wire.OpenBody, config: NetworkConfig
    ) -> dict[str, Any]:
        peer = trace.peer
        max_global = config.max_remote_tabs
        if grant.member:
            self._check_refused_open_budget(grant)
            opened_in_guest = self._open_in_guest(trace, grant, request_id, request, body, max_global)
            if opened_in_guest is not None:
                trace.admitted = True
                trace.effect = True
                tab_in_guest = opened_in_guest.get("tab")
                trace.tab = tab_in_guest if isinstance(tab_in_guest, str) else None
                return opened_in_guest
            try:
                folder = self._member_folder(grant, body, config.member_folders)
            except _Refusal:
                self._count_refused_open(grant)
                raise
        else:
            folder = self._granted_folder(grant, body)
        try:
            plan = plan_remote_open(body.agent, folder.path, self._claude_help, grant.label)
        except RemoteLaunchError:
            raise _Refusal("launch-plan") from None
        if body.model is not None:
            plan["model"] = body.model
        store = self._open_store()
        generation = store.generation()
        try:
            reservation = store.reserve_open(
                peer,
                request_id,
                _digest(request),
                generation,
                self._now_ms(),
                grant.max_tabs,
                max_global,
                grant.opens_per_hour,
                self._live_tab_ids(),
            )
        except ConflictError:
            raise _Refusal("id-conflict") from None
        if reservation is None:
            raise _Refusal("limit")
        if reservation.replayed:
            return self._replayed(trace, reservation, "tab")
        trace.admitted = True

        def still_granted() -> bool:
            try:
                current = self._policy(peer)
            except PolicyError:
                return False
            now = grant_for(current, peer)
            if now is None or current.generation != policy.generation or now.member != grant.member or folder_problem(folder) is not None:
                return False
            if now.member:
                return any(is_inside(folder.path, f) for f in link.load_config(self.home).member_folders)
            return (
                body.folder is not None
                and body.agent in now.agents
                and folder_grant(now, body.folder) == folder
                and (body.model is None or body.model in now.models)
            )

        if not store.dispatch_handoff(peer, request_id, generation, still_granted):
            raise _Refusal("superseded")
        trace.effect = True
        try:
            store.begin_launch(peer, request_id, os.path.realpath(folder.path), self._now_ms())
            opened = self._tabs().open_tab(plan, start_ide=False)
            tab = opened.get("id")
            if not isinstance(tab, str) or not is_session_id(tab):
                raise ValueError("no tab id")
        except Exception as e:  # noqa: BLE001 - the launcher can fail in many ways; the peer gets the generic refusal
            self._log(f"net: opening a tab failed: {type(e).__name__}")
            store.refuse(peer, request_id)
            self._end_launch(store, peer, request_id)
            raise _Refusal("launch-failed", "failed") from None
        trace.tab = tab
        store.complete(peer, request_id, tab)
        store.record_remote_tab(tab, peer, self._now_ms())
        self._end_launch(store, peer, request_id)
        sender, sender_name = _sender_labels(grant, body)
        self._deliver(sender, tab, body.task, None, "task-not-delivered", sender_name)
        return {"tab": tab}

    def _end_launch(self, store: NetStore, peer: str, request_id: str) -> None:
        try:
            store.end_launch(peer, request_id)
        except (NetStoreError, sqlite3.Error) as e:
            self._log(f"net: clearing a launch failed: {type(e).__name__}")

    def _replayed(self, trace: _Trace, reservation: Reservation, key: str) -> dict[str, Any]:
        if reservation.state != COMPLETED or reservation.tab_id is None:
            raise _Refusal(f"replay-{reservation.state}")
        trace.admitted = True
        trace.outcome = "replayed"
        trace.tab = reservation.tab_id
        return {"tab": reservation.tab_id} if key == "tab" else {"closed": True}

    def _deliver(
        self,
        sender: str,
        to: str,
        text: str,
        reply_to: str | None,
        reason: str,
        sender_name: str | None = None,
        one_session: bool = True,
        message_id: str | None = None,
    ) -> str:
        party: dict[str, Any] = {"id": sender, "agent": "remote", "path": ""}
        if sender_name is not None:
            party["name"] = sender_name
        out: dict[str, Any] = {"from": party, "to": to, "text": text}
        if reply_to is not None:
            out["replyTo"] = reply_to
        try:
            # A sender that stands for many sessions (an older peer's label, or the notice sender) skips the mailbox's
            # per-sender limit, which would throttle every session behind it; the grant's per-peer rate still applies.
            return str(send_message(self.home, out, limit_sender=one_session, message_id=message_id)["id"])
        except (MailError, OSError) as e:
            self._log(f"net: delivering a message failed: {type(e).__name__}")
            raise _Refusal(reason, "failed", "mailbox-full" if isinstance(e, MailboxFullError) else None) from None

    def _close(
        self, trace: _Trace, policy: Policy, grant: PeerGrant, request_id: str, request: object, body: wire.CloseBody
    ) -> dict[str, Any]:
        peer = trace.peer
        store = self._open_store()
        if store.tab_opener(body.tab) != peer:
            for label in self._guests(trace, grant):
                closed = self._ask_guest(label, trace, request, GUEST_SEND_TIMEOUT_S)
                if closed is not None:
                    trace.admitted = True
                    trace.effect = True
                    trace.tab = body.tab
                    return closed
            raise _Refusal("not-opened-by-peer")
        generation = store.generation()
        try:
            reservation = store.reserve(peer, request_id, _digest(request), "close", generation, self._now_ms(), body.tab)
        except ConflictError:
            raise _Refusal("id-conflict") from None
        trace.tab = body.tab
        if reservation.replayed:
            return self._replayed(trace, reservation, "closed")
        trace.admitted = True

        def still_granted() -> bool:
            try:
                current = self._policy(peer)
            except PolicyError:
                return False
            return grant_for(current, peer) is not None and current.generation == policy.generation

        if not store.dispatch_handoff(peer, request_id, generation, still_granted):
            raise _Refusal("superseded")
        trace.effect = True
        try:
            self._tabs().close_tab(body.tab)
        except Exception as e:  # noqa: BLE001 - the launcher can fail in many ways; the peer gets the generic refusal
            self._log(f"net: closing a tab failed: {type(e).__name__}")
            store.refuse(peer, request_id)
            raise _Refusal("close-failed", "failed") from None
        store.complete(peer, request_id, body.tab)
        return {"closed": True}

    def _rate_allows(self, peer: str, limit: int) -> bool:
        now = self._now_ms()
        with self._lock:
            window = self._sent.setdefault(peer, deque())
            while window and now - window[0] >= MINUTE_MS:
                window.popleft()
            if len(window) >= limit:
                return False
            window.append(now)
            return True

    def _remember(self, peer: str, request_id: str, digest: str, reply: dict[str, Any]) -> None:
        with self._lock:
            seen = self._seen.setdefault(peer, OrderedDict())
            seen[request_id] = (digest, reply)
            while len(seen) > REMEMBERED_REQUESTS:
                seen.popitem(last=False)

    def _send(self, trace: _Trace, grant: PeerGrant, request_id: str, request: object, body: wire.SendBody) -> dict[str, Any]:
        peer = trace.peer
        digest = _digest(request)
        with self._lock:
            known = self._seen.get(peer, {}).get(request_id)
        if known is not None:
            if known[0] != digest:
                raise _Refusal("id-conflict")
            trace.admitted = True
            trace.outcome = "replayed"
            return dict(known[1])
        # A Rex sender names its message id in the request and waits for that id, so the stored message keeps it.
        kept = request_id if is_rex_peer(peer) and MESSAGE_ID.fullmatch(request_id) is not None else None
        # A machine that stopped before it recorded a delivery sends the message again, maybe after the session closed.
        if kept is not None and holds_remote_message(self.home, kept, body.to, body.text):
            trace.admitted = True
            trace.outcome = "replayed"
            return {"id": kept}
        store = self._open_store()
        now = self._now_ms()
        legacy = f"{grant.label}-remote"
        sender, sender_name = _sender_labels(grant, body)
        owned = store.tab_opener(body.to) == peer
        direct = owned or body.to in grant.send
        allowed = direct or grant.member
        presence = live_session(self.home, body.to, self._alive, now)
        if not direct and body.reply_to is not None and presence is not None:
            generation = session_generation(presence)
            remote = None if generation is None else store.find_reply_grant(peer, body.to, generation, body.reply_to, now)
            if remote is not None:
                allowed = True
                sender = f"{remote}@{grant.label}"
        if not allowed:
            raise _Refusal("target-not-granted")
        if presence is None and not owned:
            # Before the guests are asked and the rate is counted: the pull loop sends a held message again.
            if is_pulled_host(peer) and self._guest_away(store, body.to):
                raise _Refusal("guest-away")
            if not self._guests(trace, grant):
                raise _Refusal("no-session")
            if not self._rate_allows(peer, grant.messages_per_minute):
                raise _Refusal("rate-limit")
            delivered = self._send_to_guest(trace, grant, store, request, body.to)
            if delivered is None:
                raise _Refusal("no-session")
            trace.admitted = True
            trace.effect = True
            self._remember(peer, request_id, digest, delivered)
            return delivered
        if not self._rate_allows(peer, grant.messages_per_minute):
            raise _Refusal("rate-limit")
        trace.admitted = True
        trace.effect = True
        self._note_route(trace, grant.label, body.to, body, presence)
        reply = {"id": self._deliver(sender, body.to, body.text, body.reply_to, "delivery-failed", sender_name, sender != legacy, kept)}
        self._remember(peer, request_id, digest, reply)
        return reply

    def _live_sessions(self) -> list[Presence]:
        return live_presences(self.home, self._alive, self._now_ms())

    def _inventory(self, trace: _Trace, grant: PeerGrant, member_folders: tuple[str, ...]) -> dict[str, Any]:
        from ..messaging.messaging import session_names

        trace.admitted = True
        store = self._open_store()
        live = self._live_sessions()
        names = session_names(live)
        rows: list[wire.RemoteSession] = []
        for p in live:
            if not grant.member and p["id"] not in grant.send and store.tab_opener(p["id"]) != trace.peer:
                continue
            if p["agent"] in wire.SESSION_AGENTS and p["state"] in wire.STATUSES:
                rows.append(wire.RemoteSession(p["id"], wire.clean_name(names[p["id"]]), p["agent"], p["state"]))
        folders = [f for f in member_folders if wire.valid_path(f)] if grant.member else None
        known = {row.id for row in rows}
        for label in self._guests(trace, grant):
            sessions, guest_folders = self._guest_inventory(store, label)
            rows.extend(s for s in sessions if s.id not in known)
            known.update(s.id for s in sessions)
            if folders is not None:
                folders.extend(f for f in guest_folders if f not in folders)
        if folders is not None:
            folders = folders[: wire.MAX_FOLDERS]
        try:
            return wire.inventory_body(rows[: wire.MAX_SESSIONS], folders)
        except wire.WireError:
            raise _Refusal("inventory-invalid", "failed") from None
