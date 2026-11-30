from __future__ import annotations

import contextlib
import os
import re
from typing import NamedTuple

from ..files import ensure_private_dir, read_text_if_exists, remove_file, write_atomically, write_new_private_file
from ..jsjson import is_number, parse, stringify, trim

SERVICE = "ide-agent-tabs"
DEFAULT_PORT = 47828
SERVER_DIR = "server"
TOKEN_FILE = "token"
PORT_OPTION_ENV = "CLAUDE_PLUGIN_OPTION_SERVER_PORT"
SERVER_LAUNCHER = "shared_server.py"
HEADER_CLIENT = "x-agent-tabs-client"
HEADER_TAB = "x-agent-tabs-tab"
HEADER_AGENT = "x-agent-tabs-agent"
HEADER_PID = "x-agent-tabs-pid"
HEADER_PID_START = "x-agent-tabs-pid-start"
HEADER_CWD = "x-agent-tabs-cwd"
HEADER_CHALLENGE = "x-agent-tabs-challenge"
# The first version whose /health answers a challenge. An older server is trusted only to be asked to stop.
PROOF_SINCE = "0.14.7"
PROOF_DOMAIN = b"agent-tabs health proof 1\0"
CHALLENGE = re.compile("[0-9a-f]{64}")
GENERATED_ID_PREFIX = "s-"
CODEX_ID_PREFIX = "codex-"
TAB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
AGENT_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_PORT = re.compile("[0-9]{1,5}")
_TOKEN = re.compile("[0-9a-f]{64}")
_LOOPBACK_URL = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})(?:[/?#].*)?", re.IGNORECASE | re.DOTALL)


class ServerState(NamedTuple):
    pid: float
    port: int
    version: str
    started_at: str
    shutdown_token: str


def server_dir(home: str) -> str:
    return os.path.join(home, SERVER_DIR)


def token_path(home: str) -> str:
    return os.path.join(server_dir(home), TOKEN_FILE)


def state_path(home: str, port: int) -> str:
    return os.path.join(server_dir(home), f"state-{port}.json")


def parse_port(value: str | None) -> int | None:
    if value is None or not _PORT.fullmatch(trim(value)):
        return None
    port = int(trim(value))
    return port if 0 < port <= 65535 else None


def port_from_url(value: str | None) -> int | None:
    match = _LOOPBACK_URL.fullmatch(value or "")
    return parse_port(match.group(1)) if match else None


def new_token() -> str:
    return os.urandom(32).hex()


# /health answers a client's random challenge with HMAC-SHA256 keyed by the local token over the port, the pid and
# the challenge. Only a process that can read this user's token file can answer, and the answer reveals nothing of
# the token, so a program that takes the port after the server dies can't pass as the server.
def health_proof(token: str, port: int, pid: int, challenge: str) -> str:
    import hashlib
    import hmac

    message = PROOF_DOMAIN + f"{port}\0{pid}\0{challenge}".encode("ascii")
    return hmac.new(token.encode("ascii"), message, hashlib.sha256).hexdigest()


def proof_matches(token: str, port: int, pid: int, challenge: str, proof: str) -> bool:
    import hmac

    if not CHALLENGE.fullmatch(challenge):
        return False
    return hmac.compare_digest(health_proof(token, port, pid, challenge).encode("ascii"), proof.encode("utf-8", "replace"))


def read_token(home: str) -> str | None:
    try:
        text = read_text_if_exists(token_path(home))
    except OSError:
        return None
    if text is None:
        return None
    text = trim(text)
    return text if _TOKEN.fullmatch(text) else None


def read_state(home: str, port: int) -> ServerState | None:
    try:
        data = parse(read_text_if_exists(state_path(home, port)) or "")
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    token = data.get("shutdownToken")
    version = data.get("version")
    if not isinstance(pid, (int, float)) or isinstance(pid, bool) or not is_number(data.get("port")) or data.get("port") != port:
        return None
    if not isinstance(token, str) or not isinstance(version, str):
        return None
    started = data.get("startedAt")
    return ServerState(pid, port, version, "" if started is None else str(started), token)


def ensure_token(home: str) -> str:
    known = read_token(home)
    if known is not None:
        return known
    ensure_private_dir(server_dir(home))
    with contextlib.suppress(FileExistsError):
        write_new_private_file(token_path(home), new_token())
    token = read_token(home)
    if token is None:
        raise RuntimeError(f"{token_path(home)} holds no valid token; delete it and start again")
    return token


def write_state(home: str, state: ServerState) -> None:
    body = {
        "pid": state.pid,
        "port": state.port,
        "version": state.version,
        "startedAt": state.started_at,
        "shutdownToken": state.shutdown_token,
    }
    write_atomically(state_path(home, state.port), stringify(body, 2) + "\n")


def remove_state(home: str, port: int, pid: int) -> None:
    state = read_state(home, port)
    if state is not None and state.pid == pid:
        with contextlib.suppress(OSError):
            remove_file(state_path(home, port))
