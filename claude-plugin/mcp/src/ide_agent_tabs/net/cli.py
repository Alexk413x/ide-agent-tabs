from __future__ import annotations

import argparse
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from ..clock import now_ms
from ..files import file_lock, remove_file
from ..home import agent_tabs_home
from ..jev.settings import CONFIG_FILE
from ..jsjson import parse
from ..liveness import pid_alive
from ..messaging.sessions import SESSION_ID
from ..processes import spawn_detached, terminal_environment
from ..profiles import TAB_ID_ENV
from ..shared.client import ensure_server, probe, server_command, stoppable_state
from ..shared.state import DEFAULT_PORT as SERVER_DEFAULT_PORT
from ..shared.state import PORT_OPTION_ENV, SERVER_LAUNCHER, parse_port
from ..version import PACKAGE_VERSION, compare_versions
from . import elevation, firewall, hubsync, ingress, link, login_task, selfupdate, tls, wsl
from .certgen import CertgenError, Identity, generate_identity
from .client import identity_dir, local_device_id, peer_cert_path, send_request
from .confirm import ConfirmError, confirm
from .firewall import FirewallError
from .hub import default_member_folder, wide_folder_problem
from .hubstate import HubStateError, clear_removed, ensure_hub_key, remove_hub_state
from .identity import der_from_pem, format_digest, parse_device_id
from .interfaces import InterfaceError, InterfaceInfo, interface_for
from .listener import (
    Build,
    Listener,
    ListenerInfo,
    Options,
    append_log,
    installed_build,
    is_older,
    live_listener,
    log_file,
    read_listener,
    request_stop,
    stale_reason,
    stop_file,
)
from .login_task import LoginTaskError
from .migration import ERRORS as MIGRATION_ERRORS
from .migration import Migrator
from .names import BAD_DEVICE_NAME, DeviceNameError, default_label, device_name_of
from .netid import GateState, current_network_id, gate_state
from .notify import notify
from .origin import Caller, OriginChecker
from .outbound import OFFLINE_AFTER_MS
from .pairing import PAIRING_FILE, Limits, PairingError
from .peers import LabelTaken, remove_peer, save_peer
from .policy import (
    ALIAS,
    SUPPORTED_AGENTS,
    FolderGrant,
    Hub,
    NetworkConfig,
    PeerGrant,
    Policy,
    PolicyError,
    grant_for,
    load_network_config,
    load_policy,
    policy_path,
    save_policy,
    update_network_section,
)
from .presence import read_presence
from .private_files import ensure_private_dir
from .secrets import SecretsError, new_passphrase, store_passphrase
from .store import NetStore, NetStoreError, db_path
from .tailscale import TAILSCALE_SCOPE, TailscaleClient, TailscaleError, own_user_id
from .transport import LanTransport, TailscaleTransport, network_enabled

if TYPE_CHECKING:
    from .find import FindRequest, FindResult
    from .hub_cli import PairDeps

USAGE = "net <id|status|off|trust|grant|revoke|rename|lan|hub|folders|discoverable|auto-update|networks|find|wsl>"
_GRAMMAR = (
    "agent-tabs net id | status | off | revoke <label> | rename <label> <new label>"
    " | trust <cert file> --id <device id> --address <IP> --label <name>"
    " | grant <label> [--folder <alias>=<absolute path>] [--agent claude|codex] [--model <model>] [--send <session id>]"
    " | lan setup --openssl <absolute path> | lan on --bind <address> [--at-login] | lan start | lan stop"
    " | tailscale on [--at-login] | tailscale off"
    " | hub create [--name <name>] [--folder <session folder>] [--with <device id> ...] [--bind <address>]"
    " | hub join <device id> [--folder <session folder>] [--bind <address>] | hub status | hub leave"
    " | folders [--outbound] | folders add <absolute path> [--outbound] | folders remove <absolute path> [--outbound]"
    " | discoverable [on [--bind <address>] [--folder <session folder>] | off | status]"
    " | auto-update [on | off | status]"
    " | networks | networks add | networks remove <network id>"
    " | find [--json] [--bind <address>]"
    " | wsl [on | off | status]"
)
LABEL = re.compile(r"[a-z0-9-]{1,32}")
_MAX_CERT_BYTES = 65536
_MAX_MODEL_CHARS = 128
JOINS_START_S = 15
SERVER_REPLACE_WAIT_MS = 10_000
_DRIVE_REMOTE = 4
NETWORK_SETTINGS_REFUSAL = "refused: a session opened by another machine can't change this machine's network settings"
_PROJECT_TABLE = re.compile(r"""\s*\[\s*projects\s*\.\s*("(?:[^"\\]|\\.)*"|'[^']*')\s*\]\s*(?:#.*)?""")
_TRUST_LINE = re.compile(r"""\s*trust_level\s*=\s*("trusted"|'trusted')\s*(?:#.*)?""")


class UsageError(Exception):
    pass


class CliError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(f"{self.prog}: {message}")


