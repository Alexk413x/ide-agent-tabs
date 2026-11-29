from __future__ import annotations

import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ide_agent_tabs.shared import peer as peer_module
from ide_agent_tabs.shared.ancestry import START_SLACK_MS, process_lookup, process_start_ms, process_start_raw
from ide_agent_tabs.shared.peer import (
    ENDPOINT_FILE,
    Peer,
    endpoint_for,
    find_endpoint,
    read_endpoint,
    remove_endpoint,
    still,
    unix_peer,
    write_endpoint,
)
from ide_agent_tabs.shared.state import server_dir
from support import temp_home

UNIX = sys.platform != "win32"
HAS_START = sys.platform.startswith("linux") or sys.platform in ("win32", "darwin")


def unix_socket() -> socket.socket:
    assert sys.platform != "win32"
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


def endpoint_of(test: unittest.TestCase, home: str, port: int) -> str:
    found = endpoint_for(home, port)
    if found is None:
        test.skipTest("no local endpoint on this platform")
    return found


def finished_pid() -> int:
    child = subprocess.Popen([sys.executable, "-I", "-S", "-c", "pass"])
    child.wait(30)
    return child.pid


class ProcessStartTest(unittest.TestCase):
    @unittest.skipUnless(HAS_START, "start times are read on Linux, Windows and macOS")
    def test_this_process_starts_when_the_ancestry_lookup_says(self) -> None:
        known = process_lookup()(os.getpid())
        assert known is not None
        found = process_start_ms(os.getpid())
        assert found is not None
        self.assertLessEqual(abs(found - known.start_ms), START_SLACK_MS)

    @unittest.skipUnless(HAS_START, "start times are read on Linux, Windows and macOS")
    def test_a_process_that_is_gone_or_never_existed_has_no_start(self) -> None:
        self.assertIsNone(process_start_ms(finished_pid()))
        self.assertIsNone(process_start_ms(0))
        self.assertIsNone(process_start_ms(-5))

    @unittest.skipUnless(HAS_START, "start times are read on Linux, Windows and macOS")
    def test_a_child_that_starts_later_has_a_later_start(self) -> None:
        child = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait, 10)
        self.addCleanup(child.kill)
        parent, started = process_start_ms(os.getpid()), process_start_ms(child.pid)
        assert parent is not None and started is not None
        self.assertGreaterEqual(started + START_SLACK_MS, parent)


class StillTest(unittest.TestCase):
    def this_peer(self) -> Peer:
        raw = process_start_raw(os.getpid())
        assert raw is not None
        return Peer(os.getpid(), process_start_ms(os.getpid()), raw)

    @unittest.skipUnless(HAS_START, "start times are read on Linux, Windows and macOS")
    def test_the_pid_survives_only_while_the_recorded_start_matches_exactly(self) -> None:
        peer = self.this_peer()
        assert peer.start_raw is not None
        self.assertEqual(still(peer), os.getpid())
        self.assertIsNone(still(peer._replace(start_raw=peer.start_raw + 1)))
        self.assertIsNone(still(peer._replace(start_raw=peer.start_raw - 1)))

    @unittest.skipUnless(HAS_START, "start times are read on Linux, Windows and macOS")
    def test_a_process_that_is_gone_or_never_had_a_start_recorded_is_unknown(self) -> None:
        peer = self.this_peer()
        self.assertIsNone(still(peer._replace(pid=finished_pid())))
        self.assertIsNone(still(peer._replace(start_raw=None)))
        self.assertIsNone(still(Peer(os.getpid(), peer.start_ms)))

    @unittest.skipUnless(HAS_START, "start times are read on Linux, Windows and macOS")
    def test_the_start_of_a_live_process_reads_the_same_every_time(self) -> None:
        first_raw, first_ms = process_start_raw(os.getpid()), process_start_ms(os.getpid())
        for _ in range(100):
            self.assertEqual(process_start_raw(os.getpid()), first_raw)
            self.assertEqual(process_start_ms(os.getpid()), first_ms)

    @unittest.skipUnless(HAS_START, "start times are read on Linux, Windows and macOS")
    def test_a_child_has_a_start_of_its_own(self) -> None:
        child = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait, 10)
        self.addCleanup(child.kill)
        self.assertNotEqual(process_start_raw(child.pid), process_start_raw(os.getpid()))
        self.assertIsNone(process_start_raw(finished_pid()))


class CredentialTest(unittest.TestCase):
    def test_linux_credentials_unpack_with_unsigned_ids(self) -> None:
        pid, uid, gid = peer_module._CRED.unpack(struct.pack("iII", 7, 2**32 - 2, 2**31 + 5))
        self.assertEqual((pid, uid, gid), (7, 2**32 - 2, 2**31 + 5))

    @unittest.skipUnless(sys.platform.startswith("linux"), "SO_PEERCRED is a Linux option")
    def test_the_option_number_is_the_modules_when_it_has_one(self) -> None:
        self.assertEqual(peer_module._SO_PEERCRED, getattr(socket, "SO_PEERCRED"))  # noqa: B009


