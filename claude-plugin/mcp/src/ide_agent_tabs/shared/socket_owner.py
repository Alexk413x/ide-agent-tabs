from __future__ import annotations

import contextlib
import contextvars
import functools
import os
import socket
import struct
import sys
import time
from collections.abc import Iterable, Iterator, Sequence
from typing import Any, Callable, NamedTuple

# The shared server learns who calls it from headers that any process holding the token can write, so the origin
# guard also asks the operating system which process holds the client end of the loopback connection. Linux names
# it through /proc, Windows through its TCP table and macOS through libproc's per-process socket listing. Anywhere
# else the owner stays unknown and the headers decide as before.
OWNER_TIMEOUT_S = 0.5
_TCP_TABLES = ("/proc/net/tcp", "/proc/net/tcp6")
_LISTEN = "0A"
_TCP_TABLE_OWNER_PID_ALL = 5
_ERROR_INSUFFICIENT_BUFFER = 122
_MIB_TCP_STATE_LISTEN = 2
_V4_ROW = struct.Struct("<6I")
_V6_ROW = struct.Struct("<16sII16sIIII")

Address = tuple[str, int]


# owner is the socket's inode in a /proc table and the owning process id in a Windows table.
class TcpRow(NamedTuple):
    local: Address
    remote: Address
    state: str
    owner: int


class LinuxFs(NamedTuple):
    read: Callable[[str], str | None]
    listdir: Callable[[str], list[str]]
    readlink: Callable[[str], str]


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="ascii", errors="replace") as f:
            return f.read()
    except OSError:
        return None


REAL_FS = LinuxFs(_read, os.listdir, os.readlink)


def _unmapped(ip: str) -> str:
    return ip[7:] if ip.lower().startswith("::ffff:") and "." in ip else ip


def _proc_ip(text: str, byteorder: str) -> str | None:
    if len(text) not in (8, 32):
        return None
    try:
        words = [bytes.fromhex(text[i : i + 8]) for i in range(0, len(text), 8)]
    except ValueError:
        return None
    raw = b"".join(w[::-1] if byteorder == "little" else w for w in words)
    family = socket.AF_INET if len(raw) == 4 else socket.AF_INET6
    return _unmapped(socket.inet_ntop(family, raw))


def _proc_address(text: str, byteorder: str) -> Address | None:
    ip, colon, port = text.partition(":")
    address = _proc_ip(ip, byteorder) if colon else None
    try:
        return None if address is None else (address, int(port, 16))
    except ValueError:
        return None


# A line of /proc/net/tcp or tcp6 reads: slot, local address, remote address, state, queues, timer, retransmits,
# uid, timeout, inode. Addresses are hex words in the host's byte order and ports are hex in the usual order.
def parse_proc_tcp(text: str, byteorder: str = sys.byteorder) -> list[TcpRow]:
    rows: list[TcpRow] = []
    for line in text.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 10:
            continue
        local = _proc_address(fields[1], byteorder)
        remote = _proc_address(fields[2], byteorder)
        try:
            inode = int(fields[9])
        except ValueError:
            continue
        if local is not None and remote is not None:
            rows.append(TcpRow(local, remote, fields[3].upper(), inode))
    return rows


def _matches(row: TcpRow, client: Address, server: Address) -> bool:
    return row.local == client and row.remote == server


def connection_inode(client: Address, server: Address, fs: LinuxFs = REAL_FS) -> int | None:
    for table in _TCP_TABLES:
        for row in parse_proc_tcp(fs.read(table) or ""):
            if _matches(row, client, server) and row.state != _LISTEN and row.owner > 0:
                return row.owner
    return None


# The hinted pids come first, then every process, listed only once the hints are used up.
def _candidates(hints: Iterable[int], everyone: Callable[[], Iterable[int]]) -> Iterator[int]:
    seen: set[int] = set()
    for pid in hints:
        if pid > 0 and pid not in seen:
            seen.add(pid)
            yield pid
    for pid in everyone():
        if pid > 0 and pid not in seen:
            seen.add(pid)
            yield pid


