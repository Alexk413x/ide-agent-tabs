from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import threading
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from ..clock import now_ms as current_ms
from ..files import read_text_if_exists, remove_file, write_atomically
from ..jev.settings import CONFIG_FILE
from ..messaging.db import MailError
from ..profiles import resolve_settings, rex_host_name
from . import link, rexlink, wire, wsl
from .link_host import member_grant
from .policy import PeerGrant, PolicyError
from .private_files import PrivateFileError, check_private, ensure_private_dir

IN = "in"
OUT = "out"
TO = "to"
ACK = "ack"
PEERS_FILE = "peers.json"
POLL_S = 1.0
ACK_EVERY_MS = 5_000
HOUSEKEEPING_EVERY_MS = 60_000
FRESH_MS = 5_000
OUT_MAX_AGE_MS = 10 * 60_000
TO_MAX_AGE_MS = rexlink.QUEUE_KEPT_MS
MAX_QUEUED = 200
MAX_PEERS = 64
MAX_PER_TICK = 32
MAX_IN_FLIGHT = 8
ACK_FILE = re.compile(rf"(?P<id>{rexlink.SENDER_ID.pattern})\.json")
_ID_FOLDER = rexlink.SENDER_ID
_SUFFIX_LENGTHS = (4, 8, 16, 24)

Dispatch = Callable[[str, object], "dict[str, Any]"]

_lock = threading.RLock()
_settings: dict[str, tuple[tuple[int, int], bool]] = {}
_peers: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


def rex_root(home: str) -> str:
    return os.path.join(home, rexlink.PREFIX)


def _stamp(path: str) -> tuple[int, int] | None:
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size


def inbox_enabled(home: str) -> bool:
    path = os.path.join(home, CONFIG_FILE)
    stamp = _stamp(path)
    if stamp is None:
        return False
    with _lock:
        cached = _settings.get(path)
        if cached is not None and cached[0] == stamp:
            return cached[1]
    try:
        text = read_text_if_exists(path)
    except OSError:
        return False
    enabled = text is not None and "rexInbox" in text and resolve_settings(None, text).terminal.rex_inbox
    with _lock:
        _settings[path] = (stamp, enabled)
    return enabled


def _peers_path(home: str) -> str:
    return os.path.join(rex_root(home), PEERS_FILE)


def _load_peers(home: str) -> dict[str, str]:
    path = _peers_path(home)
    stamp = _stamp(path)
    if stamp is None:
        return {}
    with _lock:
        cached = _peers.get(path)
        if cached is not None and cached[0] == stamp:
            return dict(cached[1])
    try:
        found: object = json.loads(read_text_if_exists(path) or "")
    except (OSError, ValueError):
        found = None
    table: dict[str, str] = {}
    if isinstance(found, dict):
        for key, value in found.items():  # pyright: ignore[reportUnknownVariableType]
            if (
                isinstance(key, str)
                and isinstance(value, str)
                and rexlink.SENDER_ID.fullmatch(key)
                and rexlink.SENDER_NAME.fullmatch(value)
            ):
                table[key] = value
    with _lock:
        _peers[path] = (stamp, dict(table))
    return table


def known_peers(home: str) -> dict[str, str]:
    return _load_peers(home)


def _network_labels(home: str) -> set[str]:
    try:
        return {peer.label for peer in link.effective_policy(home).peers}
    except (PolicyError, OSError):
        return set()


def _free_label(name: str, sender_id: str, taken: Collection[str]) -> str | None:
    if name not in taken:
        return name
    for length in _SUFFIX_LENGTHS:
        candidate = f"{name[: rexlink.MAX_NAME_CHARS - 1 - length].rstrip('-')}-{sender_id[:length]}"
        if candidate not in taken:
            return candidate
    return None


def assign_label(home: str, sender_id: str, name: str) -> str | None:
    with _lock:
        table = _load_peers(home)
        known = table.get(sender_id)
        if known is not None:
            return known
        if len(table) >= MAX_PEERS:
            return None
        label = _free_label(name, sender_id, set(table.values()) | _network_labels(home))
        if label is None:
            return None
        table[sender_id] = label
        write_atomically(_peers_path(home), json.dumps(table, sort_keys=True, separators=(",", ":")))
        _peers.pop(_peers_path(home), None)
        return label


