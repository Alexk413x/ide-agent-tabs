from __future__ import annotations

import contextlib
import math
import ntpath
import os
import posixpath
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Protocol, TypeVar

from .agent_config import hook_config_file
from .clock import now_ms, parse_iso
from .detection import DRIVER_ERRORS, Detection, available_drivers, detect, read_detection, unavailable_reason, write_detection
from .editor_clis import env_value, path_var_of
from .files import read_text_if_exists, remove_stale_files
from .ide_catalog import IdeEntry, entry_for_product, find_ide_entry, matches_product, product_matches_name
from .ide_client import IdeCall, IdeError
from .ide_installs import IdeInstall, discover_ides, ide_launch_command, launch_environment, spawn_ide, system_discovery
from .installed import is_cmd_shim, is_installed
from .jsjson import js_round, js_string, trim
from .launch_plan import ORI_AGENTS, ORI_PREFIX, LaunchPlan, LaunchRequest, plan_launch
from .mcp_tools import error_text
from .net.remote_launch import claude_help_text
from .net.wsl import Paths, is_wsl, windows_profile
from .parallel import Task, run_all
from .processes import spawn_detached
from .profiles import (
    AGENTS_FILE,
    CONFIG_FILE,
    LOCAL_VARIANTS,
    TAB_ID_ENV,
    AgentProfile,
    AgentSettings,
    CopilotHttp,
    claude_tab_settings,
    codex_bridge,
    codex_http,
    codex_python,
    copilot_http,
    find_profile,
    is_copilot_command,
    resolve_focus,
    resolve_settings,
    rex_host_name,
    variant_settings,
)
from .registry import Endpoint, Registry, read_registry
from .request import OpenRequest, validate_open
from .reveal import RevealDeps, check_reveal_target, file_manager_command, system_reveal
from .routing import TIE_TEXT, ChoiceError, IdeCandidate, Project, choose_ide, choose_terminal, rank_windows, same_folder
from .spec import launch_spec
from .tab_store import TabStore
from .terminals import default_terminal_name, terminal_platform
from .terminals.driver import OpenOptions, TerminalContext, TerminalDriver, TerminalTab
from .terminals.powershell import ShellProbe, list_power_shells, pick_power_shell, system_probe
from .terminals.rex import REX, Rex
from .terminals.rex_remote import REX_NOTE, RexOpen, is_rex_link, is_rex_remote, parse_rex_open, remote_command
from .wsl_editors import REMOTE_KIND, remote_wsl_launch, wsl_installs

if TYPE_CHECKING:
    from .closed import TranscriptDirs
    from .net.rex_transport import RexTransport

SPEC_MAX_AGE_MS = 60 * 60 * 1000
FRESH_TAB_START_MS = 10_000
IDE_POLL_MS = 500
IDE_SYNC_WAIT_MS = 40_000
IDE_PROGRESS_MS = 5_000
SELF_CLOSE_DELAY_MS = 500
LINK_TAB_GRACE_MS = 120_000
LINK_TAB_LIFETIME_MS = 24 * 60 * 60 * 1000


def random_uuid() -> str:
    return str(uuid.uuid4())


T = TypeVar("T")
Progress = Callable[[float, float, str], None]


class ToolError(Exception):
    pass


class IdeLauncher(Protocol):
    def discover(self) -> list[IdeInstall]: ...

    def launch(self, install: IdeInstall, folder: str) -> None: ...


class PresenceOps(Protocol):
    def read(self, home: str, session_id: str) -> dict[str, Any] | None: ...

    def update(self, home: str, session_id: str, change: Callable[[dict[str, Any] | None], dict[str, Any] | None]) -> Any: ...

    def with_state(self, p: dict[str, Any], state: str, now: int) -> dict[str, Any]: ...


class IdeWait(NamedTuple):
    poll_ms: float = IDE_POLL_MS
    sync_ms: float = IDE_SYNC_WAIT_MS
    progress_ms: float = IDE_PROGRESS_MS


class ServiceDeps(NamedTuple):
    home: str
    scripts_dir: str
    platform: str
    env: Mapping[str, str]
    call_ide: IdeCall
    drivers: Sequence[TerminalDriver]
    is_alive: Callable[[int], bool] | None = None
    new_id: Callable[[], str] | None = None
    self_close_delay_ms: float = SELF_CLOSE_DELAY_MS
    shell_probe: Callable[[bool], ShellProbe] | None = None
    transcripts: TranscriptDirs | None = None
    reveal: RevealDeps | None = None
    ides: IdeLauncher | None = None
    ide_wait: IdeWait = IdeWait()
    log: Callable[[str], None] | None = None
    presence: PresenceOps | None = None
    user_home: str | None = None
    claude_help: Callable[[], str] | None = None
    rex_link: RexTransport | None = None


class SystemIdes:
    def __init__(self, platform: str, env: Mapping[str, str]) -> None:
        self.platform = platform
        self.env = env
        self._paths = Paths()

    def discover(self) -> list[IdeInstall]:
        ctx = system_discovery(self.platform, self.env)
        found = discover_ides(ctx)
        if not is_wsl(self.env, self.platform):
            return found
        return wsl_installs(found, windows_profile, self._paths, ctx.fs.read_text, ctx.fs.exists)

    def launch(self, install: IdeInstall, folder: str) -> None:
        if install.kind == REMOTE_KIND:
            fs = system_discovery(self.platform, self.env).fs
            remote = remote_wsl_launch(install, folder, self.env, self._paths, fs.read_text, fs.exists)
            spawn_detached(remote.args, {**launch_environment(self.env), **remote.env}, remote.cwd)
            return
        comspec = env_value(self.env, "ComSpec", "COMSPEC")
        spawn_ide(ide_launch_command(install, folder, self.platform, comspec), launch_environment(self.env))


class IdeInfo(NamedTuple):
    endpoint: Endpoint
    product: str
    version: str
    projects: list[Project]
    focused_at: float = 0.0


class Started(NamedTuple):
    endpoint: Endpoint | None = None
    why: str | None = None


def _with_note(result: dict[str, Any], note: str) -> dict[str, Any]:
    return {**result, "note": note if result.get("note") is None else f"{note} {result['note']}"}


def _ide_errors(errors: Sequence[Mapping[str, str]]) -> str:
    return f" IDE errors: {'; '.join(e['error'] for e in errors)}" if errors else ""


def _launch(via: str, model: str | None, product: str, project: object = None) -> dict[str, Any]:
    launch: dict[str, Any] = {"via": via}
    if isinstance(project, str) and project != "":
        launch["project"] = project
    if model is not None:
        launch["model"] = model
    launch["product"] = product
    return launch


def projects_of(reply: Mapping[str, Any]) -> list[Project]:
    listed = reply.get("projects")
    if not isinstance(listed, list):
        listed = []
    projects: list[Project] = []
    for p in listed:
        if not isinstance(p, dict):
            continue
        name = p.get("name")
        path = p.get("path")
        projects.append(
            Project(js_string(name) if name is not None else "", js_string(path) if path is not None else "", p.get("focused") is True)
        )
    return projects


