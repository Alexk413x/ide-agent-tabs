from __future__ import annotations

import functools
import os
import re
import sys
import time
from typing import Any, Callable, NamedTuple

MAX_DEPTH = 16
LOOKUP_TIMEOUT_S = 5.0
# A child can't start before its parent; process start times on macOS have one-second steps.
START_SLACK_MS = 1_500
WINDOWS_EPOCH_OFFSET_MS = 11_644_473_600_000
_SKIPPED = re.compile(
    r"(cmd|bash|sh|dash|zsh|fish|ksh|mksh|tcsh|csh|pwsh|powershell|nu|busybox|env|wsl|conhost|py|pyw)(\.exe)?", re.IGNORECASE
)
_TH32CS_SNAPPROCESS = 0x00000002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_MAX_PATH = 260


class ProcessInfo(NamedTuple):
    pid: int
    ppid: int
    name: str
    start_ms: float


Lookup = Callable[[int], "ProcessInfo | None"]


def _base_name(name: str) -> str:
    base = name.strip().replace("\\", "/").rsplit("/", 1)[-1]
    return base.removeprefix("-")


def is_skipped_name(name: str) -> bool:
    return _SKIPPED.fullmatch(_base_name(name)) is not None


# Claude Code can run the bridge launcher through a shell, and `py -3` starts Python as its own child, so the agent is
# the nearest ancestor that is neither. A name check would pick an outer session for a nested one that runs as
# `node cli.js`.
def find_agent(lookup: Lookup, self_pid: int) -> ProcessInfo | None:
    child = lookup(self_pid)
    seen = {self_pid}
    for _ in range(MAX_DEPTH):
        if child is None or child.ppid in seen:
            return None
        seen.add(child.ppid)
        parent = lookup(child.ppid)
        if parent is None or parent.start_ms > child.start_ms + START_SLACK_MS:
            return None
        if not is_skipped_name(parent.name):
            return parent
        child = parent
    return None


@functools.cache
def _entry_type() -> Any:
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = (
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * _MAX_PATH),
        )

    return Entry


@functools.cache
def kernel32() -> Any:
    assert sys.platform == "win32"
    import ctypes
    from ctypes import wintypes

    handle, pointer, boolean, dword = wintypes.HANDLE, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD
    entry = ctypes.POINTER(_entry_type())
    process_id = ctypes.POINTER(wintypes.ULONG)
    count = ctypes.POINTER(dword)
    times = (ctypes.POINTER(wintypes.FILETIME),) * 4
    prototypes = {
        "CreateFileW": (handle, (wintypes.LPCWSTR, dword, dword, pointer, dword, dword, handle)),
        "CreateNamedPipeW": (handle, (wintypes.LPCWSTR, dword, dword, dword, dword, dword, dword, pointer)),
        "ConnectNamedPipe": (boolean, (handle, pointer)),
        "DisconnectNamedPipe": (boolean, (handle,)),
        "FlushFileBuffers": (boolean, (handle,)),
        "PeekNamedPipe": (boolean, (handle, pointer, dword, pointer, pointer, pointer)),
        "GetNamedPipeServerProcessId": (boolean, (handle, process_id)),
        "GetNamedPipeClientProcessId": (boolean, (handle, process_id)),
        "ReadFile": (boolean, (handle, pointer, dword, count, pointer)),
        "WriteFile": (boolean, (handle, pointer, dword, count, pointer)),
        "CancelIoEx": (boolean, (handle, pointer)),
        "CloseHandle": (boolean, (handle,)),
        "LocalFree": (pointer, (pointer,)),
        "OpenProcess": (handle, (dword, boolean, dword)),
        "GetProcessTimes": (boolean, (handle, *times)),
        "GetExitCodeProcess": (boolean, (handle, count)),
        "CreateToolhelp32Snapshot": (handle, (dword, dword)),
        "Process32FirstW": (boolean, (handle, entry)),
        "Process32NextW": (boolean, (handle, entry)),
    }
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, (restype, argtypes) in prototypes.items():
        function = getattr(k32, name)
        function.argtypes = argtypes
        function.restype = restype
    return k32


def _windows_lookup() -> Lookup:
    if sys.platform != "win32":
        return lambda _pid: None
    import ctypes
    from ctypes import wintypes

    k32 = kernel32()
    entry_type = _entry_type()
    table: dict[int, tuple[int, str]] = {}
    snapshot = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot is None or snapshot == wintypes.HANDLE(-1).value:
        return lambda _pid: None
    try:
        entry = entry_type()
        entry.dwSize = ctypes.sizeof(entry_type)
        more = k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            table[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile)
            more = k32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snapshot)

    def lookup(pid: int) -> ProcessInfo | None:
        known = table.get(pid)
        if known is None or pid <= 0:
            return None
        created = _windows_start_raw(pid)
        return None if created is None else ProcessInfo(pid, known[0], known[1], created / 10_000 - WINDOWS_EPOCH_OFFSET_MS)

    return lookup


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def parse_linux_stat(pid: int, stat: str, boot_ms: float, tick_ms: float) -> ProcessInfo | None:
    open_at = stat.find("(")
    close_at = stat.rfind(")")
    if open_at == -1 or close_at < open_at:
        return None
    fields = stat[close_at + 2 :].split(" ")
    try:
        return ProcessInfo(pid, int(fields[1]), stat[open_at + 1 : close_at], boot_ms + int(fields[19]) * tick_ms)
    except (IndexError, ValueError):
        return None


