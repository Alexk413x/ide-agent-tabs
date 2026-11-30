from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from typing import NamedTuple
from urllib.parse import quote

from .editor_clis import EDITOR_CLIS, editor_cli_locations
from .ide_catalog import IDE_CATALOG
from .ide_installs import IdeInstall
from .net.wsl import DISTRO_ENV, Paths

REMOTE_KIND = "vscode-wsl"
_NAME = re.compile(r'^NAME="([^"\n]+)"\s*$', re.MULTILINE)
_REMOTE_CLI = re.compile(r"/\.[^/]+-server/bin/[^/]+/bin/remote-cli/")
_DISTRO = re.compile(r"[A-Za-z0-9._-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_PROGRAM_FILES = "C:\\Program Files"


class Electron(NamedTuple):
    program: str
    cli_js: str


class RemoteLaunch(NamedTuple):
    args: list[str]
    env: dict[str, str]
    cwd: str


def distro_of(env: Mapping[str, str]) -> str | None:
    name = env.get(DISTRO_ENV) or ""
    return name if _DISTRO.fullmatch(name) else None


def is_remote_cli(launcher: str) -> bool:
    return _REMOTE_CLI.search(launcher) is not None


def electron_of(script: str, read_text: Callable[[str], str | None], exists: Callable[[str], bool]) -> Electron | None:
    found = _NAME.search(read_text(script) or "")
    if found is None:
        return None
    root = posixpath.dirname(posixpath.dirname(script))
    electron = Electron(posixpath.join(root, f"{found.group(1)}.exe"), posixpath.join(root, "resources", "app", "out", "cli.js"))
    return electron if exists(electron.program) and exists(electron.cli_js) else None


def windows_scripts(profile: str | None, paths: Paths, exists: Callable[[str], bool]) -> dict[str, str]:
    if profile is None:
        return {}
    env = {"LOCALAPPDATA": f"{profile}\\AppData\\Local", "ProgramFiles": _PROGRAM_FILES}
    found: dict[str, str] = {}
    for cli, locations in editor_cli_locations("win32", env, "").items():
        for location in locations:
            local = paths.to_wsl(location[: -len(".cmd")]) if location.endswith(".cmd") else None
            if local is not None and exists(local):
                found[cli] = local
                break
    return found


# Inside WSL an editor's own launcher script opens a Remote-WSL window only when Microsoft's Remote-WSL extension is
# installed, and otherwise opens a Windows window on a Linux path. An editor that bundles its own remote support,
# such as Antigravity, is therefore started through its Electron program and cli.js, with the folder as a remote URI.
def wsl_installs(
    installs: Sequence[IdeInstall],
    profile: Callable[[], str | None],
    paths: Paths,
    read_text: Callable[[str], str | None],
    exists: Callable[[str], bool],
) -> list[IdeInstall]:
    kept = [install for install in installs if install.kind != "vscode" or not is_remote_cli(install.launcher)]
    known = {install.key for install in kept if install.kind == "vscode"}
    scripts: dict[str, str] | None = None
    for cli in EDITOR_CLIS:
        entry = next((e for e in IDE_CATALOG if e.cli == cli), None)
        if entry is None or entry.key in known:
            continue
        if scripts is None:
            scripts = windows_scripts(profile(), paths, exists)
        if cli in scripts:
            kept.append(IdeInstall(entry.key, entry.name, "vscode", scripts[cli]))
    return [
        install._replace(kind=REMOTE_KIND)
        if install.kind == "vscode" and electron_of(install.launcher, read_text, exists) is not None
        else install
        for install in kept
    ]


def remote_wsl_launch(
    install: IdeInstall,
    folder: str,
    env: Mapping[str, str],
    paths: Paths,
    read_text: Callable[[str], str | None],
    exists: Callable[[str], bool],
) -> RemoteLaunch:
    if _CONTROL.search(folder) or not posixpath.isabs(folder):
        raise ValueError("the folder must be an absolute path with no control character")
    distro = distro_of(env)
    if distro is None:
        raise ValueError(f"{DISTRO_ENV} names no distribution, so a Remote-WSL window can't be opened")
    electron = electron_of(install.launcher, read_text, exists)
    cli_js = None if electron is None else paths.to_mixed(electron.cli_js)
    if electron is None or cli_js is None:
        raise ValueError(f"{install.product} has no Windows program to start from WSL")
    uri = f"vscode-remote://wsl+{distro}{quote(folder, safe='/')}"
    passed = env.get("WSLENV")
    return RemoteLaunch(
        [electron.program, cli_js, "--new-window", "--folder-uri", uri],
        {"ELECTRON_RUN_AS_NODE": "1", "WSLENV": "ELECTRON_RUN_AS_NODE/w" + (f":{passed}" if passed else "")},
        posixpath.dirname(electron.program),
    )
