from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from ide_agent_tabs.net import listener, tls
from ide_agent_tabs.net.private_files import ensure_private_dir
from ide_agent_tabs.shared.client import server_command, server_python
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

    def test_the_server_command_takes_the_choice_unless_a_python_is_given(self) -> None:
        with mock.patch("ide_agent_tabs.shared.client.server_python", return_value=RUNNING):
            self.assertEqual(server_command("s.py", 1, self.home)[0], RUNNING)
            self.assertEqual(server_command("s.py", 1, self.home, "/given/python")[0], "/given/python")


if __name__ == "__main__":
    unittest.main()
