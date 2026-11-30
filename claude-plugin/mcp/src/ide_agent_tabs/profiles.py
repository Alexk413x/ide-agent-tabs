from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Callable, NamedTuple, cast

from .ide_catalog import find_ide_entry
from .jev.settings import CONFIG_FILE, JEV_OFF, JevSettings, parse_jev_settings
from .jsjson import entries, is_finite, parse, stringify, trim, utf16_len
from .jspath import posix_is_absolute, win32_is_absolute

DEFAULT_AGENT = "claude"
AGENTS_FILE = "agents.json"
MAX_PROMPT_CHARS = 30_000
MAX_ENTRIES = 64
PLUGIN_ENV_PREFIX = "IDE_AGENT_TABS_"
STARTUP_ENV = "JEDITERM_SOURCE"
TAB_ID_ENV = f"{PLUGIN_ENV_PREFIX}ID"
AGENT_ENV = f"{PLUGIN_ENV_PREFIX}AGENT"
CWD_ENV = f"{PLUGIN_ENV_PREFIX}CWD"
CLAUDE_TAB_SETTINGS_FILE = "claude-tab-settings.json"
ALLOW_RESUME_KEY = "allowResume"
IDE_START_TIMEOUT_KEY = "ideStartTimeoutSec"
DEFAULT_IDE_START_TIMEOUT_SEC = 180
MAX_IDE_START_TIMEOUT_SEC = 3600
WT_PROFILE_KEY = "windowsTerminalProfile"
START_IDE_KEY = "startIde"
TAB_HOST_KEY = "tabHost"
REX_HOSTS_KEY = "rexHosts"
REX_INBOX_KEY = "rexInbox"
MAX_HOST_CHARS = 32