def focused_at_of(reply: Mapping[str, Any]) -> float:
    value = reply.get("focusedAt")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return 0.0
    return float(value)


def _copy_present(source: Mapping[str, Any], keys: Sequence[str], into: dict[str, Any]) -> None:
    for key in keys:
        if key in source:
            into[key] = source[key]


def _pending_reply(entry: IdeEntry, request: OpenRequest, settings: AgentSettings) -> dict[str, Any]:
    seconds = settings.terminal.ide_start_timeout_sec
    return {
        "pending": True,
        "ide": entry.key,
        "product": entry.name,
        "agent": request.agent if request.agent is not None else settings.default_agent.name,
        "path": request.path,
        "reason": f"started {entry.name}; it is still loading",
        "note": (
            f"{entry.name} is starting. The agent tab opens there once it loads, up to {js_string(seconds)} s after the launch. "
            "If it doesn't load by then, the tab opens in the caller's IDE or terminal instead."
        ),
    }


UPDATE_IDE_HINT = "run /ide-agent-tabs:update to update it"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _window_outcome(reply: Mapping[str, Any], product: str) -> dict[str, Any]:
    window = reply.get("window")
    if window == "closing":
        return {"windowClosing": True}
    if window == "kept":
        left = reply.get("tabsLeft")
        held = f" {_plural(left, 'agent tab')}" if isinstance(left, int) and not isinstance(left, bool) else " other agent tabs"
        return {"windowClosing": False, "note": f"The {product} window stays open because it still holds{held}."}
    return {
        "windowClosing": False,
        "note": f"The Agent Tabs plugin in {product} is too old to close windows, so the window stays open; {UPDATE_IDE_HINT}.",
    }


# An IDE plugin from before close-window answers 404 for the route: VS Code with its own JSON error, a JetBrains
# IDE with its built-in server's page.
def _close_window_error(e: IdeError, product: str) -> str:
    body = e.body if isinstance(e.body, dict) else None
    given = body.get("error") if body is not None else None
    if e.status == 404 and (not isinstance(given, str) or "route" in given):
        return f"the Agent Tabs plugin in {product} is too old to close windows; {UPDATE_IDE_HINT}"
    return error_text(e)


def _candidate(info: IdeInfo) -> IdeCandidate:
    return IdeCandidate(info.endpoint.id, info.endpoint.started_at, info.projects, info.focused_at)


def _profile_for(settings: AgentSettings, request: OpenRequest) -> AgentProfile:
    if request.agent is None:
        return settings.default_agent
    found = find_profile(settings.profiles, request.agent)
    if found is None:
        raise ToolError(f"unknown agent: {request.agent}")
    return found


