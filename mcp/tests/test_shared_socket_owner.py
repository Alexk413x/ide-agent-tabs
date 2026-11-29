from __future__ import annotations

import os
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Mapping, Sequence

from ide_agent_tabs.shared import socket_owner as so
from ide_agent_tabs.shared.socket_owner import (
    DarwinProc,
    LinuxFs,
    TableSnapshots,
    TcpRow,
    connection_inode,
    connection_owner,
    current_connection_pid,
    darwin_owner,
    find_owner_pid,
    linux_owner,
    parse_fd_list,
    parse_proc_tcp,
    parse_socket_fdinfo,
    socket_owner,
    windows_owner,
)

SERVER = ("127.0.0.1", 47828)
CLIENT = ("127.0.0.1", 54321)
LOOKUP = sys.platform.startswith("linux") or sys.platform in ("win32", "darwin")
HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
TAIL = "00000000:00000000 00:00000000 00000000  1000        0"


def line(slot: int, local: str, remote: str, state: str, inode: int) -> str:
    return f"{slot:4}: {local} {remote} {state} {TAIL} {inode} 1 0000000000000000 100 0 0 10 0\n"


# 47828 is BAD4 and 54321 is D431; the server's listener, the server's end, the client's end, a closed connection.
TCP = (
    HEADER
    + line(0, "0100007F:BAD4", "00000000:0000", "0A", 11111)
    + line(1, "0100007F:BAD4", "0100007F:D431", "01", 22222)
    + line(2, "0100007F:D431", "0100007F:BAD4", "01", 33333)
    + line(3, "0100007F:D432", "0100007F:BAD4", "06", 0)
)
MAPPED = "0000000000000000FFFF00000100007F"
TCP6 = HEADER + line(0, f"{MAPPED}:D433", f"{MAPPED}:BAD4", "01", 44444)


class FakeFs:
    def __init__(self, files: Mapping[str, str], fds: Mapping[int, Mapping[str, str]], unreadable: Sequence[int] = ()) -> None:
        self.files = dict(files)
        self.fds = {pid: dict(links) for pid, links in fds.items()}
        self.unreadable = set(unreadable)
        self.listed: list[str] = []

    def read(self, path: str) -> str | None:
        return self.files.get(path)

    def listdir(self, path: str) -> list[str]:
        self.listed.append(path)
        if path == "/proc":
            return ["self", "net", *(str(pid) for pid in sorted(set(self.fds) | self.unreadable))]
        pid = int(path.split("/")[2])
        if pid in self.unreadable or pid not in self.fds:
            raise PermissionError(path)
        return list(self.fds[pid])

    def readlink(self, path: str) -> str:
        parts = path.split("/")
        link = self.fds.get(int(parts[2]), {}).get(parts[4])
        if link is None:
            raise FileNotFoundError(path)
        return link

    def linux(self) -> LinuxFs:
        return LinuxFs(self.read, self.listdir, self.readlink)


def proc(**fds: Mapping[str, str]) -> FakeFs:
    return FakeFs({"/proc/net/tcp": TCP, "/proc/net/tcp6": TCP6}, {int(k[1:]): v for k, v in fds.items()}, unreadable=[2])


class ProcTableTest(unittest.TestCase):
    def test_rows_read_addresses_ports_states_and_inodes(self) -> None:
        rows = parse_proc_tcp(TCP, "little")
        self.assertEqual(rows[0], TcpRow(("127.0.0.1", 47828), ("0.0.0.0", 0), "0A", 11111))
        self.assertEqual(rows[2], TcpRow(CLIENT, SERVER, "01", 33333))
        self.assertEqual(len(rows), 4)

    def test_a_v4_mapped_ipv6_row_reads_as_ipv4_and_byte_order_follows_the_host(self) -> None:
        self.assertEqual(parse_proc_tcp(TCP6, "little"), [TcpRow(("127.0.0.1", 54323), SERVER, "01", 44444)])
        big = HEADER + line(0, "7F000001:D431", "7F000001:BAD4", "01", 5)
        self.assertEqual(parse_proc_tcp(big, "big"), [TcpRow(CLIENT, SERVER, "01", 5)])
        native = HEADER + line(0, "::1", "x", "01", 5) + line(1, "0100007F:ZZZZ", "0100007F:BAD4", "01", 6) + "   2: short\n"
        self.assertEqual(parse_proc_tcp(native), [], "malformed rows are skipped")

    def test_the_client_end_is_found_and_not_the_servers_end_the_listener_or_a_closed_row(self) -> None:
        fs = proc().linux()
        self.assertEqual(connection_inode(CLIENT, SERVER, fs), 33333)
        self.assertEqual(connection_inode(("127.0.0.1", 54323), SERVER, fs), 44444, "found in tcp6")
        self.assertIsNone(connection_inode(("127.0.0.1", 54322), SERVER, fs), "a row without an inode has no owner")
        self.assertIsNone(connection_inode(("127.0.0.2", 54321), SERVER, fs))
        self.assertIsNone(connection_inode(CLIENT, SERVER, FakeFs({}, {}).linux()))