def _proc_pids(fs: LinuxFs) -> list[int]:
    try:
        return [int(name) for name in fs.listdir("/proc") if name.isdigit()]
    except OSError:
        return []


def _pids(hints: Iterable[int], fs: LinuxFs) -> Iterator[int]:
    return _candidates(hints, lambda: _proc_pids(fs))


class _Late(Exception):
    pass


def _holds(pid: int, link: str, fs: LinuxFs, late: Callable[[], bool]) -> bool:
    if late():
        raise _Late
    folder = f"/proc/{pid}/fd"
    try:
        fds = fs.listdir(folder)
    except OSError:
        return False
    for fd in fds:
        if late():
            raise _Late
        with contextlib.suppress(OSError):
            if fs.readlink(f"{folder}/{fd}") == link:
                return True
    return False


def linux_owner(
    client: Address,
    server: Address,
    hints: Sequence[int] = (),
    fs: LinuxFs = REAL_FS,
    clock: Callable[[], float] = time.monotonic,
    timeout_s: float = OWNER_TIMEOUT_S,
) -> int | None:
    inode = connection_inode(client, server, fs)
    if inode is None:
        return None
    link = f"socket:[{inode}]"
    deadline = clock() + timeout_s

    def late() -> bool:
        return clock() > deadline

    # The pid the headers name is tried first, since it is the owner for Claude Code and Codex, then every process.
    # Processes of other users can't be read and are passed over; a search that runs out of time finds nothing.
    try:
        for pid in _pids(hints, fs):
            if _holds(pid, link, fs, late):
                return pid
    except _Late:
        return None
    return None


def _port(field: int) -> int:
    return ((field & 0xFF) << 8) | ((field >> 8) & 0xFF)


def parse_owner_pid_table(buffer: bytes, v6: bool) -> list[TcpRow]:
    if len(buffer) < 4:
        return []
    (count,) = struct.unpack_from("<I", buffer, 0)
    rows: list[TcpRow] = []
    # MIB_TCPTABLE_OWNER_PID and MIB_TCP6TABLE_OWNER_PID hold a count and then rows of bytes and 4-byte fields, so
    # the rows start right after the count. Each port is in network order in the low half of its field.
    layout = _V6_ROW if v6 else _V4_ROW
    for index in range(count):
        offset = 4 + index * layout.size
        if offset + layout.size > len(buffer):
            break
        if v6:
            local_ip, _, local_port, remote_ip, _, remote_port, state, pid = layout.unpack_from(buffer, offset)
            local = (_unmapped(socket.inet_ntop(socket.AF_INET6, local_ip)), _port(local_port))
            remote = (_unmapped(socket.inet_ntop(socket.AF_INET6, remote_ip)), _port(remote_port))
        else:
            state, local_ip, local_port, remote_ip, remote_port, pid = layout.unpack_from(buffer, offset)
            local = (socket.inet_ntoa(struct.pack("<I", local_ip)), _port(local_port))
            remote = (socket.inet_ntoa(struct.pack("<I", remote_ip)), _port(remote_port))
        rows.append(TcpRow(local, remote, str(state), int(pid)))
    return rows


def _windows_table(v6: bool) -> bytes | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    iphlpapi = ctypes.WinDLL("iphlpapi")
    get_table = iphlpapi.GetExtendedTcpTable
    get_table.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG)
    get_table.restype = wintypes.DWORD
    family = socket.AF_INET6 if v6 else socket.AF_INET
    size = wintypes.DWORD(0)
    for _ in range(4):
        buffer = ctypes.create_string_buffer(max(int(size.value), 4))
        size.value = len(buffer)
        code = get_table(buffer, ctypes.byref(size), False, int(family), _TCP_TABLE_OWNER_PID_ALL, 0)
        if code == 0:
            return buffer.raw[: int(size.value)]
        if code != _ERROR_INSUFFICIENT_BUFFER:
            return None
    return None


def windows_owner(client: Address, server: Address, table: Callable[[bool], bytes | None] = _windows_table) -> int | None:
    for v6 in (False, True):
        buffer = table(v6)
        for row in parse_owner_pid_table(buffer or b"", v6):
            if _matches(row, client, server) and row.state != str(_MIB_TCP_STATE_LISTEN) and row.owner > 0:
                return row.owner
    return None


