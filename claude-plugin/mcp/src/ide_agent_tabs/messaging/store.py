from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from collections.abc import Collection, Sequence
from typing import Any, Callable

from ..clock import iso, now_ms, parse_iso
from ..jsjson import stringify, utf16_len, well_formed
from .db import (
    CLEAN_DEADLINE_MS,
    TOOL_DEADLINE_MS,
    Db,
    MailError,
    StoreBusyError,
    ensure_healthy,
    is_constraint,
    is_full,
    query,
    same_file,
    tx,
)
from .sessions import is_session_id

MAX_TEXT_CHARS = 32_000
MAX_SENT_PER_MINUTE = 20
MAX_UNREAD = 50
MAX_READ_CHARS = 40_000
MAX_SENDERS = 20
KEEP_MS = 7 * 24 * 60 * 60 * 1000
DEDUPE_MS = 60_000
CLAIM_TIMEOUT_MS = 2 * 60_000
# A tool read is acknowledged by the session's next Agent Tabs tool call or its PostToolUse hook; this only bounds how
# long a result that never arrived stays hidden, and a session without hooks that works on what it read can be quiet for a while.
TOOL_CLAIM_TIMEOUT_MS = 10 * 60_000
RECHECK_MS = 10_000
_MINUTE_MS = 60_000
_CLOCK_SLACK_MS = 60_000
_CLEAN_BATCH = 500
MESSAGE_ID = re.compile(r"m-[0-9a-f]{16}")
_CLAIM_ID = re.compile(r"c-[0-9a-f]{16}")
_TOOL_CLAIM_ID = re.compile(r"t-[0-9a-f]{16}")

_COLUMNS = (
    "seq, id, route, owner, direction, from_id, from_name, from_agent, from_path, to_id, to_name, to_agent, to_path, "
    "text, reply_to, sent_at, delivery, state"
)
_STALE = "(state_ms <= CASE WHEN claim GLOB 't-*' THEN ? ELSE ? END OR state_ms > ?)"
_PENDING = f"(state = 'unread' OR (state = 'held' AND {_STALE}))"

Message = dict[str, Any]


def new_message_id() -> str:
    return f"m-{os.urandom(8).hex()}"


def _new_claim_id(prefix: str = "c") -> str:
    return f"{prefix}-{os.urandom(8).hex()}"


def check_message_id(value: str, field: str) -> None:
    if MESSAGE_ID.fullmatch(value) is None:
        raise MailError(f"{field} must be a message id such as m-0123456789abcdef")


def send_digest(to: str, text: str, reply_to: str | None = None) -> str:
    import hashlib

    payload = stringify([to, "" if reply_to is None else reply_to, text])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _bind(value: object) -> object:
    return well_formed(value) if isinstance(value, str) else value


def _pending_args(now: float) -> list[float]:
    return [now - TOOL_CLAIM_TIMEOUT_MS, now - CLAIM_TIMEOUT_MS, now + _CLOCK_SLACK_MS]


def _now(now: float | None) -> int:
    return now_ms() if now is None else int(now)


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _to_message(r: sqlite3.Row) -> Message:
    message: Message = {
        "id": str(r["id"]),
        "from": {"id": str(r["from_id"]), "agent": _str(r["from_agent"]) or "", "path": _str(r["from_path"]) or ""},
        "to": str(r["to_id"]),
        "text": str(r["text"]),
    }
    reply_to = _str(r["reply_to"])
    if reply_to is not None:
        message["replyTo"] = reply_to
    message["sentAt"] = str(r["sent_at"])
    return message


