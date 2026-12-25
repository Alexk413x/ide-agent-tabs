from __future__ import annotations

import hashlib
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
from .audit import REFUSED, Audit, AuditError, AuditRecord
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
IDLE_PULL_MS = 60_000
QUIET_MS = 120_000
FAILED_PULL_MS = 30_000
SEEN_LIMIT = 500
RETRIES = 5
HOLD_MS = 180_000
HELD_RETRY_MS = 10_000
NOTICE_TRIES = 5
NOTICE_LINES = 50
# Notices share the host's 60 requests a minute with the sends of its sessions.
NOTICE_GAP_MS = 15_000
NOTICE_RETRY_MS = 60_000
NOTICE_RETRY_MAX_MS = 900_000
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

    def request(
        self,
        label: str,
        op: str,
        body: dict[str, Any],
        timeout: float | None = None,
        *,
        request_id: str | None = None,
        notice: bool = False,
        retry: bool = False,
    ) -> dict[str, Any]:
        # A notice of the pull loop neither marks the host active nor, unanswered, marks it as having no inbox.
        if self.blocked(label):
            raise NoInbox(f"{label} did not answer through Rex a short while ago, so it has no Agent Tabs inbox for now")
        limit = REQUEST_TIMEOUT_S.get(op, DEFAULT_TIMEOUT_S) if timeout is None else timeout
        rid = secrets.token_hex(16) if request_id is None else request_id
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
            if retry:
                self._clear_reply(label, rid, me, answer)
            reply = self._exchange(label, rid, me, sent, answer, limit, remember_timeout=not notice)
            if not notice:
                self.mark_active(label)
            return reply
        finally:
            remove_file(sent)
            remove_file(answer)

    def _clear_reply(self, label: str, rid: str, me: str, answer: str) -> None:
        # Rex only copies files, so an empty one replaces the reply that an earlier try with this id left there.
        write_atomically(answer, "")
        cleared = self.copy(
            label, answer, f"{rexlink.REMOTE_PREFIX}/out/{me}/{rid}.json", upload=True, recursive=False, timeout_s=COPY_TIMEOUT_S
        )
        remove_file(answer)
        if not cleared.ok and not cleared.missing:
            raise NoInbox(f"Rex could not clear the earlier reply on {label}: {cleared.detail}")

    def _exchange(self, label: str, rid: str, me: str, sent: str, answer: str, limit: float, remember_timeout: bool) -> dict[str, Any]:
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
            if text:
                return self._answer(label, rid, text)
            if self.now_ms() >= deadline:
                break
            self._sleep(POLL_S)
        if remember_timeout:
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
    def __init__(self, news_at: int) -> None:
        self.next_at = 0
        self.news_at = news_at
        self.asked: int | None = None
        self.failing = False


def _text_of(value: object) -> str | None:
    return value if isinstance(value, str) else None


class _Held(NamedTuple):
    first: int
    due: int
    to: str


def _notice_line(entry: dict[str, Any]) -> str:
    about = f"message {entry['id'][:128]} to {entry['to'][:128]}"
    if entry["why"] == "guest-unanswered":
        return f"Delivery unconfirmed: {about} may or may not have arrived. No answer came back."
    return f"Not delivered: {about} was refused ({entry['why']})."


def _sent_ms(name: str) -> int:
    return int(name[:13])


