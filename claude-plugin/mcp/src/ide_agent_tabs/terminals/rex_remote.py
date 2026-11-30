from __future__ import annotations

import unicodedata
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from ..jsjson import trim
from ..launch_plan import MODEL_SOURCE, is_model
from ..net import wire
from ..net.remote_launch import REFUSED_FIELD, RemoteLaunchError, remote_args
from ..profiles import BUILTIN_PROFILES

REX_REFUSED_FIELDS = ("args", "env", "ide", "via", "newWindow")
REX_NOTE = (
    "The task is the agent's first prompt. send_message reaches this tab only when both machines share an Agent Tabs hub "
    "or the other machine turned on rexInbox."
)
_ALLOWED_CONTROLS = "\t\n\r"


class RexOpen(NamedTuple):
    agent: str
    path: str
    prompt: str | None
    model: str | None
    focus: bool | None


def is_rex_remote(tab: Mapping[str, Any]) -> bool:
    return isinstance(tab.get("rexHost"), str)


def is_rex_link(tab: Mapping[str, Any]) -> bool:
    return is_rex_remote(tab) and tab.get("rexLink") is True


def _unsafe_prompt_char(prompt: str) -> str | None:
    return next((c for c in prompt if c not in _ALLOWED_CONTROLS and unicodedata.category(c) in ("Cc", "Cs")), None)


def parse_rex_open(given: Mapping[str, Any]) -> RexOpen:
    for key in REX_REFUSED_FIELDS:
        if given.get(key):
            raise ValueError(REFUSED_FIELD.format(key=key))
    agent, path, prompt, model, focus = (given.get(key) for key in ("agent", "path", "prompt", "model", "focus"))
    if agent not in wire.OPEN_AGENTS:
        raise ValueError(f"agent must be one of {', '.join(wire.OPEN_AGENTS)} when host is given")
    if not isinstance(path, str) or not wire.valid_path(path) or '"' in path:
        raise ValueError("path must be an absolute folder path on the other machine, a POSIX path or a Windows drive path")
    if model is not None and not (isinstance(model, str) and is_model(model)):
        raise ValueError(f"model must match {MODEL_SOURCE}")
    if focus is not None and not isinstance(focus, bool):
        raise ValueError("focus must be true or false")
    if prompt is not None:
        if not isinstance(prompt, str) or len(prompt) > wire.MAX_TASK_CHARS:
            raise ValueError(f"prompt must hold at most {wire.MAX_TASK_CHARS} characters when host is given")
        if _unsafe_prompt_char(prompt) is not None:
            raise ValueError("prompt holds a control character that can't pass through a command line")
        if trim(prompt) == "":
            prompt = None
        elif prompt.startswith("-"):
            raise ValueError("prompt can't start with - when host is given, because the agent would read it as an option")
    return RexOpen(agent, path, prompt, model, focus)


def remote_command(request: RexOpen, claude_help: Callable[[], str]) -> list[str]:
    profile = next(p for p in BUILTIN_PROFILES if p.name == request.agent)
    try:
        pinned = remote_args(request.agent, request.path, claude_help, allow_message_tools=False)
    except RemoteLaunchError as e:
        raise ValueError(f"can't pin the permissions of {profile.label} for a Rex host: {e}") from e
    model = [profile.model_flag, request.model] if request.model is not None and profile.model_flag is not None else []
    return [profile.command, *model, *pinned, *([request.prompt] if request.prompt is not None else [])]