def _stdout(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _stderr(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def _launcher() -> str:
    return str(Path(__file__).resolve().parents[3] / "launch" / "net_listener.py")


def _spawn_listener(home: str, server_port: int, launcher: str | None = None) -> int | None:
    child = _launch_listener(home, server_port, launcher)
    return None if child is None else child.pid


def _launch_listener(
    home: str, server_port: int, launcher: str | None = None, interpreter: str | None = None
) -> subprocess.Popen[bytes] | None:
    script = launcher or _launcher()
    python = interpreter or sys.executable
    if not os.path.isabs(python) or not os.path.isfile(script):
        return None
    env = terminal_environment(os.environ)
    env["IDE_AGENT_TABS_HOME"] = home
    try:
        return spawn_detached([python, "-I", "-S", script, "--server-port", str(server_port)], env, os.path.expanduser("~"))
    except OSError:
        return None


def _spawn_with(home: str, server_port: int, interpreter: str) -> subprocess.Popen[bytes] | None:
    return _launch_listener(home, server_port, interpreter=interpreter)


def _start_blocker(home: str) -> str | None:
    return Listener(home, Options()).start_blocker()


# The Windows firewall rule admits one interpreter, so a restarted listener keeps the running one's.
def _interpreter_of(pid: int) -> str | None:
    if sys.platform != "win32":
        return sys.executable
    from ..winapi import process_image

    image = process_image(pid)
    # A leftover pid can belong to another program by now.
    if image is None or os.path.basename(image).lower() not in ("python.exe", "pythonw.exe"):
        return None
    return image if os.path.isfile(image) else None


def _server_launcher() -> str:
    return str(Path(__file__).resolve().parents[3] / "launch" / SERVER_LAUNCHER)


# A server whose state file is in another home belongs to another user or test, so it is neither shown nor replaced.
# Nothing is sent to it here, so a server older than the health proof counts when its pid and port match.
def _server_health(home: str, port: int) -> dict[str, Any] | None:
    found = probe(port)
    if found.health is None or stoppable_state(home, port, found) is None:
        return None
    return found.health


def _replace_server(home: str, port: int, launcher: str, version: str) -> str | None:
    if not os.path.isfile(launcher):
        return f"the server launcher {launcher} is missing"
    ensured = ensure_server(server_command(launcher, port), port, home, version, SERVER_REPLACE_WAIT_MS)
    if ensured.problem is not None:
        return ensured.problem
    running = str((ensured.health or {}).get("version"))
    if compare_versions(running, version) < 0:
        return f"the server on port {port} still runs {running} after {SERVER_REPLACE_WAIT_MS / 1000:g} s"
    return None


def _bind_available(address: str) -> bool:
    sock = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((address, 0))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _caller_is_remote(home: str) -> bool:
    checker = OriginChecker(home)
    try:
        return checker.is_remote(Caller("cli", os.getcwd(), os.environ.get(TAB_ID_ENV) or None, os.getpid()))
    finally:
        checker.close()


def _apply_tailscale_firewall(bind: str, scope: str, alias: str) -> str:
    return firewall.apply_listener_rule(bind, scope, alias, profile=firewall.PROFILE_ANY)


UPGRADE_LOCK_STALE_MS = 10 * 60_000


@dataclass
class Services:
    home: str
    out: Callable[[str], None] = _stdout
    err: Callable[[str], None] = _stderr
    confirm: Callable[[Sequence[str]], bool] = confirm
    notify: Callable[[str], object] = notify
    spawn: Callable[[str, int], int | None] = _spawn_listener
    build: Callable[[], Build] = installed_build
    bind_available: Callable[[str], bool] = _bind_available
    register_login: Callable[[str], str] = login_task.register
    remove_login: Callable[[str], str] = login_task.remove
    login_status: Callable[[str], str] = login_task.status
    sync_launcher: Callable[[str], str | None] = login_task.sync_launcher
    apply_firewall: Callable[[str, str, str], str] = firewall.apply_listener_rule
    remove_firewall: Callable[[], str] = firewall.remove_listener_rule
    apply_tailscale_firewall: Callable[[str, str, str], str] = _apply_tailscale_firewall
    tailscale: TailscaleClient | None = None
    interface_for: Callable[[str], InterfaceInfo] = interface_for
    unsupported_reason: Callable[[], str | None] = elevation.unsupported_reason
    pair: PairDeps | None = None
    find: Callable[[FindRequest], FindResult] | None = None
    member_request: Callable[..., dict[str, Any]] | None = None
    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    user_home: str = field(default_factory=lambda: os.path.expanduser("~"))
    server_port: int = SERVER_DEFAULT_PORT
    start_wait_s: float = 20.0
    stop_wait_s: float = 5.0
    # A running listener can spend two 15 s PowerShell calls before it reads a stop request.
    upgrade_stop_wait_s: float = 45.0
    upgrade_retry_wait_s: float = 5.0
    # Longer than a listener's own start limits: 120 s for Tailscale and two 15 s PowerShell calls.
    upgrade_start_wait_s: float = 180.0
    start_blocker: Callable[[str], str | None] = _start_blocker
    interpreter_of: Callable[[int], str | None] = _interpreter_of
    spawn_with: Callable[[str, int, str], subprocess.Popen[bytes] | None] = _spawn_with
    cwd: Callable[[], str] = os.getcwd
    new_hub_id: Callable[[], str] = lambda: os.urandom(16).hex()
    network_id: Callable[[str], str | None] = current_network_id
    is_remote_origin: Callable[[str], bool] = _caller_is_remote
    migrator: Migrator | None = None
    now_ms: Callable[[], int] = now_ms
    plugin_version: str = PACKAGE_VERSION
    update_command: Callable[[], selfupdate.UpdateCommand | None] = lambda: selfupdate.update_command(selfupdate.plugin_root())
    update_runner: selfupdate.Runner = subprocess.run
    fresh_install: Callable[[], selfupdate.Install | None] = lambda: selfupdate.newest_install(selfupdate.plugin_root())
    install_build: Callable[[selfupdate.Install], Build] = lambda install: _build_of(install)
    spawn_from: Callable[[str, int, str], int | None] = _spawn_listener
    server_health: Callable[[str, int], dict[str, Any] | None] = _server_health
    replace_server: Callable[[str, int, str, str], str | None] = _replace_server
    server_launcher: str = field(default_factory=_server_launcher)

    def record(self, event: str, **fields: object) -> None:
        pairs = " ".join(f"{key}={value}" for key, value in fields.items())
        append_log(log_file(self.home, "cli.log"), f"{event} {pairs}".strip())


def _build_of(install: selfupdate.Install) -> Build:
    from ..server_copy import Source, bundled_build

    source = Source(os.path.join(install.root, "mcp"), os.path.join(install.root, "dist", "launch"), install.version)
    return Build(install.version, bundled_build(source))


def renewed_services(svc: Services, install: selfupdate.Install) -> Services:
    build = svc.install_build(install)
    return replace(
        svc,
        build=lambda: build,
        spawn=lambda home, port: svc.spawn_from(home, port, install.listener_script),
        server_launcher=install.server_script,
    )


def default_services() -> Services:
    env = os.environ
    return Services(
        home=agent_tabs_home(env), env=env, server_port=parse_port(env.get(PORT_OPTION_ENV)) or SERVER_DEFAULT_PORT, migrator=Migrator()
    )


def make_parser(name: str) -> _Parser:
    return _Parser(prog=f"agent-tabs net {name}", add_help=False)


def net_dir_for(home: str) -> Path:
    path = ingress.net_dir(home)
    ensure_private_dir(path)
    return path


def load_config(svc: Services) -> NetworkConfig:
    config, warnings = load_network_config(svc.home)
    for warning in warnings:
        svc.err(f"warning: {warning}")
    return config


def require_tls() -> None:
    problem = tls.runtime_problem()
    if problem is not None:
        raise CliError(problem)


def require_openssl(found: str | None) -> str:
    if found is None:
        raise CliError(
            "No openssl program was found. Install Git for Windows (or openssl elsewhere), "
            "or run agent-tabs net lan setup --openssl <absolute path of openssl>, then run the command again."
        )
    return found


def bump_generation(home: str) -> int:
    store = NetStore(home)
    try:
        return store.bump_generation()
    finally:
        store.close()


def set_network(home: str, updates: Mapping[str, Any]) -> None:
    try:
        update_network_section(home, dict(updates))
    except PolicyError as error:
        raise CliError(str(error)) from error
    except ValueError as error:
        raise CliError(f"{os.path.join(home, CONFIG_FILE)} is not valid JSON: {error}") from error


def device_name(svc: Services) -> str:
    try:
        return device_name_of(svc.home)
    except DeviceNameError as error:
        raise CliError(BAD_DEVICE_NAME) from error


def refuse_remote_origin(svc: Services) -> None:
    if svc.is_remote_origin(svc.home):
        raise CliError(NETWORK_SETTINGS_REFUSAL)


def _require_confirmed(svc: Services, lines: Sequence[str]) -> None:
    if not svc.confirm(lines):
        raise CliError("not confirmed; nothing changed")


def _peer_by_label(policy: Policy, label: str) -> PeerGrant:
    peer = next((p for p in policy.peers if p.label == label), None)
    if peer is None:
        raise CliError(f"no peer is labelled {label}; agent-tabs net status lists the peers")
    return peer


def grants_text(peer: PeerGrant) -> str:
    if peer.member:
        return "hub member"
    parts: list[str] = []
    if peer.folders:
        parts.append("folders " + ", ".join(f"{f.alias}={f.path}" for f in peer.folders))
    if peer.agents:
        parts.append("agents " + ", ".join(peer.agents))
    if peer.models:
        parts.append("models " + ", ".join(peer.models))
    if peer.send:
        parts.append("send " + ", ".join(peer.send))
    return "; ".join(parts) if parts else "none"


def _wait_for(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if condition():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def replace_older_server(svc: Services) -> None:
    health = svc.server_health(svc.home, svc.server_port)
    if health is None:
        return
    running, installed = str(health.get("version")), svc.build()
    if compare_versions(running, installed.version) >= 0:
        return
    svc.out(f"The shared server (pid {health.get('pid')}) runs {running}, older than the installed {installed.version}. Replacing it.")
    problem = svc.replace_server(svc.home, svc.server_port, svc.server_launcher, installed.version)
    svc.record("server-replace", old=running, new=installed.version, ok=int(problem is None))
    if problem is not None:
        svc.err(f"warning: the shared server was not replaced: {problem}. Peers' requests reach the older server until it is replaced.")
        return
    after = svc.server_health(svc.home, svc.server_port) or {}
    svc.out(f"The shared server runs {after.get('version', installed.version)} (pid {after.get('pid', 'unknown')}).")


def start_listener(svc: Services) -> bool:
    replace_older_server(svc)
    info = live_listener(svc.home)
    if info is not None:
        stale = stale_reason(info, svc.build())
        if stale is None:
            svc.out(f"The listener already runs (pid {info.pid}).")
            return True
        svc.out(f"The listener (pid {info.pid}) {stale}. Restarting it.")
        if not _stop_listener(svc):
            return False
    pid = svc.spawn(svc.home, svc.server_port)
    if pid is None:
        svc.err("error: the listener could not be started")
        return False
    started = _wait_for(lambda: live_listener(svc.home) is not None or not pid_alive(pid), svc.start_wait_s)
    info = live_listener(svc.home) if started else None
    if info is None and pid_alive(pid):
        svc.err(
            f"error: the listener (pid {pid}) has not finished starting after {svc.start_wait_s:g} s; "
            f"run `agent-tabs net status` in a few seconds, and see {log_file(svc.home)}"
        )
        return False
    if info is None:
        svc.err(f"error: the listener did not start; see {log_file(svc.home)}")
        return False
    svc.out(f"The listener runs (pid {info.pid}) on {info.bind} port {info.port}.")
    return True


def _stop_listener(svc: Services) -> bool:
    info = live_listener(svc.home)
    if info is None:
        with contextlib.suppress(OSError):
            remove_file(str(ingress.net_dir(svc.home) / "listener.json"))
        svc.out("No listener runs.")
        return True
    request_stop(svc.home)
    pid = info.pid
    stopped = _wait_for(lambda: not pid_alive(pid) or read_listener(svc.home) is None, svc.stop_wait_s)
    if not stopped:
        svc.err(f"error: the listener (pid {pid}) did not stop within {svc.stop_wait_s:g} s; end that process yourself")
        return False
    svc.out(f"The listener stopped (pid {pid}).")
    return True


def apply_firewall(svc: Services, bind: str, port: int, mode: str = "lan") -> None:
    try:
        if port != firewall.LISTENER_PORT:
            raise FirewallError(f"{port!r} is not the listener port {firewall.LISTENER_PORT}, so no firewall rule is created")
        info = svc.interface_for(bind)
        if mode == "tailscale":
            text = svc.apply_tailscale_firewall(bind, TAILSCALE_SCOPE, info.alias)
        else:
            text = svc.apply_firewall(bind, LanTransport().firewall_scope(info), info.alias)
    except (FirewallError, InterfaceError) as error:
        svc.err(f"warning: {error}. Peers can connect only when the firewall allows them.")
        return
    if text:
        svc.out(text)


def _remove_firewall(svc: Services) -> bool:
    try:
        text = svc.remove_firewall()
    except FirewallError as error:
        svc.err(
            f"error: {error}. Delete the rules named {firewall.LISTENER_RULE} and {firewall.DISCOVERY_RULE} in Windows Defender Firewall, or run agent-tabs net off again."
        )
        return False
    if text:
        svc.out(text)
    return True


def _remove_login(svc: Services) -> bool:
    try:
        svc.out(svc.remove_login(svc.home))
    except LoginTaskError as error:
        svc.err(f"error: the login task was not removed: {error}. A leftover task runs lan start, which refuses while the network is off.")
        return False
    return True


def _cmd_id(svc: Services, args: Sequence[str]) -> int:
    make_parser("id").parse_args(args)
    identity = local_device_id(svc.home)
    if identity is None:
        svc.err("error: this machine has no identity yet; run agent-tabs net lan setup --openssl <absolute path of openssl>")
        return 1
    svc.out(f"device id: {identity}")
    svc.out(f"certificate: {identity_dir(svc.home) / 'cert.pem'}")
    return 0


def _pairing_state(svc: Services) -> str:
    if not (ingress.net_dir(svc.home) / PAIRING_FILE).exists():
        return "available"
    limits = Limits(svc.home)
    try:
        locked = limits.locked_addresses()
    except PairingError as error:
        return f"unreadable ({error})"
    if not locked:
        return "available"
    where = ", ".join(f"{address} ({-(-left // 60)} more minutes)" for address, left in sorted(locked.items()))
    return f"available; locked for {where} after failed attempts; other addresses can still pair, and `net trust` still works"


def read_network_id(svc: Services, bind: str) -> str | None:
    try:
        return svc.network_id(bind)
    except (OSError, ValueError):
        return None


def tailscale_gate(svc: Services, config: NetworkConfig) -> tuple[GateState, str | None]:
    if config.bind is None:
        return GateState(False, None, "no bind address is set"), None
    held = TailscaleTransport(svc.tailscale or TailscaleClient(), (), svc.interface_for)
    try:
        info = held.require_ready(config.bind, True)
    except (InterfaceError, OSError, ValueError) as error:
        return GateState(False, None, str(error)), None
    return GateState(True), info.address


def tailscale_gate_lines(gate: GateState, address: str | None) -> list[str]:
    return [
        f"tailscale address: {address or 'unavailable'}",
        f"network gate: {'open (Tailscale)' if gate.allowed else gate.reason}",
    ]


def listener_lines(svc: Services, info: ListenerInfo | None, expects_joins: bool) -> list[str]:
    if info is None:
        return ["listener: not running", "serving joins: no"]
    installed = svc.build()
    lines = [f"listener: running (pid {info.pid}, {info.bind} port {info.port})"]
    if info.build is None:
        lines.append(
            f"listener build: not recorded (an older plugin version started it; the installed build is {installed.id}). "
            "`agent-tabs net lan start` restarts it."
        )
    elif stale_reason(info, installed) is not None:
        lines.append(f"listener build: {info.build}, not the installed build {installed.id}. `agent-tabs net lan start` restarts it.")
    elif info.build != installed.id:
        lines.append(f"listener build: {info.build}, newer than the installed {installed.id}")
    else:
        lines.append(f"listener build: {info.build}")
    age_s = (svc.now_ms() - info.started_ms) // 1000
    if info.serving_joins:
        lines.append("serving joins: yes")
    elif expects_joins and 0 <= age_s < JOINS_START_S:
        lines.append(f"serving joins: starting (the listener started {age_s} s ago)")
    elif expects_joins:
        lines.append("serving joins: no (the running listener reports that it serves no joins, although discoverable is on)")
    else:
        lines.append("serving joins: no")
    return lines


def server_lines(svc: Services) -> list[str]:
    health = svc.server_health(svc.home, svc.server_port)
    if health is None:
        return [f"shared server: not running on port {svc.server_port}"]
    installed = svc.build()
    version, build = str(health.get("version")), health.get("build")
    shown = build if isinstance(build, str) else f"{version} (no build reported)"
    lines = [f"shared server: running (pid {health.get('pid')}, port {svc.server_port})"]
    if compare_versions(version, installed.version) < 0:
        lines.append(
            f"shared server build: {shown}, older than the installed build {installed.id}. `agent-tabs net lan start` replaces it."
        )
    elif not isinstance(build, str) or build == installed.id:
        lines.append(f"shared server build: {shown}")
    elif compare_versions(version, installed.version) > 0:
        lines.append(f"shared server build: {build}, newer than the installed {installed.id}")
    else:
        lines.append(
            f"shared server build: {build}, not the installed build {installed.id}. "
            "`agent-tabs server stop` stops it, and the next session or peer request starts the installed build."
        )
    return lines


def _cmd_status(svc: Services, args: Sequence[str]) -> int:
    make_parser("status").parse_args(args)
    unsupported = svc.unsupported_reason()
    if unsupported is not None:
        svc.out(f"unsupported: {unsupported}")
    config, warnings = load_network_config(svc.home)
    for warning in warnings:
        svc.out(f"warning: {warning}")
    svc.out(f"network: {config.network}")
    svc.out(f"bind: {config.bind or 'none'}")
    svc.out(f"port: {config.port}")
    svc.out(f"openssl: {config.openssl or 'none'}")
    gate_open = False
    tailscale = config.network == "tailscale"
    ts_gate, ts_address = tailscale_gate(svc, config) if tailscale else (GateState(False), None)
    if tailscale:
        gate_open = ts_gate.allowed
    elif network_enabled(config) and config.bind is not None:
        gate_open = gate_state(config.allowed_networks, read_network_id(svc, config.bind)).allowed
    for line in listener_lines(svc, live_listener(svc.home), config.discoverable and gate_open) + server_lines(svc):
        svc.out(line)
    svc.out(f"login task: {svc.login_status(svc.home)}")
    svc.out(f"identity: {local_device_id(svc.home) or 'none'}")
    svc.out(f"pairing: {_pairing_state(svc)}")
    svc.out(f"member folders: {', '.join(config.member_folders) or 'none'}")
    svc.out(f"discoverable: {'on' if config.discoverable else 'off'}")
    if tailscale:
        for line in tailscale_gate_lines(ts_gate, ts_address):
            svc.out(line)
    else:
        svc.out(f"allowed networks: {', '.join(config.allowed_networks) or 'none'}")
        if network_enabled(config) and config.bind is not None:
            gate = gate_state(config.allowed_networks, read_network_id(svc, config.bind))
            svc.out(f"current network: {gate.network_id or 'unreadable'}")
            svc.out(f"network gate: {'open' if gate.allowed else gate.reason}")
    for line in wsl_lines(svc, config):
        svc.out(line)
    try:
        policy = load_policy(svc.home)
    except PolicyError as error:
        svc.out(f"hub: unreadable ({error})")
        svc.out(f"peers: unreadable ({error})")
        return 0
    svc.out(f"hub: {policy.hub.name} ({policy.hub.id})" if policy.hub is not None else "hub: none")
    if not policy.peers:
        svc.out("peers: none")
        return 0
    svc.out("peers:")
    for peer in policy.peers:
        svc.out(f"  {peer.label}  {peer.device_id[:15]}  {peer.address}  grants: {grants_text(peer)}")
    return 0


def create_identity(svc: Services, openssl: str) -> Identity:
    folder = identity_dir(svc.home)
    net_dir_for(svc.home)
    ingress.ensure_ingress_token(svc.home)
    ensure_private_dir(folder)
    passphrase = new_passphrase()
    store_passphrase(folder, passphrase)
    identity = generate_identity(Path(openssl), folder, passphrase, now=datetime.now(timezone.utc))
    set_network(svc.home, {"openssl": openssl})
    svc.record("lan-setup", device=identity.device_id)
    svc.notify("network identity created")
    return identity


def _cmd_setup(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("lan setup")
    parser.add_argument("--openssl", required=True)
    options = parser.parse_args(args)
    openssl: str = options.openssl
    if not os.path.isabs(openssl) or "\0" in openssl or not os.path.isfile(openssl):
        raise CliError("--openssl must be the absolute path of an openssl program")
    require_tls()
    existing = local_device_id(svc.home)
    if existing is not None:
        ingress.ensure_ingress_token(svc.home)
        svc.out(f"This machine already has an identity: {existing}")
        return 0
    folder = identity_dir(svc.home)
    _require_confirmed(
        svc,
        [
            "Create this machine's network identity:",
            f"  openssl: {openssl}",
            f"  key and certificate: {folder}",
            f"  ingress credential: {ingress.ingress_token_path(svc.home)}",
            "  The identity changes nothing else; no peer is trusted and nothing listens.",
        ],
    )
    identity = create_identity(svc, openssl)
    svc.out(f"device id: {identity.device_id}")
    svc.out(f"certificate: {identity.cert_path}")
    return 0


def _on_windows() -> bool:
    return sys.platform == "win32"


def enable_lan(svc: Services, bind: str, port: int, at_login: bool, mode: str = "lan") -> bool:
    previous = load_network_config(svc.home)[0].network
    set_network(svc.home, {"network": mode, "bind": bind})
    svc.record("lan-on" if mode == "lan" else "tailscale-on", bind=bind, port=port)
    svc.notify(f"LAN network turned on at {bind}" if mode == "lan" else f"Tailscale network turned on at {bind}")
    apply_firewall(svc, bind, port, mode)
    login_ok = True
    if at_login:
        try:
            svc.out(svc.register_login(svc.home))
        except LoginTaskError as error:
            svc.err(f"error: the login task was not registered: {error}")
            login_ok = False
    if previous not in ("off", mode) and live_listener(svc.home) is not None and not _stop_listener(svc):
        return False
    return start_listener(svc) and login_ok


def _cmd_on(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("lan on")
    parser.add_argument("--bind", required=True)
    parser.add_argument("--at-login", action="store_true")
    options = parser.parse_args(args)
    bind: str = options.bind
    if not LanTransport().allows_bind(bind):
        raise CliError("--bind must be a private IPv4 address (10/8, 172.16/12, 192.168/16) or an IPv6 unique local address (fc00::/7)")
    if not svc.bind_available(bind):
        raise CliError(f"{bind} is not assigned to a local interface")
    require_tls()
    if local_device_id(svc.home) is None or ingress.read_ingress_token(svc.home) is None:
        raise CliError("run agent-tabs net lan setup --openssl <absolute path of openssl> first")
    config, _ = load_network_config(svc.home)
    _require_confirmed(
        svc,
        [
            "Turn the LAN network on:",
            f"  listener address: {bind} port {config.port}",
            f"  config.json network: lan (it is {config.network} now)",
            "  The listener accepts connections only from peers you trust with agent-tabs net trust.",
            *(
                [
                    "  Windows firewall: one rule for ports 47829 and 47830 from this network's subnet on Private networks.",
                    "  When the rule isn't there yet, the Windows prompt asks for your approval once.",
                ]
                if _on_windows()
                else []
            ),
            *(
                ["  At login: a task starts the listener when you sign in, as you and without administrator rights."]
                if options.at_login
                else []
            ),
            *(
                ["  Tailscale mode turns off: the listener restarts on this address, and the Tailscale firewall rule is replaced."]
                if config.network == "tailscale"
                else []
            ),
        ],
    )
    return 0 if enable_lan(svc, bind, config.port, options.at_login) else 1


def _cmd_tailscale_on(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("tailscale on")
    parser.add_argument("--at-login", action="store_true")
    options = parser.parse_args(args)
    refuse_remote_origin(svc)
    require_tls()
    client = svc.tailscale or TailscaleClient()
    try:
        own_user_id(client.self_status())
        bind = client.ip4()
    except TailscaleError as error:
        raise CliError(
            f"Tailscale mode needs Tailscale installed, running and logged in on this machine: {error}{_wsl_hint(svc)}"
        ) from error
    openssl: str | None = None
    if local_device_id(svc.home) is None:
        from .hub_cli import find_openssl

        openssl = require_openssl(find_openssl(load_network_config(svc.home)[0].openssl, svc.env))
    TailscaleTransport(client, (), svc.interface_for).require_ready(bind, True)
    if not svc.bind_available(bind):
        raise CliError(f"{bind} is not assigned to a local interface")
    config, _ = load_network_config(svc.home)
    _require_confirmed(
        svc,
        [
            "Turn the Tailscale network on:",
            f"  listener address: {bind} port {config.port} (this machine's Tailscale address)",
            f"  config.json network: tailscale (it is {config.network} now)",
            "  The listener accepts connections only from your own Tailscale devices, and only from peers you trust.",
            *([f"  identity: a new network identity for this machine, made with openssl at {openssl}"] if openssl is not None else []),
            *(
                [
                    f"  Windows firewall: one rule for ports 47829 and 47830 from {TAILSCALE_SCOPE} on the Tailscale interface only.",
                    "  The rule replaces the LAN rule. When the rule isn't there yet, the Windows prompt asks for your approval once.",
                ]
                if _on_windows()
                else []
            ),
            *(
                ["  At login: a task starts the listener when you sign in, as you and without administrator rights."]
                if options.at_login
                else []
            ),
            *(
                ["  LAN mode turns off: the listener restarts on the Tailscale address. allowedNetworks stays as it is and isn't used."]
                if config.network == "lan"
                else []
            ),
        ],
    )
    if openssl is not None:
        create_identity(svc, openssl)
    ingress.ensure_ingress_token(svc.home)
    return 0 if enable_lan(svc, bind, config.port, options.at_login, "tailscale") else 1


def _cmd_tailscale_off(svc: Services, args: Sequence[str]) -> int:
    make_parser("tailscale off").parse_args(args)
    config, _ = load_network_config(svc.home)
    if config.network != "tailscale":
        svc.out(f"Tailscale mode is not on (network is {config.network}); nothing changed.")
        return 0
    return _turn_off(svc)


Handler = Callable[[Services, Sequence[str]], int]


def _dispatch(handlers: Mapping[str, Handler], usage: str, svc: Services, args: Sequence[str]) -> int:
    if not args or args[0] not in handlers:
        raise UsageError(usage)
    return handlers[args[0]](svc, args[1:])


def _from_hub_cli(name: str) -> Handler:
    def run(svc: Services, args: Sequence[str]) -> int:
        from . import hub_cli

        handler: Handler = getattr(hub_cli, name)
        return handler(svc, args)

    return run


def _cmd_tailscale(svc: Services, args: Sequence[str]) -> int:
    return _dispatch({"on": _cmd_tailscale_on, "off": _cmd_tailscale_off}, "agent-tabs net tailscale: expected on or off", svc, args)


def _cmd_start(svc: Services, args: Sequence[str]) -> int:
    make_parser("lan start").parse_args(args)
    config = load_config(svc)
    if not network_enabled(config) or config.bind is None:
        raise CliError("the network is off or has no bind address; run agent-tabs net lan on --bind <address> in a terminal")
    require_tls()
    if local_device_id(svc.home) is None:
        raise CliError("this machine has no identity; run agent-tabs net lan setup")
    started = start_listener(svc)
    svc.record("lan-start", bind=config.bind, ok=int(started))
    kind = "Tailscale" if config.network == "tailscale" else "LAN"
    svc.notify(f"{kind} listener started at {config.bind}" if started else f"{kind} listener start failed")
    return 0 if started else 1


def _cmd_upgrade(svc: Services, args: Sequence[str]) -> int:
    make_parser("lan upgrade").parse_args(args)
    require_tls()
    from ..sync import try_lock

    # Not file_lock: it takes over a lock after 10 s, and an upgrade holds this one for minutes.
    lock = str(net_dir_for(svc.home) / "upgrade.lock")
    if not try_lock(lock, UPGRADE_LOCK_STALE_MS):
        return 0
    try:
        return _upgrade_listener(svc)
    finally:
        remove_file(lock)


# Runs unattended, so it stops the old listener only when a replacement can be expected to start.
def _upgrade_listener(svc: Services) -> int:
    version = svc.build().version
    info = live_listener(svc.home)
    if info is None or not is_older(info, version):
        return 0
    blocker = svc.start_blocker(svc.home)
    python = svc.interpreter_of(info.pid)
    if blocker is not None or python is None:
        svc.record("lan-upgrade", ok=0, kept=blocker or "the running interpreter is unknown")
        return 1
    # The checks take seconds, so another command can have replaced the listener meanwhile.
    current = live_listener(svc.home)
    if current is None or current.pid != info.pid:
        return 0
    if not _stop_for_upgrade(svc, info.pid):
        svc.record("lan-upgrade", ok=0, kept="the listener did not stop")
        return 1
    started = _respawn(svc, python, version)
    svc.record("lan-upgrade", ok=int(started))
    if not started:
        svc.notify("The network listener did not restart after the update; run agent-tabs net lan start")
    return 0 if started else 1


def _stop_for_upgrade(svc: Services, pid: int) -> bool:
    def gone() -> bool:
        return not pid_alive(pid) or read_listener(svc.home) is None

    request_stop(svc.home)
    if _wait_for(gone, svc.upgrade_stop_wait_s):
        return True
    try:
        os.remove(stop_file(svc.home))
    except FileNotFoundError:
        return _wait_for(gone, svc.upgrade_stop_wait_s)
    except OSError:
        pass
    return gone()


def _respawn(svc: Services, python: str, version: str) -> bool:
    for attempt, interpreter in enumerate((python, python, sys.executable)):
        if attempt:
            time.sleep(svc.upgrade_retry_wait_s)
        child = svc.spawn_with(svc.home, svc.server_port, interpreter)
        if child is None:
            continue
        if _listening(svc, child, version):
            return True
        if child.poll() is None:
            return False
    return False


# poll() reaps an exited child, which pid_alive would report as running.
def _listening(svc: Services, child: subprocess.Popen[bytes], version: str) -> bool:
    def up() -> bool:
        info = live_listener(svc.home)
        return info is not None and not is_older(info, version)

    _wait_for(lambda: up() or child.poll() is not None, svc.upgrade_start_wait_s)
    return up()


def _cmd_stop(svc: Services, args: Sequence[str]) -> int:
    make_parser("lan stop").parse_args(args)
    stopped = _stop_listener(svc)
    svc.record("lan-stop", ok=int(stopped))
    return 0 if stopped else 1


def _cmd_off(svc: Services, args: Sequence[str]) -> int:
    make_parser("off").parse_args(args)
    return _turn_off(svc)


def _turn_off(svc: Services) -> int:
    net_dir_for(svc.home)
    try:
        set_network(svc.home, {"network": "off", **({"discoverable": False} if load_network_config(svc.home)[0].discoverable else {})})
    except CliError as error:
        svc.err(f"warning: {error}; the network counts as off until config.json is fixed")
    generation = bump_generation(svc.home)
    svc.out(f"The network is off; the policy generation is {generation}. Requests already handed off may still finish.")
    svc.record("off", generation=generation)
    stopped = _stop_listener(svc)
    login_removed = _remove_login(svc)
    firewall_removed = _remove_firewall(svc)
    return 0 if stopped and login_removed and firewall_removed else 1


def _read_certificate(path: str) -> tuple[bytes, str]:
    try:
        size = os.path.getsize(path)
        if size > _MAX_CERT_BYTES:
            raise CliError(f"{path} is too large to be a certificate")
        with open(path, encoding="ascii") as handle:
            text = handle.read()
        der = der_from_pem(text)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise CliError(f"{path} is not a PEM certificate: {error}") from error
    pem = ssl.DER_cert_to_PEM_cert(der)
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=pem)
    except ssl.SSLError as error:
        raise CliError(f"{path} does not hold a usable certificate: {error}") from error
    return der, pem


def _address(text: str) -> str:
    try:
        ip = ipaddress.ip_address(text) if "%" not in text else None
    except ValueError:
        ip = None
    if ip is None or ip.is_unspecified or ip.is_multicast:
        raise CliError("--address must be the IPv4 or IPv6 address of one machine, without a zone")
    return str(ip)


def store_peer(svc: Services, identity: str, pem: str, address: str, label: str) -> tuple[PeerGrant, bool]:
    try:
        saved = save_peer(svc.home, identity, pem, address, label)
    except LabelTaken as error:
        raise CliError(str(error)) from error
    with contextlib.suppress(HubStateError):
        clear_removed(svc.home, identity)
    return saved


def _cmd_trust(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("trust")
    parser.add_argument("cert")
    parser.add_argument("--id", required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("--label", required=True)
    options = parser.parse_args(args)
    der, pem = _read_certificate(options.cert)
    try:
        wanted = parse_device_id(options.id)
    except ValueError as error:
        raise CliError(f"--id is not a full device id: {error}") from error
    if hashlib.sha256(der).digest() != wanted:
        raise CliError("the certificate does not match the device id; read the id again from the other machine's screen")
    identity = format_digest(wanted)
    if identity == local_device_id(svc.home):
        raise CliError("that is this machine's own device id")
    address = _address(options.address)
    label: str = options.label
    if LABEL.fullmatch(label) is None:
        raise CliError("--label is 1 to 32 characters of a-z, 0-9 and -")
    policy = load_policy(svc.home)
    known = grant_for(policy, identity)
    if known is None and any(p.label == label for p in policy.peers):
        raise CliError(f"the label {label} belongs to another peer")
    if known is not None and known.address == address and peer_cert_path(svc.home, identity).is_file():
        svc.out(f"{known.label} is already trusted at {address}. Grants: {grants_text(known)}.")
        return 0
    if known is None:
        lines = [
            "Trust a new peer:",
            f"  label: {label}",
            f"  device id: {identity}",
            f"  address: {address}",
            "  grants: none; the peer can do nothing until you run agent-tabs net grant.",
        ]
    else:
        lines = [
            "Change the address of a trusted peer; its label and grants stay as they are:",
            f"  label: {known.label}",
            f"  device id: {identity}",
            f"  address: {known.address} -> {address}",
            f"  grants: {grants_text(known)}",
        ]
    _require_confirmed(svc, lines)
    result, is_new = store_peer(svc, identity, pem, address, label)
    svc.record("trust", device=identity, label=result.label, address=address, new=int(is_new))
    svc.notify(f"trusted peer {result.label} at {address}" if is_new else f"changed the address of peer {result.label}")
    svc.out(("Trusted " if is_new else "Updated the address of ") + f"{result.label} ({identity}) at {address}.")
    svc.out(f"Effective grants: {grants_text(result)}.")
    return 0


def _strip_extended(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\") and path[5:6] == ":":
        return path[4:]
    return path


def _is_remote_drive(path: str) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    root = os.path.splitdrive(path)[0] + "\\"
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetDriveTypeW.argtypes = (ctypes.c_wchar_p,)
    kernel32.GetDriveTypeW.restype = ctypes.c_uint
    return kernel32.GetDriveTypeW(root) == _DRIVE_REMOTE


def _has_link_component(path: str) -> bool:
    parts = Path(path).parts
    current = Path(parts[0])
    for part in parts[1:]:
        current = current / part
        try:
            status = os.lstat(current)
        except OSError:
            return True
        if stat.S_ISLNK(status.st_mode) or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def _local_folder(raw: str, subject: str) -> str:
    if not os.path.isabs(raw) or "\0" in raw or raw.startswith(("\\\\", "//")):
        raise CliError(f"{subject}: the path must be a local absolute path, not a network path")
    real = _strip_extended(os.path.realpath(raw))
    if real.startswith(("\\\\", "//")) or _is_remote_drive(real):
        raise CliError(f"{subject}: network folders are refused")
    if not os.path.isdir(real):
        raise CliError(f"{subject}: {real} is not a folder")
    if _has_link_component(real):
        raise CliError(f"{subject}: {real} passes through a symbolic link or reparse point")
    return real


def folder_grant(spec: str) -> FolderGrant:
    alias, separator, raw = spec.partition("=")
    if not separator or ALIAS.fullmatch(alias) is None:
        raise CliError("--folder needs <alias>=<absolute path>; an alias is 1 to 32 characters of a-z, 0-9 and -")
    real = _local_folder(raw, f"folder {alias}")
    status = os.stat(real)
    if status.st_ino == 0:
        raise CliError(f"folder {alias}: this file system reports no file identity for {real}")
    return FolderGrant(alias, real, status.st_dev, status.st_ino)


def _same_path(left: str, right: str) -> bool:
    def normal(path: str) -> str:
        return os.path.normcase(os.path.normpath(path))

    return normal(left) == normal(right) or normal(os.path.realpath(left)) == normal(right)


def claude_trusts(svc: Services, folder: str) -> bool:
    configured = svc.env.get("CLAUDE_CONFIG_DIR")
    path = Path(configured) / ".claude.json" if configured else Path(svc.user_home) / ".claude.json"
    try:
        data = parse(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    projects = data.get("projects") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
    if not isinstance(projects, dict):
        return False
    return any(
        isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True and _same_path(str(key), folder)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        for key, entry in projects.items()  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
    )


def codex_trusts(svc: Services, folder: str) -> bool:
    configured = svc.env.get("CODEX_HOME")
    path = Path(configured) / "config.toml" if configured else Path(svc.user_home) / ".codex" / "config.toml"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    inside = False
    for line in lines:
        if line.lstrip().startswith("["):
            table = _PROJECT_TABLE.fullmatch(line)
            inside = False
            if table is not None:
                quoted = table.group(1)
                try:
                    name = json.loads(quoted) if quoted.startswith('"') else quoted[1:-1]
                except ValueError:
                    continue
                inside = isinstance(name, str) and _same_path(name, folder)
        elif inside and _TRUST_LINE.fullmatch(line):
            return True
    return False


_TRUST_CHECKS: dict[str, tuple[Callable[[Services, str], bool], str]] = {
    "claude": (claude_trusts, "open Claude Code in that folder once and accept the trust prompt"),
    "codex": (
        codex_trusts,
        'open Codex in that folder once and trust it, or add [projects."<path>"] trust_level = "trusted" to ~/.codex/config.toml',
    ),
}


def _check_trusted(svc: Services, folders: Sequence[FolderGrant], agents: Sequence[str]) -> None:
    for folder in folders:
        for agent in agents:
            check, how = _TRUST_CHECKS[agent]
            if not check(svc, folder.path):
                raise CliError(f"{agent} has not trusted {folder.path}; {how}, then run grant again")


def _checked_models(models: Sequence[str]) -> list[str]:
    for model in models:
        if not 0 < len(model) <= _MAX_MODEL_CHARS or not model.isprintable():
            raise CliError("a --model value must be 1 to 128 printable characters")
    return list(models)


def _checked_sessions(sessions: Sequence[str]) -> list[str]:
    for session in sessions:
        if SESSION_ID.fullmatch(session) is None:
            raise CliError(f"{session!r} is not a valid session id")
    return list(sessions)


def _merged(old: Sequence[str], new: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*old, *new)))


def _cmd_grant(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("grant")
    parser.add_argument("label")
    parser.add_argument("--folder", action="append", default=[])
    parser.add_argument("--agent", action="append", default=[], choices=sorted(SUPPORTED_AGENTS))
    parser.add_argument("--model", action="append", default=[])
    parser.add_argument("--send", action="append", default=[])
    options = parser.parse_args(args)
    refuse_remote_origin(svc)
    if not (options.folder or options.agent or options.model or options.send):
        raise UsageError("agent-tabs net grant: name at least one of --folder, --agent, --model or --send")
    new_folders = [folder_grant(spec) for spec in options.folder]
    if len({f.alias for f in new_folders}) != len(new_folders):
        raise CliError("--folder repeats an alias")
    models, sessions = _checked_models(options.model), _checked_sessions(options.send)
    peer = _peer_by_label(load_policy(svc.home), options.label)
    agents = _merged(peer.agents, options.agent)
    kept = tuple(f for f in peer.folders if f.alias not in {n.alias for n in new_folders})
    folders = (*kept, *new_folders)
    _check_trusted(svc, new_folders, agents)
    _check_trusted(svc, [f for f in folders if f not in new_folders], [a for a in options.agent if a not in peer.agents])
    lines = [f"Add grants to {peer.label} ({peer.device_id}):"]
    lines += [f"  folder {f.alias} = {f.path} (st_dev {f.dev}, st_ino {f.ino})" for f in new_folders]
    lines += [f"  agent {a}" for a in options.agent if a not in peer.agents]
    lines += [f"  model {m}" for m in models if m not in peer.models]
    lines += [f"  send to session {s}" for s in sessions if s not in peer.send]
    lines.append("  A granted peer can start agents in the granted folders, within each agent's unattended permissions.")
    _require_confirmed(svc, lines)
    with file_lock(policy_path(svc.home)):
        policy = load_policy(svc.home)
        current = _peer_by_label(policy, options.label)
        kept = tuple(f for f in current.folders if f.alias not in {n.alias for n in new_folders})
        updated = replace(
            current,
            folders=(*kept, *new_folders),
            agents=_merged(current.agents, options.agent),
            models=_merged(current.models, models),
            send=_merged(current.send, sessions),
        )
        save_policy(svc.home, replace(policy, peers=tuple(updated if p.device_id == current.device_id else p for p in policy.peers)))
    svc.record(
        "grant",
        device=peer.device_id,
        folders=len(new_folders),
        agents=len(options.agent),
        models=len(models),
        send=len(sessions),
    )
    svc.notify(f"changed the grants of peer {peer.label}")
    svc.out(f"Effective grants of {peer.label}: {grants_text(updated)}.")
    return 0


def _cmd_revoke(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("revoke")
    parser.add_argument("label")
    options = parser.parse_args(args)
    refuse_remote_origin(svc)
    net_dir_for(svc.home)
    policy = load_policy(svc.home)
    peer = _peer_by_label(policy, options.label)
    remove_peer(svc.home, peer.device_id)
    generation = bump_generation(svc.home)
    svc.record("revoke", device=peer.device_id, generation=generation)
    svc.out(f"Revoked {peer.label} ({peer.device_id}); the policy generation is {generation}.")
    svc.out("Requests already handed off to a local tab may still finish. Revoking here removes no trust on the other machine.")
    if peer.member and policy.hub is not None:
        report = hubsync.announce_removal(svc.home, peer.device_id, svc.member_request or send_request)
        svc.record("hub-revoke", device=peer.device_id, told=len(report.told), queued=len(report.queued))
        if report.state_problem is None:
            svc.out("The hub key was replaced, and the other members were sent the removal and the new key.")
        for line in report.lines():
            svc.out(line)
    return 0


def _cmd_rename(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("rename")
    parser.add_argument("label")
    parser.add_argument("new_label")
    options = parser.parse_args(args)
    refuse_remote_origin(svc)
    new_label: str = options.new_label
    if LABEL.fullmatch(new_label) is None:
        raise CliError("a label is 1 to 32 characters of a-z, 0-9 and -")
    net_dir_for(svc.home)
    with file_lock(policy_path(svc.home)):
        policy = load_policy(svc.home)
        peer = _peer_by_label(policy, options.label)
        if new_label != peer.label and any(p.label == new_label for p in policy.peers):
            raise CliError(f"the label {new_label} belongs to another peer")
        renamed = replace(peer, label=new_label)
        save_policy(svc.home, replace(policy, peers=tuple(renamed if p.device_id == peer.device_id else p for p in policy.peers)))
    svc.record("rename", device=peer.device_id, label=new_label)
    svc.out(f"Renamed {peer.label} to {new_label} ({peer.device_id}). Its sessions now show as <session>@{new_label}.")
    return 0


def _folder_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


# Checks a folder against the home folder as given and as its real path, since a stored folder is a real path.
def _wide_folder(svc: Services, folder: str) -> str | None:
    homes = (svc.user_home, os.path.realpath(svc.user_home)) if svc.user_home else ("",)
    return next((problem for home in homes if (problem := wide_folder_problem(folder, home)) is not None), None)


def folder_defaults(svc: Services, config: NetworkConfig, folder: str | None) -> dict[str, list[str]]:
    if config.member_folders and config.outbound_folders:
        return {}
    session = os.path.abspath(folder if folder is not None else svc.cwd())
    _local_folder(session, "the session folder")
    found = default_member_folder(session, svc.user_home)
    default = None if found is None else _local_folder(found, "the default member folder")
    # Sharing a root, the home folder or a system folder with every member is far too wide, so set nothing and let
    # the user name a folder.
    if default is None or _wide_folder(svc, default) is not None:
        reason = _wide_folder(svc, session) or "it is too close to a system folder or another user's home"
        svc.err(
            f"warning: no default member folder was set, because the session folder {session} is too wide to share "
            f"with the hub ({reason}). Members can open no tabs on this machine, and its sessions can't reach them, "
            'until you name a folder: agent-tabs net folders add "<folder>" and agent-tabs net folders add --outbound "<folder>".'
        )
        return {}
    updates: dict[str, list[str]] = {}
    if not config.member_folders:
        updates["memberFolders"] = [default]
    if not config.outbound_folders:
        updates["outboundFolders"] = [default]
    return updates


def report_folders(svc: Services, config: NetworkConfig, updates: Mapping[str, Sequence[str]]) -> None:
    svc.out(f"member folders: {', '.join(updates.get('memberFolders', config.member_folders)) or 'none'}")
    svc.out(f"outbound folders: {', '.join(updates.get('outboundFolders', config.outbound_folders)) or 'none'}")


def _cmd_hub_create(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("hub create")
    parser.add_argument("--name")
    parser.add_argument("--folder")
    parser.add_argument("--with", dest="members", action="append", default=[])
    parser.add_argument("--bind")
    options = parser.parse_args(args)
    refuse_remote_origin(svc)
    config = load_config(svc)
    name: str = options.name if options.name is not None else default_label(device_name(svc), Policy())
    if LABEL.fullmatch(name) is None:
        raise CliError("--name is 1 to 32 characters of a-z, 0-9 and -")
    _local_folder(os.path.abspath(options.folder if options.folder is not None else svc.cwd()), "the session folder")
    updates = folder_defaults(svc, config, options.folder)
    net_dir_for(svc.home)
    with file_lock(policy_path(svc.home)):
        policy = load_policy(svc.home)
        if policy.hub is not None and not options.members:
            raise CliError(f"this machine is already in the hub {policy.hub.name} ({policy.hub.id}); run agent-tabs net hub leave first")
        if policy.hub is not None and options.name is not None and options.name != policy.hub.name:
            raise CliError(f"this machine is already in the hub {policy.hub.name} ({policy.hub.id}); --name {options.name} does not match")
        created = policy.hub is None
        hub = Hub(svc.new_hub_id(), name) if policy.hub is None else policy.hub
        if created:
            save_policy(svc.home, replace(policy, hub=hub))
    ensure_hub_key(svc.home, hub.id)
    if updates:
        set_network(svc.home, updates)
    svc.record("hub-create" if created else "hub-reuse", hub=hub.id)
    svc.out(f"{'Created' if created else 'Using'} the hub {hub.name} ({hub.id}).")
    report_folders(svc, config, updates)
    if options.members:
        from . import hub_cli

        return hub_cli.join_listed(svc, options.members, options.bind, options.folder)
    return 0


def _member_state(svc: Services, peer: PeerGrant) -> str:
    seen = read_presence(svc.home).get(peer.device_id)
    cached_at: int | None = None
    if os.path.exists(db_path(svc.home)):
        try:
            store = NetStore(svc.home)
            try:
                cached = store.get_inventory(peer.device_id)
            finally:
                store.close()
        except (NetStoreError, sqlite3.Error, OSError):
            cached = None
        cached_at = None if cached is None else cached[1]
    if seen is not None and (cached_at is None or seen.at_ms >= cached_at):
        if not seen.online:
            return "offline"
        if now_ms() - seen.at_ms <= OFFLINE_AFTER_MS:
            return "online"
        if cached_at is None:
            return "unknown"
    if cached_at is None:
        return "unknown"
    return "online" if now_ms() - cached_at <= OFFLINE_AFTER_MS else "offline"


def _cmd_hub_status(svc: Services, args: Sequence[str]) -> int:
    make_parser("hub status").parse_args(args)
    config = load_config(svc)
    policy = load_policy(svc.home)
    if policy.hub is None:
        svc.out("hub: none")
        return 0
    svc.out(f"hub: {policy.hub.name} ({policy.hub.id})")
    members = [p for p in policy.peers if p.member]
    if members:
        svc.out("members:")
        for peer in members:
            svc.out(f"  {peer.label}  {peer.device_id[:15]}  {peer.address}  {_member_state(svc, peer)}")
    else:
        svc.out("members: none")
    svc.out(f"member folders: {', '.join(config.member_folders) or 'none'}")
    if config.network != "tailscale":
        svc.out(f"allowed networks: {', '.join(config.allowed_networks) or 'none'}")
    return 0


def _cmd_hub_leave(svc: Services, args: Sequence[str]) -> int:
    make_parser("hub leave").parse_args(args)
    refuse_remote_origin(svc)
    net_dir_for(svc.home)
    policy = load_policy(svc.home)
    hub = policy.hub
    if hub is None:
        raise CliError("this machine is not in a hub")
    members = [p for p in policy.peers if p.member]
    report = hubsync.leave_hub(svc.home, svc.member_request or send_request)
    with file_lock(policy_path(svc.home)):
        policy = load_policy(svc.home)
        save_policy(svc.home, replace(policy, peers=tuple(p for p in policy.peers if not p.member), hub=None))
    for peer in members:
        remove_file(str(peer_cert_path(svc.home, peer.device_id)))
    remove_hub_state(svc.home)
    generation = bump_generation(svc.home)
    svc.record(
        "hub-leave", hub=hub.id, members=len(members), generation=generation, told=len(report.told), rotator=report.rotator or "none"
    )
    svc.out(f"Left the hub {hub.name} ({hub.id}); removed {len(members)} member(s); the policy generation is {generation}.")
    if report.rotator is not None:
        for line in report.lines("Not told directly: {names}."):
            svc.out(line)
        svc.out(f"{report.rotator} replaces the hub key and sends the departure and the new key to every remaining member.")
    elif members:
        for line in report.lines("Not told: {names}."):
            svc.out(line)
        svc.out(
            "No member accepted the key change, so the hub key is not replaced yet. The members keep trusting this machine until they revoke it."
        )
    svc.out("Requests already handed off to a local tab may still finish.")
    return 0


def _cmd_hub(svc: Services, args: Sequence[str]) -> int:
    handlers: dict[str, Handler] = {
        "create": _cmd_hub_create,
        "join": _from_hub_cli("join"),
        "status": _cmd_hub_status,
        "leave": _cmd_hub_leave,
    }
    return _dispatch(handlers, "agent-tabs net hub: expected create, join, status or leave", svc, args)


def _cmd_folders(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("folders")
    parser.add_argument("action", nargs="?", choices=("add", "remove"))
    parser.add_argument("path", nargs="?")
    parser.add_argument("--outbound", action="store_true")
    options = parser.parse_args(args)
    if options.action is not None:
        refuse_remote_origin(svc)
    config = load_config(svc)
    kind, key = ("outbound folder", "outboundFolders") if options.outbound else ("member folder", "memberFolders")
    folders = list(config.outbound_folders if options.outbound else config.member_folders)
    if options.action is None:
        if options.outbound:
            svc.out("outbound folders: " + (", ".join(folders) or "none"))
        else:
            svc.out("member folders: " + (", ".join(config.member_folders) or "none"))
            svc.out("outbound folders: " + (", ".join(config.outbound_folders) or "none"))
        # An older version could set the home folder or a root as the default, so name any such folder.
        for listed in config.member_folders:
            problem = _wide_folder(svc, listed)
            if problem is not None:
                svc.err(
                    f"warning: the member folder {listed} is too wide to share with the hub ({problem}). "
                    f'Remove it with agent-tabs net folders remove "{listed}" and add a folder inside it.'
                )
        return 0
    path: str | None = options.path
    if path is None:
        raise UsageError(f"agent-tabs net folders {options.action}: expected an absolute path")
    if options.action == "add":
        real = _local_folder(path, kind)
        problem = None if options.outbound else _wide_folder(svc, real)
        if problem is not None:
            raise CliError(f"{kind}: {real} is too wide to share with the hub ({problem}); add a folder inside it instead")
        if any(_folder_key(f) == _folder_key(real) for f in folders):
            svc.out(f"{real} is already an {kind}." if options.outbound else f"{real} is already a {kind}.")
            return 0
        folders.append(real)
    else:
        if not os.path.isabs(path):
            raise CliError(f"{kind}: the path must be an absolute path")
        wanted = {_folder_key(path), _folder_key(os.path.realpath(path))}
        kept = [f for f in folders if _folder_key(f) not in wanted]
        if len(kept) == len(folders):
            flag = " --outbound" if options.outbound else ""
            raise CliError(f"{path} is not {'an' if options.outbound else 'a'} {kind}; agent-tabs net folders{flag} lists them")
        folders = kept
    set_network(svc.home, {key: folders})
    svc.record("folders", action=options.action, count=len(folders), **({"kind": "outbound"} if options.outbound else {}))
    svc.out(f"{kind}s: " + (", ".join(folders) if folders else "none"))
    return 0


def _cmd_lan(svc: Services, args: Sequence[str]) -> int:
    handlers: dict[str, Handler] = {"setup": _cmd_setup, "on": _cmd_on, "start": _cmd_start, "stop": _cmd_stop, "upgrade": _cmd_upgrade}
    return _dispatch(handlers, "agent-tabs net lan: expected setup, on, start or stop", svc, args)


def _cmd_auto_update(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("auto-update")
    parser.add_argument("action", nargs="?", choices=("on", "off", "status"), default="status")
    options = parser.parse_args(args)
    if options.action != "status":
        refuse_remote_origin(svc)
        set_network(svc.home, {"autoUpdate": options.action == "on"})
        svc.record("auto-update", state=options.action)
        svc.out(
            "Unattended update is on. A join from a machine on a newer ide-agent-tabs updates this machine's plugin from its own marketplace, at most once an hour for each machine."
            if options.action == "on"
            else "Unattended update is off. A join from a machine on a newer ide-agent-tabs sends this machine's sessions a notice with the update command."
        )
        return 0
    svc.out(f"unattended update: {'on' if selfupdate.auto_update_enabled(svc.home) else 'off'}")
    command = svc.update_command()
    svc.out(f"update command: {command.display if command is not None else 'none known for this install'}")
    return 0


def _wsl_hint(svc: Services) -> str:
    if not wsl.is_wsl(svc.env):
        return ""
    return (
        ". This is WSL. Its sessions use the Windows host's network through the WSL link, so run this command in a "
        "Windows shell instead. `agent-tabs net wsl status` shows the link."
    )


def _server_link_status(svc: Services) -> dict[str, Any] | None:
    try:
        return link.local_status(svc.home)
    except link.LinkError:
        return None


def wsl_lines(svc: Services, config: NetworkConfig) -> list[str]:
    if wsl.is_wsl(svc.env):
        if config.network != "off":
            return ["wsl link: not used, because this distribution has its own network turned on"]
        if not config.wsl_link:
            return ["wsl link: off (`agent-tabs net wsl on` turns it on)"]
        if not wsl.interop_enabled():
            return ["wsl link: not available, because Windows interop is off in this distribution"]
        host = wsl.find_host(svc.env)
        if host is None:
            return ["wsl link: no Windows host found with Agent Tabs installed and its server run once"]
        if host.network == "off":
            return [f"wsl link: waiting, because the network is off on the Windows host ({host.home_windows})"]
        if not host.link:
            return ["wsl link: off on the Windows host (`agent-tabs net wsl on` there turns it on)"]
        status = _server_link_status(svc)
        label = wsl.guest_label(svc.env)
        if status is None or status.get("role") != "guest":
            return [f"wsl link: not linked yet; the link starts with the next agent session here (host network: {host.network})"]
        if status.get("connected") is True:
            return [
                f"wsl link: linked to the Windows host as {label} (host network: {host.network}, host version {status.get('hostVersion')})"
            ]
        return [f"wsl link: not linked: {status.get('problem')}"]
    if not _on_windows():
        return []
    if not config.wsl_link:
        return ["wsl link: off (`agent-tabs net wsl on` turns it on)"]
    if not network_enabled(config):
        return []
    status = _server_link_status(svc)
    guests = status.get("guests") if status is not None else None
    return [f"wsl guests: {', '.join(guests) if isinstance(guests, list) and guests else 'none linked'}"]


def _cmd_wsl(svc: Services, args: Sequence[str]) -> int:
    parser = make_parser("wsl")
    parser.add_argument("action", nargs="?", choices=("on", "off", "status"), default="status")
    options = parser.parse_args(args)
    if options.action != "status":
        refuse_remote_origin(svc)
        set_network(svc.home, {"wslLink": options.action == "on"})
        svc.record("wsl-link", state=options.action)
        svc.out(
            "The WSL link is on. WSL sessions on this machine use the Windows host's network and hub."
            if options.action == "on"
            else "The WSL link is off. It ends within a minute, and WSL and Windows sessions no longer see each other."
        )
        return 0
    config, _ = load_network_config(svc.home)
    lines = wsl_lines(svc, config)
    for line in lines or ["wsl link: not used on this platform"]:
        svc.out(line)
    return 0


def _sync_launcher(svc: Services) -> None:
    try:
        changed = svc.sync_launcher(svc.home)
    except (LoginTaskError, OSError) as error:
        svc.record("launcher", ok=0)
        svc.err(f"warning: {error}")
        return
    if changed is not None:
        svc.record("launcher", ok=1)
        svc.err(changed)


def main(argv: Sequence[str], services: Services | None = None) -> int:
    svc = services or default_services()
    if svc.migrator is not None:
        try:
            svc.migrator.start(svc.home, svc.cwd())
        except MIGRATION_ERRORS as error:
            svc.record("migrate-failed", error=type(error).__name__)
    _sync_launcher(svc)
    handlers: dict[str, Handler] = {
        "id": _cmd_id,
        "status": _cmd_status,
        "off": _cmd_off,
        "trust": _cmd_trust,
        "grant": _cmd_grant,
        "revoke": _cmd_revoke,
        "rename": _cmd_rename,
        "lan": _cmd_lan,
        "tailscale": _cmd_tailscale,
        "hub": _cmd_hub,
        "folders": _cmd_folders,
        "discoverable": _from_hub_cli("discoverable"),
        "auto-update": _cmd_auto_update,
        "networks": _from_hub_cli("networks"),
        "find": _from_hub_cli("find"),
        "wsl": _cmd_wsl,
    }
    try:
        if not argv or argv[0] not in handlers:
            raise UsageError("expected a command")
        return handlers[argv[0]](svc, list(argv[1:]))
    except UsageError as error:
        svc.err(f"{error}\nUsage: {_GRAMMAR}")
        return 2
    except (
        CliError,
        ConfirmError,
        PolicyError,
        NetStoreError,
        CertgenError,
        SecretsError,
        ingress.IngressTokenError,
        elevation.ElevationError,
        PairingError,
        InterfaceError,
        FirewallError,
        OSError,
    ) as error:
        svc.err(f"error: {error}")
        return 1