# An inbox machine chooses its own name, so the label a guest sees must not read as the host or as a machine from
# the host's rexHosts, whose names the guest can't know.
def forwarded_label(home: str, peer: str) -> str | None:
    label = rex_peer_label(home, peer)
    if label is None or rexlink.is_pulled_host(peer):
        return label
    from .rex_transport import configured_hosts

    pulled = {wsl.HOST_LABEL, *(rex_host_name(host) for host in configured_hosts(home))}
    if label not in pulled:
        return label
    return _free_label(label, rexlink.peer_key(peer), pulled | set(_load_peers(home).values()) | _network_labels(home))


def rex_peer_label(home: str, peer: str) -> str | None:
    if not rexlink.is_rex_peer(peer):
        return None
    key = rexlink.peer_key(peer)
    if rexlink.SENDER_ID.fullmatch(key) is not None:
        return _load_peers(home).get(key) if inbox_enabled(home) else None
    from .rex_transport import host_label_for_peer

    return host_label_for_peer(home, peer)


def rex_grant_for(home: str, peer: str) -> PeerGrant | None:
    label = rex_peer_label(home, peer)
    return None if label is None else member_grant(peer, label)


def rex_peer_grant(home: str, label: str) -> PeerGrant | None:
    if not inbox_enabled(home):
        return None
    for key, held in _load_peers(home).items():
        if held == label:
            return member_grant(rexlink.peer_id(key), label)
    return None


def queue_for_rex_peer(home: str, label: str, request: Mapping[str, Any], now_ms: Callable[[], int] = current_ms) -> dict[str, Any] | None:
    grant = rex_peer_grant(home, label)
    if grant is None:
        return None
    folder = os.path.join(rex_root(home), TO, rexlink.peer_key(grant.device_id))
    ensure_private_dir(Path(folder))
    try:
        held = sum(1 for name in os.listdir(folder) if rexlink.MESSAGE_FILE.fullmatch(name))
    except OSError:
        held = 0
    if held >= MAX_QUEUED:
        raise MailError(f"{label} already has {MAX_QUEUED} queued messages; wait until that machine collects them")
    name = rexlink.message_name(now_ms(), str(request.get("id")))
    write_atomically(os.path.join(folder, name), rexlink.encode_message(request))
    return wire.ok_reply(str(request["id"]), {"id": request["id"]})


def send_for_guest(home: str, peer: str, body: Mapping[str, Any], request_id: str) -> dict[str, Any]:
    from .outbound import OutboundError

    grant = rex_grant_for(home, peer)
    if grant is None:
        raise OutboundError("the Windows host does not reach that machine through Rex")
    if not rexlink.is_pulled_host(peer):
        return queue_send(home, grant, "send", body)
    from .rex_transport import configured_hosts, transport_for

    host = next(h for h in configured_hosts(home) if rex_host_name(h) == rexlink.peer_key(peer))
    return transport_for(home).request(host, "send", dict(body), request_id=request_id)


def queue_send(home: str, peer: PeerGrant, op: str, body: Mapping[str, Any], now_ms: Callable[[], int] = current_ms) -> dict[str, Any]:
    from .outbound import OutboundError

    if op != "send":
        raise OutboundError(f"{peer.label} reached this machine through Rex, which carries only messages to it")
    request = {"id": f"m-{secrets.token_hex(8)}", "op": "send", "body": dict(body)}
    try:
        reply = queue_for_rex_peer(home, peer.label, request, now_ms)
    except (rexlink.RexLinkError, PrivateFileError, OSError) as error:
        raise OutboundError(f"the message for {peer.label} could not be queued: {error}") from error
    if reply is None:
        raise OutboundError(f"{peer.label} does not reach this machine through Rex any more")
    return reply


def started_by_peer(home: str) -> bool:
    from ..profiles import TAB_ID_ENV
    from .origin import Caller, OriginChecker

    checker = OriginChecker(home)
    try:
        return checker.is_remote(Caller("rex-inbox", "", os.environ.get(TAB_ID_ENV), os.getpid()))
    finally:
        checker.close()


