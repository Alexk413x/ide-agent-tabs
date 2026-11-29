from __future__ import annotations

import contextlib
import os
import socket
import struct
import sys
from typing import NamedTuple

from ..files import read_text_if_exists, remove_file, write_atomically
from ..jsjson import parse, stringify
from ..liveness import pid_alive
from .ancestry import process_start_ms, process_start_raw
from .state import server_dir

ENDPOINT_FILE = "local-{port}.json"
MAX_SOCKET_PATH_BYTES = 100
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_LOCAL_PEERPID = 0x002
_XUCRED_SIZE = 76
_CRED = struct.Struct("iII")


class Peer(NamedTuple):
    pid: int
    start_ms: float | None
    start_raw: int | None = None


class LocalEndpoint(NamedTuple):
    endpoint: str
    pid: int


def endpoint_for(home: str, port: int, platform: str = sys.platform) -> str | None:
    if platform == "win32":
        try:
            from ..net import private_files

            return rf"\\.\pipe\ide-agent-tabs-{private_files._user_sid()}-{port}"
        except Exception:  # noqa: BLE001 - no user SID, no pipe name
            return None
    if platform.startswith("linux") or platform == "darwin":
        path = os.path.join(server_dir(home), f"s-{port}.sock")
        return None if len(os.fsencode(path)) > MAX_SOCKET_PATH_BYTES else path
    return None


def _endpoint_path(home: str, port: int) -> str:
    return os.path.join(server_dir(home), ENDPOINT_FILE.format(port=port))


def write_endpoint(home: str, port: int, pid: int, endpoint: str) -> None:
    write_atomically(_endpoint_path(home, port), stringify({"pid": pid, "endpoint": endpoint}) + "\n")


def _read_endpoint_file(home: str, port: int) -> tuple[int, str] | None:
    try:
        data = parse(read_text_if_exists(_endpoint_path(home, port)) or "")
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    endpoint = data.get("endpoint")
    if not isinstance(pid, (int, float)) or isinstance(pid, bool) or pid != int(pid) or not isinstance(endpoint, str):
        return None
    return int(pid), endpoint


def find_endpoint(home: str, port: int) -> LocalEndpoint | None:
    found = _read_endpoint_file(home, port)
    if found is None:
        return None
    pid, endpoint = found
    return LocalEndpoint(endpoint, pid) if pid_alive(pid) and endpoint == endpoint_for(home, port) else None


def read_endpoint(home: str, port: int) -> str | None:
    found = find_endpoint(home, port)
    return None if found is None else found.endpoint


def remove_endpoint(home: str, port: int, pid: int) -> None:
    found = _read_endpoint_file(home, port)
    if found is not None and found[0] == pid:
        with contextlib.suppress(OSError):
            remove_file(_endpoint_path(home, port))


def unix_peer(sock: socket.socket) -> Peer | None:
    if sys.platform == "win32":
        return None
    try:
        if sys.platform == "darwin":
            (pid,) = struct.unpack("i", sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID, 4))
            cred = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED_SIZE)
            uid = struct.unpack_from("2I", cred)[1]
        else:
            pid, uid, _gid = _CRED.unpack(sock.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, _CRED.size))
    except (OSError, struct.error):
        return None
    if uid != os.geteuid() or pid <= 0:
        return None
    return Peer(pid, process_start_ms(pid), process_start_raw(pid))


def pipe_peer(handle: int) -> Peer | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetNamedPipeClientProcessId.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG))
    k32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    pid = wintypes.ULONG()
    if not k32.GetNamedPipeClientProcessId(handle, ctypes.byref(pid)) or pid.value == 0:
        return None
    return Peer(int(pid.value), process_start_ms(int(pid.value)), process_start_raw(int(pid.value)))


def still(peer: Peer) -> int | None:
    if peer.start_raw is None:
        return None
    return peer.pid if process_start_raw(peer.pid) == peer.start_raw else None