class Service:
    def __init__(self, deps: ServiceDeps) -> None:
        self.deps = deps
        self.store = TabStore(deps.home)
        self.ctx = TerminalContext(deps.home, deps.scripts_dir, path_var_of(deps.env), deps.env)
        self._starting: dict[str, Task[Started]] = {}
        self._background: set[threading.Thread] = set()
        self._lock = threading.Lock()

    @property
    def is_windows(self) -> bool:
        return self.deps.platform == "win32"

    def _copilot_http(self, command: str, pipe: bool) -> CopilotHttp | None:
        if not is_copilot_command(command):
            return None
        hooks_file = hook_config_file("copilot", self.deps.env, self.deps.user_home or os.path.expanduser("~"), self.deps.platform)
        return copilot_http(self.deps.home, self.is_windows, hooks_file, pipe=pipe)

    def settings(self) -> AgentSettings:
        agents_path = os.path.join(self.deps.home, AGENTS_FILE)
        config_path = os.path.join(self.deps.home, CONFIG_FILE)

        def read(file: str) -> str | None:
            try:
                return read_text_if_exists(file)
            except OSError:
                return None

        return resolve_settings(read(agents_path), read(config_path), agents_path, config_path)

    def _registry(self) -> Registry:
        return read_registry(self.deps.home, self.deps.is_alive) if self.deps.is_alive else read_registry(self.deps.home)

    def call_ide(self, endpoint: Endpoint, route: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self.deps.call_ide(endpoint, route, body)
        except IdeError as e:
            if e.status != 401:
                raise
            fresh = next((f for f in self._registry().endpoints if f.id == endpoint.id and f.token != endpoint.token), None)
            if fresh is None:
                raise
            return self.deps.call_ide(fresh, route, body)

    def _info(self, endpoint: Endpoint) -> IdeInfo | dict[str, str]:
        try:
            reply = self.call_ide(endpoint, "info")
        except Exception as e:  # noqa: BLE001
            return {"id": endpoint.id, "error": error_text(e)}
        product = reply.get("product")
        version = reply.get("version")
        return IdeInfo(
            endpoint,
            product if isinstance(product, str) else endpoint.product,
            version if isinstance(version, str) else endpoint.version,
            projects_of(reply),
            focused_at_of(reply),
        )

    def _infos(self, endpoints: Sequence[Endpoint]) -> tuple[list[IdeInfo], list[dict[str, str]]]:
        results = run_all([lambda e=e: self._info(e) for e in endpoints])
        return [r for r in results if isinstance(r, IdeInfo)], [r for r in results if isinstance(r, dict)]

    def _driver(self, name: str | None) -> TerminalDriver | None:
        return next((d for d in self.deps.drivers if d.name == name), None)

    def _stored_tab(self, tab_id: str | None) -> TerminalTab | None:
        return next((t for t in self.store.read() if t["id"] == tab_id), None)

    def _available_drivers(self) -> list[TerminalDriver]:
        return available_drivers(self.deps.drivers, self.ctx)

    def _driver_available(self, driver: TerminalDriver) -> bool:
        try:
            return driver.available(self.ctx)
        except DRIVER_ERRORS:
            return False

    def refresh_detection(self, available: Sequence[TerminalDriver] | None = None) -> Detection:
        drivers = available if available is not None else self._available_drivers()
        detection = detect(
            self.deps.home,
            self.deps.platform,
            self.deps.env,
            [{"id": d.name, "name": d.label} for d in drivers],
            probe=self.deps.shell_probe(True) if self.deps.shell_probe else None,
        )
        with contextlib.suppress(OSError, TimeoutError):
            write_detection(self.deps.home, detection)
        return detection

    # Detection probes every shell and takes seconds on Windows, so a caller that can live with a recent result
    # passes the age it accepts; the session start hook and the shared server refresh the file.
    def _detection(self, drivers: Sequence[TerminalDriver], max_age_ms: float | None) -> Detection | None:
        if max_age_ms is not None:
            known = read_detection(self.deps.home)
            at = parse_iso(known["detectedAt"]) if known is not None else None
            if known is not None and at is not None and 0 <= now_ms() - at < max_age_ms:
                return known
        try:
            return self.refresh_detection(drivers)
        except DRIVER_ERRORS:
            return None

    def _capabilities(self, driver: TerminalDriver) -> dict[str, str]:
        try:
            return driver.current_capabilities(self.ctx)
        except DRIVER_ERRORS:
            return driver.capabilities

    def list_ides(self, detection_max_age_ms: float | None = None) -> dict[str, Any]:
        registry = self._registry()
        settings = self.settings()
        drivers = self._available_drivers()
        jobs: list[Callable[[], Any]] = [
            lambda: self._infos(registry.endpoints),
            lambda: self._detection(drivers, detection_max_age_ms),
            self._discover,
            lambda: [self._capabilities(d) for d in drivers],
        ]
        (infos, errors), detection, installs, capabilities = run_all(jobs)
        running = [i.product for i in infos]
        listed: set[str] = set()
        installed: list[dict[str, Any]] = []
        for i in installs:
            if any(product_matches_name(product, i.key) for product in running) or i.key in listed:
                continue
            listed.add(i.key)
            row: dict[str, Any] = {"name": i.key, "product": i.product, "kind": i.kind}
            if i.version is not None:
                row["version"] = i.version
            installed.append(row)
        result: dict[str, Any] = {
            "ides": [
                {
                    "id": i.endpoint.id,
                    "ide": i.endpoint.ide,
                    "product": i.product,
                    "version": i.version,
                    "projects": [p.to_json() for p in i.projects],
                }
                for i in infos
            ],
            "terminals": [
                {
                    "id": d.name,
                    "name": d.label,
                    "capabilities": capabilities[n],
                    "preferred": settings.terminal.preferred_terminal == d.name,
                }
                for n, d in enumerate(drivers)
            ],
            "installed": installed,
            "shells": detection["shells"] if detection is not None else [],
        }
        if errors:
            result["errors"] = errors
        if registry.warnings:
            result["warnings"] = registry.warnings
        return result

    def list_agents(self) -> dict[str, Any]:
        settings = self.settings()
        detection = read_detection(self.deps.home)
        ori = detection.get("ori") if detection is not None else None
        shown = variant_settings(settings.terminal)
        variants = {v.name: v for v in LOCAL_VARIANTS}
        agents: list[dict[str, Any]] = []

        def row_of(p: AgentProfile) -> dict[str, Any]:
            return {
                "name": p.name,
                "label": p.label,
                "command": p.command,
                "installed": is_installed(p.command, self.ctx.path_var, self.is_windows),
                "model": p.model_flag is not None,
            }

        for p in settings.profiles:
            if p.name in variants:
                continue
            row = row_of(p)
            agents.append(row)
            if ori is not None and p.name in ori["agents"] and p.name in ORI_AGENTS:
                row["ori"] = True
                if settings.terminal.show_ori_agents:
                    agents.append(
                        {
                            "name": f"{ORI_PREFIX}{p.name}",
                            "label": f"{p.label} - Ori",
                            "command": "ori",
                            "installed": True,
                            "model": row["model"],
                            "via": "ori",
                            "base": p.name,
                        }
                    )
            for v in LOCAL_VARIANTS:
                local = find_profile(settings.profiles, v.name) if v.base == p.name and shown[v.setting] else None
                if local is not None:
                    agents.append(row_of(local))
        result: dict[str, Any] = {"default": settings.default_agent.name, "agents": agents, "launchVia": settings.terminal.launch_via}
        for key, on in (("showOriAgents", settings.terminal.show_ori_agents), *shown.items()):
            if on:
                result[key] = True
        if settings.warnings:
            result["warnings"] = settings.warnings
        return result

    def _ides(self) -> IdeLauncher:
        return self.deps.ides if self.deps.ides is not None else SystemIdes(self.deps.platform, self.deps.env)

    def _discover(self) -> list[IdeInstall]:
        try:
            return self._ides().discover()
        except DRIVER_ERRORS:
            return []

    # A peer's open passes start_ide=False, so a remote request never starts the IDE that startIde names.
    def open_tab(
        self, given: Mapping[str, Any], wait: str = "full", on_progress: Progress | None = None, *, start_ide: bool = True
    ) -> dict[str, Any]:
        try:
            request = validate_open(dict(given))
        except ValueError as e:
            raise ToolError(error_text(e)) from e
        endpoints = self._registry().endpoints
        settings = self.settings()
        request = request.with_focus(resolve_focus(settings.terminal.focus_new_tabs, request.focus))
        if request.new_window:
            return self._open_new_window(request, endpoints, settings, wait, on_progress)
        if request.ide is not None:
            driver = self._driver(request.ide)
            if driver is not None:
                if not self._driver_available(driver):
                    raise ToolError(f"terminal {driver.name} is not available on this machine: {unavailable_reason(driver, self.ctx)}")
                return self._open_in_terminal(driver, request, "named by ide")
            endpoint = next((e for e in endpoints if e.id == request.ide), None)
            if endpoint is not None:
                return self._open_in_ide(endpoint, request, "named by ide")
            return self._open_named(request.ide, request, endpoints, settings, wait, on_progress)
        return self._route(request, endpoints, settings, wait, on_progress, start_ide)

    def _caller_host(self) -> tuple[str | None, str | None]:
        own = self.deps.env.get(TAB_ID_ENV)
        if not own:
            return own, None
        try:
            return own, self.find_host(own)
        except (OSError, ValueError, IdeError):
            return own, None

    def _route(
        self,
        request: OpenRequest,
        endpoints: Sequence[Endpoint],
        settings: AgentSettings,
        wait: str = "full",
        on_progress: Progress | None = None,
        start_ide: bool = True,
    ) -> dict[str, Any]:
        host = settings.terminal.tab_host
        if settings.terminal.tab_routing == "fixed" and host is not None:
            fixed = self._open_fixed(host, request, endpoints, settings, wait, on_progress, start_ide)
            if fixed is not None:
                return fixed
            routed = self._route_in_order(request, endpoints, settings, wait, on_progress, start_ide)
            return _with_note(routed, f"tabHost {host} isn't available here, so the tab opened by the usual order.")
        return self._route_in_order(request, endpoints, settings, wait, on_progress, start_ide)

    def _open_fixed(
        self,
        host: str,
        request: OpenRequest,
        endpoints: Sequence[Endpoint],
        settings: AgentSettings,
        wait: str,
        on_progress: Progress | None,
        start_ide: bool,
    ) -> dict[str, Any] | None:
        driver = self._driver(host)
        if driver is not None:
            if not self._driver_available(driver):
                return None
            return self._open_in_terminal(driver, request, f"tabRouting is fixed; tabHost {host}")
        if find_ide_entry(host) is None:
            return None
        if any(product_matches_name(e.product, host) for e in endpoints) or start_ide:
            opened = self._open_named(host, request, endpoints, settings, wait, on_progress)
            return {**opened, "reason": f"tabRouting is fixed; {opened['reason']}"}
        return None

    def _route_in_order(
        self,
        request: OpenRequest,
        endpoints: Sequence[Endpoint],
        settings: AgentSettings,
        wait: str,
        on_progress: Progress | None,
        start_ide: bool,
    ) -> dict[str, Any]:
        own, caller_host = self._caller_host()
        caller_terminal = self._driver(caller_host)
        if settings.terminal.tab_routing == "caller" and caller_terminal is not None and self._driver_available(caller_terminal):
            near = self._stored_tab(own)
            return self._open_in_terminal(caller_terminal, request, "tabRouting is caller; the caller's terminal window", near)
        infos, errors = self._infos(endpoints)
        candidates = [_candidate(i) for i in infos]
        choice = choose_ide(candidates, request.path, self.is_windows, caller_host, settings.terminal.tab_routing)
        if choice is not None:
            endpoint = next(i.endpoint for i in infos if i.endpoint.id == choice.name)
            return self._open_in_ide(endpoint, request, choice.reason)
        if start_ide and settings.terminal.start_ide is not None:
            return self._open_named(settings.terminal.start_ide, request, endpoints, settings, wait, on_progress)
        available = [d.name for d in self._available_drivers()]
        default = default_terminal_name(terminal_platform(self.deps.platform, self.deps.env), available)
        terminal = choose_terminal(settings.terminal.preferred_terminal, default, available)
        if isinstance(terminal, ChoiceError):
            raise ToolError(f"{terminal.error}.{_ide_errors(errors)}")
        driver = next(d for d in self.deps.drivers if d.name == terminal.name)
        return self._open_in_terminal(driver, request, terminal.reason)

    def _open_named(
        self,
        name: str,
        request: OpenRequest,
        endpoints: Sequence[Endpoint],
        settings: AgentSettings,
        wait: str,
        on_progress: Progress | None,
    ) -> dict[str, Any]:
        entry = find_ide_entry(name)
        matching = [e for e in endpoints if product_matches_name(e.product, name)]
        if matching:
            return self._open_in_running(entry, matching, request)
        if entry is None:
            raise ToolError(
                f"no running IDE or terminal with id {name}, and no IDE by that name; pass an IDE name such as vscode, idea or "
                "android-studio, or an id that the Agent Tabs command line's list-ides prints"
            )
        return self._start_and_open(entry, request, endpoints, settings, wait, on_progress)

    def _start_and_open(
        self,
        entry: IdeEntry,
        request: OpenRequest,
        endpoints: Sequence[Endpoint],
        settings: AgentSettings,
        wait: str,
        on_progress: Progress | None,
    ) -> dict[str, Any]:
        install = next((i for i in self._discover() if i.key == entry.key), None)
        if install is None:
            return self._fallback(request, f"{entry.name} isn't installed")
        budget_ms = settings.terminal.ide_start_timeout_sec * 1000
        started = self._start_ide(entry, install, request.path, {e.id for e in endpoints}, budget_ms)
        message = f"Waiting for {entry.name} to load"
        if wait != "background":
            early = self._wait_for(started, budget_ms, budget_ms, message, on_progress)
            return self._finish_start(entry, request, early if early is not None else started.result())
        sync_ms = min(self.deps.ide_wait.sync_ms, budget_ms)
        early = self._wait_for(started, sync_ms, budget_ms, message, on_progress)
        if early is not None:
            return self._finish_start(entry, request, early)
        self._open_when_started(entry, request, started)
        return _pending_reply(entry, request, settings)

    def _open_in_running(self, entry: IdeEntry | None, matching: Sequence[Endpoint], request: OpenRequest) -> dict[str, Any]:
        infos, _ = self._infos(matching)
        _, caller = self._caller_host()
        ranked = rank_windows([_candidate(i) for i in infos], request.path, self.is_windows, caller)
        endpoint = (
            next(i.endpoint for i in infos if i.endpoint.id == ranked.candidate.id)
            if ranked is not None
            else max(matching, key=lambda e: e.started_at)
        )
        label = entry.name if entry is not None else endpoint.product
        tie = TIE_TEXT.get(ranked.tie) if ranked is not None else None
        if ranked is not None and ranked.depth >= 0:
            reason = f"{label} is running; an open project contains the path" + (f"; {tie}" if tie else "")
        else:
            reason = f"{label} is running; " + (f"no open project contains the path; {tie}" if tie else "most recently started")
        return self._open_in_ide(endpoint, request, reason)

    def _open_new_window(
        self,
        request: OpenRequest,
        endpoints: Sequence[Endpoint],
        settings: AgentSettings,
        wait: str,
        on_progress: Progress | None,
    ) -> dict[str, Any]:
        if request.ide is not None and (self._driver(request.ide) is not None or any(e.id == request.ide for e in endpoints)):
            raise ToolError(
                f"newWindow opens an IDE window and needs an IDE name, but ide is {request.ide}, a terminal or an endpoint id; "
                "pass an IDE name such as vscode or idea, or leave ide out"
            )
        _, caller = self._caller_host()
        entry = self._new_window_ide(request, endpoints, settings, caller)
        matching = [e for e in endpoints if matches_product(entry, e.product)]
        infos, _ = self._infos(matching)
        holders = [i for i in infos if any(same_folder(p.path, request.path, self.is_windows) for p in i.projects)]
        holder = rank_windows([_candidate(i) for i in holders], request.path, self.is_windows, caller)
        if holder is None:
            return self._start_and_open(entry, request, endpoints, settings, wait, on_progress)
        endpoint = next(i.endpoint for i in holders if i.endpoint.id == holder.candidate.id)
        opened = self._open_in_ide(endpoint, request, f"newWindow; a {entry.name} window already has the folder open")
        note = f"A {entry.name} window already has {request.path} open, and editors focus that window instead of opening a second one."
        return {**opened, "note": note}

    def _new_window_ide(self, request: OpenRequest, endpoints: Sequence[Endpoint], settings: AgentSettings, caller: str | None) -> IdeEntry:
        if request.ide is not None:
            named = find_ide_entry(request.ide)
            if named is None:
                raise ToolError(f"no IDE by the name {request.ide}; pass an IDE name such as vscode, idea or android-studio")
            return named
        own = next((e for e in endpoints if e.id == caller), None)
        found = entry_for_product(own.product) if own is not None else None
        if found is None and settings.terminal.start_ide is not None:
            found = find_ide_entry(settings.terminal.start_ide)
        if found is None:
            infos, _ = self._infos(endpoints)
            products = {i.endpoint.id: i.product for i in infos if entry_for_product(i.product) is not None}
            best = rank_windows([_candidate(i) for i in infos if i.endpoint.id in products], request.path, self.is_windows)
            found = entry_for_product(products[best.candidate.id]) if best is not None else None
        if found is None:
            raise ToolError("newWindow needs an IDE and none is running or configured; pass ide with an IDE name such as vscode or idea")
        return found

    def _finish_start(self, entry: IdeEntry, request: OpenRequest, s: Started) -> dict[str, Any]:
        if s.endpoint is None:
            return self._fallback(request, s.why or "")
        try:
            return self._open_in_ide(s.endpoint, request, f"started {entry.name}")
        except Exception as e:  # noqa: BLE001
            return self._fallback(request, f"{entry.name} started but couldn't open the tab: {error_text(e)}")

    def _open_when_started(self, entry: IdeEntry, request: OpenRequest, started: Task[Started]) -> None:
        def later() -> None:
            try:
                opened = self._finish_start(entry, request, started.result())
                self._log(f"opened tab {js_string(opened.get('id'))} in {js_string(opened.get('product'))} after starting {entry.name}")
            except Exception as e:  # noqa: BLE001
                self._log(f"couldn't open the tab after starting {entry.name}: {error_text(e)}")
            finally:
                with self._lock:
                    self._background.discard(threading.current_thread())

        thread = threading.Thread(target=later, name=f"open-after-{entry.key}", daemon=True)
        with self._lock:
            self._background.add(thread)
        thread.start()

    def _log(self, message: str) -> None:
        if self.deps.log is not None:
            self.deps.log(message)

    def _start_ide(self, entry: IdeEntry, install: IdeInstall, folder: str, before: set[str], budget_ms: float) -> Task[Started]:
        with self._lock:
            running = self._starting.get(entry.key)
            if running is not None:
                return running
        poll_ms = self.deps.ide_wait.poll_ms
        seconds = js_string(js_round(budget_ms / 100) / 10)
        piece = "plugin" if entry.kind == "jetbrains" else "extension"

        def start() -> Started:
            deadline = now_ms() + budget_ms
            try:
                self._ides().launch(install, folder)
            except Exception as e:  # noqa: BLE001
                return Started(why=f"{entry.name} couldn't start: {error_text(e)}")
            registered = False
            while now_ms() < deadline:
                time.sleep(min(poll_ms, max(0, deadline - now_ms())) / 1000)
                fresh = [e for e in self._registry().endpoints if e.id not in before and matches_product(entry, e.product)]
                for endpoint in fresh:
                    try:
                        reply = self.call_ide(endpoint, "info")
                    except Exception:  # noqa: BLE001, S112
                        continue
                    registered = True
                    if projects_of(reply):
                        return Started(endpoint=endpoint)
            if registered:
                return Started(why=f"{entry.name} started but opened no project within {seconds} s")
            return Started(
                why=(
                    f"{entry.name} started but didn't register within {seconds} s; if the Agent Tabs {piece} isn't installed in it, "
                    "run /ide-agent-tabs:setup"
                )
            )

        def run() -> Started:
            try:
                return start()
            finally:
                with self._lock:
                    self._starting.pop(entry.key, None)

        with self._lock:
            task = self._starting[entry.key] = Task(run, f"start-{entry.key}")
        return task

    def _wait_for(
        self, started: Task[Started], limit_ms: float, total_ms: float, message: str, on_progress: Progress | None
    ) -> Started | None:
        begin = now_ms()
        deadline = begin + limit_ms
        step = self.deps.ide_wait.progress_ms
        if on_progress is not None:
            on_progress(0, total_ms, message)
        while True:
            left = deadline - now_ms()
            if left <= 0:
                return started.result() if started.done() else None
            try:
                return started.result(timeout=(min(left, step) if on_progress is not None else left) / 1000)
            except TimeoutError:
                if on_progress is not None and now_ms() < deadline:
                    on_progress(now_ms() - begin, total_ms, message)

    def _fallback(self, request: OpenRequest, why: str) -> dict[str, Any]:
        endpoints = self._registry().endpoints
        settings = self.settings()
        own, host = self._caller_host()
        endpoint = next((e for e in endpoints if e.id == host), None)
        driver = self._driver(host)
        if endpoint is not None:
            opened = self._open_in_ide(endpoint, request, f"{why}; the caller's IDE")
        elif driver is not None and self._driver_available(driver):
            near = self._stored_tab(own)
            opened = self._open_in_terminal(driver, request, f"{why}; the caller's terminal", near)
        else:
            routed = self._route(request, endpoints, settings, start_ide=False)
            opened = {**routed, "reason": f"{why}; {routed['reason']}"}
        return _with_note(opened, f"{why}, so the tab opened in {js_string(opened.get('product'))} instead.")

    def _open_in_ide(self, endpoint: Endpoint, request: OpenRequest, reason: str) -> dict[str, Any]:
        fields = (
            ("agent", request.agent),
            ("prompt", request.prompt),
            ("args", request.args or None),
            ("env", request.env or None),
            ("model", request.model),
            ("via", request.via),
        )
        body: dict[str, Any] = {"path": request.path, **{k: v for k, v in fields if v is not None}, "focus": request.focus is True}
        try:
            reply = self.call_ide(endpoint, "open", body)
        except Exception as e:
            raise ToolError(error_text(e)) from e
        launch = _launch("ori" if reply.get("via") == "ori" else "direct", request.model, endpoint.product, reply.get("project"))
        self._mark_opened(reply.get("id"), endpoint.id, request.prompt is None, launch)
        result: dict[str, Any] = {}
        _copy_present(reply, ["id"], result)
        result["ide"] = endpoint.id
        result["product"] = endpoint.product
        _copy_present(reply, ["agent", "project", "path"], result)
        result["reason"] = reason
        if reply.get("via") == "ori":
            result["via"] = "ori"
        return result

    def _power_shell(self, configured: str | None) -> str | None:
        if not self.is_windows:
            return None
        probe = self.deps.shell_probe(False) if self.deps.shell_probe else system_probe(self.deps.env, False)
        detection = read_detection(self.deps.home)
        detected = detection["shells"] if detection is not None else []
        shells = detected if any(probe.exists(s["path"]) for s in detected) else list_power_shells(probe)
        return pick_power_shell(shells, configured, probe.exists)

    def _open_in_terminal(
        self, driver: TerminalDriver, request: OpenRequest, reason: str, near: TerminalTab | None = None
    ) -> dict[str, Any]:
        settings = self.settings()
        profile = _profile_for(settings, request)
        detection = read_detection(self.deps.home)
        tab_id = (self.deps.new_id or random_uuid)()
        plan = self._plan_terminal_launch(profile, request, settings, detection, tab_id)
        spec = launch_spec(tab_id, request.path, plan.launch)
        remove_stale_files(os.path.join(self.deps.home, "launch"), [".json", ".spec"], SPEC_MAX_AGE_MS)
        power_shell = self._power_shell(settings.terminal.shell)
        ctx = self.ctx if power_shell is None else self.ctx.with_power_shell(power_shell)
        try:
            options = OpenOptions(
                settings.terminal.terminal_window, near, request.focus is True, settings.terminal.windows_terminal_profile
            )
            opened = driver.open(ctx, spec, profile.label, options)
        except Exception as e:
            raise ToolError(f"{driver.label}: {error_text(e)}") from e
        tab = {k: v for k, v in opened.items() if k != "note"}
        note = opened.get("note")
        self.store.add(tab)
        launch = _launch(plan.via, request.model, driver.label)
        self._mark_opened(tab["id"], driver.name, request.prompt is None, launch)
        result: dict[str, Any] = {
            "id": tab["id"],
            "ide": driver.name,
            "product": driver.label,
            "agent": profile.name,
            "path": request.path,
            "reason": reason,
        }
        if plan.via == "ori":
            result["via"] = "ori"
        if note is not None:
            result["note"] = note
        return result

    def _plan_terminal_launch(
        self, profile: AgentProfile, request: OpenRequest, settings: AgentSettings, detection: Detection | None, tab_id: str
    ) -> LaunchPlan:
        http = codex_http(self.deps.home, self.is_windows, tab_id, profile.name)
        pipe = settings.terminal.shared_transport == "pipe"
        bridge = codex_bridge(http, self.is_windows) if pipe else None
        try:
            return plan_launch(
                profile,
                LaunchRequest(
                    args=request.args,
                    env=request.env,
                    launch_via=settings.terminal.launch_via,
                    ori=detection.get("ori") if detection is not None else None,
                    platform=self.deps.platform,
                    prompt=request.prompt,
                    model=request.model,
                    via=request.via,
                    cmd_shim=self.is_windows and is_cmd_shim(profile.command, self.ctx.path_var),
                    python=codex_python(self.deps.home, self.is_windows),
                    http=http,
                    bridge=bridge,
                    copilot=self._copilot_http(profile.command, pipe),
                    claude_settings=claude_tab_settings(self.deps.home, self.is_windows),
                    cwd=request.path,
                ),
            )
        except ValueError as e:
            raise ToolError(error_text(e)) from e

    # Some CLIs, such as Codex, run no start hook until their first turn, so a tab opened without a prompt would
    # stay unknown and never be woken. It waits at its prompt once the CLI has had FRESH_TAB_START_MS to start.
    def _mark_opened(self, tab_id: Any, host: str, fresh: bool, launch: dict[str, Any]) -> None:
        presence = self.deps.presence
        from .messaging.sessions import is_session_id

        if presence is None or not isinstance(tab_id, str) or not is_session_id(tab_id):
            return
        at = now_ms() + FRESH_TAB_START_MS

        def change(current: dict[str, Any] | None) -> dict[str, Any]:
            base = {**(current if current is not None else {"id": tab_id}), **launch}
            state = current.get("state") if current is not None else None
            if not fresh or (state is not None and state != "unknown"):
                return base
            return presence.with_state({**base, "host": host}, "idle", at)

        with contextlib.suppress(Exception):
            presence.update(self.deps.home, tab_id, change)

    def live_host(self, host: str | None, product: str | None) -> str | None:
        driver = self._driver(host)
        if driver is not None:
            return driver.name if self._driver_available(driver) else None
        endpoints = self._registry().endpoints
        found = next((e for e in endpoints if e.id == host), None) or next(
            (e for e in endpoints if product is not None and e.product == product), None
        )
        return found.id if found is not None else None

    def describe_host(self, host: str) -> str | None:
        driver = self._driver(host)
        if driver is not None:
            return driver.label
        return next((e.product for e in self._registry().endpoints if e.id == host), None)

    def _terminal_tabs(self, only: TerminalDriver | None = None) -> tuple[list[TerminalTab], list[dict[str, str]]]:
        tabs = self.store.read()
        alive: list[TerminalTab] = []
        dead: set[str] = set()
        errors: list[dict[str, str]] = []
        for driver in [only] if only is not None else self._available_drivers():
            mine = [t for t in tabs if t["terminal"] == driver.name and not is_rex_remote(t)]
            if not mine:
                continue
            try:
                ids = driver.alive(self.ctx, mine)
            except Exception as e:  # noqa: BLE001
                errors.append({"id": driver.name, "error": error_text(e)})
                continue
            for t in mine:
                if t["id"] in ids:
                    alive.append(t)
                else:
                    dead.add(t["id"])
        if dead:
            self.store.remove(dead)
            for t in tabs:
                if t["id"] in dead and t.get("pidFile"):
                    with contextlib.suppress(OSError):
                        os.remove(t["pidFile"])
        return alive, errors

    def list_tabs(self, ide: str | None = None) -> dict[str, Any]:
        endpoints = self._registry().endpoints
        driver = self._driver(ide)
        chosen = endpoints if ide is None else [e for e in endpoints if e.id == ide]
        if ide is not None and driver is None and not chosen:
            raise ToolError(f"no running IDE or terminal with id {ide}; the Agent Tabs command line's list-ides prints the ids")
        tabs: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []

        def listed(endpoint: Endpoint) -> tuple[Endpoint, Any]:
            try:
                return endpoint, self.call_ide(endpoint, "list")
            except Exception as e:  # noqa: BLE001
                return endpoint, e

        for endpoint, reply in run_all([lambda e=e: listed(e) for e in ([] if driver is not None else chosen)]):
            if isinstance(reply, BaseException):
                errors.append({"id": endpoint.id, "error": error_text(reply)})
                continue
            for t in reply.get("tabs") if isinstance(reply.get("tabs"), list) else []:
                row = dict(t) if isinstance(t, dict) else {}
                row["ide"] = endpoint.id
                tabs.append(row)
        if ide is None or driver is not None:
            alive, terminal_errors = self._terminal_tabs(driver)
            tabs.extend({"id": t["id"], "agent": t["agent"], "path": t["path"], "ide": t["terminal"]} for t in alive)
            errors.extend(terminal_errors)
            if driver is None or driver.name == REX:
                tabs.extend(self._rex_remote_rows())
                tabs.extend(self._rex_link_rows())
        result: dict[str, Any] = {"tabs": tabs}
        if errors:
            result["errors"] = errors
        return result

    def rex_host(self, host: str) -> str | None:
        return next((label for label in self.settings().terminal.rex_hosts if rex_host_name(label) == host), None)

    def rex_tab(self, tab_id: str | None) -> TerminalTab | None:
        record = self._stored_tab(tab_id)
        return record if record is not None and is_rex_remote(record) else None

    def _rex_driver(self) -> Rex:
        driver = self._driver(REX)
        if not isinstance(driver, Rex):
            raise ToolError("Rex is not available to this server")
        if not self._driver_available(driver):
            raise ToolError(f"terminal rex is not available on this machine: {unavailable_reason(driver, self.ctx)}")
        return driver

    def rex_link(self) -> RexTransport:
        if self.deps.rex_link is not None:
            return self.deps.rex_link
        from .net.rex_transport import transport_for

        return transport_for(self.deps.home)

    # The link request needs a task and carries no focus, so an open without a prompt or with focus set takes the direct route.
    def _open_through_link(self, label: str, request: RexOpen, sender: Mapping[str, str] | None) -> dict[str, Any] | None:
        from .messaging.sessions import SESSION_ID
        from .net.client import NetClientError
        from .net.outbound import PEER_REPLY_INVALID, refusal_text
        from .net.rex_transport import NoInbox

        if request.prompt is None or request.focus is not None:
            return None
        body: dict[str, Any] = {"agent": request.agent, "path": request.path, "task": request.prompt}
        if request.model is not None:
            body["model"] = request.model
        if sender is not None:
            body["from"] = dict(sender)
        try:
            reply = self.rex_link().request(label, "open", body)
        except NoInbox:
            return None
        except NetClientError as e:
            raise ToolError(f"Rex: {error_text(e)}") from e
        name = rex_host_name(label)
        if reply.get("ok") is not True:
            raise ToolError(refusal_text(name, reply, body))
        answered = reply.get("body")
        tab_id = answered.get("tab") if isinstance(answered, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(tab_id, str) or SESSION_ID.fullmatch(tab_id) is None:
            raise ToolError(PEER_REPLY_INVALID)
        self.store.add(
            {
                "id": tab_id,
                "terminal": REX,
                "agent": request.agent,
                "path": request.path,
                "createdAt": now_ms(),
                "rexHost": label,
                "rexLink": True,
            }
        )
        return {"remote": name, "tab": tab_id, "via": "rex-link"}

    def open_rex_tab(self, label: str, given: Mapping[str, Any], admit: Callable[[], Mapping[str, str] | None]) -> dict[str, Any]:
        try:
            request = parse_rex_open(given)
        except ValueError as e:
            raise ToolError(error_text(e)) from e
        sender = admit()
        driver = self._rex_driver()
        linked = self._open_through_link(label, request, sender)
        if linked is not None:
            return linked
        try:
            argv = remote_command(request, self.deps.claude_help or claude_help_text)
        except ValueError as e:
            raise ToolError(error_text(e)) from e
        settings = self.settings()
        profile = find_profile(settings.profiles, request.agent)
        focus = resolve_focus(settings.terminal.focus_new_tabs, request.focus)
        dedicated = settings.terminal.terminal_window == "dedicated"
        try:
            block, window, session = driver.open_remote(
                self.ctx, label, profile.label if profile is not None else request.agent, request.path, focus, dedicated, argv
            )
        except Exception as e:
            raise ToolError(f"Rex: {error_text(e)}") from e
        tab_id = (self.deps.new_id or random_uuid)()
        tab: TerminalTab = {
            "id": tab_id,
            "terminal": REX,
            "agent": request.agent,
            "path": request.path,
            "createdAt": now_ms(),
            "terminalId": block,
            "session": session,
            "rexHost": label,
        }
        if window is not None:
            tab["window"] = window
        self.store.add(tab)
        return {"remote": rex_host_name(label), "tab": tab_id, "via": "rex", "agent": request.agent, "note": REX_NOTE}

    def _close_through_link(self, record: TerminalTab, label: str) -> dict[str, Any]:
        from .net.client import NetClientError
        from .net.outbound import refusal_text
        from .net.rex_transport import NoInbox

        name = rex_host_name(label)
        body = {"tab": record["id"]}
        try:
            reply = self.rex_link().request(label, "close", body)
        except NoInbox as e:
            raise ToolError(f"{error_text(e)}. Close tab {record['id']} on that machine.") from e
        except NetClientError as e:
            raise ToolError(f"Rex: {error_text(e)}") from e
        if reply.get("ok") is not True:
            raise ToolError(refusal_text(name, reply, body))
        self.store.remove({record["id"]})
        return {"id": record["id"], "remote": name, "via": "rex-link", "closed": True}

    def close_rex_tab(
        self, record: TerminalTab, host: str | None, close_window: bool, admit: Callable[[], Mapping[str, str] | None]
    ) -> dict[str, Any]:
        label = record["rexHost"]
        name = rex_host_name(label)
        if host is not None and host != name:
            raise ToolError(f"tab {record['id']} is on {name}, not {host}")
        if close_window:
            raise ToolError("closeWindow can't be set for a tab on another machine; the other machine closes its own windows")
        if label not in self.settings().terminal.rex_hosts:
            raise ToolError(f"{label} is not in rexHosts in config.json, so this server doesn't use it")
        admit()
        if is_rex_link(record):
            return self._close_through_link(record, label)
        driver = self._rex_driver()
        try:
            driver.close_remote(self.ctx, label, record)
        except Exception as e:
            raise ToolError(f"Rex: {error_text(e)}") from e
        self.store.remove({record["id"]})
        return {"id": record["id"], "remote": name, "via": "rex", "closed": True}

    def _rex_remote_rows(self) -> list[dict[str, Any]]:
        hosts = set(self.settings().terminal.rex_hosts)
        remote = [t for t in self.store.read() if is_rex_remote(t) and not is_rex_link(t) and t["rexHost"] in hosts]
        if not remote:
            return []
        driver = self._driver(REX)
        rex = driver if isinstance(driver, Rex) and self._driver_available(driver) else None
        groups = list(dict.fromkeys((t["rexHost"], t.get("session")) for t in remote))

        def blocks(group: tuple[str, Any]) -> set[str] | None:
            host, session = group
            return rex.remote_blocks(self.ctx, host, session) if rex is not None and isinstance(session, str) else None

        found = dict(zip(groups, run_all([lambda g=g: blocks(g) for g in groups])))
        rows: list[dict[str, Any]] = []
        gone: set[str] = set()
        for t in remote:
            answered = found[(t["rexHost"], t.get("session"))]
            if answered is not None and t.get("terminalId") not in answered:
                gone.add(t["id"])
                continue
            row: dict[str, Any] = {
                "id": t["id"],
                "agent": t["agent"],
                "path": t["path"],
                "ide": REX,
                "remote": rex_host_name(t["rexHost"]),
                "via": "rex",
            }
            if answered is None:
                row["offline"] = True
            rows.append(row)
        if gone:
            self.store.remove(gone)
        return rows

    def _rex_link_rows(self) -> list[dict[str, Any]]:
        from .net.client import NetClientError

        hosts = set(self.settings().terminal.rex_hosts)
        linked = [t for t in self.store.read() if is_rex_link(t) and t["rexHost"] in hosts]
        if not linked:
            return []
        link = self.rex_link()
        labels = list(dict.fromkeys(t["rexHost"] for t in linked))

        def listed(label: str) -> set[str] | None:
            try:
                return {s.id for s in link.inventory(label).sessions}
            except NetClientError:
                return None

        found = dict(zip(labels, run_all([lambda label=label: listed(label) for label in labels])))
        now = now_ms()
        rows: list[dict[str, Any]] = []
        gone: set[str] = set()
        for t in linked:
            age = now - t["createdAt"]
            ids = found[t["rexHost"]]
            if age >= (LINK_TAB_LIFETIME_MS if ids is None else LINK_TAB_GRACE_MS) and (ids is None or t["id"] not in ids):
                gone.add(t["id"])
                continue
            row: dict[str, Any] = {
                "id": t["id"],
                "agent": t["agent"],
                "path": t["path"],
                "ide": REX,
                "remote": rex_host_name(t["rexHost"]),
                "via": "rex-link",
            }
            if ids is None:
                row["offline"] = True
            rows.append(row)
        if gone:
            self.store.remove(gone)
        return rows

    def reveal(self, target: str, preferred: str | None, session_folders: Sequence[str]) -> dict[str, Any]:
        endpoints = self._registry().endpoints
        infos, _ = self._infos(endpoints)
        deps = self.deps.reveal if self.deps.reveal is not None else system_reveal(self.deps.platform)
        try:
            real = check_reveal_target(target, [*session_folders, *(p.path for i in infos for p in i.projects)], deps)
        except ValueError as e:
            return {"ok": False, "reason": error_text(e)}
        order = [*(e for e in endpoints if e.id == preferred), *(e for e in endpoints if e.id != preferred)]
        errors: list[str] = []
        for endpoint in order:
            try:
                self.call_ide(endpoint, "reveal", {"path": real})
                return {"ok": True, "ide": endpoint.id, "product": endpoint.product, "path": real}
            except Exception as e:  # noqa: BLE001
                errors.append(error_text(e))
        if not order:
            errors.append("no IDE is running")
        try:
            deps.open(real)
            return {"ok": True, "ide": "system", "product": file_manager_command(self.deps.platform), "path": real}
        except Exception as e:  # noqa: BLE001
            errors.append(error_text(e))
        return {"ok": False, "reason": "; ".join(errors)}

    def close_tab(self, tab_id: str | None = None, close_window: bool = False) -> dict[str, Any]:
        own = self.deps.env.get(TAB_ID_ENV)
        target = tab_id if tab_id is not None else own
        if not target:
            raise ToolError(f"no id given, and {TAB_ID_ENV} is not set, so this session was not opened as an agent tab")
        ending: dict[str, Any] | None = None
        if self.deps.presence is not None:
            with contextlib.suppress(Exception):
                ending = self.deps.presence.read(self.deps.home, target)
        record = self._stored_tab(target)
        if record is not None and is_rex_remote(record):
            return self.close_rex_tab(record, None, close_window, lambda: None)
        if record is not None:
            closed = self._close_terminal_tab(record, target, target == own, ending)
            if close_window:
                closed["note"] = f"{closed['product']} closes a window by itself once the window's last tab closes."
            closed.pop("product", None)
            return closed
        owner = self._ide_owner(target)
        if owner is None:
            raise ToolError(f"no open agent tab with id {target}; list_tabs shows the open ones")
        body: dict[str, Any] = {"id": target}
        if close_window:
            body["closeWindow"] = True
        try:
            reply = self.call_ide(owner, "close", body)
        except Exception as e:
            raise ToolError(error_text(e)) from e
        self._record_ended(ending)
        result: dict[str, Any] = {"id": target, "ide": owner.id, "closed": True}
        if close_window:
            result.update(_window_outcome(reply, owner.product))
        return result

    def _close_terminal_tab(self, record: TerminalTab, target: str, is_self: bool, ending: dict[str, Any] | None) -> dict[str, Any]:
        driver = self._driver(record["terminal"])
        if driver is None:
            raise ToolError(f"tab {target} belongs to terminal {record['terminal']}, which this server can't drive")

        def close() -> None:
            driver.close(self.ctx, record)
            self.store.remove({target})

        if is_self:
            self._record_ended(ending)

            def close_quietly() -> None:
                with contextlib.suppress(Exception):
                    close()

            threading.Timer(self.deps.self_close_delay_ms / 1000, close_quietly).start()
            return {"id": target, "ide": driver.name, "closing": True, "product": driver.label}
        try:
            close()
        except Exception as e:
            raise ToolError(f"{driver.label}: {error_text(e)}") from e
        self._record_ended(ending)
        return {"id": target, "ide": driver.name, "closed": True, "product": driver.label}

    # An IDE window is closed only when the IDE itself finds no agent tab in it, so the check and the close happen
    # together there. A terminal window needs no tool: it closes by itself with its last tab, and one with no agent
    # tab left holds only the user's own shells.
    def close_window(self, path: str, ide: str | None = None) -> dict[str, Any]:
        if trim(path) == "" or not (ntpath.isabs(path) if self.is_windows else posixpath.isabs(path)):
            raise ToolError(f"path must be an absolute folder path: {path}")
        driver = self._driver(ide)
        if driver is not None:
            raise ToolError(
                f"{driver.label} closes a window by itself once its last tab closes, and a {driver.label} window with no agent tab "
                "holds only the user's own shells, so Agent Tabs leaves it open"
            )
        endpoints = self._registry().endpoints
        if ide is not None:
            endpoints = [e for e in endpoints if e.id == ide] or [e for e in endpoints if product_matches_name(e.product, ide)]
            if not endpoints:
                raise ToolError(f"no running IDE matches {ide}; the Agent Tabs command line's list-ides prints the ids")
        infos, errors = self._infos(endpoints)
        found = [(i, p) for i in infos for p in i.projects if same_folder(p.path, path, self.is_windows)]
        if not found:
            raise ToolError(f"no IDE window has {path} open.{_ide_errors(errors)}")
        if len(found) > 1:
            listed = ", ".join(f"{i.endpoint.id} ({i.product})" for i, _ in found)
            raise ToolError(f"{len(found)} IDE windows have {path} open: {listed}; pass ide set to one of those ids")
        info, project = found[0]
        try:
            self.call_ide(info.endpoint, "close-window", {"path": project.path})
        except IdeError as e:
            raise ToolError(_close_window_error(e, info.product)) from e
        except Exception as e:
            raise ToolError(error_text(e)) from e
        return {"ide": info.endpoint.id, "product": info.product, "path": project.path, "closing": True}

    def _record_ended(self, ending: dict[str, Any] | None) -> None:
        if ending is None:
            return
        with contextlib.suppress(Exception):
            from .closed import record_ended, transcript_dirs

            record_ended(self.deps.home, ending, now_ms(), self.deps.transcripts or transcript_dirs(self.deps.env))

    def _ide_owner(self, tab_id: str) -> Endpoint | None:
        endpoints = self._registry().endpoints

        def owns(endpoint: Endpoint) -> bool:
            try:
                reply = self.call_ide(endpoint, "list")
            except Exception:  # noqa: BLE001
                return False
            tabs = reply.get("tabs")
            return isinstance(tabs, list) and any(isinstance(t, dict) and t.get("id") == tab_id for t in tabs)

        flags = run_all([lambda e=e: owns(e) for e in endpoints])
        return next((e for e, owned in zip(endpoints, flags) if owned), None)

    def find_host(self, tab_id: str) -> str | None:
        record = self._stored_tab(tab_id)
        if record is not None and not is_rex_remote(record):
            return record["terminal"]
        owner = self._ide_owner(tab_id)
        return owner.id if owner is not None else None

    def type_into(self, tab_id: str, host: str, text: str) -> dict[str, Any]:
        driver = self._driver(host)
        if driver is not None:
            if not driver.can_input:
                return {"ok": False, "reason": f"{driver.label} can't take input from outside", "canInput": False, "host": host}
            record = next((t for t in self.store.read() if t["id"] == tab_id and t["terminal"] == host and not is_rex_remote(t)), None)
            if record is None:
                return {"ok": False, "reason": f"no {driver.label} tab with id {tab_id}"}
            try:
                driver.input(self.ctx, record, text)
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "reason": f"{driver.label}: {error_text(e)}"}
            return {"ok": True}
        endpoint = next((e for e in self._registry().endpoints if e.id == host), None)
        if endpoint is None:
            return {"ok": False, "reason": f"no running IDE or terminal with id {host}"}
        try:
            self.call_ide(endpoint, "input", {"id": tab_id, "text": text})
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "reason": error_text(e)}
        return {"ok": True}
