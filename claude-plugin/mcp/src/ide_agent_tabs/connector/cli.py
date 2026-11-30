from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from typing import Callable

from ..home import agent_tabs_home
from ..jsjson import stringify
from ..shared.state import DEFAULT_PORT as SERVER_PORT
from ..shared.state import PORT_OPTION_ENV, parse_port
from . import switch
from .oauth import PAIRING_TTL_S, AuthServer, connector_workspace, new_pairing_code, valid_public_url

CONNECTOR_PORT = 47832
USAGE = "connector <enable|disable|status|serve|pair|revoke|machines>"
DETAIL = (
    "connector enable | connector disable | connector status"
    " | connector serve --public-url <https url> [--port <port>] [--server-port <port>] [--allow-from <cidr,...>]"
    " | connector pair | connector revoke | connector machines [allow|deny <machine>]"
)
ALLOW_WARNING = (
    "Allowing {label} lets a connected Claude list and message the agent sessions on that machine, and those agents",
    "can run commands there.",
    "",
    "Type yes only if you are the one at this keyboard and you asked for this.",
    "Take it back any time with: agent-tabs connector machines deny {label}",
)
OFF = "the Claude Duet connector is off. It is public facing, so it starts only after you run agent-tabs connector enable in your own terminal and type yes"
NEEDS_CONSOLE = "this needs your own terminal, because it opens your computers to Claude; run it yourself, not from an agent"
FROM_PEER = "refused: a session another machine started can't change the Claude Duet connector"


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


def reach_peers(home: str) -> tuple[str | None, str | None]:
    """Make the connector's folder an outbound folder, in the person's own settings, where they can see and undo it.

    Returns the folder when it was added, and a warning when it could not be. The outbound rules themselves don't
    know about the connector: the folder reaches other machines the same way any outbound folder does.
    """
    from ..files import ensure_private_dir
    from ..net.outbound import is_inside
    from ..net.policy import PolicyError, load_network_config, update_network_section

    workspace = connector_workspace(home)
    ensure_private_dir(workspace)
    config, warnings = load_network_config(home)
    if any(is_inside(workspace, folder) for folder in config.outbound_folders):
        return None, None
    manual = f"agent-tabs net folders add {workspace} --outbound"
    if warnings:
        return None, f"the network settings have problems, so Duet reaches only this machine; fix them, then run {manual}"
    try:
        update_network_section(home, {"outboundFolders": [*config.outbound_folders, workspace]})
    except (PolicyError, ValueError, OSError) as error:
        return None, f"could not add the connector's folder to outboundFolders ({error}); run {manual}"
    return workspace, None


def reaches_peers(home: str) -> bool:
    from ..net.outbound import is_inside
    from ..net.policy import load_network_config

    config, _ = load_network_config(home)
    workspace = connector_workspace(home)
    return any(is_inside(workspace, folder) for folder in config.outbound_folders)


def drop_peers(home: str) -> tuple[bool, str | None]:
    """Take the connector's folder back out of network.outboundFolders.

    Returns whether it was taken out, and a warning when it is still there and the person has to remove it.
    """
    from ..net.policy import PolicyError, load_network_config, update_network_section

    workspace = connector_workspace(home)
    config, warnings = load_network_config(home)
    kept = [folder for folder in config.outbound_folders if os.path.normcase(os.path.normpath(folder)) != os.path.normcase(workspace)]
    if len(kept) == len(config.outbound_folders):
        return False, None
    manual = f"agent-tabs net folders remove {workspace} --outbound"
    if warnings:
        return False, f"the network settings have problems, so Duet's folder is still an outbound folder; fix them, then run {manual}"
    try:
        update_network_section(home, {"outboundFolders": kept})
    except (PolicyError, ValueError, OSError) as error:
        return False, f"could not take Duet's folder out of outboundFolders ({error}); run {manual}"
    return True, None


def _machines(
    home: str, rest: list[str], out: Callable[[str], None], confirm: Callable[[Sequence[str]], bool], fail: Callable[[str], int]
) -> int:
    from . import machines

    if not rest:
        choices = machines.load_choices(home)
        kinds = machines.known_kinds(home)
        listed = machines.summary([], kinds, choices)
        for entry in listed:
            # The CLI reads settings only, so it has no live state or session count to show.
            entry.pop("state", None)
            entry.pop("sessions", None)
            entry.pop("note", None)
        result: dict[str, object] = {"machines": listed, "file": machines.machines_path(home)}
        if choices is None:
            result["warning"] = "the machine list can't be read, so Duet reaches only this machine until it is fixed or deleted"
        out(stringify(result, 2) + "\n")
        return 0
    if len(rest) != 2 or rest[0] not in ("allow", "deny") or not machines.valid_label(rest[1]):
        out(stringify({"error": f"Usage: agent-tabs {DETAIL}"}) + "\n")
        return 2
    verb, label = rest
    if verb == "allow":
        from ..net.confirm import ConfirmError

        try:
            agreed = confirm([line.format(label=label) for line in ALLOW_WARNING])
        except ConfirmError:
            return fail(NEEDS_CONSOLE)
        if not agreed:
            return fail("not allowed; nothing changed")
    try:
        machines.save_choice(home, label, verb == "allow")
    except (ValueError, OSError) as error:
        return fail(str(error))
    out(stringify({"machine": label, "allowed": verb == "allow"}, 2) + "\n")
    return 0


