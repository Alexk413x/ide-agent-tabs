from __future__ import annotations

import os
import re
import secrets
import socket
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..files import read_text_if_exists, write_atomically, write_new_private_file
from ..profiles import rex_host_name
from . import wire
from .private_files import ensure_private_dir

PREFIX = "rex"
REMOTE_PREFIX = ".ide-agent-tabs/rex"
PEER_PREFIX = "rex:"
VERSION = 1
ID_FILE = "id"
MAX_NAME_CHARS = 32
FALLBACK_NAME = "rex-peer"
SERVICE_OPS = ("open", "close", "send", "inventory")

QUEUE_KEPT_MS = 24 * 3_600_000
SENDER_ID = re.compile(r"[0-9a-f]{32}")
SENDER_NAME = re.compile(r"[a-z0-9-]{1,32}")
REQUEST_FILE = re.compile(rf"(?P<id>{wire.REQUEST_ID.pattern})\.json")
MESSAGE_FILE = re.compile(rf"[0-9]{{13}}-{wire.REQUEST_ID.pattern}\.json")


class RexLinkError(Exception):
    pass


def _fail(reason: str) -> RexLinkError:
    return RexLinkError(reason)


def normalize_name(text: str) -> str:
    return rex_host_name(text)[:MAX_NAME_CHARS].strip("-") or FALLBACK_NAME


def own_name() -> str:
    return normalize_name(socket.gethostname())


def _stored_id(path: str) -> str | None:
    text = (read_text_if_exists(path) or "").strip()
    return text if SENDER_ID.fullmatch(text) else None


def own_id(home: str) -> str:
    folder = os.path.join(home, PREFIX)
    path = os.path.join(folder, ID_FILE)
    found = _stored_id(path)
    if found is not None:
        return found
    ensure_private_dir(Path(folder))
    created = secrets.token_hex(16)
    try:
        if os.path.exists(path):
            write_atomically(path, created)
        else:
            write_new_private_file(path, created)
    except FileExistsError:
        raced = _stored_id(path)
        if raced is None:
            raise
        return raced
    return created


def peer_id(key: str) -> str:
    return PEER_PREFIX + key


def is_rex_peer(peer: str) -> bool:
    return peer.startswith(PEER_PREFIX) and len(peer) > len(PEER_PREFIX)


def is_pulled_host(peer: str) -> bool:
    # A host that pushes to the inbox is named by a 32-digit id; one that this machine pulls from, by its name.
    return is_rex_peer(peer) and SENDER_ID.fullmatch(peer_key(peer)) is None


def peer_key(peer: str) -> str:
    if not is_rex_peer(peer):
        raise _fail("not a Rex peer")
    return peer[len(PEER_PREFIX) :]


def _check_id(value: object) -> str:
    if not isinstance(value, str) or SENDER_ID.fullmatch(value) is None:
        raise _fail("the sender id must be 32 lowercase hex characters")
    return value


def _check_name(value: object) -> str:
    if not isinstance(value, str) or SENDER_NAME.fullmatch(value) is None:
        raise _fail("the sender name must be 1 to 32 characters of a-z, 0-9 and -")
    return value


def _service_request(request: object) -> dict[str, Any]:
    try:
        parsed = wire.parse_request(request)
    except wire.WireError as error:
        raise _fail(f"the request is not a valid peer request: {error}") from error
    if parsed.op not in SERVICE_OPS:
        raise _fail(f"the operation {parsed.op} is not carried over a Rex link")
    assert isinstance(request, dict)
    return dict(request)  # pyright: ignore[reportUnknownArgumentType]


def _dump(envelope: Mapping[str, Any]) -> str:
    try:
        data = wire.encode(envelope)
    except (TypeError, ValueError) as error:
        raise _fail(f"the file content is not JSON: {error}") from error
    if len(data) > wire.MAX_FRAME:
        raise _fail("the file is larger than the frame limit")
    return data.decode("utf-8")


def _load(text: str, keys: Sequence[str]) -> dict[str, Any]:
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise _fail("the file is not valid UTF-8") from error
    if len(data) > wire.MAX_FRAME:
        raise _fail("the file is larger than the frame limit")
    try:
        value = wire.parse_json(data)
    except wire.WireError as error:
        raise _fail(str(error)) from error
    if not isinstance(value, dict):
        raise _fail("the file does not hold an object")
    envelope = dict(value)  # pyright: ignore[reportUnknownArgumentType]
    version = envelope.get("v")
    if isinstance(version, bool) or version != VERSION:
        raise _fail("unsupported Rex link version")
    if set(envelope) != {"v", *keys}:
        raise _fail("the file has missing or unknown keys")
    return envelope


def encode_request(sender_id: str, sender_name: str, request: Mapping[str, Any]) -> str:
    return _dump(
        {
            "v": VERSION,
            "from": {"id": _check_id(sender_id), "name": _check_name(sender_name)},
            "request": _service_request(dict(request)),
        }
    )


def decode_request(text: str) -> tuple[str, str, dict[str, Any]]:
    envelope = _load(text, ("from", "request"))
    sender = envelope["from"]
    if not isinstance(sender, dict) or set(sender) != {"id", "name"}:  # pyright: ignore[reportUnknownArgumentType]
        raise _fail("the sender must hold exactly an id and a name")
    return _check_id(sender["id"]), _check_name(sender["name"]), _service_request(envelope["request"])  # pyright: ignore[reportUnknownArgumentType]


def encode_reply(reply: Mapping[str, Any]) -> str:
    value = dict(reply)
    try:
        wire.parse_reply(value)
    except wire.WireError as error:
        raise _fail(f"the reply is not a valid peer reply: {error}") from error
    return _dump({"v": VERSION, "reply": value})


def decode_reply(text: str) -> dict[str, Any]:
    envelope = _load(text, ("reply",))
    reply = envelope["reply"]
    try:
        wire.parse_reply(reply)
    except wire.WireError as error:
        raise _fail(f"the reply is not a valid peer reply: {error}") from error
    assert isinstance(reply, dict)
    return dict(reply)  # pyright: ignore[reportUnknownArgumentType]


def _send_request(request: object) -> dict[str, Any]:
    checked = _service_request(request)
    if checked["op"] != "send":
        raise _fail("a message must be a send request")
    return checked


def encode_message(request: Mapping[str, Any]) -> str:
    return _dump({"v": VERSION, "request": _send_request(dict(request))})


def decode_message(text: str) -> dict[str, Any]:
    return _send_request(_load(text, ("request",))["request"])


def _message_names(value: object) -> list[str]:
    if not isinstance(value, list):
        raise _fail("the names must be a list")
    names: list[str] = []
    for item in value:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, str) or MESSAGE_FILE.fullmatch(item) is None:
            raise _fail("a name does not match the message file pattern")
        names.append(item)
    return names


def encode_ack(names: Sequence[str]) -> str:
    return _dump({"v": VERSION, "got": _message_names(list(names))})


def decode_ack(text: str) -> list[str]:
    return _message_names(_load(text, ("got",))["got"])


def message_name(now_ms: int, request_id: str) -> str:
    if isinstance(now_ms, bool) or not 0 <= now_ms < 10**13:
        raise _fail("the time must fit 13 digits")
    if wire.REQUEST_ID.fullmatch(request_id) is None:
        raise _fail("the request id is malformed")
    return f"{now_ms:013d}-{request_id}.json"