_PROC_PIDLISTFDS = 1
_PROC_PIDFDSOCKETINFO = 3
_PROX_FDTYPE_SOCKET = 2
_SOCKINFO_TCP = 2
_DARWIN_AF_INET = 2
_DARWIN_AF_INET6 = 30
_INI_IPV4 = 0x1
_INI_IPV6 = 0x2
_FDINFO = struct.Struct("<iI")
# Offsets into struct socket_fdinfo from <sys/proc_info.h>: proc_fileinfo is 24 bytes, then socket_info holds
# vinfo_stat (136 bytes), soi_so and soi_pcb (8 each), then soi_type, soi_protocol and soi_family (4 each), eight
# shorts, soi_oobmark, two 24-byte sockbuf_info, soi_kind and rfu_1, and then the union where in_sockinfo starts.
# in_sockinfo holds insi_fport and insi_lport, insi_gencnt, insi_flags, insi_flow, insi_vflag, insi_ip_ttl and
# rfu_1, then the foreign and the local address as 16 bytes each; an IPv4 address is the last 4 of the 16.
_SOI_FAMILY = 24 + 160
_SOI_KIND = 24 + 232
_INSI = 24 + 240
_INSI_VFLAG = _INSI + 24
_INSI_FADDR = _INSI + 32
_INSI_LADDR = _INSI + 48
_INSI_END = _INSI + 64
_SOCKET_FDINFO_SIZE = 792


class DarwinProc(NamedTuple):
    pids: Callable[[], list[int]]
    fds: Callable[[int], bytes | None]
    socket: Callable[[int, int], bytes | None]


# PROC_PIDLISTFDS fills proc_fdinfo entries, an fd and its type, and only sockets are kept.
def parse_fd_list(buffer: bytes) -> list[int]:
    usable = len(buffer) - len(buffer) % _FDINFO.size
    return [fd for fd, kind in _FDINFO.iter_unpack(buffer[:usable]) if kind == _PROX_FDTYPE_SOCKET and fd >= 0]


def _darwin_ip(buffer: bytes, offset: int, vflag: int) -> str:
    if vflag & _INI_IPV4:
        return socket.inet_ntoa(buffer[offset + 12 : offset + 16])
    return _unmapped(socket.inet_ntop(socket.AF_INET6, buffer[offset : offset + 16]))


# PROC_PIDFDSOCKETINFO fills a socket_fdinfo. A TCP socket answers its local and foreign address, and anything
# else answers None. Each port is in network order in the low half of its int.
def parse_socket_fdinfo(buffer: bytes) -> tuple[Address, Address] | None:
    if len(buffer) < _INSI_END:
        return None
    (family,) = struct.unpack_from("<i", buffer, _SOI_FAMILY)
    (kind,) = struct.unpack_from("<i", buffer, _SOI_KIND)
    if kind != _SOCKINFO_TCP or family not in (_DARWIN_AF_INET, _DARWIN_AF_INET6):
        return None
    fport, lport = struct.unpack_from("<II", buffer, _INSI)
    vflag = buffer[_INSI_VFLAG]
    if not vflag & (_INI_IPV4 | _INI_IPV6):
        return None
    local = (_darwin_ip(buffer, _INSI_LADDR, vflag), _port(lport))
    foreign = (_darwin_ip(buffer, _INSI_FADDR, vflag), _port(fport))
    return local, foreign


