from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable, Sequence
from typing import NamedTuple

from ..clock import now_ms as current_ms
from ..messaging.sessions import SESSIONS_DIR, Presence, is_session_id, read_presence
from ..shared.ancestry import MAX_DEPTH, START_SLACK_MS, Lookup, process_lookup
from .store import NetStore, NetStoreError, db_path

REMOTE_REPLY_REFUSAL = "refused: a peer machine started this session, so it can message only sessions on that machine"
REMOTE_ORIGIN_REFUSAL = "refused: a peer machine started this session, and a session a peer started can't use this tool"
CACHE_MS = 10_000
MAX_CACHED = 512


class Caller(NamedTuple):
    session: str
    path: str
    tab: str | None = None
    pid: int | None = None
    pid_start: int | None = None
    # The process the operating system says holds the client end of the caller's connection to the shared server,
    # when it could be found. The other fields come from what the client sent, which any local process can write.
    socket_pid: int | None = None


def _canonical(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _within(folder: str, path: str) -> bool:
    try:
        return os.path.commonpath([folder, path]) == folder
    except ValueError:
        return False


def _started_close(recorded: int | None, found: float) -> bool:
    return recorded is None or abs(found - recorded) <= START_SLACK_MS


class OriginChecker:
    def __init__(
        self,
        home: str,
        now: Callable[[], int] = current_ms,
        open_store: Callable[[str], NetStore] = NetStore,
        lookup: Callable[[], Lookup] = process_lookup,
    ) -> None:
        self.home = home
        self._now = now
        self._open_store = open_store
        self._lookup = lookup
        self._lock = threading.Lock()
        self._store: NetStore | None = None
        self._cache: dict[tuple[str, int | None], int] = {}

    def close(self) -> None:
        with self._lock:
            store, self._store = self._store, None
            self._cache.clear()
        if store is not None:
            store.close()

    def _db(self) -> NetStore:
        with self._lock:
            if self._store is None:
                self._store = self._open_store(self.home)
            return self._store

    def _launched_by_peer(self, store: NetStore, tab: str) -> bool:
        return is_session_id(tab) and (store.remote_tab_peer(tab) is not None or store.opened_by(tab) is not None)

    def _in_launching_folder(self, store: NetStore, caller: Caller) -> bool:
        if not caller.path:
            return False
        path = _canonical(caller.path)
        return any(_within(_canonical(launch.folder), path) for launch in store.inflight_launches(self._now()))

    def _presences(self) -> list[Presence]:
        folder = os.path.join(self.home, SESSIONS_DIR)
        try:
            names = [n[:-5] for n in os.listdir(folder) if n.endswith(".json")]
        except OSError:
            return []
        found = (read_presence(self.home, name) for name in names)
        return [p for p in found if p is not None]

    # The ancestry of the pid the caller named and of the process that holds its connection, together: a session
    # counts as started by a peer when either descends from a tab a peer opened.
    def _chain(self, caller: Caller) -> dict[int, float]:
        return self._chain_of([pid for pid in (caller.pid, caller.socket_pid) if pid is not None])

    def _chain_of(self, starts: list[int]) -> dict[int, float]:
        if not starts:
            return {}
        lookup = self._lookup()
        chain: dict[int, float] = {}
        for start in starts:
            pid = start
            for _ in range(MAX_DEPTH):
                if pid in chain:
                    break
                info = lookup(pid)
                if info is None:
                    break
                chain[pid] = info.start_ms
                pid = info.ppid
        return chain

    def _ancestor_tabs(self, caller: Caller) -> list[str]:
        return self._tabs_in(self._chain(caller), caller.session)

    def _tabs_in(self, chain: dict[int, float], skip: str | None) -> list[str]:
        if not chain:
            return []
        tabs: list[str] = []
        for p in self._presences():
            if p["id"] == skip:
                continue
            for pid_key, start_key in (("pid", "pidStart"), ("agentPid", "agentPidStart")):
                pid = p.get(pid_key)
                if pid in chain and _started_close(p.get(start_key), chain[pid]):
                    tabs.append(p["id"])
        return tabs

    def _compute(self, caller: Caller) -> bool:
        store = self._db()
        own = [t for t in (caller.session, caller.tab) if t is not None]
        if any(self._launched_by_peer(store, tab) for tab in own):
            return True
        if any(self._launched_by_peer(store, tab) for tab in self._ancestor_tabs(caller)):
            return True
        return self._in_launching_folder(store, caller)

    def _openers(self, store: NetStore, tabs: Sequence[str | None]) -> list[str]:
        found: list[str] = []
        for tab in tabs:
            peer = (store.remote_tab_peer(tab) or store.opened_by(tab)) if tab is not None and is_session_id(tab) else None
            if peer is not None and peer not in found:
                found.append(peer)
        return found

    # The headers name the opener unless the process that holds the connection descends from a tab a peer opened; then
    # that tab names it, and headers that name another opener leave none.
    def opener(self, caller: Caller) -> str | None:
        try:
            claimed_chain = self._chain_of([] if caller.pid is None else [caller.pid])
            owned_chain = self._chain_of([] if caller.socket_pid is None else [caller.socket_pid])
            store = self._db()
            claimed = self._openers(store, [caller.session, caller.tab, *self._tabs_in(claimed_chain, caller.session)])
            owned = self._openers(store, self._tabs_in(owned_chain, None))
        except (NetStoreError, sqlite3.Error, OSError):
            return None
        if not owned:
            return claimed[0] if claimed else None
        return owned[0] if len(owned) == 1 and claimed in ([], owned) else None

    # False only when no peer has started a tab here, so no caller can be remote. A store that can't be read
    # counts as having records, which leaves the decision to the full check.
    def has_launch_records(self) -> bool:
        if not os.path.exists(db_path(self.home)):
            return False
        try:
            return self._db().has_peer_launches()
        except (NetStoreError, sqlite3.Error, OSError):
            return True

    def is_remote(self, caller: Caller) -> bool:
        if not os.path.exists(db_path(self.home)):
            return False
        now = self._now()
        key = (caller.session, caller.socket_pid)
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None and 0 <= now - hit < CACHE_MS:
            return True
        try:
            remote = self._compute(caller)
        except (NetStoreError, sqlite3.Error, OSError):
            # Provenance that can't be read is unknown, and unknown counts as remote.
            return True
        if remote:
            with self._lock:
                if len(self._cache) >= MAX_CACHED:
                    self._cache.clear()
                self._cache[key] = now
        return remote
