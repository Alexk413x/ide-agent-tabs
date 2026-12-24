from __future__ import annotations

import os
import threading
from typing import Any, NamedTuple

from ..files import read_text_if_exists, write_atomically
from . import wire
from .ingress import net_dir
from .store import REPLY_GRANT_TTL_MS

FILE = "via-host.json"
LIMIT = 200
_FIELDS = ("session", "generation", "label", "peer", "remote", "name")

_lock = threading.Lock()


class HostRoute(NamedTuple):
    peer: str
    remote: str


def _path(home: str) -> str:
    return os.path.join(net_dir(home), FILE)


def _load(home: str, now_ms: int) -> list[dict[str, Any]]:
    try:
        text = read_text_if_exists(_path(home))
        value = None if text is None else wire.parse_json(text.encode("utf-8"))
    except (OSError, wire.WireError):
        return []
    return [
        entry  # pyright: ignore[reportUnknownVariableType]
        for entry in (value if isinstance(value, list) else [])  # pyright: ignore[reportUnknownVariableType]
        if isinstance(entry, dict)
        and all(isinstance(entry.get(field), str) for field in _FIELDS)  # pyright: ignore[reportUnknownMemberType]
        and isinstance(entry.get("at"), int)  # pyright: ignore[reportUnknownMemberType]
        and 0 <= now_ms - entry["at"] < REPLY_GRANT_TTL_MS
    ]


def _without(entries: list[dict[str, Any]], session: str, label: str, remote: str) -> list[dict[str, Any]]:
    return [e for e in entries if (e["session"], e["label"], e["remote"]) != (session, label, remote)]


def remember(home: str, session: str, generation: str, label: str, peer: str, remote: str, name: str, now_ms: int) -> None:
    entry = {"session": session, "generation": generation, "label": label, "peer": peer, "remote": remote, "name": name, "at": now_ms}
    with _lock:
        kept = _without(_load(home, now_ms), session, label, remote)
        write_atomically(_path(home), wire.encode([*kept, entry][-LIMIT:]))


def forget(home: str, session: str, label: str, remote: str, now_ms: int) -> None:
    with _lock:
        entries = _load(home, now_ms)
        kept = _without(entries, session, label, remote)
        if len(kept) != len(entries):
            write_atomically(_path(home), wire.encode(kept))


def find(home: str, session: str, generation: str, label: str, named: str, now_ms: int) -> list[HostRoute]:
    mine = [e for e in _load(home, now_ms) if e["session"] == session and e["label"] == label and e["generation"] in ("", generation)]
    matched = [e for e in mine if e["remote"] == named] or [
        e for e in mine if e["name"] and named in (e["name"], wire.escape_display(e["name"]))
    ]
    return [HostRoute(e["peer"], e["remote"]) for e in matched]


def has_label(home: str, label: str, now_ms: int) -> bool:
    return any(e["label"] == label for e in _load(home, now_ms))