class RexInbox:
    def __init__(self, home: str, dispatch: Dispatch, log: Callable[[str], None], now_ms: Callable[[], int] = current_ms) -> None:
        self.home = home
        self._dispatch = dispatch
        self._log = log
        self._now = now_ms
        self._root = rex_root(home)
        self._last_ack = 0
        self._last_housekeeping = 0
        self._futures: set[Future[None]] = set()
        self._futures_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._closed = False
        self._complaint = ""

    def _folder(self, *parts: str) -> str:
        return os.path.join(self._root, *parts)

    def _complain(self, text: str) -> None:
        if text != self._complaint:
            self._complaint = text
            self._log(f"rex inbox: {text}")

    def prepare(self) -> bool:
        try:
            ensure_private_dir(Path(self._root))
            for name in (IN, OUT, TO, ACK):
                ensure_private_dir(Path(self._folder(name)))
        except OSError as error:
            self._complain(f"cannot prepare {self._root}: {error}")
            return False
        return True

    def _private(self, folder: str) -> bool:
        return not check_private(Path(folder), root=Path(self.home))

    def _repaired(self, folder: str) -> bool:
        try:
            ensure_private_dir(Path(folder))
        except OSError as error:
            self._complain(f"cannot use {folder}: {error}")
            return False
        return True

    def _safe(self, folder: str) -> bool:
        return self._private(folder) or (self.prepare() and self._private(folder))

    def _scan(self, folder: str, pattern: re.Pattern[str]) -> list[tuple[float, str]]:
        found: list[tuple[float, str]] = []
        if not self._safe(folder):
            return found
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if pattern.fullmatch(entry.name) is None:
                        continue
                    if entry.is_symlink():
                        with contextlib.suppress(OSError):
                            os.remove(entry.path)
                        continue
                    if entry.is_file(follow_symlinks=False):
                        found.append((entry.stat(follow_symlinks=False).st_mtime, entry.name))
        except OSError as error:
            self._complain(f"cannot list {folder}: {error}")
        return sorted(found)

    @staticmethod
    def _read(path: str) -> bytes | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as handle:
            return handle.read(wire.MAX_FRAME + 1)

    def _fresh(self, mtime: float, now: int) -> bool:
        return now - mtime * 1000 < FRESH_MS

    def tick(self) -> None:
        now = self._now()
        if now - self._last_housekeeping >= HOUSEKEEPING_EVERY_MS:
            self._last_housekeeping = now
            if not self.prepare():
                return
            self._housekeep(now)
        if now - self._last_ack >= ACK_EVERY_MS:
            self._last_ack = now
            self._acks(now)
        self._requests(now)

    def _requests(self, now: int) -> None:
        for mtime, name in self._scan(self._folder(IN), rexlink.REQUEST_FILE)[:MAX_PER_TICK]:
            with self._futures_lock:
                if self._closed or len(self._futures) >= MAX_IN_FLIGHT:
                    return
            self._take(name, mtime, now)

    def _take(self, name: str, mtime: float, now: int) -> None:
        path = self._folder(IN, name)
        data = self._read(path)
        if data is None:
            return
        try:
            sender_id, sender_name, request = rexlink.decode_request(data.decode("utf-8", "surrogateescape"))
        except rexlink.RexLinkError:
            if not self._fresh(mtime, now):
                remove_file(path)
            return
        remove_file(path)
        if request["id"] + ".json" != name:
            return
        label = self._label(sender_id, sender_name)
        if label is None:
            return
        # The reply folder is made here, on the one polling thread: several workers that restrict the same new folder
        # at once fail on Windows, and that request then gets no reply.
        try:
            ensure_private_dir(Path(self._folder(OUT, sender_id)))
        except (OSError, PrivateFileError) as error:
            self._complain(f"cannot make the reply folder: {error}")
            return
        executor = self._executor or ThreadPoolExecutor(max_workers=MAX_IN_FLIGHT, thread_name_prefix="rex-inbox")
        self._executor = executor
        future = executor.submit(self._answer, sender_id, request)
        with self._futures_lock:
            self._futures.add(future)
        future.add_done_callback(self._finished)

    def _label(self, sender_id: str, sender_name: str) -> str | None:
        try:
            label = assign_label(self.home, sender_id, sender_name)
        except OSError as error:
            self._log(f"rex inbox: cannot record a peer: {error}")
            return None
        if label is None:
            self._log("rex inbox: refusing a new Rex peer: no free label or too many peers")
        return label

    def _finished(self, future: Future[None]) -> None:
        with self._futures_lock:
            self._futures.discard(future)

    def _answer(self, sender_id: str, request: dict[str, Any]) -> None:
        request_id = str(request["id"])
        try:
            reply = self._dispatch(rexlink.peer_id(sender_id), request)
        except Exception as error:  # noqa: BLE001 - any failure of the dispatcher becomes the generic refusal
            self._log(f"rex inbox: {request.get('op')} failed: {type(error).__name__}")
            reply = wire.refused_reply(request_id)
        try:
            text = rexlink.encode_reply(reply)
        except rexlink.RexLinkError:
            text = rexlink.encode_reply(wire.refused_reply(request_id))
        try:
            write_atomically(self._folder(OUT, sender_id, f"{request_id}.json"), text)
        except OSError as error:
            self._complain(f"cannot write a reply: {error}")

    def _acks(self, now: int) -> None:
        for mtime, name in self._scan(self._folder(ACK), ACK_FILE):
            path = self._folder(ACK, name)
            data = self._read(path)
            if data is None:
                continue
            try:
                names = rexlink.decode_ack(data.decode("utf-8", "surrogateescape"))
            except rexlink.RexLinkError:
                if not self._fresh(mtime, now):
                    remove_file(path)
                continue
            sender = name[: -len(".json")]
            queue = self._folder(TO, sender)
            if os.path.isdir(queue) and self._repaired(queue):
                for message in names:
                    remove_file(os.path.join(queue, message))
            remove_file(path)

    def _housekeep(self, now: int) -> None:
        for name, max_age in ((IN, OUT_MAX_AGE_MS), (ACK, OUT_MAX_AGE_MS)):
            self._expire(self._folder(name), max_age, now)
        for name, max_age in ((OUT, OUT_MAX_AGE_MS), (TO, TO_MAX_AGE_MS)):
            for folder in self._subfolders(self._folder(name)):
                self._expire(folder, max_age, now)

    def _subfolders(self, folder: str) -> list[str]:
        try:
            with os.scandir(folder) as entries:
                return [e.path for e in entries if _ID_FOLDER.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
        except OSError:
            return []

    def _expire(self, folder: str, max_age_ms: int, now: int) -> None:
        try:
            with os.scandir(folder) as entries:
                stale = [
                    e.path
                    for e in entries
                    if e.is_file(follow_symlinks=False) and now - e.stat(follow_symlinks=False).st_mtime * 1000 > max_age_ms
                ]
        except OSError:
            return
        for path in stale:
            remove_file(path)

    def wait(self, timeout: float | None = None) -> bool:
        with self._futures_lock:
            pending = set(self._futures)
        _, not_done = wait(pending, timeout=timeout)
        return not not_done

    def close(self) -> None:
        executor, self._executor = self._executor, None
        self._closed = True
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)


