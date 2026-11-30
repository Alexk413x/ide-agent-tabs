from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Callable, NamedTuple, cast

from .detection import DRIVER_ERRORS, unavailable_reason
from .editor_clis import path_var_of
from .files import list_dir, read_bytes, read_text_if_exists
from .home import agent_tabs_home
from .ide_catalog import find_ide_entry
from .ide_installs import IdeInstall
from .jsjson import stringify
from .liveness import pid_alive
from .net.policy import load_network_config
from .net.wsl import DISTRO_ENV, interop_enabled, is_wsl
from .processes import platform_name
from .profiles import CONFIG_FILE, resolve_settings, rex_host_name
from .registry import ENDPOINTS_DIR, Skip, parse_endpoint
from .routing import ChoiceError, choose_terminal
from .terminals import default_terminal_name, terminal_platform
from .terminals.driver import TerminalContext, TerminalDriver
from .terminals.rex import RexHost, rex
from .wsl_editors import REMOTE_KIND

USAGE = "setup [--json]"

WINDOWS_SIDE_NOTE = (
    "network and hub commands belong on the Windows side; run them there, or from WSL with powershell.exe and the Windows launcher"
)
WSL_LINK_NOTE = "run `agent-tabs net wsl status` for the link"
NO_REX = "Rex is not installed"
NOT_FOUND = "listed, not found by rex hosts"
REMOTE_NOTE = "starts as a Remote-WSL window"
PLAIN_VSCODE_WSL_NOTE = "opens a Remote-WSL window only when its Remote-WSL extension is installed"
PROJECTS_NOTE = "run `agent-tabs list-ides` for each IDE's open folders"

Report = dict[str, Any]


def _rex_not_installed(_ctx: TerminalContext) -> list[RexHost] | None:
    return None


class SetupDeps(NamedTuple):
    env: Mapping[str, str]
    platform: str
    home: str
    scripts_dir: str
    drivers: Sequence[TerminalDriver]
    discover: Callable[[], list[IdeInstall]]
    wsl: bool
    interop: Callable[[], bool] = interop_enabled
    is_alive: Callable[[int], bool] = pid_alive
    rex_hosts: Callable[[TerminalContext], list[RexHost] | None] = _rex_not_installed


def system_deps(env: Mapping[str, str]) -> SetupDeps:
    from .list_ides_cli import scripts_dir
    from .service import SystemIdes
    from .terminals import TERMINAL_DRIVERS

    platform = platform_name()
    return SetupDeps(
        env=env,
        platform=platform,
        home=agent_tabs_home(env),
        scripts_dir=scripts_dir(),
        drivers=TERMINAL_DRIVERS,
        discover=SystemIdes(platform, env).discover,
        wsl=is_wsl(env, platform),
        rex_hosts=rex.hosts,
    )


def _environment(deps: SetupDeps) -> Report:
    found: Report = {"platform": deps.platform, "wsl": deps.wsl}
    if deps.wsl:
        found["distribution"] = deps.env.get(DISTRO_ENV) or None
        found["interop"] = deps.interop()
        found["note"] = WINDOWS_SIDE_NOTE
    return found


def _terminal_row(driver: TerminalDriver, ctx: TerminalContext) -> Report:
    try:
        available = driver.available(ctx)
        reason = None if available else unavailable_reason(driver, ctx)
    except DRIVER_ERRORS as e:
        available, reason = False, f"the availability check failed: {e}"
    try:
        notes = driver.notes(ctx)
    except DRIVER_ERRORS:
        notes = []
    return {
        "name": driver.name,
        "label": driver.label,
        "available": available,
        "canInput": driver.can_input,
        "reason": reason,
        "notes": notes,
    }


def _terminals(deps: SetupDeps, ctx: TerminalContext, preferred: str | None) -> tuple[list[Report], str | None]:
    rows = [_terminal_row(driver, ctx) for driver in deps.drivers]
    names = [row["name"] for row in rows if row["available"]]
    default = default_terminal_name(terminal_platform(deps.platform, deps.env), names)
    for row in rows:
        row["configured"] = row["name"] == preferred
        row["default"] = row["name"] == default
    return rows, default


