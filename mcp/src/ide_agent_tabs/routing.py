from __future__ import annotations

import re
from typing import NamedTuple

from .jsjson import trim
from .jspath import posix_resolve, win32_resolve


class Project(NamedTuple):
    name: str
    path: str
    focused: bool

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "path": self.path, "focused": self.focused}


class IdeCandidate(NamedTuple):
    id: str
    started_at: float
    projects: list[Project]
    focused_at: float = 0.0


class RankedWindow(NamedTuple):
    candidate: IdeCandidate
    project: Project | None
    depth: int
    tie: str


class _Window(NamedTuple):
    ranked: RankedWindow
    focused: bool
    caller: bool


class Choice(NamedTuple):
    name: str
    reason: str


class ChoiceError(NamedTuple):
    error: str


TIE_TEXT = {"caller": "the caller's window", "focused": "the focused window", "focused-last": "the window focused last"}

_WIN_SEPS = re.compile(r"[\\/]+")
_POSIX_SEPS = re.compile(r"/+")


def _segments(p: str, is_windows: bool) -> list[str]:
    normal = win32_resolve(p) if is_windows else posix_resolve(p)
    parts = [s for s in (_WIN_SEPS if is_windows else _POSIX_SEPS).split(normal) if s != ""]
    return [s.lower() for s in parts] if is_windows else parts


def project_depth(base: str, target: str, is_windows: bool) -> int | None:
    if trim(base) == "":
        return None
    b = _segments(base, is_windows)
    t = _segments(target, is_windows)
    if len(b) > len(t):
        return None
    return len(b) if all(s == t[i] for i, s in enumerate(b)) else None


def same_folder(a: str, b: str, is_windows: bool) -> bool:
    return project_depth(a, b, is_windows) is not None and project_depth(b, a, is_windows) is not None


def _best_project(candidate: IdeCandidate, target: str, is_windows: bool) -> tuple[Project | None, int]:
    best: Project | None = None
    best_depth = -1
    for project in candidate.projects:
        depth = project_depth(project.path, target, is_windows)
        if depth is None:
            continue
        if depth > best_depth or (depth == best_depth and project.focused and best is not None and not best.focused):
            best, best_depth = project, depth
    return best, best_depth


def rank_windows(candidates: list[IdeCandidate], target: str, is_windows: bool, caller_ide: str | None = None) -> RankedWindow | None:
    windows: list[_Window] = []
    for candidate in candidates:
        project, depth = _best_project(candidate, target, is_windows)
        focused = project.focused if project is not None else any(p.focused for p in candidate.projects)
        windows.append(_Window(RankedWindow(candidate, project, depth, ""), focused, candidate.id == caller_ide))
    if not windows:
        return None
    windows.sort(key=lambda w: (-w.ranked.depth, -w.caller, -w.focused, -w.ranked.candidate.focused_at, -w.ranked.candidate.started_at))
    best = windows[0]
    others = [w for w in windows[1:] if w.ranked.depth == best.ranked.depth]
    tie_breaks = (
        ("caller", lambda w: w.caller),
        ("focused", lambda w: w.focused),
        ("focused-last", lambda w: w.ranked.candidate.focused_at),
    )
    for name, value in tie_breaks:
        if any(value(o) != value(best) for o in others):
            return best.ranked._replace(tie=name)
    return best.ranked


def choose_ide(
    candidates: list[IdeCandidate],
    target: str,
    is_windows: bool,
    caller_ide: str | None = None,
    routing: str = "project",
) -> Choice | None:
    if routing == "caller" and any(c.id == caller_ide and c.projects for c in candidates):
        assert caller_ide is not None
        return Choice(caller_ide, "tabRouting is caller; the caller's IDE")
    best = rank_windows([c for c in candidates if c.projects], target, is_windows, caller_ide)
    if best is None:
        return None
    ide = best.candidate.id
    tie_text = {**TIE_TEXT, "caller": "the caller's IDE"}
    suffix = f"; {tie_text[best.tie]}" if best.tie else ""
    if best.project is not None:
        return Choice(ide, f"open project {best.project.name} contains the path{suffix}")
    if ide == caller_ide:
        return Choice(ide, "no open project contains the path; the caller's IDE")
    return Choice(ide, f"no open project contains the path{suffix or '; most recently started IDE'}")


def choose_terminal(preferred: str | None, default_terminal: str | None, known: list[str]) -> Choice | ChoiceError:
    if preferred is not None:
        if preferred in known:
            return Choice(preferred, "no IDE is running; preferred terminal from config.json")
        if default_terminal is not None:
            return Choice(
                default_terminal, f'config.json names terminal "{preferred}", which isn\'t available here; platform default terminal'
            )
        supported = ", ".join(known) or "none"
        return ChoiceError(f'config.json names terminal "{preferred}", which this server can\'t drive on this OS; supported: {supported}')
    if default_terminal is not None:
        return Choice(default_terminal, "no IDE is running; platform default terminal")
    return ChoiceError("no IDE is running and no supported terminal is available on this OS")