class LinuxOwnerTest(unittest.TestCase):
    def test_the_process_holding_the_socket_is_found_past_unreadable_ones(self) -> None:
        fs = proc(p7={"0": "/dev/null", "3": "socket:[22222]"}, p9={"0": "pipe:[5]", "4": "socket:[33333]"})
        self.assertEqual(linux_owner(CLIENT, SERVER, (), fs.linux()), 9)
        self.assertIsNone(linux_owner(("127.0.0.1", 1), SERVER, (), fs.linux()), "no connection, no scan")

    def test_the_hinted_pid_is_read_first_and_a_wrong_hint_costs_one_listing(self) -> None:
        fs = proc(p7={"3": "socket:[1]"}, p9={"4": "socket:[33333]"})
        self.assertEqual(linux_owner(CLIENT, SERVER, (9,), fs.linux()), 9)
        self.assertEqual(fs.listed, ["/proc/9/fd"])
        fs = proc(p7={"3": "socket:[1]"}, p9={"4": "socket:[33333]"})
        self.assertEqual(linux_owner(CLIENT, SERVER, (7, 0, -3), fs.linux()), 9)
        self.assertEqual(fs.listed, ["/proc/7/fd", "/proc", "/proc/2/fd", "/proc/9/fd"], "the hint is not read twice")

    def test_a_socket_no_readable_process_holds_has_no_owner(self) -> None:
        self.assertIsNone(linux_owner(CLIENT, SERVER, (), proc(p7={"3": "socket:[1]"}).linux()))
        broken = proc(p7={"3": "socket:[33333]"})
        broken.files.pop("/proc/net/tcp")
        self.assertIsNone(linux_owner(CLIENT, SERVER, (), broken.linux()))

    def test_a_search_that_runs_out_of_time_finds_nothing(self) -> None:
        fs = proc(p7={str(n): "socket:[1]" for n in range(50)}, p9={"4": "socket:[33333]"})
        ticks = iter(range(1000))
        self.assertIsNone(linux_owner(CLIENT, SERVER, (), fs.linux(), clock=lambda: next(ticks) / 100, timeout_s=0.2))
        self.assertNotIn("/proc/9/fd", fs.listed)


def v4_row(state: int, local: tuple[str, int], remote: tuple[str, int], pid: int) -> bytes:
    def addr(ip: str) -> int:
        return struct.unpack("<I", socket.inet_aton(ip))[0]

    def port(number: int) -> int:
        return struct.unpack("<H", struct.pack(">H", number))[0]

    return struct.pack("<6I", state, addr(local[0]), port(local[1]), addr(remote[0]), port(remote[1]), pid)


def v6_row(state: int, local: tuple[str, int], remote: tuple[str, int], pid: int) -> bytes:
    def port(number: int) -> int:
        return struct.unpack("<H", struct.pack(">H", number))[0]

    ip = socket.inet_pton(socket.AF_INET6, local[0])
    rip = socket.inet_pton(socket.AF_INET6, remote[0])
    return struct.pack("<16sII16sIIII", ip, 0, port(local[1]), rip, 0, port(remote[1]), state, pid)


def table(*rows: bytes) -> bytes:
    return struct.pack("<I", len(rows)) + b"".join(rows)