def _open_choice(rows: list[Report], default: str | None, preferred: str | None, start_ide: str | None, installed: set[str]) -> Report:
    choice = choose_terminal(preferred, default, [row["name"] for row in rows if row["available"]])
    found: Report = {}
    if start_ide is not None:
        entry = find_ide_entry(start_ide)
        found["startIde"] = {"name": start_ide, "installed": entry is not None and entry.key in installed}
    if isinstance(choice, ChoiceError):
        found["error"] = choice.error
    else:
        found.update({"terminal": choice.name, "reason": choice.reason})
    return found


def _install_row(install: IdeInstall, wsl: bool) -> Report:
    row: Report = {"key": install.key, "product": install.product, "kind": install.kind, "launcher": install.launcher}
    if install.kind == REMOTE_KIND:
        row["note"] = REMOTE_NOTE
    elif install.kind == "vscode" and wsl:
        row["note"] = PLAIN_VSCODE_WSL_NOTE
    return row


def running_ides(home: str, is_alive: Callable[[int], bool]) -> list[Report]:
    folder = os.path.join(home, ENDPOINTS_DIR)
    found: list[Report] = []
    for name in sorted(n for n in list_dir(folder) if n.endswith(".json")):
        file = os.path.join(folder, name)
        try:
            parsed = parse_endpoint(read_bytes(file).decode("utf-8", "replace"), file, 0)
        except OSError:
            continue
        if not isinstance(parsed, Skip) and is_alive(parsed.pid):
            found.append({"id": parsed.id, "product": parsed.product, "version": parsed.version or None})
    return found


def _ides(deps: SetupDeps) -> tuple[Report, set[str]]:
    try:
        installs = deps.discover()
        problem = None
    except DRIVER_ERRORS as e:
        installs, problem = [], f"the search for installed IDEs failed: {e}"
    found: Report = {
        "installed": [_install_row(install, deps.wsl) for install in installs],
        "running": running_ides(deps.home, deps.is_alive),
        "runningNote": PROJECTS_NOTE,
    }
    if problem is not None:
        found["problem"] = problem
    return found, {install.key for install in installs}


def _rex_hosts(deps: SetupDeps, ctx: TerminalContext, listed: Sequence[str]) -> Report:
    try:
        detected = deps.rex_hosts(ctx)
    except DRIVER_ERRORS:
        detected = []
    if detected is None:
        return {"installed": False, "hosts": []}
    names = {rex_host_name(label) for label in listed}
    hosts = [{"label": h.label, "host": h.host, "listed": h.host in names, "found": True} for h in detected]
    seen = {h.host for h in detected}
    hosts += [
        {"label": label, "host": rex_host_name(label), "listed": True, "found": False}
        for label in listed
        if rex_host_name(label) not in seen
    ]
    return {"installed": True, "hosts": hosts}


def _read_config(home: str) -> str | None:
    try:
        return read_text_if_exists(os.path.join(home, CONFIG_FILE))
    except OSError:
        return None


def _network(deps: SetupDeps) -> Report:
    config, warnings = load_network_config(deps.home)
    found: Report = {"network": config.network}
    if deps.wsl:
        found["wslLink"] = config.wsl_link
        found["wslNote"] = WSL_LINK_NOTE
    if warnings:
        found["warnings"] = warnings
    return found


def build_report(deps: SetupDeps) -> Report:
    settings = resolve_settings(None, _read_config(deps.home))
    terminal = settings.terminal
    ctx = TerminalContext(deps.home, deps.scripts_dir, path_var_of(deps.env), deps.env)
    rows, default = _terminals(deps, ctx, terminal.preferred_terminal)
    ides, installed = _ides(deps)
    return {
        "environment": _environment(deps),
        "terminals": rows,
        "open": _open_choice(rows, default, terminal.preferred_terminal, terminal.start_ide, installed),
        "ides": ides,
        "rexHosts": _rex_hosts(deps, ctx, terminal.rex_hosts),
        "settings": {
            "terminal": terminal.preferred_terminal,
            "startIde": terminal.start_ide,
            "windowsTerminalProfile": terminal.windows_terminal_profile,
            "tabHost": terminal.tab_host,
            "tabRouting": terminal.tab_routing,
            "rexHosts": list(terminal.rex_hosts),
            "rexInbox": terminal.rex_inbox,
            "terminalWindow": terminal.terminal_window,
            "warnings": settings.warnings,
        },
        "network": _network(deps),
    }


def _table(rows: list[tuple[str, ...]], indent: str = "  ") -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)] if rows else []
    return [indent + "  ".join(cell.ljust(widths[i]) if i < len(widths) else cell for i, cell in enumerate(row)).rstrip() for row in rows]


