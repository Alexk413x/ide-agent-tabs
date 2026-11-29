"""Forward the connector's tool calls to this machine's shared server as one fixed caller.

The shared server keys a caller without a process id on its client id, so every call from the connector binds the
same session, with the same id, mailbox and reply grants. Sends from it carry that session as `from`, so a session
on another machine can answer it.

That session names its agent `duet` and works in its own folder, `connector/workspace` under the Agent Tabs home,
so a recipient never takes it for a Claude Code session in the person's home folder. The outbound checks treat that
folder as an outbound folder, so the connector sees and messages the sessions on every machine of the hub.
"""

from __future__ import annotations

import http.client
from typing import Any, Callable
from urllib.parse import quote

from ..files import ensure_private_dir
from ..jsjson import parse, stringify
from ..shared.client import probe, verified_state
from ..shared.state import HEADER_AGENT, HEADER_CLIENT, HEADER_CWD, read_token
from .oauth import connector_workspace

CONNECTOR_CLIENT = "claude-duet-connector"
CONNECTOR_AGENT = "duet"
# Not "claude": the shared server takes an agent from the User-Agent product, and this caller is no Claude Code session.
USER_AGENT = "duet-connector/1"
CLASSIC_PROTOCOL = "2025-11-25"
# claude.ai gives a tool call 240 s, so a wait ends well before that and its answer still arrives.
WAIT_CAP_S = 200
CALL_TIMEOUT_S = WAIT_CAP_S + 30


class UpstreamError(Exception):
    pass


def _limited(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "wait_for_message":
        timeout = arguments.get("timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > WAIT_CAP_S:
            return {**arguments, "timeout": WAIT_CAP_S}
    return arguments


class Upstream:
    def __init__(
        self,
        home: str,
        port: int,
        folder: str | None = None,
        connect: Callable[[int, float], http.client.HTTPConnection] | None = None,
        check: Callable[[], bool] | None = None,
    ) -> None:
        self.home = home
        self.port = port
        self.folder = folder or connector_workspace(home)
        if folder is None:
            ensure_private_dir(self.folder)
        self._connect = connect or (lambda port, timeout: http.client.HTTPConnection("127.0.0.1", port, timeout=timeout))
        self._check = check or self._verified

    def _verified(self) -> bool:
        # The token goes only to a server whose pid and port match its state file, as the headers helper does.
        found = probe(self.port)
        return found.kind == "ours" and found.health is not None and verified_state(self.home, self.port, found.health) is not None

    def call(self, name: str, arguments: dict[str, Any], request_id: int | str = 1) -> dict[str, Any]:
        if not self._check():
            raise UpstreamError(f"the Agent Tabs server isn't running on port {self.port} on this machine")
        token = read_token(self.home)
        if token is None:
            raise UpstreamError("this machine has no Agent Tabs server token yet")
        body = stringify(
            {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": _limited(name, arguments)}}
        ).encode("utf-8")
        headers = {
            "Host": f"127.0.0.1:{self.port}",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "mcp-protocol-version": CLASSIC_PROTOCOL,
            HEADER_CLIENT: CONNECTOR_CLIENT,
            HEADER_AGENT: CONNECTOR_AGENT,
            HEADER_CWD: quote(self.folder, safe=":/\\ "),
        }
        conn = self._connect(self.port, CALL_TIMEOUT_S)
        try:
            conn.request("POST", "/mcp", body=body, headers=headers)
            response = conn.getresponse()
            text = response.read().decode("utf-8", "replace")
            status = response.status
        except (OSError, http.client.HTTPException) as e:
            raise UpstreamError(f"the Agent Tabs server didn't answer: {type(e).__name__}") from e
        finally:
            conn.close()
        try:
            reply = parse(text)
        except ValueError as e:
            raise UpstreamError(f"the Agent Tabs server answered {status} with no JSON") from e
        if not isinstance(reply, dict):
            raise UpstreamError(f"the Agent Tabs server answered {status} with no JSON-RPC reply")
        error = reply.get("error")
        if isinstance(error, dict):
            raise UpstreamError(str(error.get("message") or "tool call failed"))
        result = reply.get("result")
        if not isinstance(result, dict):
            raise UpstreamError(f"the Agent Tabs server answered {status} with no result")
        return result
