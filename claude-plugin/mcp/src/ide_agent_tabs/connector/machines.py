"""Which machines Claude Duet may reach through this connector.

The connector's workspace is an outbound folder, so the shared server would let Duet reach every machine this one
reaches: hub members, linked WSL distributions, peers trusted by hand, Rex hosts and machines that use this one as
their Rex host. This list narrows that. Hub members and WSL distributions start allowed, because the owner asked for
every PC on the hub. Peers trusted by hand, both kinds of Rex machine and any label the connector can't place start
denied, until the person runs `connector machines allow`. A choice is kept by label, so it carries over to whatever
machine holds that label later.

The connector checks the list before it calls the shared server, so a denied machine's sessions never reach Duet and
a send to one never leaves this machine, and it withholds messages from one. A list that can't be read denies every
other machine.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from typing import Any

from ..files import file_lock, read_text_if_exists, write_atomically
from ..jsjson import parse, stringify
from .oauth import connector_dir

MACHINES_FILE = "machines.json"
# What list_machines calls the connector's own machine, whose sessions are always reachable, since the person runs the
# connector there. Inside this module the own machine is None, never a label, so a peer that happens to be labelled
# "local" gets no free pass.
LOCAL = "local"
HUB, WSL, PEER, REX, UNKNOWN = "hub", "wsl", "peer", "rex", "unknown"
ALLOWED_BY_DEFAULT = frozenset((HUB, WSL))
LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


def machines_path(home: str) -> str:
    return os.path.join(connector_dir(home), MACHINES_FILE)


def valid_label(label: object) -> bool:
    return isinstance(label, str) and LABEL.fullmatch(label) is not None


def load_choices(home: str) -> dict[str, bool] | None:
    """The person's own allow and deny choices, by label. None when the file can't be read, which denies all."""
    try:
        text = read_text_if_exists(machines_path(home))
    except OSError:
        return None
    if text is None:
        return {}
    try:
        value = parse(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    choices: dict[str, bool] = {}
    for key, flag in (("allow", True), ("deny", False)):
        labels: Any = value.get(key, [])  # pyright: ignore[reportUnknownMemberType]
        if not isinstance(labels, list):
            return None
        for label in labels:  # pyright: ignore[reportUnknownVariableType]
            if not valid_label(label):
                return None
            choices[label] = flag  # pyright: ignore[reportArgumentType]
    return choices


def save_choice(home: str, label: str, allowed: bool) -> None:
    if not valid_label(label):
        raise ValueError(f"{label!r} is not a machine label")
    # Under a file lock, so an allow and a deny run at once can't lose either.
    with file_lock(machines_path(home)):
        choices = load_choices(home)
        if choices is None:
            raise ValueError(f"{machines_path(home)} can't be read; fix or delete it first")
        choices[label] = allowed
        body = {
            "allow": sorted(name for name, flag in choices.items() if flag),
            "deny": sorted(name for name, flag in choices.items() if not flag),
        }
        write_atomically(machines_path(home), stringify(body, 2) + "\n")


def known_kinds(home: str) -> dict[str, str]:
    """The kind of every machine label this one can reach, from its own settings. It opens no connection.

    It follows the shared server's routing: a send to `<id>@<label>` goes to a hub peer when the network is on and a
    peer holds that label, and otherwise to a Rex host or a machine that uses this one as its Rex host. A label is a
    WSL guest only when the link says so, never because of its shape, so a remote machine named wsl-box is unknown.
    """
    kinds: dict[str, str] = {}
    try:
        from ..net.rex_transport import configured_hosts
        from ..profiles import rex_host_name

        for host in configured_hosts(home):
            kinds[rex_host_name(host)] = REX
    except Exception:  # noqa: BLE001, S110 - unreadable Rex settings leave those hosts unknown, which denies them
        pass
    try:
        from ..net import rex_inbox

        if rex_inbox.inbox_enabled(home):
            for label in rex_inbox._load_peers(home).values():  # pyright: ignore[reportPrivateUsage]
                kinds[label] = REX
    except Exception:  # noqa: BLE001, S110 - an unreadable Rex inbox leaves those machines unknown, which denies them
        pass
    try:
        from ..net import link
        from ..net.link_host import LINK_PREFIX
        from ..net.transport import network_enabled

        if network_enabled(link.load_config(home)):
            for peer in link.effective_policy(home).peers:
                # The WSL link names a guest link:<label> on the host and the host link:host in a guest.
                if peer.device_id.startswith(LINK_PREFIX):
                    kinds[peer.label] = WSL
                else:
                    kinds[peer.label] = HUB if peer.member else PEER
    except Exception:  # noqa: BLE001, S110 - an unreadable policy leaves the peers unknown, which denies them
        pass
    return kinds


def kind_of(label: str, kinds: Mapping[str, str]) -> str:
    return kinds.get(label, UNKNOWN)


def is_allowed(label: str | None, kinds: Mapping[str, str], choices: Mapping[str, bool] | None) -> bool:
    """Whether Duet may reach the machine: None is the connector's own machine."""
    if label is None:
        return True
    if not valid_label(label) or choices is None:
        return False
    chosen = choices.get(label)
    if chosen is not None:
        return chosen
    return kind_of(label, kinds) in ALLOWED_BY_DEFAULT