class EndpointNameTest(unittest.TestCase):
    def test_a_unix_endpoint_sits_in_the_server_folder_and_a_long_path_has_none(self) -> None:
        home = os.path.join(os.sep, "tmp", "iat-home")
        self.assertEqual(endpoint_for(home, 47828, "linux"), os.path.join(server_dir(home), "s-47828.sock"))
        self.assertEqual(endpoint_for(home, 47828, "darwin"), os.path.join(server_dir(home), "s-47828.sock"))
        longest = os.path.join(os.sep, "t" * 60)
        self.assertIsNotNone(endpoint_for(longest, 1, "linux"))
        self.assertIsNone(endpoint_for(os.path.join(longest, "h" * 40), 1, "linux"))
        self.assertIsNone(endpoint_for(os.path.join(os.sep, "é" * 50), 1, "linux"), "the limit counts bytes")

    def test_other_platforms_have_no_endpoint(self) -> None:
        self.assertIsNone(endpoint_for("/tmp/h", 1, "freebsd"))
        self.assertIsNone(endpoint_for("/tmp/h", 1, "cygwin"))

    @unittest.skipUnless(sys.platform == "win32", "the pipe name carries the Windows user SID")
    def test_a_windows_endpoint_is_a_pipe_named_for_the_user_and_port(self) -> None:
        from ide_agent_tabs.net import private_files

        self.assertEqual(endpoint_for("C:\\h", 47828), rf"\\.\pipe\ide-agent-tabs-{private_files._user_sid()}-47828")


class EndpointFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self, "iat-peer-")
        self.endpoint = endpoint_of(self, self.home, 4711)
        self.path = os.path.join(server_dir(self.home), ENDPOINT_FILE.format(port=4711))
        os.makedirs(server_dir(self.home), exist_ok=True)

    def test_a_missing_file_names_no_endpoint(self) -> None:
        self.assertIsNone(read_endpoint(self.home, 4711))

    def test_a_live_pid_and_the_expected_endpoint_name_it(self) -> None:
        write_endpoint(self.home, 4711, os.getpid(), self.endpoint)
        self.assertEqual(read_endpoint(self.home, 4711), self.endpoint)
        self.assertIsNone(read_endpoint(self.home, 4712), "the port is part of the file name")

    def test_the_endpoint_comes_with_the_pid_of_its_server(self) -> None:
        write_endpoint(self.home, 4711, os.getpid(), self.endpoint)
        found = find_endpoint(self.home, 4711)
        assert found is not None
        self.assertEqual((found.endpoint, found.pid), (self.endpoint, os.getpid()))
        self.assertIsNone(find_endpoint(self.home, 4712))

    def test_a_dead_pid_names_no_endpoint(self) -> None:
        write_endpoint(self.home, 4711, finished_pid(), self.endpoint)
        self.assertIsNone(read_endpoint(self.home, 4711))

    def test_an_endpoint_other_than_the_expected_one_is_refused(self) -> None:
        write_endpoint(self.home, 4711, os.getpid(), os.path.join(os.path.dirname(self.endpoint), "elsewhere.sock"))
        self.assertIsNone(read_endpoint(self.home, 4711))

    def test_an_unreadable_file_names_no_endpoint(self) -> None:
        for text in (
            "",
            "not json",
            "[]",
            '{"pid": "1", "endpoint": 5}',
            '{"pid": true, "endpoint": "x"}',
            '{"pid": 1.5, "endpoint": "x"}',
        ):
            with self.subTest(text=text):
                with open(self.path, "w", encoding="utf-8") as f:
                    f.write(text)
                self.assertIsNone(read_endpoint(self.home, 4711))

    def test_removal_needs_the_pid_the_file_names(self) -> None:
        write_endpoint(self.home, 4711, os.getpid(), self.endpoint)
        remove_endpoint(self.home, 4711, os.getpid() + 1)
        self.assertTrue(os.path.exists(self.path))
        remove_endpoint(self.home, 4711, os.getpid())
        self.assertFalse(os.path.exists(self.path))
        remove_endpoint(self.home, 4711, os.getpid())


@unittest.skipIf(sys.platform == "win32", "Unix sockets name their peer through the kernel")
class UnixPeerTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.mkdtemp(prefix="iat-up-")
        self.addCleanup(shutil.rmtree, folder, True)
        self.path = os.path.join(folder, "s.sock")
        self.listener = unix_socket()
        self.addCleanup(self.listener.close)
        self.listener.bind(self.path)
        self.listener.listen(4)

    def test_a_connection_from_this_process_names_it(self) -> None:
        client = unix_socket()
        self.addCleanup(client.close)
        client.connect(self.path)
        conn, _ = self.listener.accept()
        self.addCleanup(conn.close)
        found = unix_peer(conn)
        assert found is not None
        self.assertEqual(found.pid, os.getpid())
        if HAS_START:
            self.assertIsNotNone(found.start_raw)
            self.assertEqual(still(found), os.getpid())

    def test_a_connection_from_a_child_names_the_child(self) -> None:
        code = "import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); print('up', flush=True); sys.stdin.read()"
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", code, self.path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(child.wait, 10)
        assert child.stdin is not None and child.stdout is not None
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.stdout.close)
        conn, _ = self.listener.accept()
        self.addCleanup(conn.close)
        self.assertEqual(child.stdout.readline().strip(), "up")
        found = unix_peer(conn)
        assert found is not None
        self.assertEqual(found.pid, child.pid)
        self.assertNotEqual(found.pid, os.getpid())

    def test_a_peer_of_another_user_is_refused(self) -> None:
        client = unix_socket()
        self.addCleanup(client.close)
        client.connect(self.path)
        conn, _ = self.listener.accept()
        self.addCleanup(conn.close)
        with mock.patch.object(peer_module.os, "geteuid", create=True, return_value=2**31 - 2):
            self.assertIsNone(unix_peer(conn))

    def test_a_socket_that_is_not_connected_names_no_peer(self) -> None:
        fresh = unix_socket()
        self.addCleanup(fresh.close)
        self.assertIsNone(unix_peer(fresh))