def _shown(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ", ".join(cast("list[str]", value)) or "unset"
    return "unset" if value is None else str(value)


def _terminal_lines(rows: list[Report]) -> list[str]:
    table: list[tuple[str, ...]] = []
    for row in rows:
        marks = [mark for mark, on in (("named in config.json", row["configured"]), ("platform default here", row["default"])) if on]
        state = "available" if row["available"] else "not available"
        table.append((row["name"], row["label"], state, "typed input" if row["canInput"] else "no typed input", ", ".join(marks)))
    lines = _table(table)
    for row in rows:
        detail = [row["reason"]] if row["reason"] else row["notes"]
        lines += [f"    {row['name']}: {text}" for text in detail]
    return lines


def _open_lines(found: Report) -> list[str]:
    lines: list[str] = []
    start = found.get("startIde")
    if start is not None:
        state = "installed" if start["installed"] else "not installed, so the terminal is used"
        lines.append(f"  startIde {start['name']} starts first when no running IDE has the project ({state})")
    if "error" in found:
        lines.append(f"  no terminal: {found['error']}")
    else:
        lines.append(f"  terminal {found['terminal']}: {found['reason']}")
    return lines


def _ide_lines(found: Report) -> list[str]:
    lines = ["  installed:"]
    installed = found["installed"]
    lines += _table([(i["key"], i["product"], i["kind"], i["launcher"]) for i in installed], "    ") or ["    none found"]
    lines += [f"      {i['key']}: {i['note']}" for i in installed if "note" in i]
    if "problem" in found:
        lines.append(f"    {found['problem']}")
    running = found["running"]
    lines.append("  running:" if running else "  running: none")
    lines += _table([(r["id"], r["product"], r["version"] or "") for r in running], "    ") if running else []
    lines.append(f"  {found['runningNote']}")
    return lines


def _rex_host_lines(found: Report) -> list[str]:
    if not found["installed"]:
        return [f"  {NO_REX}"]
    if not found["hosts"]:
        return ["  none found"]
    state = {(True, True): "listed", (False, True): "not listed", (True, False): NOT_FOUND}
    return _table([(h["label"], h["host"], state[(h["listed"], h["found"])]) for h in found["hosts"]])


def render_text(report: Report) -> str:
    env = report["environment"]
    lines = ["Environment"]
    where = f"{env['platform']}, WSL {env['distribution'] or 'unknown distribution'}" if env["wsl"] else env["platform"]
    lines.append(f"  platform  {where}")
    if env["wsl"]:
        lines.append(f"  interop   {'on' if env['interop'] else 'off'}")
        lines.append(f"  note      {env['note']}")
    lines += ["", "Terminals", *_terminal_lines(report["terminals"])]
    lines += ["", "An open_tab with no ide, when no IDE has the project", *_open_lines(report["open"])]
    lines += ["", "IDEs", *_ide_lines(report["ides"])]
    lines += ["", "Rex hosts", *_rex_host_lines(report["rexHosts"])]
    settings = report["settings"]
    lines += ["", "Settings (config.json)"]
    lines += _table(
        [
            (key, _shown(settings[key]))
            for key in ("terminal", "startIde", "windowsTerminalProfile", "tabHost", "tabRouting", "rexHosts", "rexInbox", "terminalWindow")
        ]
    )
    lines += [f"  warning: {w}" for w in settings["warnings"]]
    net = report["network"]
    lines += ["", "Network", f"  network   {net['network']}"]
    if "wslLink" in net:
        lines.append(f"  wsl link  {'on' if net['wslLink'] else 'off'}; {net['wslNote']}")
    lines += [f"  warning: {w}" for w in net.get("warnings", [])]
    return "\n".join(lines) + "\n"


def _stdout(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def main(
    args: Sequence[str],
    env: Mapping[str, str] | None = None,
    out: Callable[[str], None] = _stdout,
    deps: SetupDeps | None = None,
) -> int:
    if list(args) not in ([], ["--json"]):
        out(stringify({"error": f"Usage: agent-tabs {USAGE}"}) + "\n")
        return 2
    try:
        report = build_report(deps if deps is not None else system_deps(os.environ if env is None else env))
    except Exception as e:  # noqa: BLE001
        out(stringify({"error": str(e) or type(e).__name__}) + "\n")
        return 1
    out(stringify(report, 2) + "\n" if args else render_text(report))
    return 0