def _party(r: sqlite3.Row, side: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in ("id", "name", "agent", "path"):
        value = _str(r[f"{side}_{key}"])
        if value is not None:
            out[key] = value
    return out


def _to_stored(r: sqlite3.Row) -> Message:
    out: Message = {"id": str(r["id"]), "route": r["route"]}
    for key in ("owner", "direction"):
        if isinstance(r[key], str):
            out[key] = r[key]
    out["from"] = _party(r, "from")
    out["to"] = _party(r, "to")
    out["text"] = str(r["text"])
    if isinstance(r["reply_to"], str):
        out["replyTo"] = r["reply_to"]
    out["sentAt"] = str(r["sent_at"])
    for key in ("delivery", "state"):
        if isinstance(r[key], str):
            out[key] = r[key]
    return out


def _count(db: Db, text: str, *args: object) -> int:
    row = db.one(text, *[_bind(a) for a in args])
    return int(row["n"]) if row is not None else 0


class MailboxFullError(MailError):
    pass


def _insert_checked(
    db: Db,
    out: Message,
    message_id: str,
    digest: str,
    now: int,
    delivery: str | None,
    limit_sender: bool = True,
    given: bool = False,
) -> Message:
    sender = out["from"]
    if given:
        held = db.one("SELECT from_id, digest FROM messages WHERE route = 'agent-tabs' AND id = ?", _bind(message_id))
        if held is not None:
            if held["from_id"] == sender["id"] and held["digest"] == digest:
                return {"id": message_id, "duplicate": True}
            raise MailError(f"message id {message_id} is already used by a different message")
    # A kept id is matched by id above; a repeated text must not hand back an earlier id, or the sender's reply never matches.
    dup = (
        None
        if given
        else db.one(
            "SELECT id FROM messages WHERE route = 'agent-tabs' AND from_id = ? AND to_id = ? AND digest = ? AND sent_ms > ? "
            "ORDER BY seq DESC LIMIT 1",
            _bind(sender["id"]),
            _bind(out["to"]),
            digest,
            now - DEDUPE_MS,
        )
    )
    if dup is not None:
        return {"id": str(dup["id"]), "duplicate": True}
    sent_last_minute = (
        _count(
            db,
            "SELECT count(*) AS n FROM messages WHERE route = 'agent-tabs' AND from_id = ? AND sent_ms > ?",
            sender["id"],
            now - _MINUTE_MS,
        )
        if limit_sender
        else 0
    )
    if sent_last_minute >= MAX_SENT_PER_MINUTE:
        raise MailError(f"this session sent {MAX_SENT_PER_MINUTE} messages in the last minute; wait before sending more")
    unread = _count(db, "SELECT count(*) AS n FROM messages WHERE route = 'agent-tabs' AND to_id = ? AND state = 'unread'", out["to"])
    if unread >= MAX_UNREAD:
        raise MailboxFullError(f"session {out['to']} already has {MAX_UNREAD} unread messages; wait until it reads them")
    db.run(
        "INSERT INTO messages (id, route, from_id, from_name, from_agent, from_path, to_id, to_name, text, reply_to, sent_at, sent_ms, "
        "digest, delivery, state, state_ms) VALUES (?, 'agent-tabs', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unread', ?)",
        *[
            _bind(v)
            for v in (
                message_id,
                sender["id"],
                sender.get("name"),
                sender["agent"],
                sender["path"],
                out["to"],
                out.get("toName"),
                out["text"],
                out.get("replyTo"),
                iso(now),
                now,
                digest,
                delivery,
                now,
            )
        ],
    )
    return {"id": message_id}


def send_message(
    home: str,
    out: Message,
    now: float | None = None,
    delivery: str | None = None,
    limit_sender: bool = True,
    message_id: str | None = None,
) -> Message:
    if utf16_len(out["text"]) > MAX_TEXT_CHARS:
        raise MailError(f"text exceeds {MAX_TEXT_CHARS} characters")
    if not is_session_id(out["to"]):
        raise MailError(f"not a session id: {out['to']}")
    if message_id is not None and MESSAGE_ID.fullmatch(message_id) is None:
        raise MailError(f"not a message id: {message_id}")
    at = _now(now)
    digest = send_digest(out["to"], out["text"], out.get("replyTo"))
    attempt = 0
    while True:
        chosen = message_id if message_id is not None else new_message_id()
        try:
            sent = tx(
                home,
                lambda db, chosen=chosen: _insert_checked(db, out, chosen, digest, at, delivery, limit_sender, message_id is not None),
                label="send",
            )
        except sqlite3.Error as e:
            if is_constraint(e) and attempt == 0 and message_id is None:
                attempt += 1
                continue
            if is_full(e):
                raise MailError("the disk is full; the message was not sent") from e
            raise
        if not sent.get("duplicate"):
            from .wake import notify_local

            notify_local(home, out["to"])
        return sent


def set_delivery(home: str, message_id: str, delivery: str) -> None:
    query(
        home,
        lambda db: db.run("UPDATE messages SET delivery = ? WHERE route = 'agent-tabs' AND id = ?", _bind(delivery), _bind(message_id)),
    )


def _return_stale(db: Db, session_id: str, now: int) -> None:
    db.run(
        "UPDATE messages SET state = 'unread', claim = NULL, state_ms = ? WHERE route = 'agent-tabs' AND to_id = ? AND state = 'held' "
        f"AND {_STALE}",
        now,
        _bind(session_id),
        *_pending_args(now),
    )


def _filtered(where: list[str], args: list[object], flt: dict[str, str] | None) -> None:
    flt = flt or {}
    if flt.get("from") is not None:
        where.append("from_id = ?")
        args.append(_bind(flt["from"]))
    if flt.get("replyTo") is not None:
        where.append("reply_to = ?")
        args.append(_bind(flt["replyTo"]))


def _unread_rows(db: Db, session_id: str, flt: dict[str, str] | None) -> list[sqlite3.Row]:
    where = ["route = 'agent-tabs'", "to_id = ?", "state = 'unread'"]
    args: list[object] = [_bind(session_id)]
    _filtered(where, args, flt)
    return db.all(f"SELECT {_COLUMNS} FROM messages WHERE {' AND '.join(where)} ORDER BY seq", *args)


def _pick(rows: Sequence[sqlite3.Row], count: float, chars: float) -> tuple[list[sqlite3.Row], int]:
    picked: list[sqlite3.Row] = []
    size = 0
    for index, row in enumerate(rows):
        length = utf16_len(str(row["text"]))
        if len(picked) >= count or (picked and size + length > chars):
            return picked, len(rows) - index
        size += length
        picked.append(row)
    return picked, 0


def _claim_rows(db: Db, session_id: str, flt: dict[str, str] | None, count: float, chars: float, at: int, prefix: str) -> Message:
    _return_stale(db, session_id, at)
    picked, remaining = _pick(_unread_rows(db, session_id, flt), count, chars)
    messages = [_to_message(r) for r in picked]
    claim = _new_claim_id(prefix) if picked else None
    for row in picked:
        db.run("UPDATE messages SET state = 'held', claim = ?, state_ms = ? WHERE seq = ? AND state = 'unread'", claim, at, row["seq"])
    return {"claim": claim, "messages": messages, "ids": [m["id"] for m in messages], "remaining": remaining, "unreadable": 0}


# A read tool claims what it returns; the session's next tool call settles the claim (settle_read_claims).
def take_batch(
    home: str,
    session_id: str,
    flt: dict[str, str] | None = None,
    count: float = float("inf"),
    chars: float = float("inf"),
    now: float | None = None,
) -> Message:
    at = _now(now)
    return tx(home, lambda db: _claim_rows(db, session_id, flt, count, chars, at, "t"), label="read")


def claim_batch(home: str, session_id: str, count: float, chars: float = MAX_READ_CHARS, now: float | None = None) -> Message:
    at = _now(now)
    return tx(home, lambda db: _claim_rows(db, session_id, None, count, chars, at, "c"), label="claim")


def settle_read_claims(
    home: str,
    session_id: str,
    claims: Collection[str] | None,
    op: str = "ack",
    now: float | None = None,
    deadline_ms: float = TOOL_DEADLINE_MS,
) -> int:
    where = ["route = 'agent-tabs'", "to_id = ?", "state = 'held'"]
    args: list[object] = [_bind(session_id)]
    if claims is None:
        where.append("claim GLOB 't-*'")
    else:
        valid = [c for c in claims if _TOOL_CLAIM_ID.fullmatch(c) is not None]
        if not valid:
            return 0
        where.append(f"claim IN ({', '.join('?' for _ in valid)})")
        args.extend(valid)
    at = _now(now)
    return tx(
        home,
        lambda db: db.run(
            f"UPDATE messages SET state = ?, claim = NULL, state_ms = ? WHERE {' AND '.join(where)}",
            "read" if op == "ack" else "unread",
            at,
            *args,
        ),
        deadline_ms,
        op,
    )


def settle_claim(home: str, session_id: str, claim: str, op: str, now: float | None = None) -> int:
    if _CLAIM_ID.fullmatch(claim) is None:
        return 0
    at = _now(now)
    return tx(
        home,
        lambda db: db.run(
            "UPDATE messages SET state = ?, claim = NULL, state_ms = ? WHERE route = 'agent-tabs' AND to_id = ? AND claim = ? AND state = 'held'",
            "read" if op == "ack" else "unread",
            at,
            _bind(session_id),
            claim,
        ),
        label=op,
    )


def peek_unread(home: str, session_id: str, now: float | None = None, deadline_ms: float = TOOL_DEADLINE_MS) -> list[Message]:
    at = _now(now)
    return query(
        home,
        lambda db: [
            _to_message(r)
            for r in db.all(
                f"SELECT {_COLUMNS} FROM messages WHERE route = 'agent-tabs' AND to_id = ? AND {_PENDING} ORDER BY seq",
                _bind(session_id),
                *_pending_args(at),
            )
        ],
        deadline_ms,
    )


def has_unread(home: str, session_id: str, flt: dict[str, str] | None = None, now: float | None = None) -> bool:
    at = _now(now)
    where = ["route = 'agent-tabs'", "to_id = ?", _PENDING]
    args: list[object] = [_bind(session_id), *_pending_args(at)]
    _filtered(where, args, flt)

    def work(db: Db) -> bool:
        row = db.one(f"SELECT EXISTS (SELECT 1 FROM messages WHERE {' AND '.join(where)}) AS hit", *args)
        return row is not None and row["hit"] == 1

    return query(home, work)


def unread_summary(home: str, session_id: str, now: float | None = None) -> dict[str, Any]:
    at = _now(now)

    def work(db: Db) -> dict[str, Any]:
        n = _count(
            db,
            f"SELECT count(*) AS n FROM messages WHERE route = 'agent-tabs' AND to_id = ? AND {_PENDING}",
            session_id,
            *_pending_args(at),
        )
        rows = (
            db.all(
                f"SELECT from_id, max(from_name) AS from_name FROM messages WHERE route = 'agent-tabs' AND to_id = ? AND {_PENDING} "
                "GROUP BY from_id ORDER BY max(seq) DESC LIMIT ?",
                _bind(session_id),
                *_pending_args(at),
                MAX_SENDERS,
            )
            if n
            else []
        )
        senders = [str(r["from_id"]) for r in rows]
        names = {str(r["from_id"]): r["from_name"] for r in rows if isinstance(r["from_name"], str)}
        newest = (
            db.one(
                f"SELECT id FROM messages WHERE route = 'agent-tabs' AND to_id = ? AND {_PENDING} ORDER BY seq DESC LIMIT 1",
                _bind(session_id),
                *_pending_args(at),
            )
            if n
            else None
        )
        return {
            "count": n,
            "senders": senders,
            **({"names": names} if names else {}),
            **({"newest": str(newest["id"])} if newest is not None else {}),
        }

    return query(home, work)


def holds_remote_message(home: str, message_id: str, to: str, text: str) -> bool:
    return (
        query(
            home,
            lambda db: db.one(
                "SELECT 1 AS found FROM messages WHERE route = 'agent-tabs' AND id = ? AND from_agent = 'remote' AND to_id = ? AND text = ?",
                _bind(message_id),
                _bind(to),
                _bind(text),
            ),
        )
        is not None
    )


def mail_to(home: str, session_id: str) -> list[Message]:
    return query(
        home,
        lambda db: [
            _to_message(r)
            for r in db.all(
                f"SELECT {_COLUMNS} FROM messages WHERE route = 'agent-tabs' AND to_id = ? ORDER BY seq",
                _bind(session_id),
            )
        ],
    )


def log_native(home: str, record: Message) -> None:
    if utf16_len(record["text"]) > MAX_TEXT_CHARS:
        raise MailError(f"text exceeds {MAX_TEXT_CHARS} characters")
    at = parse_iso(record["sentAt"])
    sender = record.get("from") or {}
    receiver = record.get("to") or {}
    values = (
        record["id"],
        record["owner"],
        record["direction"],
        sender.get("id"),
        sender.get("name"),
        sender.get("agent"),
        sender.get("path"),
        receiver.get("id"),
        receiver.get("name"),
        receiver.get("agent"),
        receiver.get("path"),
        record["text"],
        record["sentAt"],
        at if at is not None else now_ms(),
        record.get("delivery"),
    )
    query(
        home,
        lambda db: db.run(
            "INSERT OR IGNORE INTO messages (id, route, owner, direction, from_id, from_name, from_agent, from_path, to_id, to_name, "
            "to_agent, to_path, text, sent_at, sent_ms, delivery) VALUES (?, 'native', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            *[_bind(v) for v in values],
        ),
    )


# A claim past its timeout is unread again, so a history row shows it as unread before any read hands it back.
def stored_for(home: str, session_id: str | None, names: Sequence[str], now: float | None = None) -> list[Message]:
    at = _now(now)
    columns = f"{_COLUMNS[: -len('state')]}CASE WHEN state = 'held' AND {_STALE} THEN 'unread' ELSE state END AS state"
    marks = ", ".join("?" for _ in names)
    by_name = f" OR from_name IN ({marks}) OR to_name IN ({marks})" if names else ""
    bound = [_bind(n) for n in names]
    sid = _bind(session_id)
    return query(
        home,
        lambda db: [
            _to_stored(r)
            for r in db.all(
                f"SELECT {columns} FROM messages WHERE from_id = ? OR to_id = ? OR owner = ?{by_name} ORDER BY seq",
                *_pending_args(at),
                sid,
                sid,
                sid,
                *bound,
                *bound,
            )
        ],
    )


def wait_for_message(
    home: str,
    session_id: str,
    flt: dict[str, str] | None,
    timeout_ms: float,
    cancel: threading.Event | None = None,
    now: Callable[[], float] | None = None,
    claimed: Callable[[str], None] | None = None,
) -> Message | None:
    clock = now or now_ms
    deadline = time.monotonic() + timeout_ms / 1000
    woken = threading.Event()
    from .wake import on_wake

    stop = on_wake(home, session_id, woken.set)
    dirty = True
    checked = time.monotonic()
    try:
        while True:
            if dirty:
                dirty = False
                checked = time.monotonic()
                if has_unread(home, session_id, flt, clock()):
                    batch = take_batch(home, session_id, flt, count=1, now=clock())
                    if batch["messages"] and cancel is not None and cancel.is_set():
                        settle_read_claims(home, session_id, [batch["claim"]], "release", clock())
                        return None
                    if batch["messages"]:
                        if claimed is not None:
                            claimed(batch["claim"])
                        return batch["messages"][0]
            left = deadline - time.monotonic()
            if left <= 0 or (cancel is not None and cancel.is_set()):
                return None
            if woken.wait(min(left, 0.1)):
                woken.clear()
                dirty = True
            elif time.monotonic() - checked >= RECHECK_MS / 1000:
                dirty = True
    finally:
        stop()


def _delete_in_batches(home: str, text: str, args: Sequence[object]) -> None:
    while True:
        changes = tx(home, lambda db: db.run(text, *args), CLEAN_DEADLINE_MS)
        if changes < _CLEAN_BATCH:
            return


def clean_store(home: str, live: Collection[str], now: float | None = None) -> None:
    at = _now(now)
    try:
        same_file(home)
        if not ensure_healthy(home, at):
            return
        cutoff = at - KEEP_MS
        _delete_in_batches(
            home,
            "DELETE FROM messages WHERE seq IN (SELECT seq FROM messages WHERE sent_ms < ? AND (route = 'native' OR state = 'read') "
            f"LIMIT {_CLEAN_BATCH})",
            [cutoff],
        )
        boxes = query(
            home,
            lambda db: db.all(
                "SELECT to_id, max(max(sent_ms, coalesce(state_ms, 0))) AS newest FROM messages "
                "WHERE route = 'agent-tabs' AND to_id IN (SELECT DISTINCT to_id FROM messages WHERE route = 'agent-tabs' "
                "AND state IN ('unread', 'held')) GROUP BY to_id"
            ),
            CLEAN_DEADLINE_MS,
        )
        for box in boxes:
            to = str(box["to_id"])
            if to in live or int(box["newest"]) >= cutoff:
                continue
            _delete_in_batches(
                home,
                "DELETE FROM messages WHERE seq IN (SELECT seq FROM messages WHERE route = 'agent-tabs' AND to_id = ? "
                f"AND state IN ('unread', 'held') LIMIT {_CLEAN_BATCH})",
                [to],
            )
        query(home, lambda db: db.all("PRAGMA wal_checkpoint(TRUNCATE)"), CLEAN_DEADLINE_MS)
    except StoreBusyError:
        return
