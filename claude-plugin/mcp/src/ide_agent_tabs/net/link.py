from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from ..home import agent_tabs_home
from . import wsl
from .link_guest import LinkClient
from .link_host import CALL_TIMEOUT_S, HOST_PEER, LinkError, LinkHub, guest_peer_id, is_link_peer, member_grant
from .policy import DEFAULT_PORT, NetworkConfig, PeerGrant, Policy, load_network_config, load_policy
from .transport import network_enabled

LINK_PATH = "/net/link"
LINK_ORIGIN_REFUSAL = "refused: a peer machine started this process, and a process a peer started can't use the WSL link"
ROLE_CACHE_S = 5.0
PEERS_CACHE_S = 15.0
GUESTS_CACHE_S = 5.0
LOCAL_TIMEOUT_MS = 130_000

_lock = threading.Lock()
_clients: dict[str, LinkClient] = {}
_hubs: dict[str, LinkHub] = {}
_roles: dict[str, tuple[float, wsl.Host | None]] = {}
_peers: dict[str, tuple[float, dict[str, Any]]] = {}
_guests: dict[str, tuple[float, list[str]]] = {}
_servers: set[str] = set()


def _key(home: str) -> str:
    return os.path.abspath(home)


def reset() -> None:
    with _lock:
        clients, hubs = list(_clients.values()), list(_hubs.values())
        _clients.clear()
        _hubs.clear()
        _roles.clear()
        _peers.clear()
        _guests.clear()
        _servers.clear()
    for client in clients:
        client.stop()
    for hub in hubs:
        hub.close()


def guest_host(home: str) -> wsl.Host | None:
    if not wsl.is_wsl():
        return None
    key = _key(home)
    # Only the user's own home links by itself; a test home or a second home names its host with the variable.
    if key != _key(agent_tabs_home({})) and not os.environ.get(wsl.HOST_HOME_ENV):
        return None
    now = time.monotonic()
    with _lock:
        cached = _roles.get(key)
    if cached is not None and now - cached[0] < ROLE_CACHE_S:
        return cached[1]
    own, _ = load_network_config(home)
    host = wsl.find_host() if own.network == "off" and own.wsl_link and wsl.interop_enabled() else None
    found = host if host is not None and host.network != "off" and host.link else None
    with _lock:
        _roles[key] = (now, found)
    return found


def is_guest(home: str) -> bool:
    return guest_host(home) is not None


def client_for(home: str) -> LinkClient | None:
    with _lock:
        return _clients.get(_key(home))


def hub_for(home: str) -> LinkHub | None:
    with _lock:
        return _hubs.get(_key(home))