class WindowsOwnerTest(unittest.TestCase):
    def test_the_client_row_names_its_pid_and_other_rows_do_not(self) -> None:
        buffer = table(v4_row(2, ("127.0.0.1", 47828), ("0.0.0.0", 0), 4), v4_row(5, SERVER, CLIENT, 4000), v4_row(5, CLIENT, SERVER, 812))
        self.assertEqual(find_owner_pid(buffer, False, CLIENT, SERVER), 812)
        self.assertIsNone(find_owner_pid(buffer[:-4], False, CLIENT, SERVER), "a cut row is dropped")
        self.assertIsNone(find_owner_pid(b"", False, CLIENT, SERVER))
        self.assertIsNone(find_owner_pid(table(v4_row(5, CLIENT, ("127.0.0.1", 47829), 812)), False, CLIENT, SERVER))
        self.assertIsNone(find_owner_pid(table(v4_row(2, CLIENT, SERVER, 812)), False, CLIENT, SERVER), "a listener")
        self.assertIsNone(find_owner_pid(table(v4_row(5, CLIENT, SERVER, 0)), False, CLIENT, SERVER), "a row with no owner")
        self.assertIsNone(
            find_owner_pid(struct.pack("<I", 9) + v4_row(5, SERVER, CLIENT, 1), False, CLIENT, SERVER), "a count past the end"
        )
        self.assertIsNone(find_owner_pid(buffer, False, ("::1", 54321), ("::1", 47828)), "an IPv6 pair is not in the IPv4 table")

    def test_only_the_low_half_of_a_port_field_counts(self) -> None:
        state, local_ip, local_port, remote_ip, remote_port, pid = struct.unpack("<6I", v4_row(5, CLIENT, SERVER, 812))
        dirty = struct.pack("<6I", state, local_ip, local_port | 0xBEEF0000, remote_ip, remote_port | 0x12340000, pid)
        self.assertEqual(find_owner_pid(table(dirty), False, CLIENT, SERVER), 812)

    def test_the_ipv6_table_holds_ipv6_pairs_and_mapped_ipv4_pairs(self) -> None:
        mapped = table(v6_row(5, ("::ffff:127.0.0.1", 54321), ("::ffff:127.0.0.1", 47828), 77))
        self.assertEqual(find_owner_pid(mapped, True, CLIENT, SERVER), 77)
        six = table(
            v6_row(2, ("::1", 47828), ("::", 0), 4),
            v6_row(5, ("::1", 47828), ("::1", 54321), 9),
            v6_row(5, ("::1", 54321), ("::1", 47828), 78),
        )
        self.assertEqual(find_owner_pid(six, True, ("::1", 54321), ("::1", 47828)), 78)
        self.assertIsNone(find_owner_pid(six, True, CLIENT, SERVER))

    def test_the_owner_is_the_pid_of_the_client_row_in_either_table(self) -> None:
        v4 = table(v4_row(5, SERVER, CLIENT, 4000), v4_row(5, CLIENT, SERVER, 812))
        self.assertEqual(windows_owner(CLIENT, SERVER, lambda v6: None if v6 else v4), 812)
        v6 = table(v6_row(5, ("::ffff:127.0.0.1", 54321), ("::ffff:127.0.0.1", 47828), 77))
        self.assertEqual(windows_owner(CLIENT, SERVER, lambda v6_: v6 if v6_ else table()), 77)
        self.assertIsNone(windows_owner(CLIENT, SERVER, lambda _v6: table(v4_row(5, SERVER, CLIENT, 4000))))
        self.assertIsNone(windows_owner(CLIENT, SERVER, lambda _v6: None))

    def test_the_table_of_the_clients_own_family_is_read_first_and_the_other_only_on_a_miss(self) -> None:
        read: list[bool] = []
        v4 = table(v4_row(5, CLIENT, SERVER, 812))
        six = table(v6_row(5, ("::1", 54321), ("::1", 47828), 78))

        def tables(v6: bool) -> bytes:
            read.append(v6)
            return six if v6 else v4

        self.assertEqual(windows_owner(CLIENT, SERVER, tables), 812)
        self.assertEqual(read, [False])
        read.clear()
        self.assertEqual(windows_owner(("::1", 54321), ("::1", 47828), tables), 78)
        self.assertEqual(read, [True])
        read.clear()
        self.assertIsNone(windows_owner(("127.0.0.1", 1), SERVER, tables))
        self.assertEqual(read, [False, True])


class TableSnapshotsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.reads = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self.rows: list[bytes] = []
        self.gate = False

    def read(self, v6: bool) -> bytes:
        self.reads += 1
        rows = table(*self.rows)
        if self.gate:
            self.entered.set()
            self.release.wait(10)
        return rows

    def test_a_lookup_never_uses_a_read_that_began_before_it(self) -> None:
        held = TableSnapshots(self.read)
        self.assertIsNone(windows_owner(CLIENT, SERVER, snapshots=held))
        before = self.reads
        self.rows.append(v4_row(5, CLIENT, SERVER, 812))
        self.assertEqual(windows_owner(CLIENT, SERVER, snapshots=held), 812)
        self.assertEqual(self.reads, before + 1)

    def test_lookups_that_wait_for_a_read_share_the_next_one(self) -> None:
        held = TableSnapshots(self.read)
        self.rows.append(v4_row(5, CLIENT, SERVER, 812))
        self.gate = True
        found: list[int | None] = []
        first = threading.Thread(target=lambda: found.append(windows_owner(CLIENT, SERVER, snapshots=held)))
        first.start()
        self.assertTrue(self.entered.wait(10))
        late = ("127.0.0.1", 54400)
        self.rows.append(v4_row(5, late, SERVER, 900))
        waiters = [threading.Thread(target=lambda: found.append(windows_owner(late, SERVER, snapshots=held))) for _ in range(8)]
        for t in waiters:
            t.start()
        deadline = time.monotonic() + 10
        while held.waiting(False) < 9 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(held.waiting(False), 9, "the reader and the eight behind it")
        self.gate = False
        self.release.set()
        for t in [first, *waiters]:
            t.join(10)
        self.assertEqual(sorted(found, key=str), [812, *[900] * 8])
        self.assertEqual(self.reads, 2, "the first read began before the eight arrived, so they share one more")

    def test_a_miss_in_a_shared_read_is_checked_against_a_read_of_its_own(self) -> None:
        held = TableSnapshots(self.read)
        self.gate = True
        blocker = threading.Thread(target=lambda: held.fresh(False))
        blocker.start()
        self.assertTrue(self.entered.wait(10))
        self.entered.clear()
        found: list[int | None] = []
        sharer = threading.Thread(target=lambda: found.append(windows_owner(CLIENT, SERVER, snapshots=held)))
        other = threading.Thread(target=lambda: held.after_now(False))
        other.start()
        deadline = time.monotonic() + 10
        while held.waiting(False) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        sharer.start()
        while held.waiting(False) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(held.waiting(False), 2)
        self.gate = False
        self.release.set()
        for t in (blocker, other, sharer):
            t.join(10)
        self.assertEqual(found, [None])
        self.assertGreaterEqual(self.reads, 3, "the miss in the shared read led to one more read")


def net_port(number: int) -> int:
    return struct.unpack("<H", struct.pack(">H", number))[0]


# Built field by field from <sys/proc_info.h>, apart from the offsets the module uses: proc_fileinfo, vinfo_stat,
# soi_so to soi_oobmark, the two sockbuf_info, soi_kind and rfu_1, then in_sockinfo and the rest of the union.
def socket_fdinfo(local: tuple[str, int], foreign: tuple[str, int], v6: bool = False, kind: int = 2, family: int | None = None) -> bytes:
    if v6:
        laddr = socket.inet_pton(socket.AF_INET6, local[0])
        faddr = socket.inet_pton(socket.AF_INET6, foreign[0])
    else:
        laddr = bytes(12) + socket.inet_aton(local[0])
        faddr = bytes(12) + socket.inet_aton(foreign[0])
    family = (30 if v6 else 2) if family is None else family
    fileinfo = struct.pack("<IIqiI", 3, 0, 0, 0, 0)
    head = struct.pack("<QQiii8hI", 0xAAAA, 0xBBBB, 1, 6, family, *range(8), 0)
    tail = struct.pack("<iI", kind, 0)
    vflag = 2 if v6 else 1
    in_sockinfo = struct.pack("<iiQIIBBxxI16s16s", net_port(foreign[1]), net_port(local[1]), 9, 0, 0, vflag, 64, 0, faddr, laddr)
    body = fileinfo + bytes(136) + head + bytes(48) + tail + in_sockinfo
    assert len(fileinfo) == 24 and len(fileinfo + bytes(136) + head + bytes(48) + tail) == 264
    return body + bytes(792 - len(body))


def fd_list(*entries: tuple[int, int]) -> bytes:
    return b"".join(struct.pack("<iI", fd, kind) for fd, kind in entries)


