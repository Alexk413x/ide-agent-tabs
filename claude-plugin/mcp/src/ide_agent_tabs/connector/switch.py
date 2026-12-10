"""The connector's on switch. It is off until the person turns it on, in their own terminal, with a typed yes.

The connector is reachable from the public internet once Funnel publishes it, so it never runs by default.
`connector enable` writes connector/enabled.json after the person types yes at a console. That stops an agent that
runs commands the usual way, but it is a speed bump, not a lock: a program running as the same user can fake a
console or write the file itself. `connector serve` refuses to start while the switch is off, and the running server
reads the switch on every request, so `connector disable` closes it at once.
"""

from __future__ import annotations

import os

from ..clock import iso, now_ms
from ..files import read_text_if_exists, remove_file, write_atomically
from ..jsjson import parse, stringify
from .oauth import connector_dir

ENABLED_FILE = "enabled.json"

WARNING = (
    "The Claude Duet connector is a public web server. Once Tailscale Funnel publishes it, anyone on the internet",
    "can reach its address. It answers only Anthropic's addresses and the pairing page, and a Claude account needs",
    "a pairing code from this machine to connect. A connected Claude can list and message the agent sessions on",
    "this machine and on every machine of your hub, and those agents can run commands.",
    "",
    "Type yes only if you are the one at this keyboard and you asked for this.",
    "Turn it off any time with: agent-tabs connector disable",
)


def enabled_path(home: str) -> str:
    return os.path.join(connector_dir(home), ENABLED_FILE)


def is_enabled(home: str) -> bool:
    try:
        text = read_text_if_exists(enabled_path(home))
        value = parse(text) if text else None
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(value, dict) and value.get("enabled") is True


def enable(home: str) -> None:
    write_atomically(enabled_path(home), stringify({"enabled": True, "enabledAt": iso(now_ms())}, 2) + "\n")


def disable(home: str) -> bool:
    was = is_enabled(home)
    remove_file(enabled_path(home))
    return was
