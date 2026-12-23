from __future__ import annotations

import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple, Protocol

from ..clock import now_ms as current_ms
from ..editor_clis import path_var_of
from ..files import (
    ensure_private_dir,
    list_dir,
    read_text_if_exists,
    remove_file,
    remove_tree,
    write_atomically,
    write_new_private_file,
)
from ..mcp_tools import error_text
from ..profiles import AGENTS_FILE, CONFIG_FILE, resolve_settings, rex_host_name
from ..tab_store import TabStore
from ..terminals.driver import TerminalContext
from ..terminals.rex import Rex
from ..terminals.rex import rex as system_rex
from ..terminals.rex_remote import is_rex_link
from . import rexlink, wire
from .client import NetClientError

REQUEST_TIMEOUT_S = {"open": 30.0, "inventory": 8.0, "send": 8.0, "close": 8.0}
DEFAULT_TIMEOUT_S = 8.0
COPY_TIMEOUT_S = 5.0
POLL_S = 0.5
NO_INBOX_MS = 300_000
ACTIVE_MS = 1_800_000
ACTIVE_WRITE_MS = 30_000
INVENTORY_TTL_MS = 30_000
FAST_PULL_MS = 3_000
SLOW_PULL_MS = 15_000
QUIET_MS = 120_000
FAILED_PULL_MS = 30_000
WAITING_GRACE_MS = 60_000
SEEN_LIMIT = 500
NOT_DELIVERED_AFTER_MS = 60 * 60 * 1000
TICK_S = 1.0
_MISSING = re.compile(r"not found|no such file|cannot find|does not exist", re.IGNORECASE)


class NoInbox(NetClientError):
    pass


class CopyResult(NamedTuple):
    ok: bool
    missing: bool
    detail: str


class Copier(Protocol):
    def __call__(self, host: str, local: str, remote: str, *, upload: bool, recursive: bool, timeout_s: float) -> CopyResult: ...


class Inventory(NamedTuple):
    sessions: list[wire.RemoteSession]
    folders: list[str] | None
    fetched_ms: int


def rex_copier(driver: Rex, ctx: TerminalContext) -> Copier:
    def copy(host: str, local: str, remote: str, *, upload: bool, recursive: bool, timeout_s: float) -> CopyResult:
        try:
            result = driver.copy(ctx, host, local, remote, upload=upload, recursive=recursive, timeout_s=timeout_s)
        except (OSError, RuntimeError, TimeoutError, ValueError) as e:
            return CopyResult(False, False, error_text(e))
        if result.code == 0:
            return CopyResult(True, False, "")
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.code}"
        return CopyResult(False, _MISSING.search(detail) is not None, detail)

    return copy


_hosts_cache: dict[str, tuple[tuple[int, int] | None, tuple[str, ...]]] = {}