class RexInboxService:
    def __init__(
        self,
        home: str,
        dispatch: Dispatch,
        log: Callable[[str], None],
        remote_origin: Callable[[str], bool] = started_by_peer,
        now_ms: Callable[[], int] = current_ms,
    ) -> None:
        self.home = home
        self._dispatch = dispatch
        self._log = log
        self._remote_origin = remote_origin
        self._now = now_ms
        self._inbox: RexInbox | None = None
        self._blocked: bool | None = None

    @property
    def running(self) -> bool:
        return self._inbox is not None

    def _allowed(self) -> bool:
        if self._blocked is None:
            self._blocked = self._remote_origin(self.home)
            if self._blocked:
                self._log("rex inbox: not started, because a peer machine started this server")
        return not self._blocked

    def tick(self) -> bool:
        if not inbox_enabled(self.home):
            self.close()
            return False
        if self._inbox is None:
            if not self._allowed():
                return False
            inbox = RexInbox(self.home, self._dispatch, self._log, self._now)
            if not inbox.prepare():
                return False
            self._inbox = inbox
            self._log("rex inbox: on")
        self._inbox.tick()
        return False

    def close(self) -> None:
        inbox, self._inbox = self._inbox, None
        if inbox is not None:
            inbox.close()
            self._log("rex inbox: off")