_WT_PROFILE = re.compile(r'[^\s\x00-\x1f\x7f-\x9f;"-][^\s\x00-\x1f\x7f-\x9f;"]{0,79}')
_PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_BAD_ENV_NAME = re.compile("[=\\s\ufeff\x00]")
_NOT_HOST_CHARS = re.compile(r"[^a-z0-9]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

Env = dict[str, str]
_NO_ENV: Mapping[str, str] = MappingProxyType({})


class AgentProfile(NamedTuple):
    name: str
    label: str
    command: str
    args: tuple[str, ...] = ()
    prompt_flag: str | None = None
    model_flag: str | None = None
    env: Mapping[str, str] = _NO_ENV
    icon: str | None = None


class AgentLaunch(NamedTuple):
    agent: str
    command: str
    args: list[str]
    prompt: str | None
    env: dict[str, str]


class ConfigError(ValueError):
    pass


def _profile(
    name: str, label: str, command: str, model_flag: str | None, prompt_flag: str | None = None, args: tuple[str, ...] = ()
) -> AgentProfile:
    return AgentProfile(name, label, command, tuple(args), prompt_flag or None, model_flag or None)


# Codex's shared daemon runs MCP servers and hooks with its own environment and a stale IDE_AGENT_TABS_ID, so a
# Codex tab runs in-process with its own server and trusted hooks. The IDE copies hold the same strings.
# No '"' or '%', and a space in any argument with a cmd.exe metacharacter: PowerShell 5.1 and codex.cmd mangle them.
CODEX_SERVER_SCRIPT = (
    "import os,runpy;h=os.environ.get('IDE_AGENT_TABS_HOME') or os.path.join(os.path.expanduser('~'),'.ide-agent-tabs');"
    "runpy.run_path(os.path.join(h,'mcp','py','launch','mcp_server.py'),run_name='__main__')"
)
CODEX_SERVER_TAIL = (
    f"'-I', '-S', '-c', '''{CODEX_SERVER_SCRIPT}'''], env_vars = ['IDE_AGENT_TABS_ID', 'IDE_AGENT_TABS_AGENT', 'IDE_AGENT_TABS_HOME'], "
    "tool_timeout_sec = 660 }"
)
CODEX_SERVER_ARG = f"mcp_servers.ide-agent-tabs={{ command = 'python3', args = [{CODEX_SERVER_TAIL}"
CODEX_TAB_ARGS: tuple[str, ...] = (
    "--no-daemon",
    "-c",
    CODEX_SERVER_ARG,
    "-c",
    "hooks.UserPromptSubmit=[{ hooks = [{ type = 'mcp_tool', server = 'ide-agent-tabs', tool = 'agent_tabs_hook', input = { event = 'UserPromptSubmit', session_id = '${session_id}', turn_id = '${turn_id}' }, timeout = 10 }] }]",
    "-c",
    "hooks.PostToolUse=[{ hooks = [{ type = 'mcp_tool', server = 'ide-agent-tabs', tool = 'agent_tabs_hook', input = { event = 'PostToolUse', session_id = '${session_id}', turn_id = '${turn_id}' }, timeout = 10 }] }]",
    "-c",
    "hooks.PermissionRequest=[{ hooks = [{ type = 'mcp_tool', server = 'ide-agent-tabs', tool = 'agent_tabs_hook', input = { event = 'PermissionRequest', session_id = '${session_id}', turn_id = '${turn_id}' }, timeout = 10 }] }]",
    "-c",
    "hooks.Stop=[{ hooks = [{ type = 'mcp_tool', server = 'ide-agent-tabs', tool = 'agent_tabs_hook', input = { event = 'Stop', session_id = '${session_id}', turn_id = '${turn_id}' }, timeout = 10 }] }]",
    "-c",
    "hooks.Interrupt=[{ hooks = [{ type = 'mcp_tool', server = 'ide-agent-tabs', tool = 'agent_tabs_hook', input = { event = 'Interrupt', session_id = '${session_id}', turn_id = '${turn_id}' }, timeout = 3 }] }]",
    "-c",
    "hooks.state={ '/<session-flags>/config.toml:user_prompt_submit:0:0' = { trusted_hash = 'sha256:aac36b4c0cfafe0f4ae641176bcc1ab25ae590dbe3be9268f7570b55ab4afe89' }, 'C:\\<session-flags>\\config.toml:user_prompt_submit:0:0' = { trusted_hash = 'sha256:aac36b4c0cfafe0f4ae641176bcc1ab25ae590dbe3be9268f7570b55ab4afe89' }, '/<session-flags>/config.toml:post_tool_use:0:0' = { trusted_hash = 'sha256:75aa06c6f44c8918fe729537b56d5f498c931e032f5d89499593b4cd67ba335e' }, 'C:\\<session-flags>\\config.toml:post_tool_use:0:0' = { trusted_hash = 'sha256:75aa06c6f44c8918fe729537b56d5f498c931e032f5d89499593b4cd67ba335e' }, '/<session-flags>/config.toml:permission_request:0:0' = { trusted_hash = 'sha256:5e1483151807db1577272adc730b9ffe56c96d22b1a8fe7c7ff6d6efe42f3626' }, 'C:\\<session-flags>\\config.toml:permission_request:0:0' = { trusted_hash = 'sha256:5e1483151807db1577272adc730b9ffe56c96d22b1a8fe7c7ff6d6efe42f3626' }, '/<session-flags>/config.toml:stop:0:0' = { trusted_hash = 'sha256:a97c883d6b41f88f6879ce99d0d343a7069f3fded56573aaa2b15fc5bbd01c6f' }, 'C:\\<session-flags>\\config.toml:stop:0:0' = { trusted_hash = 'sha256:a97c883d6b41f88f6879ce99d0d343a7069f3fded56573aaa2b15fc5bbd01c6f' }, '/<session-flags>/config.toml:interrupt:0:0' = { trusted_hash = 'sha256:c2704217d5db401ed47f178ff9db1a7be09662f73b3e55753f8600e42bd53165' }, 'C:\\<session-flags>\\config.toml:interrupt:0:0' = { trusted_hash = 'sha256:c2704217d5db401ed47f178ff9db1a7be09662f73b3e55753f8600e42bd53165' } }",
)


# A Codex tab runs its server on the interpreter that python.json records, so no py.exe stays behind as its parent.
# The path goes into a TOML literal string and through cmd.exe, so it may not hold a quote, % or !, or end in \.
_CODEX_PYTHON_SAFE = re.compile(r"[^'\"%!\x00-\x1f\x7f]*[^'\"%!\x00-\x1f\x7f\\]\Z")


def codex_server_arg(python: Sequence[str]) -> str:
    head = "".join(f"'{a}', " for a in python[1:])
    return f"mcp_servers.ide-agent-tabs={{ command = '{python[0]}', args = [{head}{CODEX_SERVER_TAIL}"


def with_codex_python(args: Sequence[str], python: Sequence[str] | None) -> tuple[str, ...]:
    if not python:
        return tuple(args)
    arg = codex_server_arg(python)
    return tuple(arg if a == CODEX_SERVER_ARG else a for a in args)


class CodexHttp(NamedTuple):
    python: str
    headers: str
    port: int
    tab: str
    agent: str
    home: str


# The helper command goes into a TOML literal string and through PowerShell 5.1 and cmd.exe, which mangle a quote, a
# space or a % in an argument, so a path with one leaves the tab on the stdio server.
_HTTP_SAFE = re.compile(r"[A-Za-z0-9_./:\\+-]+\Z")
_HTTP_WORD = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")


def codex_http_arg(http: CodexHttp) -> str:
    helper = f"{http.python} -I -S {http.headers} --tab {http.tab} --agent {http.agent} --port {http.port} --home {http.home}"
    return (
        f"mcp_servers.ide-agent-tabs={{ url = 'http://127.0.0.1:{http.port}/mcp', http_headers_helper = '{helper}', "
        "startup_timeout_sec = 30, tool_timeout_sec = 660 }"
    )


def with_codex_http(args: Sequence[str], http: CodexHttp | None) -> tuple[str, ...] | None:
    if http is None or CODEX_SERVER_ARG not in args:
        return None
    arg = codex_http_arg(http)
    return tuple(arg if a == CODEX_SERVER_ARG else a for a in args)


def codex_http(home: str, windows: bool, tab: str, agent: str) -> CodexHttp | None:
    from .server_copy import headers_copy_path, read_port

    python = recorded_python(home, windows)
    port = read_port(home)
    headers = headers_copy_path(home, "win32" if windows else "linux")
    if python is None or port is None or not os.path.isfile(headers):
        return None
    if not _HTTP_WORD.match(tab) or not _HTTP_WORD.match(agent):
        return None
    if any(_HTTP_SAFE.match(p) is None for p in (python, headers, home)):
        return None
    return CodexHttp(python, headers, port, tab, agent, home)


class CodexBridge(NamedTuple):
    python: str
    bridge: str
    port: int
    tab: str
    agent: str
    home: str


def codex_bridge_arg(bridge: CodexBridge) -> str:
    args = ", ".join(
        f"'{a}'"
        for a in (
            "-I",
            "-S",
            bridge.bridge,
            "--tab",
            bridge.tab,
            "--agent",
            bridge.agent,
            "--port",
            str(bridge.port),
            "--home",
            bridge.home,
        )
    )
    return (
        f"mcp_servers.ide-agent-tabs={{ command = '{bridge.python}', args = [{args}], startup_timeout_sec = 30, tool_timeout_sec = 660 }}"
    )


def with_codex_bridge(args: Sequence[str], bridge: CodexBridge | None) -> tuple[str, ...] | None:
    if bridge is None or CODEX_SERVER_ARG not in args:
        return None
    arg = codex_bridge_arg(bridge)
    return tuple(arg if a == CODEX_SERVER_ARG else a for a in args)


def codex_bridge(http: CodexHttp | None, windows: bool) -> CodexBridge | None:
    from .server_copy import bridge_copy_path

    if http is None:
        return None
    stub = bridge_copy_path(http.home, "win32" if windows else "linux")
    if _HTTP_SAFE.match(stub) is None or not os.path.isfile(stub):
        return None
    return CodexBridge(http.python, stub, http.port, http.tab, http.agent, http.home)


class CopilotHttp(NamedTuple):
    config: str
    port: int


def copilot_bridge_paths(home: str, windows: bool) -> tuple[str, str] | None:
    from .server_copy import bridge_copy_path

    python = recorded_python(home, windows)
    stub = bridge_copy_path(home, "win32" if windows else "linux")
    if python is None or not os.path.isfile(stub) or any(_HTTP_SAFE.match(p) is None for p in (python, stub, home)):
        return None
    return python, stub


COPILOT_HEALTH_TIMEOUT_MS = 500
MAX_CWD_CHARS = 1024
_JS_DOT = r"[^\n\r  ]"
_COPILOT_COMMAND = re.compile(rf"(?:{_JS_DOT}*[\\/])?copilot(?:\.(?:exe|cmd|bat|ps1))?\Z", re.IGNORECASE | re.ASCII)


def is_copilot_command(command: str) -> bool:
    return _COPILOT_COMMAND.match(command) is not None


def cwd_header(cwd: str) -> str:
    from urllib.parse import quote

    return quote(cwd, safe="/: \\", errors="surrogatepass")


def copilot_http(
    home: str, windows: bool, hooks_file: str, answers: Callable[[int], bool] | None = None, pipe: bool = False
) -> CopilotHttp | None:
    from .server_copy import (
        copilot_bridge_config_path,
        copilot_bridge_config_port,
        copilot_config_path,
        copilot_config_port,
        read_port,
    )

    port = read_port(home)
    if port is None or not os.path.isfile(hooks_file):
        return None
    platform = "win32" if windows else "linux"
    bridge = copilot_bridge_config_path(home, platform)
    http = copilot_config_path(home, platform)
    if pipe and copilot_bridge_config_port(home) == port and _HTTP_SAFE.match(bridge) is not None:
        config = bridge
    elif copilot_config_port(home) == port and _HTTP_SAFE.match(http) is not None:
        config = http
    else:
        return None
    from .shared.client import answers_health

    answered = answers(port) if answers is not None else answers_health(port, COPILOT_HEALTH_TIMEOUT_MS)
    return CopilotHttp(config, port) if answered else None


# Copilot CLI adds the servers in --additional-mcp-config to its own for one run, and an entry with the registered
# server's name replaces it, so the tab starts no stdio server.
def with_copilot_http(
    command: str, args: Sequence[str], env: Mapping[str, str], http: CopilotHttp | None, cwd: str | None
) -> tuple[tuple[str, ...], Mapping[str, str]]:
    if http is None or not is_copilot_command(command):
        return tuple(args), env
    folder = {CWD_ENV: cwd_header(cwd)} if cwd is not None and 0 < len(cwd) <= MAX_CWD_CHARS else {}
    return (*args, "--additional-mcp-config", f"@{http.config}"), {**env, **folder}


def recorded_python(home: str, windows: bool) -> str | None:
    try:
        with open(os.path.join(home, "mcp", "python.json"), encoding="utf-8") as f:
            python = json.load(f).get("python")
    except (OSError, ValueError, AttributeError):
        python = None
    absolute = win32_is_absolute if windows else posix_is_absolute
    if isinstance(python, str) and absolute(python) and _CODEX_PYTHON_SAFE.match(python) and os.path.isfile(python):
        return python
    return None


def codex_python(home: str, windows: bool) -> tuple[str, ...]:
    python = recorded_python(home, windows)
    if python is not None:
        return (python,)
    return ("py", "-3") if windows else ("python3",)


# The settings path reaches cmd.exe when claude is a .cmd shim, so it may not hold a double quote or a cmd.exe metacharacter.
_CMD_SAFE_PATH = re.compile(r'[^"%!^&|<>\x00-\x1f\x7f]+\Z')
_CLAUDE_COMMAND = re.compile(rf"(?:{_JS_DOT}*[\\/])?claude(?:\.(?:exe|cmd|bat|ps1))?\Z", re.IGNORECASE | re.ASCII)


def claude_tab_settings(home: str, windows: bool) -> str | None:
    path = os.path.join(home, "mcp", CLAUDE_TAB_SETTINGS_FILE)
    if recorded_python(home, windows) is None or not _CMD_SAFE_PATH.match(path) or not os.path.isfile(path):
        return None
    return path


def _without_settings(args: Sequence[str]) -> tuple[list[str], str | None]:
    kept: list[str] = []
    value: str | None = None
    i = 0
    while i < len(args):
        if args[i] == "--settings" and i + 1 < len(args):
            value = args[i + 1]
            i += 2
            continue
        if args[i].startswith("--settings="):
            value = args[i][len("--settings=") :]
        else:
            kept.append(args[i])
        i += 1
    return kept, value


def _read_settings(value: str, cwd: str | None) -> dict[str, Any] | None:
    try:
        if trim(value).startswith("{"):
            data = parse(value)
        else:
            if not (posix_is_absolute(value) or win32_is_absolute(value)):
                if cwd is None:
                    return None
                value = os.path.join(cwd, value)
            with open(value, encoding="utf-8") as f:
                data = parse(f.read())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def merged_claude_settings(settings: str, value: str, cwd: str | None) -> str | None:
    import contextlib

    from .files import read_text_if_exists, write_atomically
    from .jsjson import stringify

    user = _read_settings(value, cwd)
    ours = _read_settings(settings, None)
    if user is None or ours is None or not isinstance(ours.get("hooks"), dict):
        return None
    hooks = user.get("hooks", {})
    if not isinstance(hooks, dict) or any(not isinstance(hooks.get(e, []), list) for e in ours["hooks"]):
        return None
    merged_hooks = dict(hooks)
    for event, groups in ours["hooks"].items():
        merged_hooks[event] = [*hooks.get(event, []), *groups]
    text = stringify({**user, "hooks": merged_hooks}, 2) + "\n"
    import hashlib

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    path = os.path.join(os.path.dirname(settings), f"{os.path.splitext(CLAUDE_TAB_SETTINGS_FILE)[0]}-{digest}.json")
    try:
        if read_text_if_exists(path) != text:
            write_atomically(path, text)
        else:
            # Retention deletes these files by age, so a reused one counts as new.
            with contextlib.suppress(OSError):
                os.utime(path)
    except OSError:
        return None
    return path


# claude reads only the last --settings, so a tab whose profile or request passes its own gets one file that
# merges those settings with the tab's hooks, and keeps the user's flag only when that merge is impossible.
def with_claude_settings(
    command: str, args: Sequence[str], caller_args: Sequence[str], settings: str | None, cwd: str | None = None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if settings is None or not _CLAUDE_COMMAND.match(command):
        return tuple(args), tuple(caller_args)
    own, own_value = _without_settings(args)
    caller, caller_value = _without_settings(caller_args)
    value = caller_value if caller_value is not None else own_value
    if value is None:
        return (*args, "--settings", settings), tuple(caller_args)
    merged = merged_claude_settings(settings, value, cwd)
    if merged is None:
        return tuple(args), tuple(caller_args)
    return (*own, "--settings", merged), tuple(caller)


# goose run -s takes the first message from -t and stays interactive, but refuses to start without one.
GOOSE_RUN_ARGS: tuple[str, ...] = ("run", "-s")
GOOSE_EMPTY_ARGS: tuple[str, ...] = ("session",)

BUILTIN_PROFILES: tuple[AgentProfile, ...] = (
    _profile("claude", "Claude Code", "claude", "--model"),
    _profile("codex", "Codex", "codex", "-m", None, CODEX_TAB_ARGS),
    _profile("agy", "Antigravity CLI", "agy", "--model", "-i"),
    _profile("copilot", "Copilot CLI", "copilot", "--model", "-i"),
    _profile("grok", "Grok Build", "grok", "-m"),
    _profile("pi", "Pi", "pi", "--model"),
    _profile("hermes", "Hermes", "hermes", "-m", "-q", ("chat",)),
    _profile("opencode", "OpenCode", "opencode", "-m", "--prompt"),
    # A positional prompt makes Qwen Code answer once and exit.
    _profile("qwen", "Qwen Code", "qwen", "-m", "-i"),
    _profile("goose", "Goose", "goose", "--model", "-t", GOOSE_RUN_ARGS),
    # Without --local-provider, --oss stops at a picker between LM Studio and Ollama.
    _profile("codex-lmstudio", "Codex - LM Studio", "codex", "-m", None, (*CODEX_TAB_ARGS, "--oss", "--local-provider", "lmstudio")),
    _profile("codex-ollama", "Codex - Ollama", "codex", "-m", None, (*CODEX_TAB_ARGS, "--oss", "--local-provider", "ollama")),
)

AGENT_ALIASES: dict[str, str] = {"codex-local": "codex-ollama"}
CODEX_AGENTS: tuple[str, ...] = ("codex", "codex-lmstudio", "codex-ollama")


class LocalVariant(NamedTuple):
    name: str
    base: str
    setting: str


LOCAL_VARIANTS: tuple[LocalVariant, ...] = (
    LocalVariant("codex-lmstudio", "codex", "showLmStudioAgents"),
    LocalVariant("codex-ollama", "codex", "showOllamaAgents"),
)


def canonical_agent(name: str) -> str:
    return AGENT_ALIASES.get(name, name)


def find_profile(profiles: Sequence[AgentProfile], name: str | None) -> AgentProfile | None:
    if name is None:
        return None
    exact = next((p for p in profiles if p.name == name), None)
    if exact is not None or name not in AGENT_ALIASES:
        return exact
    return next((p for p in profiles if p.name == AGENT_ALIASES[name]), None)


def launch_of(
    p: AgentProfile, prompt: str | None = None, caller_args: list[str] | None = None, caller_env: Env | None = None
) -> AgentLaunch:
    flag = [p.prompt_flag] if p.prompt_flag is not None and prompt is not None else []
    env = dict(p.env)
    env.update(caller_env or {})
    return AgentLaunch(p.name, p.command, [*p.args, *(caller_args or []), *flag], prompt, env)


def is_reserved_env(name: str) -> bool:
    upper = name.upper()
    return upper.startswith((PLUGIN_ENV_PREFIX, STARTUP_ENV))


def _is_blank(s: str) -> bool:
    return trim(s) == ""


def check_env(env: dict[str, Any], field_name: str) -> None:
    items = entries(env)
    if len(items) > MAX_ENTRIES:
        raise ConfigError(f"{field_name} exceeds {MAX_ENTRIES} entries")
    for name, value in items:
        if _is_blank(name) or _BAD_ENV_NAME.search(name):
            raise ConfigError(f"{field_name} name is not a valid variable name: '{name}'")
        if is_reserved_env(name):
            raise ConfigError(f"{field_name} name {name} is reserved by the plugin")
        if utf16_len(value) > MAX_PROMPT_CHARS or "\0" in value:
            raise ConfigError(f"{field_name} {name} is longer than {MAX_PROMPT_CHARS} characters or holds a NUL")


def parse_json_object(text: str, file: str) -> dict[str, Any]:
    try:
        value = parse(text)
    except ValueError as e:
        raise ConfigError(f"{file} is not JSON: {e}") from e
    if not isinstance(value, dict):
        raise ConfigError(f"{file} must hold a JSON object")
    return value


def _opt_string(obj: dict[str, Any], name: str, key: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string")
    return value


def _opt_string_list(obj: dict[str, Any], name: str, key: str) -> list[str]:
    value = obj.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ConfigError(f"{name} must be an array of strings")
    return list(value)


def _opt_string_map(obj: dict[str, Any], name: str, key: str) -> Env:
    value = obj.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be an object of strings")
    out: Env = {}
    for k, v in entries(value):
        if not isinstance(v, str):
            raise ConfigError(f"{name}.{k} must be a string")
        out[k] = v
    return out


def parse_profiles(text: str) -> list[AgentProfile]:
    root = parse_json_object(text, AGENTS_FILE)
    profiles: list[AgentProfile] = []
    for name, value in entries(root):
        if not _PROFILE_NAME.fullmatch(name):
            raise ConfigError(f"profile name '{name}' must be letters, digits, '.', '_' or '-'")
        if not isinstance(value, dict):
            raise ConfigError(f"profile {name} must be an object")
        command = _opt_string(value, f"{name}.command", "command")
        if command is None or _is_blank(command) or "\0" in command:
            raise ConfigError(f"profile {name} needs a command")
        args = _opt_string_list(value, f"{name}.args", "args")
        if len(args) > MAX_ENTRIES:
            raise ConfigError(f"{name}.args exceeds {MAX_ENTRIES} entries")
        if any("\0" in a for a in args):
            raise ConfigError(f"{name}.args holds a NUL")
        prompt_flag = _opt_string(value, f"{name}.promptFlag", "promptFlag")
        if prompt_flag is not None and (_is_blank(prompt_flag) or "\0" in prompt_flag):
            raise ConfigError(f"{name}.promptFlag must not be blank")
        model_flag = _opt_string(value, f"{name}.modelFlag", "modelFlag")
        if model_flag is not None and (_is_blank(model_flag) or "\0" in model_flag):
            raise ConfigError(f"{name}.modelFlag must not be blank")
        env = _opt_string_map(value, f"{name}.env", "env")
        check_env(env, f"{name}.env")
        label = _opt_string(value, f"{name}.label", "label")
        icon = _opt_string(value, f"{name}.icon", "icon")
        profiles.append(
            AgentProfile(
                name=name,
                label=label if label is not None and not _is_blank(label) else name,
                command=command,
                args=tuple(args),
                prompt_flag=prompt_flag,
                model_flag=model_flag,
                env=env,
                icon=icon if icon is not None and not _is_blank(icon) else None,
            )
        )
    return profiles


def merge_profiles(builtins: tuple[AgentProfile, ...] | list[AgentProfile], custom: list[AgentProfile]) -> list[AgentProfile]:
    by_name = {c.name: c for c in custom}
    names = {b.name for b in builtins}
    return [*(by_name.get(b.name, b) for b in builtins), *(c for c in custom if c.name not in names)]


AUTO = "auto"


class TerminalSettings(NamedTuple):
    tab_routing: str = "project"
    terminal_window: str = "last"
    launch_via: str = "direct"
    shared_transport: str = "pipe"
    focus_new_tabs: str = "auto"
    claude_mod: str = "on"
    allow_resume: bool = True
    show_ori_agents: bool = False
    show_lmstudio_agents: bool = False
    show_ollama_agents: bool = False
    ide_start_timeout_sec: float = DEFAULT_IDE_START_TIMEOUT_SEC
    preferred_terminal: str | None = None
    shell: str | None = None
    windows_terminal_profile: str | None = None
    start_ide: str | None = None
    tab_host: str | None = None
    rex_hosts: tuple[str, ...] = ()
    rex_inbox: bool = False


def variant_settings(t: TerminalSettings) -> dict[str, bool]:
    return {"showLmStudioAgents": t.show_lmstudio_agents, "showOllamaAgents": t.show_ollama_agents}


def resolve_focus(setting: str, requested: bool | None) -> bool:
    if setting == "auto":
        return bool(requested)
    return setting == "always"


def _flag(config: dict[str, Any], key: str, fallback: bool, warnings: list[str]) -> bool:
    value = config.get(key)
    if value is None:
        return fallback
    if isinstance(value, bool):
        return value
    warnings.append(f"Ignoring {key} in {CONFIG_FILE}: it must be true or false")
    return fallback


def _seconds(config: dict[str, Any], key: str, fallback: float, maximum: float, warnings: list[str]) -> float:
    value = config.get(key)
    if value is None:
        return fallback
    if is_finite(value) and 0 < value <= maximum:
        return value
    warnings.append(f"Ignoring {key} in {CONFIG_FILE}: it must be a number of seconds above 0 and at most {maximum}")
    return fallback


def _choice(config: dict[str, Any], key: str, values: tuple[str, ...], warnings: list[str], default: str | None = None) -> str:
    fallback = default or values[0]
    value = config.get(key)
    if value is None:
        return fallback
    if isinstance(value, str) and value in values:
        return value
    listed = " or ".join(f'"{v}"' for v in values)
    warnings.append(f"Ignoring {key} in {CONFIG_FILE}: it must be {listed}")
    return fallback


def _named(config: dict[str, Any], key: str, valid: Callable[[str], bool], rest: str, warnings: list[str]) -> str | None:
    value = config.get(key)
    if isinstance(value, str):
        if _is_blank(value) or value == AUTO:
            return None
        if valid(value):
            return value
    elif value is None:
        return None
    warnings.append(f"Ignoring {key} in {CONFIG_FILE}: {rest}")
    return None


def rex_host_name(label: str) -> str:
    return _NOT_HOST_CHARS.sub("-", label.lower()).strip("-")


def rex_label_problem(label: object) -> str | None:
    if not isinstance(label, str):
        return "a Rex host label is a string"
    if _CONTROL.search(label):
        return "it holds a control character"
    name = rex_host_name(label)
    if name == "":
        return "it holds no letter or digit"
    if len(name) > MAX_HOST_CHARS:
        return f"its host name {name} is longer than {MAX_HOST_CHARS} characters"
    return None


def _rex_hosts(config: dict[str, Any], warnings: list[str]) -> tuple[str, ...]:
    value = config.get(REX_HOSTS_KEY)
    if value is None:
        return ()
    if not isinstance(value, list):
        warnings.append(f"Ignoring {REX_HOSTS_KEY} in {CONFIG_FILE}: it must be a list of Rex host labels")
        return ()
    labels: dict[str, str] = {}
    for item in cast("list[object]", value):
        problem = rex_label_problem(item)
        if problem is not None or not isinstance(item, str):
            warnings.append(f"Ignoring {stringify(item)} in {REX_HOSTS_KEY} in {CONFIG_FILE}: {problem}")
            continue
        name = rex_host_name(item)
        if name in labels:
            warnings.append(
                f"Ignoring {stringify(item)} in {REX_HOSTS_KEY} in {CONFIG_FILE}: it names the same host as {stringify(labels[name])}"
            )
            continue
        labels[name] = item
    return tuple(labels.values())


def read_terminal_settings(config: dict[str, Any], warnings: list[str]) -> TerminalSettings:
    tab_routing = _choice(config, "tabRouting", ("project", "caller", "fixed"), warnings)
    terminal_window = _choice(config, "terminalWindow", ("last", "dedicated"), warnings)
    launch_via = _choice(config, "launchVia", ("direct", "ori"), warnings)
    shared_transport = _choice(config, "sharedTransport", ("http", "pipe"), warnings, default="pipe")
    focus_new_tabs = _choice(config, "focusNewTabs", ("auto", "always", "never"), warnings)
    claude_mod = _choice(config, "claudeMod", ("on", "off"), warnings)
    allow_resume = _flag(config, ALLOW_RESUME_KEY, True, warnings)
    show_ori_agents = _flag(config, "showOriAgents", False, warnings)
    show_lmstudio_agents = _flag(config, "showLmStudioAgents", False, warnings)
    show_ollama_agents = _flag(config, "showOllamaAgents", False, warnings)
    timeout = _seconds(config, IDE_START_TIMEOUT_KEY, DEFAULT_IDE_START_TIMEOUT_SEC, MAX_IDE_START_TIMEOUT_SEC, warnings)
    preferred = _named(config, "terminal", lambda _: True, "it must be a string", warnings)
    shell = _named(
        config,
        "shell",
        lambda v: "\0" not in v and (win32_is_absolute(v) or posix_is_absolute(v)),
        'it must be "auto" or the absolute path of a shell executable',
        warnings,
    )
    wt_profile = _named(
        config,
        WT_PROFILE_KEY,
        lambda v: _WT_PROFILE.fullmatch(v) is not None,
        "it must be a Windows Terminal profile name or GUID with no space, ';' or quote",
        warnings,
    )
    start_ide = _named(
        config,
        START_IDE_KEY,
        lambda v: find_ide_entry(v) is not None,
        "it must be an IDE name such as vscode, antigravity or idea",
        warnings,
    )
    # Imported here: terminals imports this module.
    from .terminals import TERMINAL_NAMES

    tab_host = _named(
        config,
        TAB_HOST_KEY,
        lambda v: v in TERMINAL_NAMES or find_ide_entry(v) is not None,
        f'it must be "auto", a terminal ({", ".join(TERMINAL_NAMES)}), or an IDE name such as vscode, antigravity or idea',
        warnings,
    )
    rex_hosts = _rex_hosts(config, warnings)
    rex_inbox = _flag(config, REX_INBOX_KEY, False, warnings)
    if tab_routing == "fixed" and tab_host is None:
        warnings.append(f'tabRouting is "fixed" in {CONFIG_FILE} but {TAB_HOST_KEY} is not set; new tabs follow the project order')
    return TerminalSettings(
        tab_routing=tab_routing,
        terminal_window=terminal_window,
        launch_via=launch_via,
        shared_transport=shared_transport,
        focus_new_tabs=focus_new_tabs,
        claude_mod=claude_mod,
        allow_resume=allow_resume,
        show_ori_agents=show_ori_agents,
        show_lmstudio_agents=show_lmstudio_agents,
        show_ollama_agents=show_ollama_agents,
        ide_start_timeout_sec=timeout,
        preferred_terminal=preferred,
        shell=shell,
        windows_terminal_profile=wt_profile,
        start_ide=start_ide,
        tab_host=tab_host,
        rex_hosts=rex_hosts,
        rex_inbox=rex_inbox,
    )


class AgentSettings(NamedTuple):
    profiles: list[AgentProfile]
    default_agent: AgentProfile
    terminal: TerminalSettings
    jev: JevSettings
    warnings: list[str]


def resolve_settings(
    agents_text: str | None,
    config_text: str | None,
    agents_path: str = AGENTS_FILE,
    config_path: str = CONFIG_FILE,
) -> AgentSettings:
    warnings: list[str] = []
    profiles: list[AgentProfile] = list(BUILTIN_PROFILES)
    if agents_text is not None:
        try:
            profiles = merge_profiles(BUILTIN_PROFILES, parse_profiles(agents_text))
        except ValueError as e:
            warnings.append(f"Ignoring {agents_path} and using the built-in agent profiles: {e}")
    configured: str | None = None
    terminal = TerminalSettings()
    jev = JEV_OFF
    if config_text is not None:
        config: dict[str, Any] | None = None
        try:
            config = parse_json_object(config_text, CONFIG_FILE)
            agent = config.get("defaultAgent")
            configured = agent if isinstance(agent, str) else None
            terminal = read_terminal_settings(config, warnings)
        except ValueError as e:
            config = None
            warnings.append(f"Ignoring {config_path}: {e}")
        if config is not None:
            try:
                jev = parse_jev_settings(config.get("jev"))
            except (ValueError, TypeError) as e:
                warnings.append(f"Ignoring jev in {config_path}, so Jev is off: {e}")
    default = find_profile(profiles, configured) or next(p for p in profiles if p.name == DEFAULT_AGENT)
    return AgentSettings(profiles, default, terminal, jev, warnings)
