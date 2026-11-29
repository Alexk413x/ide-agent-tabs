from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from typing import Callable

from ..home import agent_tabs_home
from ..jsjson import stringify
from ..shared.state import DEFAULT_PORT as SERVER_PORT
from ..shared.state import PORT_OPTION_ENV, parse_port
from .oauth import PAIRING_TTL_S, AuthServer, new_pairing_code, valid_public_url

CONNECTOR_PORT = 47832
USAGE = "connector <serve|pair|revoke>"
DETAIL = (
    "connector serve --public-url <https url> [--port <port>] [--server-port <port>] [--allow-from <cidr,...>]"
    " | connector pair | connector revoke"
)


def _stdout(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def _options(rest: list[str]) -> dict[str, str] | None:
    options: dict[str, str] = {}
    while rest:
        key = rest.pop(0)
        if key not in ("--public-url", "--port", "--server-port", "--allow-from") or not rest or key in options:
            return None
        options[key] = rest.pop(0)
    return options


def main(args: Sequence[str], env: Mapping[str, str] | None = None, out: Callable[[str], None] = _stdout) -> int:
    env = os.environ if env is None else env
    home = agent_tabs_home(env)
    action, rest = (args[0], list(args[1:])) if args else ("", [])
    if action == "pair" and not rest:
        code = new_pairing_code(home)
        out(
            stringify({"code": code, "expiresInSeconds": PAIRING_TTL_S, "note": "Type this code on the Connect page. It works once."}, 2)
            + "\n"
        )
        return 0
    if action == "revoke" and not rest:
        dropped = AuthServer(home, "https://localhost").revoke_all()
        out(stringify({"revoked": dropped}, 2) + "\n")
        return 0
    options = _options(rest) if action == "serve" else None
    public_url = valid_public_url(options.get("--public-url", "")) if options is not None else None
    port = parse_port(options.get("--port")) if options is not None and "--port" in options else CONNECTOR_PORT
    server_port = (
        parse_port(options.get("--server-port"))
        if options is not None and "--server-port" in options
        else parse_port(env.get(PORT_OPTION_ENV)) or SERVER_PORT
    )
    from .server import ANTHROPIC_SOURCES, ConnectorServer, parse_sources
    from .upstream import Upstream

    # --allow-from replaces Anthropic's published ranges, for the day they change. It takes no range wider than a
    # /16, so there is no way to let everyone in.
    sources = parse_sources(options["--allow-from"].split(",") if options and "--allow-from" in options else list(ANTHROPIC_SOURCES))
    if options is None or public_url is None or port is None or server_port is None or sources is None:
        out(stringify({"error": f"Usage: agent-tabs {DETAIL}"}) + "\n")
        return 2

    def log(message: str) -> None:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()

    server = ConnectorServer(port, AuthServer(home, public_url), Upstream(home, server_port), log, allowed_sources=sources)
    listening = {
        "listening": f"http://127.0.0.1:{port}",
        "publicUrl": f"{public_url}/mcp",
        "serverPort": server_port,
        "allowFrom": [str(network) for network in sources],
    }
    out(stringify(listening, 2) + "\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