class FakeLibproc:
    def __init__(self, sockets: Mapping[int, Mapping[int, bytes]], unreadable: Sequence[int] = (), pids: Sequence[int] = ()) -> None:
        self.sockets = {pid: dict(fds) for pid, fds in sockets.items()}
        self.unreadable = set(unreadable)
        self.order = list(pids) or sorted(set(self.sockets) | self.unreadable, reverse=True)
        self.calls: list[str] = []

    def pids(self) -> list[int]:
        self.calls.append("pids")
        return [0, *self.order]

    def fds(self, pid: int) -> bytes | None:
        self.calls.append(f"fds {pid}")
        if pid in self.unreadable or pid not in self.sockets:
            return None
        return fd_list((0, 1), *((fd, 2) for fd in self.sockets[pid]))

    def socket(self, pid: int, fd: int) -> bytes | None:
        return self.sockets.get(pid, {}).get(fd)

    def darwin(self) -> DarwinProc:
        return DarwinProc(self.pids, self.fds, self.socket)


def mac(**sockets: Mapping[int, bytes]) -> FakeLibproc:
    return FakeLibproc({int(k[1:]): v for k, v in sockets.items()}, unreadable=[2])


class DarwinOwnerTest(unittest.TestCase):
    def test_socket_info_reads_the_local_and_foreign_ends_of_a_tcp_socket(self) -> None:
        self.assertEqual(parse_socket_fdinfo(socket_fdinfo(CLIENT, SERVER)), (CLIENT, SERVER))
        six = socket_fdinfo(("::1", 54321), ("::1", 47828), v6=True)
        self.assertEqual(parse_socket_fdinfo(six), (("::1", 54321), ("::1", 47828)))
        mapped = socket_fdinfo(("::ffff:127.0.0.1", 54321), ("::ffff:127.0.0.1", 47828), v6=True)
        self.assertEqual(parse_socket_fdinfo(mapped), (CLIENT, SERVER))
        self.assertIsNone(parse_socket_fdinfo(socket_fdinfo(CLIENT, SERVER, kind=1)), "not a TCP socket")
        self.assertIsNone(parse_socket_fdinfo(socket_fdinfo(CLIENT, SERVER, family=1)), "not an internet socket")
        self.assertIsNone(parse_socket_fdinfo(socket_fdinfo(CLIENT, SERVER)[:300]), "a cut buffer")
        self.assertIsNone(parse_socket_fdinfo(b""))

    def test_the_fd_list_keeps_sockets_only(self) -> None:
        self.assertEqual(parse_fd_list(fd_list((0, 1), (3, 2), (4, 5), (7, 2)) + b"xx"), [3, 7])
        self.assertEqual(parse_fd_list(b""), [])

    def test_the_process_holding_the_client_end_is_found_past_unreadable_ones(self) -> None:
        fake = mac(p7={3: socket_fdinfo(SERVER, CLIENT)}, p9={4: socket_fdinfo(("127.0.0.1", 1), SERVER), 5: socket_fdinfo(CLIENT, SERVER)})
        self.assertEqual(darwin_owner(CLIENT, SERVER, (), fake.darwin()), 9)
        self.assertIsNone(darwin_owner(("127.0.0.1", 2), SERVER, (), fake.darwin()))

    def test_the_hinted_pid_is_read_first_and_not_read_twice(self) -> None:
        fake = mac(p7={3: socket_fdinfo(SERVER, CLIENT)}, p9={5: socket_fdinfo(CLIENT, SERVER)})
        self.assertEqual(darwin_owner(CLIENT, SERVER, (9,), fake.darwin()), 9)
        self.assertEqual(fake.calls, ["fds 9"], "a right hint lists no processes")
        fake = mac(p7={3: socket_fdinfo(SERVER, CLIENT)}, p9={5: socket_fdinfo(CLIENT, SERVER)})
        fake.order = [7, 2, 9]
        self.assertEqual(darwin_owner(CLIENT, SERVER, (7, 0, -3), fake.darwin()), 9)
        self.assertEqual(fake.calls, ["fds 7", "pids", "fds 2", "fds 9"])

    def test_a_search_that_runs_out_of_time_finds_nothing(self) -> None:
        fake = mac(p7={n: socket_fdinfo(SERVER, CLIENT) for n in range(50)}, p1={5: socket_fdinfo(CLIENT, SERVER)})
        ticks = iter(range(1000))
        self.assertIsNone(darwin_owner(CLIENT, SERVER, (), fake.darwin(), clock=lambda: next(ticks) / 100, timeout_s=0.2))
        self.assertNotIn("fds 1", fake.calls)

    @unittest.skipIf(sys.platform == "darwin", "libproc is there on macOS")
    def test_without_libproc_there_is_no_owner(self) -> None:
        self.assertIsNone(darwin_owner(CLIENT, SERVER))


