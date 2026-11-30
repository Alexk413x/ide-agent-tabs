from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence

from .jsjson import stringify
from .processes import utf8_stdio

COMMANDS: dict[str, str] = {
    "list-ides": "ide_agent_tabs.list_ides_cli",
    "jev": "ide_agent_tabs.jev.cli",
    "net": "ide_agent_tabs.net.cli",
    "connector": "ide_agent_tabs.connector.cli",
    "server": "ide_agent_tabs.server_cli",
    "setup": "ide_agent_tabs.setup_cli",
    "sync-ides": "ide_agent_tabs.sync_cli",
}


def usage() -> str:
    parts = [importlib.import_module(module).USAGE for module in COMMANDS.values()]
    return f"Usage: agent-tabs {' | '.join(parts)}"


def main(argv: Sequence[str]) -> int:
    utf8_stdio()
    if not argv or argv[0] not in COMMANDS:
        sys.stderr.write(stringify({"error": usage()}) + "\n")
        return 2
    if list(argv[:3]) == ["net", "wsl", "relay"]:
        # The relay runs for as long as a WSL guest is linked, so it loads only what it needs and skips the net command's
        # migration and launcher sync.
        from .net.link_relay import main as relay_main

        return relay_main(argv[3:])
    module = importlib.import_module(COMMANDS[argv[0]])
    if argv[0] == "jev":
        from .list_ides_cli import agent_profiles

        return module.main(list(argv[1:]), profiles=agent_profiles)
    return module.main(list(argv[1:]))