def _caller_is_remote(home: str) -> bool:
    from ..net.cli import _caller_is_remote as is_remote  # pyright: ignore[reportPrivateUsage]

    return is_remote(home)


def _confirm(lines: Sequence[str]) -> bool:
    from ..net.confirm import confirm

    return confirm(lines)


def _console() -> bool:
    from ..net.confirm import interactive

    return interactive()


def main(
    args: Sequence[str],
    env: Mapping[str, str] | None = None,
    out: Callable[[str], None] = _stdout,
    confirm: Callable[[Sequence[str]], bool] = _confirm,
    console: Callable[[], bool] = _console,
    is_remote: Callable[[str], bool] = _caller_is_remote,
) -> int:
    env = os.environ if env is None else env
    home = agent_tabs_home(env)
    action, rest = (args[0], list(args[1:])) if args else ("", [])

    def fail(message: str, code: int = 1) -> int:
        out(stringify({"error": message}) + "\n")
        return code

    if (action in ("enable", "pair") and not rest or action == "machines" and rest[:1] == ["allow"]) and is_remote(home):
        return fail(FROM_PEER)
    if action == "machines":
        return _machines(home, rest, out, confirm, fail)
    if action == "enable" and not rest:
        if switch.is_enabled(home):
            out(stringify({"enabled": True, "note": "already on"}, 2) + "\n")
            return 0
        from ..net.confirm import ConfirmError

        try:
            agreed = confirm(switch.WARNING)
        except ConfirmError:
            return fail(NEEDS_CONSOLE)
        if not agreed:
            return fail("not turned on; nothing changed")
        switch.enable(home)
        # Reach is granted here, once, with the person's yes, so `serve` never undoes a later opt-out.
        added, warning = reach_peers(home)
        enabled: dict[str, object] = {
            "enabled": True,
            "next": "agent-tabs connector serve --public-url https://<this machine>.<tailnet>.ts.net",
        }
        if added is not None:
            enabled["outboundFolderAdded"] = added
            enabled["note"] = f"Duet can reach your other machines. agent-tabs net folders remove {added} --outbound keeps it to this one."
        if warning is not None:
            enabled["warning"] = warning
        out(stringify(enabled, 2) + "\n")
        return 0
    if action == "disable" and not rest:
        was = switch.disable(home)
        dropped = AuthServer(home, "https://localhost").revoke_all()
        folder, warning = drop_peers(home)
        result: dict[str, object] = {"enabled": False, "wasEnabled": was, "revoked": dropped, "outboundFolderRemoved": folder}
        if warning is not None:
            result["warning"] = warning
        out(stringify(result, 2) + "\n")
        return 0 if warning is None else 1
    if action == "status" and not rest:
        status = {
            "enabled": switch.is_enabled(home),
            "reachesOtherMachines": reaches_peers(home),
            "sendLog": os.path.join(os.path.dirname(connector_workspace(home)), "sends.jsonl"),
        }
        out(stringify(status, 2) + "\n")
        return 0
    if action == "pair" and not rest:
        if not switch.is_enabled(home):
            return fail(OFF)
        # A code printed to an agent could be sent anywhere, so only a person at a console gets one.
        if not console():
            return fail(NEEDS_CONSOLE)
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
    # The connector is public facing once Funnel publishes it, so it runs only after the person turned it on.
    if not switch.is_enabled(home):
        return fail(OFF)

    def log(message: str) -> None:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()

    server = ConnectorServer(port, AuthServer(home, public_url), Upstream(home, server_port), log, allowed_sources=sources)
    listening: dict[str, object] = {
        "listening": f"http://127.0.0.1:{port}",
        "publicUrl": f"{public_url}/mcp",
        "serverPort": server_port,
        "allowFrom": [str(network) for network in sources],
        "reachesOtherMachines": reaches_peers(home),
    }
    out(stringify(listening, 2) + "\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