@functools.cache
def _libproc() -> DarwinProc | None:
    if sys.platform != "darwin":
        return None
    import ctypes

    lib = None
    for path in ("/usr/lib/libproc.dylib", "/usr/lib/libSystem.B.dylib"):
        try:
            lib = ctypes.CDLL(path)
            break
        except OSError:
            continue
    if lib is None:
        return None
    list_pids = lib.proc_listallpids
    list_pids.argtypes = (ctypes.c_void_p, ctypes.c_int)
    list_pids.restype = ctypes.c_int
    pid_info = lib.proc_pidinfo
    pid_info.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    pid_info.restype = ctypes.c_int
    fd_info = lib.proc_pidfdinfo
    fd_info.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
    fd_info.restype = ctypes.c_int

    # Asked with no buffer, proc_listallpids answers a count and PROC_PIDLISTFDS a size in bytes, each with room
    # to spare; a process that can't be read answers 0.
    def pids() -> list[int]:
        count = int(list_pids(None, 0))
        if count <= 0:
            return []
        array = (ctypes.c_int * (count + 64))()
        count = int(list_pids(array, ctypes.sizeof(array)))
        return [int(pid) for pid in array[: max(0, min(count, len(array)))]]

    def fds(pid: int) -> bytes | None:
        size = int(pid_info(pid, _PROC_PIDLISTFDS, 0, None, 0))
        if size <= 0:
            return None
        buffer = ctypes.create_string_buffer(size + 32 * _FDINFO.size)
        used = int(pid_info(pid, _PROC_PIDLISTFDS, 0, buffer, len(buffer)))
        return buffer.raw[: min(used, len(buffer))] if used > 0 else None

    # The kernel takes any buffer at least as large as socket_fdinfo, so this one leaves room for it to grow.
    def sock(pid: int, fd: int) -> bytes | None:
        buffer = ctypes.create_string_buffer(2 * _SOCKET_FDINFO_SIZE)
        used = int(fd_info(pid, fd, _PROC_PIDFDSOCKETINFO, buffer, len(buffer)))
        return buffer.raw[: min(used, len(buffer))] if used > 0 else None

    return DarwinProc(pids, fds, sock)


def darwin_owner(
    client: Address,
    server: Address,
    hints: Sequence[int] = (),
    proc: DarwinProc | None = None,
    clock: Callable[[], float] = time.monotonic,
    timeout_s: float = OWNER_TIMEOUT_S,
) -> int | None:
    proc = proc or _libproc()
    if proc is None:
        return None
    deadline = clock() + timeout_s
    # As on Linux, the hinted pids go first, processes of other users can't be read and are passed over, and a
    # search that runs out of time finds nothing.
    for pid in _candidates(hints, proc.pids):
        if clock() > deadline:
            return None
        for fd in parse_fd_list(proc.fds(pid) or b""):
            if clock() > deadline:
                return None
            if parse_socket_fdinfo(proc.socket(pid, fd) or b"") == (client, server):
                return pid
    return None


def _address(value: Any) -> Address | None:
    if not isinstance(value, tuple) or len(value) < 2:
        return None
    host: object = value[0]
    port: object = value[1]
    return (_unmapped(host), port) if isinstance(host, str) and isinstance(port, int) else None


# Best effort: any failure, and any platform without a lookup, answers None, which leaves the headers to decide.
def socket_owner(sock: socket.socket, hints: Sequence[int] = (), platform: str = sys.platform) -> int | None:
    try:
        client = _address(sock.getpeername())
        server = _address(sock.getsockname())
        if client is None or server is None:
            return None
        if platform.startswith("linux"):
            return linux_owner(client, server, hints)
        if platform == "win32":
            return windows_owner(client, server)
        if platform == "darwin":
            return darwin_owner(client, server, hints)
    except Exception:  # noqa: BLE001 - finding the owner must never fail a request
        return None
    return None


_resolver: contextvars.ContextVar[Callable[[], int | None] | None] = contextvars.ContextVar("agent_tabs_connection_owner", default=None)


# The shared server runs each tool call on the thread that read its request; the call's code asks for the owner of
# that connection only when a decision needs it, and the server finds it once per connection.
@contextlib.contextmanager
def connection_owner(resolve: Callable[[], int | None]) -> Iterator[None]:
    token = _resolver.set(resolve)
    try:
        yield
    finally:
        _resolver.reset(token)


def current_connection_pid() -> int | None:
    resolve = _resolver.get()
    if resolve is None:
        return None
    try:
        return resolve()
    except Exception:  # noqa: BLE001 - an owner that can't be found is unknown
        return None