class PullLoop:
    def __init__(
        self,
        transport: RexTransport,
        hosts: Callable[[], Sequence[str]],
        dispatch: Callable[[str, dict[str, Any]], object],
        log: Callable[[str], None],
    ) -> None:
        self._transport = transport
        self._hosts = hosts
        self._dispatch = dispatch
        self._log = log
        self._state: dict[str, _Host] = {}
        self._failures: dict[str, int] = {}
        self._owed: dict[str, dict[str, dict[str, Any]]] = {}
        self._notice_backoff: dict[str, tuple[int, int]] = {}
        self._unrecorded: dict[tuple[str, str], tuple[dict[str, Any], str]] = {}
        self._broken: dict[str, int] = {}
        self._held: dict[tuple[str, str], _Held] = {}
        self._seen: dict[str, list[str]] = {}
        self._unread: set[str] = set()
        self._audit = Audit(transport.home, transport.now_ms)

    def _now(self) -> int:
        return self._transport.now_ms()

    def tick(self) -> None:
        now = self._now()
        for label in self._hosts():
            key = rex_host_name(label)
            if now < self._broken.get(key, 0):
                continue
            try:
                self._tick_host(label, key, now)
            except Exception as e:  # noqa: BLE001 - one host's failure must not stop the mail of the others
                self._broken[key] = now + FAILED_PULL_MS
                self._log(f"rex link: pull from {label} failed: {type(e).__name__}: {error_text(e)}")

    def _tick_host(self, label: str, key: str, now: int) -> None:
        asked = self._transport.last_request_ms(key)
        active = self._transport.is_active(label)
        # A host that never answered a request is taken to hold no mail: most hosts have no inbox at all.
        if self._transport.blocked(label) or (asked is None and not active):
            self._state.pop(key, None)
            return
        state = self._state.setdefault(key, _Host(now if active else 0))
        if now < state.next_at and asked == state.asked:
            return
        state.asked = asked
        if not self._pull(label, key, state, now):
            return
        try:
            self._send_notice(label, key)
        except OSError as e:
            self._notice_backoff[key] = (now + NOTICE_RETRY_MS, NOTICE_RETRY_MS)
            self._log(f"rex link: cannot send the owed notices to {label}: {error_text(e)}")

    def _interval(self, label: str, key: str, state: _Host, now: int) -> int:
        if now - max(state.news_at, self._transport.last_request_ms(key) or 0) < QUIET_MS:
            return FAST_PULL_MS
        # A held message is tried again only on a pull, and is given up after HOLD_MS.
        if self._transport.is_active(label) or (not state.failing and any(host == key for host, _name in self._held)):
            return SLOW_PULL_MS
        return IDLE_PULL_MS

    def _seen_file(self, key: str) -> str:
        return os.path.join(self._transport.home, rexlink.PREFIX, "seen", f"{key}.json")

    def _load_seen(self, key: str) -> list[str]:
        if key in self._seen and key not in self._unread:
            return self._seen[key]
        try:
            text = read_text_if_exists(self._seen_file(key))
        except OSError as e:
            if key not in self._unread:
                self._log(f"rex link: cannot read the seen list for {key}: {error_text(e)}")
            self._unread.add(key)
            return self._seen.setdefault(key, [])
        try:
            value = wire.parse_json(text.encode("utf-8")) if text is not None else None
        except wire.WireError:
            value = None
        found: list[str] = []
        if isinstance(value, list):
            found = [n for n in value if isinstance(n, str) and rexlink.MESSAGE_FILE.fullmatch(n)]  # pyright: ignore[reportUnknownVariableType]
        self._unread.discard(key)
        self._seen[key] = (found + [n for n in self._seen.get(key, []) if n not in found])[-SEEN_LIMIT:]
        return self._seen[key]

    def _remember(self, key: str, name: str) -> None:
        seen = self._load_seen(key)
        seen.append(name)
        del seen[:-SEEN_LIMIT]
        if key in self._unread:
            # Saved over a file that can't be read, the list would lose the names in it.
            return
        try:
            write_atomically(self._seen_file(key), wire.encode(seen))
        except OSError as e:
            # Kept in memory: the name was handled, and the messages after it must still arrive.
            self._log(f"rex link: cannot save the seen list for {key}: {error_text(e)}")

    def _pull(self, label: str, key: str, state: _Host, now: int) -> bool:
        # False means the host did not answer, so nothing else is sent to it now.
        home = self._transport.home
        try:
            me = rexlink.own_id(home)
            folder = os.path.join(home, rexlink.PREFIX, "pull", key)
            remove_tree(folder)
            ensure_private_dir(folder)
        except (rexlink.RexLinkError, OSError) as e:
            self._log(f"rex link: cannot prepare the pull from {label}: {error_text(e)}")
            state.next_at = now + FAILED_PULL_MS
            return False
        got = self._transport.copy(
            label, folder, f"{rexlink.REMOTE_PREFIX}/to/{me}", upload=False, recursive=True, timeout_s=COPY_TIMEOUT_S
        )
        if not got.ok:
            if not got.missing and not state.failing:
                self._log(f"rex link: cannot copy messages from {label}: {got.detail}")
            state.failing = not got.missing
            interval = self._interval(label, key, state, now)
            state.next_at = now + (interval if got.missing else max(interval, FAILED_PULL_MS))
            return got.missing
        state.failing = False
        names = sorted(n for n in list_dir(os.path.join(folder, me)) if rexlink.MESSAGE_FILE.fullmatch(n))
        for gone in [held for held in self._held if held[0] == key and held[1] not in names]:
            del self._held[gone]
        known = set(self._load_seen(key))
        fresh = 0
        # The recipients of a held message: a later message to one of them must not arrive before it.
        waiting: set[str] = set()
        for name in names:
            if name not in known and self._deliver(key, os.path.join(folder, me, name), name, waiting):
                fresh += 1
        if fresh:
            state.news_at = now
        known = set(self._load_seen(key))
        if any(name in known for name in names):
            self._acknowledge(label, key, [name for name in names if name in known])
        state.next_at = now + self._interval(label, key, state, now)
        remove_tree(folder)
        return True

    def _deliver(self, key: str, path: str, name: str, waiting: set[str]) -> bool:
        if (key, name) in self._unrecorded:
            # Not dispatched again: each dispatch of a refused message counts against the host's rate.
            return self._settle(key, name, *self._unrecorded[key, name])
        # A refusal recorded before a stop is void while the message still waits to be dispatched again.
        self._forget_notice(key, name)
        held = self._held.get((key, name))
        if held is not None and (held.to in waiting or self._now() < held.due):
            waiting.add(held.to)
            return False
        try:
            request = rexlink.decode_message(read_text_if_exists(path) or "")
        except (rexlink.RexLinkError, OSError) as e:
            self._log(f"rex link: dropping an invalid message from {key}: {error_text(e)}")
            self._remember(key, name)
            return False
        body = request.get("body")
        to = str(body.get("to")) if isinstance(body, dict) else ""  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        if to in waiting:
            self._held[key, name] = _Held(self._now() if held is None else held.first, self._now(), to)
            return False
        reply: object
        try:
            reply = self._dispatch(rexlink.peer_id(key), request)
        except Exception as e:  # noqa: BLE001 - a failing dispatch retries on the next pull
            failed = self._failures.get(name, 0) + 1
            self._failures[name] = failed
            self._log(f"rex link: delivering {name} from {key} failed: {type(e).__name__}")
            if failed < RETRIES:
                if held is not None:
                    waiting.add(to)
                return False
            reply = {"ok": False, "why": "internal"}
        self._failures.pop(name, None)
        if isinstance(reply, dict) and reply.get("ok") is False:  # pyright: ignore[reportUnknownMemberType]
            why = _text_of(reply.get("why")) or "refused"  # pyright: ignore[reportUnknownMemberType]
            if why == "guest-away":
                if self._keep_holding(key, name, to):
                    waiting.add(to)
                    return False
                why = "guest-unreachable"
            self._held.pop((key, name), None)
            return self._settle(key, name, request, why)
        self._held.pop((key, name), None)
        self._remember(key, name)
        return True

    def _keep_holding(self, key: str, name: str, to: str) -> bool:
        now = self._now()
        held = self._held.get((key, name))
        first = now if held is None else held.first
        if now - first >= HOLD_MS:
            return False
        if held is None:
            self._log(f"rex link: holding {name} from {key} until the WSL guest links")
        self._held[key, name] = _Held(first, now + HELD_RETRY_MS, to)
        return True

    def _settle(self, key: str, name: str, request: dict[str, Any], why: str) -> bool:
        # Recorded before the seen list: once the message is acknowledged, this record is all that is left of it.
        try:
            self._owe(key, name, request, why)
        except OSError as e:
            if (key, name) not in self._unrecorded:
                self._log(f"rex link: cannot record the notice for {name} from {key}: {error_text(e)}")
            self._unrecorded[key, name] = (request, why)
            return False
        self._unrecorded.pop((key, name), None)
        self._remember(key, name)
        return True

    def _forget_notice(self, key: str, name: str) -> None:
        try:
            owed = self._owed_for(key)
            if name in owed:
                self._save_owed(key, {n: entry for n, entry in owed.items() if n != name})
        except OSError as e:
            self._log(f"rex link: cannot check the owed notices for {key}: {error_text(e)}")

    def _owed_file(self, key: str) -> str:
        return os.path.join(self._transport.home, rexlink.PREFIX, "owed", f"{key}.json")

    def _owed_for(self, key: str) -> dict[str, dict[str, Any]]:
        if key not in self._owed:
            # A file that can't be read raises: taken as empty, the next save would lose the notices in it.
            text = read_text_if_exists(self._owed_file(key))
            try:
                value = wire.parse_json(text.encode("utf-8")) if text is not None else None
            except wire.WireError:
                value = None
            found = value.items() if isinstance(value, dict) else ()  # pyright: ignore[reportUnknownVariableType]
            self._owed[key] = {
                name: entry  # pyright: ignore[reportUnknownVariableType]
                for name, entry in found  # pyright: ignore[reportUnknownVariableType]
                if isinstance(name, str)
                and rexlink.MESSAGE_FILE.fullmatch(name)
                and isinstance(entry, dict)
                and all(isinstance(entry.get(field), str) for field in ("id", "to", "from", "why"))  # pyright: ignore[reportUnknownMemberType]
                and isinstance(entry.get("tries"), int)  # pyright: ignore[reportUnknownMemberType]
                and isinstance(entry.get("batch", ""), str)  # pyright: ignore[reportUnknownMemberType]
            }
        return self._owed[key]

    def _save_owed(self, key: str, owed: dict[str, dict[str, Any]]) -> None:
        write_atomically(self._owed_file(key), wire.encode(owed))
        self._owed[key] = owed

    def _owe(self, key: str, name: str, request: dict[str, Any], why: str) -> None:
        if (key, name) not in self._unrecorded:
            self._log(f"rex link: {name} from {key} was refused ({why})")
        body = request.get("body")
        sender = body.get("from") if isinstance(body, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        sender_id = _text_of(sender.get("id")) if isinstance(sender, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        # A notice names no sender and every message from a session does, so a notice is never answered with another one.
        if sender_id is None or not isinstance(body, dict):
            return
        entry = {"id": str(request.get("id")), "to": str(body.get("to")), "from": sender_id, "why": why, "tries": 0}  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        self._save_owed(key, {**self._owed_for(key), name: entry})

    def _send_notice(self, label: str, key: str) -> None:
        # One send for each pull and one back-off for the host, so owed notices can't hold up the other hosts.
        owed = self._owed_for(key)
        now = self._now()
        # A batch ages as one, so it is never sent again with fewer lines under a new id.
        newest: dict[str, int] = {}
        for name, entry in owed.items():
            group = entry.get("batch", name)
            newest[group] = max(newest.get(group, 0), _sent_ms(name))
        stale = [name for name, entry in owed.items() if now - newest[entry.get("batch", name)] > rexlink.QUEUE_KEPT_MS]
        if stale:
            self._drop_notices(key, stale)
            owed = self._owed_for(key)
        due, delay = self._notice_backoff.get(key, (0, 0))
        if not owed or now < due:
            return
        # The fewest tries go first, so a sender that keeps refusing holds up no other.
        oldest = min(owed, key=lambda n: (owed[n]["tries"], n))
        first = owed[oldest]
        if "batch" in first:
            batch = [n for n in sorted(owed) if owed[n].get("batch") == first["batch"]]
        else:
            batch = [n for n in sorted(owed) if owed[n]["from"] == first["from"] and "batch" not in owed[n]][:NOTICE_LINES]
            # Recorded before the send: every retry holds the same lines, so the other machine stores the notice once.
            owed = {n: {**entry, "batch": oldest} if n in batch else entry for n, entry in owed.items()}
            self._save_owed(key, owed)
        if self._tell(label, first["from"], [owed[n] for n in batch], retry="batch" in first):
            self._notice_backoff[key] = (self._now() + NOTICE_GAP_MS, 0)
            self._save_owed(key, {n: entry for n, entry in owed.items() if n not in batch})
            return
        delay = min(delay * 2 or NOTICE_RETRY_MS, NOTICE_RETRY_MAX_MS)
        self._notice_backoff[key] = (self._now() + delay, delay)
        if first["tries"] + 1 >= NOTICE_TRIES:
            self._drop_notices(key, batch)
        else:
            self._save_owed(key, {n: {**entry, "tries": entry["tries"] + 1} if n in batch else entry for n, entry in owed.items()})

    def _tell(self, label: str, sender_id: str, entries: list[dict[str, Any]], *, retry: bool) -> bool:
        text = "\n".join(_notice_line(entry) for entry in entries)
        # The id is the same on every retry, so the other machine stores one copy of a notice whose reply was lost.
        notice_id = "m-" + hashlib.sha256(f"{sender_id}\n{text}".encode()).hexdigest()[:16]
        try:
            reply = self._transport.request(
                label,
                "send",
                {"to": sender_id, "text": text, "replyTo": entries[0]["id"]},
                request_id=notice_id,
                notice=True,
                retry=retry,
            )
        except Exception as e:  # noqa: BLE001 - any failure is one failed try
            self._log(f"rex link: cannot send the notice to {label}: {type(e).__name__}")
            return False
        if reply.get("ok") is not True:
            self._log(f"rex link: {label} refused a notice")
            return False
        return True

    def _drop_notices(self, key: str, names: list[str]) -> None:
        owed = self._owed_for(key)
        for name in names:
            self._log(f"rex link: dropping the notice for {name} from {key}")
            try:
                self._audit.write(AuditRecord(rexlink.peer_id(key), owed[name]["id"], "send", REFUSED, "failed", "notice-dropped", None))
            except AuditError as e:
                self._log(f"rex link: {e}")
        self._save_owed(key, {n: entry for n, entry in owed.items() if n not in names})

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
    loop = PullLoop(transport_for(home), lambda: configured_hosts(home), dispatch, log)

    def run() -> None:
        while not stop.wait(TICK_S):
            try:
                loop.tick()
            except Exception as e:  # noqa: BLE001 - the loop outlives one failed pull
                log(f"rex link: pull failed: {type(e).__name__}: {error_text(e)}")

    thread = threading.Thread(target=run, name="agent-tabs-rex-pull", daemon=True)
    thread.start()
    return thread