class _Broken:
    def getpeername(self) -> object:
        raise OSError("not connected")

    def getsockname(self) -> object:
        return SERVER


class SocketOwnerTest(unittest.TestCase):
    def test_other_platforms_and_failures_answer_none(self) -> None:
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        self.assertIsNone(socket_owner(a, (), "freebsd"))
        self.assertIsNone(socket_owner(_Broken(), (), "linux"))  # type: ignore[arg-type]

    def test_a_lookup_that_raises_answers_none(self) -> None:
        def boom(*_a: object, **_k: object) -> int | None:
            raise RuntimeError("boom")

        for name, platform in (("linux_owner", "linux"), ("darwin_owner", "darwin")):
            original = getattr(so, name)
            setattr(so, name, boom)
            try:
                _, _, accepted = self.pair()
                self.assertIsNone(socket_owner(accepted, (), platform))
            finally:
                setattr(so, name, original)

    def pair(self, family: int = socket.AF_INET, host: str = "127.0.0.1") -> tuple[socket.socket, socket.socket, socket.socket]:
        listener = socket.socket(family, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind((host, 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname()[:2])
        self.addCleanup(client.close)
        accepted, _ = listener.accept()
        self.addCleanup(accepted.close)
        return listener, client, accepted

    @unittest.skipUnless(sys.platform == "win32", "lookups share a table read on Windows only")
    def test_forty_real_connections_looked_up_at_once_each_name_this_process(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(64)
        accepted: list[socket.socket] = []
        for _ in range(40):
            client = socket.create_connection(listener.getsockname()[:2])
            self.addCleanup(client.close)
            accepted.append(listener.accept()[0])
            self.addCleanup(accepted[-1].close)
        found: list[int | None] = []
        start = threading.Barrier(40)

        def look(conn: socket.socket) -> None:
            start.wait(20)
            found.append(socket_owner(conn, (os.getpid(),)))

        threads = [threading.Thread(target=look, args=(conn,)) for conn in accepted]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(found, [os.getpid()] * 40)

    @unittest.skipUnless(LOOKUP, "the owner is found on Linux, Windows and macOS")
    def test_a_real_ipv6_loopback_connection_names_this_process(self) -> None:
        try:
            _, _, accepted = self.pair(socket.AF_INET6, "::1")
        except OSError as error:
            self.skipTest(f"no IPv6 loopback: {error}")
        self.assertEqual(socket_owner(accepted), os.getpid())

    @unittest.skipUnless(LOOKUP, "the owner is found on Linux, Windows and macOS")
    def test_a_real_loopback_connection_names_the_process_that_opened_it(self) -> None:
        _, _, accepted = self.pair()
        self.assertEqual(socket_owner(accepted), os.getpid())
        self.assertEqual(socket_owner(accepted, (os.getpid(),)), os.getpid(), "found from the hint")
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        code = "import socket,sys; s=socket.create_connection(('127.0.0.1', int(sys.argv[1]))); print('up', flush=True); sys.stdin.read()"
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", code, str(listener.getsockname()[1])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(child.wait, 10)
        assert child.stdin is not None and child.stdout is not None
        self.addCleanup(child.stdin.close)
        conn, _ = listener.accept()
        self.addCleanup(conn.close)
        self.assertEqual(child.stdout.readline().strip(), "up")
        self.assertEqual(socket_owner(conn), child.pid)
        self.assertEqual(socket_owner(conn, (os.getpid(), child.pid)), child.pid, "a hint that does not hold it is passed over")


class ConnectionContextTest(unittest.TestCase):
    def test_the_owner_is_known_only_inside_the_call_and_a_failing_resolver_is_unknown(self) -> None:
        self.assertIsNone(current_connection_pid())
        asked: list[int] = []

        def resolve() -> int | None:
            asked.append(1)
            return 4321

        with connection_owner(resolve):
            self.assertEqual(asked, [], "nothing is looked up until asked")
            self.assertEqual(current_connection_pid(), 4321)
        self.assertIsNone(current_connection_pid())

        def boom() -> int | None:
            raise OSError("gone")

        with connection_owner(boom):
            self.assertIsNone(current_connection_pid())


if __name__ == "__main__":
    unittest.main()