def _linux_lookup() -> Lookup:
    match = re.search(r"^btime (\d+)$", _read("/proc/stat") or "", re.MULTILINE)
    boot_ms = int(match.group(1)) * 1000 if match else 0
    tick_ms = 1000 / ((os.sysconf("SC_CLK_TCK") if sys.platform != "win32" else 0) or 100)

    def lookup(pid: int) -> ProcessInfo | None:
        stat = _read(f"/proc/{pid}/stat") if pid > 0 else None
        return None if stat is None or not match else parse_linux_stat(pid, stat, boot_ms, tick_ms)

    return lookup


def parse_ps_table(text: str) -> dict[int, ProcessInfo]:
    table: dict[int, ProcessInfo] = {}
    for line in text.split("\n"):
        parts = line.split()
        if len(parts) < 8:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
            local = time.strptime(" ".join(parts[2:7]), "%a %b %d %H:%M:%S %Y")
        except ValueError:
            continue
        if pid > 0:
            table[pid] = ProcessInfo(pid, ppid, " ".join(parts[7:]), time.mktime(local) * 1000)
    return table


def _ps_lookup(timeout_s: float) -> Lookup:
    import subprocess

    try:
        done = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,lstart=,comm="],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env={**os.environ, "LC_ALL": "C"},
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return lambda _pid: None
    table = parse_ps_table(done.stdout or "")
    return table.get


def process_lookup(platform: str = sys.platform, timeout_s: float = LOOKUP_TIMEOUT_S) -> Lookup:
    if platform == "win32":
        return _windows_lookup()
    if platform.startswith("linux"):
        return _linux_lookup()
    return _ps_lookup(timeout_s)


def _windows_start_raw(pid: int) -> int | None:
    if sys.platform != "win32" or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    k32 = kernel32()
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        # The process object of an exited process stays openable while any handle to it is open. A process that really
        # exits with code 259 still reads as alive, which GetExitCodeProcess cannot tell apart.
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return created or None
    finally:
        k32.CloseHandle(handle)


_PROC_PIDTBSDINFO = 3
# struct proc_bsdinfo from <sys/proc_info.h> is 136 bytes; pbi_start_tvsec and pbi_start_tvusec are its last two fields.
_BSDINFO_SIZE = 136
_BSDINFO_START = 120
_LIBPROC_PATHS = ("/usr/lib/libproc.dylib", "/usr/lib/libSystem.B.dylib")


@functools.cache
def libproc() -> Any:
    if sys.platform != "darwin":
        return None
    import ctypes

    c_int, c_void_p = ctypes.c_int, ctypes.c_void_p
    for path in _LIBPROC_PATHS:
        try:
            lib = ctypes.CDLL(path)
        except OSError:
            continue
        lib.proc_listallpids.argtypes = (c_void_p, c_int)
        lib.proc_pidinfo.argtypes = (c_int, c_int, ctypes.c_uint64, c_void_p, c_int)
        lib.proc_pidfdinfo.argtypes = (c_int, c_int, c_int, c_void_p, c_int)
        for function in (lib.proc_listallpids, lib.proc_pidinfo, lib.proc_pidfdinfo):
            function.restype = c_int
        return lib
    return None


def _darwin_start_raw(pid: int) -> int | None:
    if sys.platform != "darwin" or pid <= 0:
        return None
    import ctypes
    import struct

    lib = libproc()
    if lib is None:
        return None
    try:
        pid_info = lib.proc_pidinfo
        buffer = ctypes.create_string_buffer(_BSDINFO_SIZE)
        if int(pid_info(pid, _PROC_PIDTBSDINFO, 0, buffer, _BSDINFO_SIZE)) != _BSDINFO_SIZE:
            return None
        seconds, micros = struct.unpack_from("<QQ", buffer.raw, _BSDINFO_START)
    except (OSError, AttributeError, struct.error):
        return None
    return seconds * 1_000_000 + micros if seconds else None


def _linux_start_raw(pid: int) -> int | None:
    stat = _read(f"/proc/{pid}/stat") if pid > 0 else None
    info = None if stat is None else parse_linux_stat(pid, stat, 0, 1)
    return None if info is None else int(info.start_ms)


def process_start_raw(pid: int) -> int | None:
    if sys.platform == "win32":
        return _windows_start_raw(pid)
    if sys.platform == "darwin":
        return _darwin_start_raw(pid)
    return _linux_start_raw(pid) if sys.platform.startswith("linux") else None


def find_agent_process(self_pid: int | None = None, timeout_s: float = LOOKUP_TIMEOUT_S) -> ProcessInfo | None:
    try:
        return find_agent(process_lookup(sys.platform, timeout_s), os.getpid() if self_pid is None else self_pid)
    except (OSError, ValueError, AttributeError):
        return None