def configured_hosts(home: str) -> tuple[str, ...]:
    path = os.path.join(home, CONFIG_FILE)
    try:
        status = os.stat(path)
        stamp: tuple[int, int] | None = (status.st_mtime_ns, status.st_size)
    except OSError:
        stamp = None
    cached = _hosts_cache.get(path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    config = None if stamp is None else read_text_if_exists(path)
    hosts = resolve_settings(None, config, AGENTS_FILE, CONFIG_FILE).terminal.rex_hosts
    _hosts_cache[path] = (stamp, hosts)
    return hosts


def host_label_for_peer(home: str, peer: str) -> str | None:
    key = rexlink.peer_key(peer) if rexlink.is_rex_peer(peer) else None
    return key if key is not None and any(rex_host_name(host) == key for host in configured_hosts(home)) else None


def link_tab_hosts(home: str) -> set[str]:
    return {rex_host_name(t["rexHost"]) for t in TabStore(home).read() if is_rex_link(t)}


def _tmp_dir(home: str) -> str:
    folder = os.path.join(home, rexlink.PREFIX, "tmp")
    ensure_private_dir(folder)
    return folder


class RexTransport:
    def __init__(
        self,
        home: str,
        copy: Copier,
        *,
        now_ms: Callable[[], int] = current_ms,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.home = home
        self.copy = copy
        self.now_ms = now_ms
        self._sleep = sleep
        self._lock = threading.Lock()
        self._no_inbox: dict[str, int] = {}
        self._inventories: dict[str, Inventory] = {}
        self._inventory_errors: dict[str, tuple[int, NetClientError]] = {}
        self._marked: dict[str, int] = {}

    def _active_file(self, key: str) -> str:
        return os.path.join(self.home, rexlink.PREFIX, "active", key)

    def last_request_ms(self, key: str) -> int | None:
        text = read_text_if_exists(self._active_file(key))
        return int(text) if text is not None and text.strip().isdigit() else None

    def mark_active(self, label: str) -> None:
        key, now = rex_host_name(label), self.now_ms()
        with self._lock:
            if now - self._marked.get(key, -ACTIVE_WRITE_MS) < ACTIVE_WRITE_MS:
                return
            self._marked[key] = now
        write_atomically(self._active_file(key), str(now))

    def is_active(self, label: str) -> bool:
        key = rex_host_name(label)
        last = self.last_request_ms(key)
        return (last is not None and self.now_ms() - last < ACTIVE_MS) or key in link_tab_hosts(self.home)

    def blocked(self, label: str) -> bool:
        key = rex_host_name(label)
        with self._lock:
            until = self._no_inbox.get(key)
            if until is not None and self.now_ms() >= until:
                del self._no_inbox[key]
                return False
            return until is not None

    def _remember_no_inbox(self, label: str) -> None:
        with self._lock:
            self._no_inbox[rex_host_name(label)] = self.now_ms() + NO_INBOX_MS

    def _clear_no_inbox(self, label: str) -> None:
        with self._lock:
            self._no_inbox.pop(rex_host_name(label), None)

    def request(self, label: str, op: str, body: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        if self.blocked(label):
            raise NoInbox(f"{label} did not answer through Rex a short while ago, so it has no Agent Tabs inbox for now")
        limit = REQUEST_TIMEOUT_S.get(op, DEFAULT_TIMEOUT_S) if timeout is None else timeout
        rid = secrets.token_hex(16)
        sent = ""
        try:
            me = rexlink.own_id(self.home)
            text = rexlink.encode_request(me, rexlink.own_name(), {"id": rid, "op": op, "body": dict(body)})
            folder = _tmp_dir(self.home)
            sent, answer = os.path.join(folder, f"{rid}.json"), os.path.join(folder, f"{rid}.reply.json")
            write_new_private_file(sent, text)
        except (rexlink.RexLinkError, OSError) as e:
            if sent:
                remove_file(sent)
            raise NetClientError(f"the request is invalid: {e}") from e
        try:
            return self._exchange(label, rid, me, sent, answer, limit)
        finally:
            remove_file(sent)
            remove_file(answer)

    def _exchange(self, label: str, rid: str, me: str, sent: str, answer: str, limit: float) -> dict[str, Any]:
        uploaded = self.copy(label, sent, f"{rexlink.REMOTE_PREFIX}/in/{rid}.json", upload=True, recursive=False, timeout_s=COPY_TIMEOUT_S)
        if not uploaded.ok:
            raise NoInbox(f"Rex could not copy the request to {label}: {uploaded.detail}")
        deadline = self.now_ms() + int(limit * 1000)
        while True:
            remaining = (deadline - self.now_ms()) / 1000
            got = self.copy(
                label,
                answer,
                f"{rexlink.REMOTE_PREFIX}/out/{me}/{rid}.json",
                upload=False,
                recursive=False,
                timeout_s=max(1.0, min(COPY_TIMEOUT_S, remaining)),
            )
            text = read_text_if_exists(answer) if got.ok else None
            if text is not None:
                return self._answer(label, rid, text)
            if self.now_ms() >= deadline:
                break
            self._sleep(POLL_S)
        self._remember_no_inbox(label)
        raise NoInbox(
            f"{label} did not answer within {limit:g} s, so it has no Agent Tabs inbox. "
            'Its user turns one on with "rexInbox": true in config.json there'
        )

    def _answer(self, label: str, rid: str, text: str) -> dict[str, Any]:
        try:
            reply = rexlink.decode_reply(text)
            answered = wire.parse_reply(reply).re
        except (rexlink.RexLinkError, wire.WireError) as e:
            raise NetClientError(f"the reply from {label} is invalid: {e}") from e
        if answered != rid:
            raise NetClientError("the reply answers a different request")
        self._clear_no_inbox(label)
        self.mark_active(label)
        return reply

    def cached_inventory(self, label: str) -> Inventory | None:
        with self._lock:
            return self._inventories.get(rex_host_name(label))

    def inventory(self, label: str) -> Inventory:
        key, now = rex_host_name(label), self.now_ms()
        with self._lock:
            cached, failed = self._inventories.get(key), self._inventory_errors.get(key)
        if cached is not None and now - cached.fetched_ms < INVENTORY_TTL_MS:
            return cached
        if failed is not None and now - failed[0] < INVENTORY_TTL_MS:
            raise failed[1]
        try:
            found = self._fetch_inventory(label)
        except NetClientError as e:
            with self._lock:
                self._inventory_errors[key] = (now, e)
            raise
        with self._lock:
            self._inventories[key] = found
            self._inventory_errors.pop(key, None)
        return found

    def _fetch_inventory(self, label: str) -> Inventory:
        reply = self.request(label, "inventory", {})
        if reply.get("ok") is not True:
            raise NetClientError(f"{label} refused the inventory request")
        try:
            body = reply["body"]
            return Inventory(wire.parse_inventory(body), wire.parse_inventory_folders(body), self.now_ms())
        except wire.WireError as e:
            raise NetClientError(f"the inventory from {label} is invalid: {e}") from e


_transports: dict[str, RexTransport] = {}
_transports_lock = threading.Lock()


def transport_for(home: str) -> RexTransport:
    key = os.path.abspath(home)
    with _transports_lock:
        if key not in _transports:
            ctx = TerminalContext(home, "", path_var_of(os.environ), dict(os.environ))
            _transports[key] = RexTransport(home, rex_copier(system_rex, ctx))
        return _transports[key]


class _Host:
    def __init__(self, now: int) -> None:
        self.next_at = 0
        self.news_at = now
        self.failing = False
        self.seen: list[str] | None = None


NOTICE_PREFIX = "Not delivered:"


def _recipient(request: dict[str, Any]) -> str | None:
    body = request.get("body")
    to = body.get("to") if isinstance(body, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return to if isinstance(to, str) else None


def _is_notice(request: dict[str, Any]) -> bool:
    body = request.get("body")
    text = body.get("text") if isinstance(body, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return isinstance(text, str) and text.startswith(NOTICE_PREFIX)


def _sent_ms(name: str) -> int:
    return int(name[:13])


def tell_sender_not_delivered(transport: RexTransport, log: Callable[[str], None]) -> Callable[[str, dict[str, Any], str], None]:
    def tell(label: str, request: dict[str, Any], reason: str) -> None:
        body = request.get("body")
        sender = body.get("from") if isinstance(body, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        sender_id = sender.get("id") if isinstance(sender, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(sender_id, str):
            log(f"rex link: message {request.get('id')} from {label} has no sender to tell")
            return
        text = f"{NOTICE_PREFIX} message {request.get('id')} to {_recipient(request)} was refused ({reason})."
        try:
            reply = transport.request(label, "send", {"to": sender_id, "text": text, "replyTo": request.get("id")})
        except Exception as e:  # noqa: BLE001 - the notice is best effort; the caller settles the message either way
            log(f"rex link: cannot tell {label} that message {request.get('id')} was not delivered: {type(e).__name__}")
            return
        if reply.get("ok") is not True:
            log(f"rex link: {label} refused the notice for message {request.get('id')}")

    return tell


class PullLoop:
    def __init__(
        self,
        transport: RexTransport,
        hosts: Callable[[], Sequence[str]],
        dispatch: Callable[[str, dict[str, Any]], object],
        log: Callable[[str], None],
        notify: Callable[[str, dict[str, Any], str], None] | None = None,
    ) -> None:
        self._transport = transport
        self._hosts = hosts
        self._dispatch = dispatch
        self._log = log
        self._notify = notify
        self._state: dict[str, _Host] = {}
        self._waiting: dict[str, int] = self._load_waiting()

    def _now(self) -> int:
        return self._transport.now_ms()

    def tick(self) -> None:
        now = self._now()
        for label in self._hosts():
            key = rex_host_name(label)
            if self._transport.blocked(label) or not (self._transport.is_active(label) or self._still_waiting(key, now)):
                self._state.pop(key, None)
                continue
            state = self._state.setdefault(key, _Host(now))
            if now >= state.next_at:
                self._pull(label, key, state, now)

    def _waiting_file(self) -> str:
        return os.path.join(self._transport.home, rexlink.PREFIX, "waiting.json")

    def _load_waiting(self) -> dict[str, int]:
        try:
            text = read_text_if_exists(self._waiting_file())
            value = wire.parse_json(text.encode("utf-8")) if text is not None else None
        except (wire.WireError, OSError):
            return {}
        if not isinstance(value, dict):
            return {}
        return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, int)}  # pyright: ignore[reportUnknownVariableType]

    def _note_waiting(self, key: str, waiting: list[str]) -> None:
        before = self._waiting.get(key)
        if waiting:
            self._waiting[key] = min(_sent_ms(name) for name in waiting)
        else:
            self._waiting.pop(key, None)
        if self._waiting.get(key) == before:
            return
        try:
            write_atomically(self._waiting_file(), wire.encode(self._waiting))
        except OSError as e:
            self._log(f"rex link: cannot record the waiting messages: {error_text(e)}")

    def _still_waiting(self, key: str, now: int) -> bool:
        oldest = self._waiting.get(key)
        if oldest is None:
            return False
        if now - oldest > NOT_DELIVERED_AFTER_MS + WAITING_GRACE_MS:
            self._note_waiting(key, [])
            return False
        return True

    def _interval(self, key: str, state: _Host, now: int) -> int:
        news = max(state.news_at, self._transport.last_request_ms(key) or 0)
        return FAST_PULL_MS if now - news < QUIET_MS else SLOW_PULL_MS

    def _seen_file(self, key: str) -> str:
        return os.path.join(self._transport.home, rexlink.PREFIX, "seen", f"{key}.json")

    def _load_seen(self, key: str, state: _Host) -> list[str]:
        if state.seen is None:
            text = read_text_if_exists(self._seen_file(key))
            found: list[str] = []
            try:
                value = wire.parse_json(text.encode("utf-8")) if text is not None else None
            except wire.WireError:
                value = None
            if isinstance(value, list):
                found = [n for n in value if isinstance(n, str) and rexlink.MESSAGE_FILE.fullmatch(n)]  # pyright: ignore[reportUnknownVariableType]
            state.seen = found[-SEEN_LIMIT:]
        return state.seen

    def _remember(self, key: str, state: _Host, name: str) -> None:
        seen = self._load_seen(key, state)
        seen.append(name)
        del seen[:-SEEN_LIMIT]
        write_atomically(self._seen_file(key), wire.encode(seen))

    def _pull(self, label: str, key: str, state: _Host, now: int) -> None:
        home = self._transport.home
        try:
            me = rexlink.own_id(home)
            folder = os.path.join(home, rexlink.PREFIX, "pull", key)
            remove_tree(folder)
            ensure_private_dir(folder)
        except (rexlink.RexLinkError, OSError) as e:
            self._log(f"rex link: cannot prepare the pull from {label}: {error_text(e)}")
            state.next_at = now + FAILED_PULL_MS
            return
        got = self._transport.copy(
            label, folder, f"{rexlink.REMOTE_PREFIX}/to/{me}", upload=False, recursive=True, timeout_s=COPY_TIMEOUT_S
        )
        if not got.ok:
            if not got.missing and not state.failing:
                self._log(f"rex link: cannot copy messages from {label}: {got.detail}")
            state.failing = not got.missing
            state.next_at = now + (self._interval(key, state, now) if got.missing else FAILED_PULL_MS)
            return
        state.failing = False
        names = sorted(n for n in list_dir(os.path.join(folder, me)) if rexlink.MESSAGE_FILE.fullmatch(n))
        known = set(self._load_seen(key, state))
        fresh = 0
        blocked: set[str] = set()
        for name in names:
            if name not in known and self._deliver(label, key, state, os.path.join(folder, me, name), name, blocked):
                fresh += 1
        if fresh:
            state.news_at = now
        known = set(self._load_seen(key, state))
        self._note_waiting(key, [name for name in names if name not in known])
        if any(name in known for name in names):
            self._acknowledge(label, key, [name for name in names if name in known])
        state.next_at = now + self._interval(key, state, now)
        remove_tree(folder)

    def _deliver(self, label: str, key: str, state: _Host, path: str, name: str, blocked: set[str]) -> bool:
        # Returns True when the message is settled (delivered, or dropped with a notice) and remembered; False when it
        # stays queued on the other machine. A message that waits blocks the later ones for the same recipient.
        try:
            request = rexlink.decode_message(read_text_if_exists(path) or "")
        except (rexlink.RexLinkError, OSError) as e:
            self._log(f"rex link: dropping an invalid message from {key}: {error_text(e)}")
            self._remember(key, state, name)
            return True
        to = _recipient(request)
        if to in blocked:
            return False
        try:
            reply = self._dispatch(rexlink.peer_id(key), request)
        except Exception as e:  # noqa: BLE001 - any failure is retried until the message is one hour old
            self._log(f"rex link: delivering {name} from {key} failed: {type(e).__name__}")
            return self._give_up_or_wait(label, key, state, name, request, to, blocked, type(e).__name__, retry=True)
        if not (isinstance(reply, dict) and reply.get("ok") is False):  # pyright: ignore[reportUnknownArgumentType]
            self._remember(key, state, name)
            return True
        reason = reply.get("reason")
        self._log(f"rex link: {name} from {key} was refused")
        return self._give_up_or_wait(
            label,
            key,
            state,
            name,
            request,
            to,
            blocked,
            reason if isinstance(reason, str) else "refused",
            retry=reply.get("retry") is True,
        )

    def _give_up_or_wait(
        self,
        label: str,
        key: str,
        state: _Host,
        name: str,
        request: dict[str, Any],
        to: str | None,
        blocked: set[str],
        reason: str,
        retry: bool,
    ) -> bool:
        if retry and self._now() - _sent_ms(name) < NOT_DELIVERED_AFTER_MS:
            blocked.add(to or "")
            return False
        if self._notify is not None and not _is_notice(request):
            try:
                self._notify(label, request, reason)
            except Exception as e:  # noqa: BLE001 - the notice is best effort; the message is settled either way
                self._log(f"rex link: telling the sender of {name} failed: {type(e).__name__}")
        self._remember(key, state, name)
        return True

    def _acknowledge(self, label: str, key: str, names: list[str]) -> None:
        home = self._transport.home
        local = os.path.join(_tmp_dir(home), f"ack-{key}.json")
        try:
            me = rexlink.own_id(home)
            write_atomically(local, rexlink.encode_ack(names))
            done = self._transport.copy(
                label, local, f"{rexlink.REMOTE_PREFIX}/ack/{me}.json", upload=True, recursive=False, timeout_s=COPY_TIMEOUT_S
            )
            if not done.ok:
                self._log(f"rex link: cannot acknowledge messages to {label}: {done.detail}")
        except (rexlink.RexLinkError, OSError) as e:
            self._log(f"rex link: cannot acknowledge messages to {label}: {error_text(e)}")
        finally:
            remove_file(local)


def start_pull_loop(
    home: str,
    stop: threading.Event,
    dispatch: Callable[[str, dict[str, Any]], object],
    log: Callable[[str], None],
) -> threading.Thread | None:
    from .rex_inbox import started_by_peer

    if started_by_peer(home):
        log("rex link: not started, because a peer machine started this server")
        return None
    transport = transport_for(home)
    loop = PullLoop(transport, lambda: configured_hosts(home), dispatch, log, tell_sender_not_delivered(transport, log))

    def run() -> None:
        while not stop.wait(TICK_S):
            try:
                loop.tick()
            except Exception as e:  # noqa: BLE001 - the loop outlives one failed pull
                log(f"rex link: pull failed: {type(e).__name__}: {error_text(e)}")

    thread = threading.Thread(target=run, name="agent-tabs-rex-pull", daemon=True)
    thread.start()
    return thread