def target_label(to: object) -> str | None:
    """The machine a send_message `to` names, or None for a session on this machine.

    It reads `to` with the same parsers the shared server routes by, so a target the connector reads as local is one
    the shared server delivers locally too.
    """
    if not isinstance(to, str) or "@" not in to:
        return None
    from ..net.outbound import parse_remote_name, parse_remote_target

    target = parse_remote_target(to) or parse_remote_name(to)
    return None if target is None else target[1]


def sender_label(sender: object) -> str | None:
    """The machine a message came from: None for this machine, "" when the sender can't be placed.

    The network delivers a remote message from `<session>@<label>`, or `<label>-remote` for an older peer, with the
    agent "remote"; its own notices come from net-notice.
    """
    if not isinstance(sender, dict):
        return ""
    agent, given = sender.get("agent"), sender.get("id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if agent != "remote":
        return None
    if given == "net-notice":
        return None
    if not isinstance(given, str):
        return ""
    if "@" in given:
        label = given.rsplit("@", 1)[1]
    elif given.endswith("-remote"):
        label = given[: -len("-remote")]
    else:
        return ""
    return label if valid_label(label) else ""


def row_label(row: Mapping[str, Any]) -> str | None:
    """The machine a list_sessions row is on: None for this machine, "" for a remote row with no usable label."""
    if row.get("route") != "remote":
        return None
    remote = row.get("remote")
    label = remote.get("label") if isinstance(remote, dict) else None  # pyright: ignore[reportUnknownMemberType]
    return label if valid_label(label) else ""  # pyright: ignore[reportReturnType]


def summary(rows: Iterable[Mapping[str, Any]], kinds: Mapping[str, str], choices: Mapping[str, bool] | None) -> list[dict[str, Any]]:
    """One entry per machine: from the session rows the shared server listed, plus every label the settings know."""
    counts: dict[str | None, list[int]] = {None: [0, 0]}
    for label in kinds:
        counts.setdefault(label, [0, 0])
    for row in rows:
        label = row_label(row)
        if label == "":
            continue
        remote = row.get("remote")
        offline = isinstance(remote, dict) and remote.get("offline") is True  # pyright: ignore[reportUnknownMemberType]
        counts.setdefault(label, [0, 0])[1 if offline else 0] += 1
    machines: list[dict[str, Any]] = []
    for label in sorted(counts, key=lambda name: (name is not None, name or "")):
        allowed = is_allowed(label, kinds, choices)
        name = LOCAL if label is None else label
        entry: dict[str, Any] = {"machine": name, "kind": LOCAL if label is None else kind_of(label, kinds), "allowed": allowed}
        if label is not None and not allowed:
            entry["note"] = f"not allowed; the person can run agent-tabs connector machines allow {label}"
            machines.append(entry)
            continue
        live, offline = counts[label]
        if label is None or live:
            entry["state"] = "online"
        else:
            entry["state"] = "offline" if offline else "unknown"
        entry["sessions"] = live + offline
        machines.append(entry)
    return machines
