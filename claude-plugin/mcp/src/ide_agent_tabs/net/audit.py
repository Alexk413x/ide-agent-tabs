from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..clock import iso
from ..files import file_lock, replace_retrying
from .private_files import PrivateFileError, check_private, ensure_private_dir, make_private_file

AUDIT_FILE = "audit.jsonl"
LISTINGS_FILE = "audit-listings.jsonl"
MAX_BYTES = 5 * 1024 * 1024
ADMITTED = "admitted"
REFUSED = "refused"


class AuditError(Exception):
    pass


@dataclass(frozen=True)
class AuditRecord:
    peer: str
    request_id: str | None
    op: str | None
    decision: str
    outcome: str
    reason: str
    generation: int | None
    tab: str | None = None


def audit_path(home: str) -> str:
    return os.path.join(home, "net", AUDIT_FILE)


def _is_listing(record: AuditRecord) -> bool:
    return record.op == "inventory" and record.decision == ADMITTED and record.outcome == "completed"


class Audit:
    def __init__(self, home: str, now_ms: Callable[[], int], max_bytes: int = MAX_BYTES) -> None:
        self._path = audit_path(home)
        self._listings = os.path.join(os.path.dirname(self._path), LISTINGS_FILE)
        self._now_ms = now_ms
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._folder_ready = False

    def _ready(self) -> None:
        if not self._folder_ready:
            ensure_private_dir(Path(os.path.dirname(self._path)))
            self._folder_ready = True

    def _open(self, path: str) -> int:
        created = not os.path.exists(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
        if created:
            try:
                make_private_file(Path(path))
            except BaseException:
                os.close(fd)
                raise
        elif check_private(Path(path)):
            os.close(fd)
            raise PrivateFileError(f"{path} is not private")
        return fd

    def check(self) -> None:
        with self._lock:
            try:
                self._ready()
                os.close(self._open(self._path))
            except OSError as e:
                raise AuditError(f"the audit log can't be written: {e}") from e

    def _rotate(self, path: str, incoming: int) -> None:
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        if size > 0 and size + incoming > self._max_bytes:
            replace_retrying(path, f"{path}.1")

    def write(self, record: AuditRecord) -> None:
        line = json.dumps(
            {
                "time": iso(self._now_ms()),
                "peer": record.peer,
                "id": record.request_id,
                "op": record.op,
                "decision": record.decision,
                "outcome": record.outcome,
                "reason": record.reason,
                "generation": record.generation,
                "tab": record.tab,
            },
            separators=(",", ":"),
        )
        data = (line + "\n").encode("utf-8")
        path = self._listings if _is_listing(record) else self._path
        with self._lock:
            try:
                self._ready()
                with file_lock(path):
                    self._rotate(path, len(data))
                    fd = self._open(path)
                    with os.fdopen(fd, "ab") as f:
                        f.write(data)
            except OSError as e:
                raise AuditError(f"the audit log can't be written: {e}") from e
