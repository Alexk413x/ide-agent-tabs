"""Adapt Agent Plugins 1.1 portable hooks to the Agent Tabs session and messaging hooks.

A client that loads claude-plugin/ as an Agent Plugins 1.1 package runs this through
`hooks/iat-agent-plugins`. The event comes from `hook_event_name` on stdin.

SessionStart does what the Claude Code plugin's SessionStart hooks do: it starts the
shared Agent Tabs server (`server_hook.py server SessionStart`) and runs
`agent_tabs.py sync-ides --hook`.

Inside a tab that Agent Tabs opened, IDE_AGENT_TABS_ID names the tab and
IDE_AGENT_TABS_AGENT names its agent. When that agent has messaging hook events, the
matching event runs through `messaging.hook.run_hook`, the same code `agent_hook.py`
uses for that agent's own hooks. Outside a tab, or for an agent without that event,
the messaging step does nothing.

Output follows the 1.1 contract: nothing on stdout for no opinion (`{}` is not a valid
no-opinion result). SessionStart, UserPromptSubmit and PostToolUse may return
`{"additional_context": ...}`; Stop may return `{"decision": "continue", "reason": ...}`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("PLUGIN_ROOT") or HERE.parent).resolve()
LAUNCH = ROOT / "mcp" / "launch"
sys.path.insert(0, str(ROOT / "mcp" / "src"))

EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")

# Portable 1.1 event -> the event name that agent's own messaging hooks use.
MESSAGING_EVENTS: dict[str, dict[str, str]] = {
    "claude": {"SessionStart": "SessionStart", "UserPromptSubmit": "UserPromptSubmit", "PostToolUse": "PostToolUse", "Stop": "Stop"},
    "codex": {"UserPromptSubmit": "UserPromptSubmit", "PostToolUse": "PostToolUse", "Stop": "Stop"},
    "copilot": {
        "SessionStart": "sessionStart",
        "UserPromptSubmit": "userPromptSubmitted",
        "PreToolUse": "preToolUse",
        "PostToolUse": "postToolUse",
        "Stop": "agentStop",
    },
    "agy": {"PostToolUse": "PostToolUse", "Stop": "Stop"},
    "grok": {"UserPromptSubmit": "UserPromptSubmit", "PreToolUse": "PreToolUse", "PostToolUse": "PostToolUse", "Stop": "Stop"},
    "hermes": {"UserPromptSubmit": "pre_llm_call", "PostToolUse": "post_tool_call", "Stop": "pre_verify"},
    "qwen": {"UserPromptSubmit": "UserPromptSubmit", "PreToolUse": "PreToolUse", "PostToolUse": "PostToolUse", "Stop": "Stop"},
    "goose": {"UserPromptSubmit": "UserPromptSubmit", "PostToolUse": "PostToolUse", "Stop": "Stop"},
    "cursor": {
        "SessionStart": "sessionStart",
        "UserPromptSubmit": "beforeSubmitPrompt",
        "PreToolUse": "preToolUse",
        "PostToolUse": "postToolUse",
        "Stop": "stop",
    },
}


def _run(args: list[str], stdin: bytes) -> str:
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-S", *args],
            input=stdin,
            capture_output=True,
            cwd=str(ROOT),
            env=dict(os.environ),
            timeout=55,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.decode("utf-8", "replace")


def _context_of(output: Any) -> str:
    """Pull the reminder text out of whichever shape the agent's own hook output uses."""
    if not isinstance(output, dict):
        return ""
    for key in ("additional_context", "additionalContext", "context"):
        value = output.get(key)
        if isinstance(value, str) and value:
            return value
    specific = output.get("hookSpecificOutput")
    if isinstance(specific, dict) and isinstance(specific.get("additionalContext"), str):
        return specific["additionalContext"]
    steps = output.get("injectSteps")
    if isinstance(steps, list):
        texts = [s["ephemeralMessage"] for s in steps if isinstance(s, dict) and isinstance(s.get("ephemeralMessage"), str)]
        return "\n".join(t for t in texts if t)
    return ""


def session_start(raw: bytes) -> list[str]:
    notes: list[str] = []
    problem = _run([str(LAUNCH / "server_hook.py"), "server", "SessionStart"], raw).strip()
    if problem:
        notes.append(problem)
    synced = _run([str(LAUNCH / "agent_tabs.py"), "sync-ides", "--hook"], b"").strip()
    if synced:
        try:
            notes.append(_context_of(json.loads(synced)) or "")
        except ValueError:
            pass
    return [n for n in notes if n]


def messaging(event: str, data: dict[str, Any]) -> dict[str, Any] | None:
    tab = os.environ.get("IDE_AGENT_TABS_ID")
    if not tab or tab == os.environ.get("IDE_AGENT_TABS_MOD"):
        return None
    from ide_agent_tabs.home import agent_tabs_home
    from ide_agent_tabs.messaging.hook import HOOK_EVENTS, is_hook_cli, run_hook
    from ide_agent_tabs.messaging.sessions import read_presence

    home = agent_tabs_home()
    agent = os.environ.get("IDE_AGENT_TABS_AGENT") or ""
    if not agent:
        agent = str((read_presence(home, tab) or {}).get("agent") or "")
    if not is_hook_cli(agent):
        return None
    native = MESSAGING_EVENTS.get(agent, {}).get(event)
    if native is None or native not in HOOK_EVENTS.get(agent, {}):
        return None
    process = None
    if HOOK_EVENTS[agent][native].get("owner"):
        from ide_agent_tabs.shared.ancestry import find_agent_process

        found = find_agent_process(None, 2.0)
        process = None if found is None else (found.pid, max(0, round(found.start_ms)))
    return run_hook(agent, native, data, home, tab, agent_process=process)


def respond(event: str, data: dict[str, Any], raw: bytes) -> dict[str, Any] | None:
    notes = session_start(raw) if event == "SessionStart" else []
    out = messaging(event, data)
    if event == "Stop":
        if isinstance(out, dict):
            reason = out.get("reason") or out.get("followup_message")
            if isinstance(reason, str) and reason:
                return {"decision": "continue", "reason": reason}
        return None
    text = _context_of(out)
    if text:
        notes.append(text)
    if event == "PreToolUse" or not notes:
        return None
    return {"additional_context": "\n".join(notes)}


def main() -> None:
    raw = sys.stdin.buffer.read()
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "null")
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    event = data.get("hook_event_name")
    if event not in EVENTS:
        return
    result = respond(event, data, raw)
    if result:
        sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    # A failed portable hook contributes nothing; never fail the client's event.
    try:
        main()
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"ide-agent-tabs: {e}\n")
    sys.exit(0)
