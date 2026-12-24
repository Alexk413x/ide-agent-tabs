from __future__ import annotations

import os
import sys
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

from ide_agent_tabs.net import listener, tls
from ide_agent_tabs.net.private_files import ensure_private_dir
from ide_agent_tabs.shared import client
from ide_agent_tabs.shared.client import Probe, ensure_server, server_command, server_python
from support import temp_home

RUNNING = "/listener/python3"


class ServerPythonTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)

    def recorded(self, name: str = "python3", create: bool = True) -> str:
        path = os.path.join(self.home, "interpreters", name)
        if create:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            Path(path).touch()
        record = listener._python_record(self.home)
        ensure_private_dir(record.parent)
        record.write_text(path + "\n", encoding="utf-8")
        return path

    def chosen(self, problem: str | None, running: str | None = None) -> str:
        info = None if running is None else mock.Mock(pid=4242)
        with (
            mock.patch.object(tls, "runtime_problem", return_value=problem),
            mock.patch.object(listener, "live_listener", return_value=info),
            mock.patch.object(listener, "interpreter_of", return_value=running),
        ):
            return server_python(self.home)

    def test_a_python_with_tls_13_starts_the_server_itself(self) -> None:
        self.recorded()
        self.assertEqual(self.chosen(None, RUNNING), sys.executable)

    def test_without_tls_13_the_running_listeners_python_is_used(self) -> None:
        self.recorded()
        self.assertEqual(self.chosen("no TLS 1.3", RUNNING), RUNNING)

    def test_without_tls_13_or_a_running_listener_the_recorded_python_is_used(self) -> None:
        recorded = self.recorded()
        self.assertEqual(self.chosen("no TLS 1.3"), recorded)

    def test_a_record_that_names_no_python_file_is_ignored(self) -> None:
        for name, create in (("python3", False), ("sh", True)):
            with self.subTest(name=name, create=create):
                self.recorded(f"{name}-missing" if not create else name, create)
                self.assertEqual(self.chosen("no TLS 1.3"), sys.executable)

    def test_with_nothing_better_known_the_server_still_starts(self) -> None:
        self.assertEqual(self.chosen("no TLS 1.3"), sys.executable)


class StartChoiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)

    def started(self, python: str, alive: bool, pid: int | None = 4242) -> list[str]:
        started: list[str] = []

        def start(command: Sequence[str], home: str, env: object = None) -> int | None:
            started.append(command[0])
            return pid

        with (
            mock.patch.object(client, "probe", return_value=Probe("free")),
            mock.patch.object(client, "server_python", return_value=python),
            mock.patch.object(client, "start_server", side_effect=start),
            mock.patch.object(client, "pid_alive", return_value=alive),
        ):
            ensure_server(server_command("server.py", 1), 1, self.home, "1", 200)
        return started

    def test_the_server_starts_on_the_chosen_python(self) -> None:
        self.assertEqual(self.started(RUNNING, alive=True), [RUNNING])

    def test_a_chosen_python_that_exits_or_does_not_spawn_gives_way_to_the_callers(self) -> None:
        for pid in (4242, None):
            with self.subTest(pid=pid):
                self.assertEqual(self.started(RUNNING, alive=False, pid=pid), [RUNNING, sys.executable])

    def test_the_callers_own_python_is_started_once(self) -> None:
        self.assertEqual(self.started(sys.executable, alive=False), [sys.executable])

    def test_a_healthy_server_costs_no_choice(self) -> None:
        health = {"version": "1", "pid": os.getpid()}
        with (
            mock.patch.object(client, "probe", return_value=Probe("ours", health)),
            mock.patch.object(client, "verified_token", return_value="token"),
            mock.patch.object(client, "server_python") as choose,
        ):
            self.assertEqual(ensure_server(server_command("server.py", 1), 1, self.home, "1").token, "token")
        choose.assert_not_called()

    def test_a_python_without_an_ssl_module_keeps_its_own(self) -> None:
        with mock.patch.object(tls, "runtime_problem", side_effect=ImportError("No module named '_ssl'")):
            self.assertEqual(server_python(self.home), sys.executable)


if __name__ == "__main__":
    unittest.main()