def _local_server(home: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    from ..server_copy import read_port
    from ..shared.client import request, running_servers
    from ..shared.state import PORT_OPTION_ENV, parse_port

    # A home can have a server on each of two ports, and only one of them holds the link, so each one is asked in turn.
    problem = "the Agent Tabs server is not running on this machine"
    text = json.dumps(payload, separators=(",", ":"))
    for port, token in running_servers(home, [parse_port(os.environ.get(PORT_OPTION_ENV)) or 0, read_port(home) or 0]):
        reply = request(port, "POST", LINK_PATH, token, LOCAL_TIMEOUT_MS, text)
        try:
            body = json.loads(reply.body) if reply is not None and reply.status == 200 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            problem = "the Agent Tabs server on this machine did not answer the link request"
        elif body.get("error") is not None:  # pyright: ignore[reportUnknownMemberType]
            problem = str(body["error"])  # pyright: ignore[reportUnknownArgumentType]
        else:
            return body  # pyright: ignore[reportUnknownVariableType]
    raise LinkError(problem)


def _guest_call(home: str, op: str, args: Mapping[str, Any], timeout_s: float = CALL_TIMEOUT_S) -> dict[str, Any]:
    client = client_for(home)
    if client is not None:
        return client.call(op, args, timeout_s)
    return _local_server(home, {"op": "proxy", "call": op, "args": dict(args), "timeout": timeout_s})


def host_view(home: str) -> dict[str, Any] | None:
    key = _key(home)
    now = time.monotonic()
    with _lock:
        cached = _peers.get(key)
    if cached is not None and now - cached[0] < PEERS_CACHE_S:
        return cached[1]
    try:
        found = _guest_call(home, "peers", {})
    except LinkError:
        return None if cached is None else cached[1]
    with _lock:
        _peers[key] = (now, found)
    return found


def forget_host_view(home: str) -> None:
    with _lock:
        _peers.pop(_key(home), None)


def _string_list(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []  # pyright: ignore[reportUnknownVariableType]


def _merged(own: tuple[str, ...], extra: list[str]) -> tuple[str, ...]:
    return own + tuple(folder for folder in extra if folder not in own)


def load_config(home: str) -> NetworkConfig:
    config, _ = load_network_config(home)
    host = guest_host(home)
    if host is None:
        return config
    view = host_view(home) or {}
    return replace(
        config,
        network=host.network,
        outbound_folders=_merged(config.outbound_folders, wsl.to_guest_folders(_string_list(view.get("outboundFolders")))),
        member_folders=_merged(config.member_folders, wsl.to_guest_folders(_string_list(view.get("memberFolders")))),
    )


def host_label(labels: set[str]) -> str:
    label, number = wsl.HOST_LABEL, 1
    while label in labels:
        label, number = f"{wsl.HOST_LABEL}-host" + ("" if number == 1 else f"-{number}"), number + 1
    return label


def _guest_policy(home: str) -> Policy:
    view = host_view(home)
    if view is None:
        return Policy()
    peers: list[PeerGrant] = []
    listed = view.get("peers")
    for item in listed if isinstance(listed, list) else []:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("label"), str):  # pyright: ignore[reportUnknownMemberType]
            peers.append(member_grant(item["id"], item["label"], item))  # pyright: ignore[reportUnknownArgumentType]
    peers.append(member_grant(HOST_PEER, host_label({peer.label for peer in peers})))
    generation = view.get("generation")
    return Policy(peers=tuple(peers), generation=generation if isinstance(generation, int) and not isinstance(generation, bool) else 0)


def connected_guests(home: str) -> list[str]:
    hub = hub_for(home)
    if hub is not None:
        return hub.connected()
    key = _key(home)
    with _lock:
        serving = key in _servers
    if serving or sys.platform != "win32":
        return []
    config, _ = load_network_config(home)
    if not network_enabled(config) or not config.wsl_link:
        return []
    now = time.monotonic()
    with _lock:
        cached = _guests.get(key)
    if cached is not None and now - cached[0] < GUESTS_CACHE_S:
        return cached[1]
    try:
        found = _string_list(_local_server(home, {"op": "guests"}).get("guests"))
    except LinkError:
        found = []
    with _lock:
        _guests[key] = (now, found)
    return found


def effective_policy(home: str) -> Policy:
    if is_guest(home):
        return _guest_policy(home)
    policy = load_policy(home)
    guests = connected_guests(home)
    if not guests:
        return policy
    taken = {peer.label for peer in policy.peers}
    extra = tuple(member_grant(guest_peer_id(label), label) for label in guests if label not in taken)
    return replace(policy, peers=policy.peers + extra)


# A peer saved after a guest linked can hold the guest's label; the guest stays out of the policy then, and the label
# names neither of them for sure.
def guest_clash(home: str, label: str) -> bool:
    return not is_guest(home) and label in connected_guests(home)


def send_request(
    home: str,
    peer_device_id: str,
    op: str,
    body: Mapping[str, Any],
    *,
    timeout: float = 30,
    port: int = DEFAULT_PORT,
    request_id: str | None = None,
) -> dict[str, Any]:
    from .client import NetClientError
    from .client import send_request as dial

    request = {"id": request_id or secrets.token_hex(16), "op": op, "body": dict(body)}
    try:
        if is_guest(home):
            reply = _guest_call(home, "request", {"peer": peer_device_id, "request": request, "timeout": timeout}, timeout + 5).get("reply")
        elif is_link_peer(peer_device_id):
            label = peer_device_id[len(guest_peer_id("")) :]
            hub = hub_for(home)
            if hub is not None:
                reply = hub.call_guest(label, HOST_PEER, request, timeout)
            else:
                reply = _local_server(home, {"op": "guest-call", "guest": label, "request": request, "timeout": timeout}).get("reply")
        else:
            return dial(home, peer_device_id, op, body, timeout=timeout, port=port, request_id=request_id)
    except LinkError as error:
        raise NetClientError(str(error)) from error
    if not isinstance(reply, dict):
        raise NetClientError("the WSL link returned a reply that is not valid")
    return reply  # pyright: ignore[reportUnknownVariableType]


def _number(value: object, default: float) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 120 else default


def handle_local(
    home: str,
    payload: object,
    dispatch: Callable[[str, object], dict[str, Any]],
    log: Callable[[str], None],
    from_peer: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"error": "send a JSON object"}
    # The token is readable by every local process, a tab a peer opened among them, and the link reaches every peer.
    if from_peer():
        return {"error": LINK_ORIGIN_REFUSAL}
    op = payload.get("op")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    try:
        if op == "status":
            return status(home)
        if op == "proxy":
            client = client_for(home)
            call, args = payload.get("call"), payload.get("args")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if client is None or call not in ("peers", "request") or not isinstance(args, dict):
                raise LinkError("this server holds no WSL link to a Windows host")
            return client.call(call, args, _number(payload.get("timeout"), CALL_TIMEOUT_S))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        if is_guest(home) or wsl.is_wsl():
            raise LinkError("this server is a WSL guest and serves no guests")
        hub = _ensure_hub(home, dispatch, log)
        if op == "guests":
            return {"guests": hub.connected(), "versions": hub.guest_versions()}
        if op == "guest-call":
            label, request = payload.get("guest"), payload.get("request")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if not isinstance(label, str) or not isinstance(request, dict):
                raise LinkError("send {guest, request}")
            return {"reply": hub.call_guest(label, HOST_PEER, request, _number(payload.get("timeout"), CALL_TIMEOUT_S))}  # pyright: ignore[reportUnknownMemberType]
        return hub.handle(payload)
    except LinkError as error:
        return {"error": str(error)}


def _wake_poller(home: str) -> None:
    from . import poller

    poller.wake(home)


def _ensure_hub(home: str, dispatch: Callable[[str, object], dict[str, Any]], log: Callable[[str], None]) -> LinkHub:
    key = _key(home)
    with _lock:
        hub = _hubs.get(key)
        if hub is None:
            hub = _hubs[key] = LinkHub(home, dispatch, log, on_connect=lambda _peer: _wake_poller(home))
        return hub


def sync(home: str, dispatch: Callable[[str, object], dict[str, Any]], log: Callable[[str], None]) -> None:
    key = _key(home)
    wanted = is_guest(home)
    with _lock:
        _servers.add(key)
        client = _clients.get(key)
        if wanted and client is None:

            def linked() -> None:
                forget_host_view(home)
                _wake_poller(home)

            client = _clients[key] = LinkClient(home, dispatch, log, find_host=lambda: guest_host(home), on_connect=linked)
            start, stop = client, None
        elif not wanted and client is not None:
            del _clients[key]
            start, stop = None, client
        else:
            start = stop = None
    if start is not None:
        start.start()
    if stop is not None:
        stop.stop()


def close(home: str) -> None:
    key = _key(home)
    with _lock:
        client, hub = _clients.pop(key, None), _hubs.pop(key, None)
        _servers.discard(key)
    if client is not None:
        client.stop()
    if hub is not None:
        hub.close()


def local_status(home: str) -> dict[str, Any]:
    return _local_server(home, {"op": "status"})


def status(home: str) -> dict[str, Any]:
    client = client_for(home)
    if client is not None:
        return client.status()
    hub = hub_for(home)
    if hub is not None:
        return {"role": "host", "guests": hub.connected(), "versions": hub.guest_versions()}
    return {"role": None}
