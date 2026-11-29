from __future__ import annotations

import ntpath
import posixpath
import re
from collections.abc import Sequence
from types import ModuleType

_WINDOWS_PATH = re.compile(r"[A-Za-z]:[\\/]|\\\\")
# Top-level folders that hold the system, programs, every user's home or every mounted drive. Only a session folder
# deep inside one is narrow enough to share.
_WINDOWS_SYSTEM = frozenset({"windows", "program files", "program files (x86)", "programdata", "users"})
_POSIX_SYSTEM = frozenset(
    {
        "usr",
        "etc",
        "bin",
        "sbin",
        "lib",
        "lib64",
        "var",
        "tmp",
        "dev",
        "proc",
        "sys",
        "run",
        "boot",
        "private",
        "system",
        "library",
        "opt",
        "home",
        "users",
        "mnt",
        "media",
        "volumes",
    }
)
_SYSTEM_DEPTH = 3


def _flavor(path: str) -> ModuleType:
    return ntpath if _WINDOWS_PATH.match(path) else posixpath


def _split(flavor: ModuleType, path: str) -> tuple[str, list[str]]:
    drive, rest = flavor.splitdrive(flavor.normpath(path))
    return flavor.normcase(drive), [part for part in rest.replace("\\", "/").split("/") if part]


def _starts_with(parts: Sequence[str], prefix: Sequence[str]) -> bool:
    return list(parts[: len(prefix)]) == list(prefix)


def _home_parts(flavor: ModuleType, drive: str, home: str) -> list[str]:
    home_drive, home_parts = _split(flavor, home) if home else ("", [])
    return [flavor.normcase(part) for part in home_parts] if home_drive == drive else []


# Says why a folder is too wide to share with peers: a root, the home folder, a folder that holds home or a
# top-level system folder. None means it is narrow enough.
def wide_folder_problem(folder: str, home: str) -> str | None:
    flavor = _flavor(folder)
    drive, parts = _split(flavor, folder)
    if not parts:
        return "it is a drive root or /"
    folded = [flavor.normcase(part) for part in parts]
    home_folded = _home_parts(flavor, drive, home)
    if home_folded and folded == home_folded:
        return "it is the home folder"
    if home_folded and _starts_with(home_folded, folded):
        return "it holds the home folder"
    system = _WINDOWS_SYSTEM if flavor is ntpath else _POSIX_SYSTEM
    if len(parts) == 1 and parts[0].casefold() in system:
        return "it is a system folder"
    return None


# Picks the folder this machine shares with its hub for a session folder. None means no default is narrow enough,
# and the user names the folder with net folders add.
def default_member_folder(session_folder: str, home: str) -> str | None:
    flavor = _flavor(session_folder)
    drive, parts = _split(flavor, session_folder)
    itself = flavor.normpath(session_folder)
    folded = [flavor.normcase(part) for part in parts]
    home_folded = _home_parts(flavor, drive, home)
    # A root, the home folder and a folder that holds home are far too wide to share.
    if not parts or (home_folded and _starts_with(home_folded, folded)):
        return None
    root = flavor.splitdrive(itself)[0] + flavor.sep
    # Inside home, share the folder one level below home.
    if home_folded and _starts_with(folded, home_folded):
        return root + flavor.sep.join(parts[: len(home_folded) + 1])
    # Beside home, as in another user's home, only a folder deeper than home is narrow enough.
    if home_folded and _starts_with(home_folded, folded[:1]):
        return itself if len(parts) > len(home_folded) else None
    # Under a system folder, only a session folder deep inside it is narrow enough.
    if parts[0].casefold() in (_WINDOWS_SYSTEM if flavor is ntpath else _POSIX_SYSTEM):
        return itself if len(parts) >= _SYSTEM_DEPTH else None
    return root + parts[0]
