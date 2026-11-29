"""A record of every message the connector sends, so the person can see what Duet told their agents.

Each send is one JSON line in connector/sends.jsonl, written 0600 in the private connector folder, with the whole
text, so nothing can hide past a cut. The file rotates at MAX_LOG_BYTES to sends.1.jsonl, sends.2.jsonl and so on,
and KEPT_LOGS old files are kept, so a burst of sends can't push the earlier history out of reach quickly.
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
from typing import Any, Callable

from ..clock import iso, now_ms
from ..files import ensure_private_dir, replace_retrying
from ..jsjson import stringify

SENDS_FILE = "sends.jsonl"
MAX_LOG_BYTES = 4 * 1024 * 1024
KEPT_LOGS = 9
_MESSAGE_ID = re.compile(r"\bm-[0-9a-f]{16}\b")


def _message_id(result: Any) -> str | None:
    found = _MESSAGE_ID.search(stringify(result)) if result is not None else None
    return found.group(0) if found else None


class SendLog:
    def __init__(self, folder: str, clock: Callable[[], int] = now_ms) -> None:
        self.folder = folder
        self.path = os.path.join(folder, SENDS_FILE)
        self.clock = clock
        self.lock = threading.Lock()

    def record(self, arguments: dict[str, Any], result: Any, error: str | None) -> None:
        text = arguments.get("text")
        text = text if isinstance(text, str) else ""
        entry: dict[str, Any] = {
            "at": iso(self.clock()),
            "to": arguments.get("to") if isinstance(arguments.get("to"), str) else None,
            "chars": len(text),
            "text": text,
        }
        if isinstance(arguments.get("replyTo"), str):
            entry["replyTo"] = arguments["replyTo"]
        if error is not None:
            entry["error"] = error[:500]
        elif isinstance(result, dict) and result.get("isError") is True:
            entry["error"] = "the shared server refused the send"
        else:
            entry["messageId"] = _message_id(result)
        line = (stringify(entry) + "\n").encode("utf-8")
        with self.lock:
            ensure_private_dir(self.folder)
            with contextlib.suppress(OSError):
                if os.path.getsize(self.path) + len(line) > MAX_LOG_BYTES:
                    self._rotate()
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "ab") as f:
                f.write(line)

    def _rotate(self) -> None:
        # sends.jsonl becomes sends.1.jsonl, the old sends.1 becomes sends.2, and the oldest past KEPT_LOGS goes.
        for number in range(KEPT_LOGS - 1, 0, -1):
            older = os.path.join(self.folder, f"sends.{number}.jsonl")
            if os.path.exists(older):
                replace_retrying(older, os.path.join(self.folder, f"sends.{number + 1}.jsonl"))
        replace_retrying(self.path, os.path.join(self.folder, "sends.1.jsonl"))
