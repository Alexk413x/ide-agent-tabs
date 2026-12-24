from __future__ import annotations

import json
import os
import sys
import unittest
from collections.abc import Mapping, Sequence
from unittest import mock

from ide_agent_tabs.home import HOME_ENV
from ide_agent_tabs.net.listener import listener_file, write_atomically
from ide_agent_tabs.net.private_files import ensure_private_dir
from ide_agent_tabs.shared import start_hook
from ide_agent_tabs.shared.client import Ensured
from ide_agent_tabs.shared.state import PORT_OPTION_ENV
from support import temp_home

LAUNCHER = os.path.join(os.sep, "plugin", "mcp", "launch", "shared_server.py")


class RestartOlderListenerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)
        self.spawned: list[tuple[list[str], dict[str, str]]] = []
        patch = mock.patch.object(start_hook, "ensure_server", return_value=Ensured(False))
        patch.start()
        self.addCleanup(patch.stop)

    def listener(self, version: str | None, pid: int | None = None) -> None:
        info = {"pid": pid or os.getpid(), "startedMs": 1, "bind": "10.0.0.5", "port": 47829, "version": version, "build": "b"}
        path = listener_file(self.home)
        ensure_private_dir(path.parent)
        write_atomically(str(path), json.dumps({key: value for key, value in info.items() if value is not None}))

    def spawn(self, command: Sequence[str], env: Mapping[str, str], cwd: str) -> None:
        self.spawned.append((list(command), dict(env)))

    def start(self) -> None:
        start_hook.run("SessionStart", {HOME_ENV: self.home, PORT_OPTION_ENV: "47901"}, LAUNCHER, b"", "2.0.0", self.spawn)

    def test_an_older_listener_is_restarted_with_this_install(self) -> None:
        for version in ("1.9.9", None):
            with self.subTest(version=version):
                self.spawned.clear()
                self.listener(version)
                self.start()
                [(command, env)] = self.spawned
                self.assertEqual(command[-3:], ["net", "lan", "upgrade"])
                self.assertEqual(command[-4], os.path.join(os.path.dirname(LAUNCHER), "agent_tabs.py"))
                self.assertEqual((env[HOME_ENV], env[PORT_OPTION_ENV]), (self.home, "47901"))

    def test_the_upgrade_runs_under_the_listeners_interpreter_when_it_is_known(self) -> None:
        self.listener("1.0.0")
        for found, used in (("/listener/python", "/listener/python"), (None, sys.executable)):
            with self.subTest(found=found):
                self.spawned.clear()
                with mock.patch("ide_agent_tabs.net.listener.interpreter_of", return_value=found):
                    self.start()
                [(command, _env)] = self.spawned
                self.assertEqual(command[0], used)

    def test_a_listener_of_this_version_or_newer_is_left_running(self) -> None:
        for version in ("2.0.0", "2.0.1"):
            with self.subTest(version=version):
                self.listener(version)
                self.start()
                self.assertEqual(self.spawned, [])

    def test_no_listener_means_nothing_is_started(self) -> None:
        self.start()
        self.listener("1.0.0", pid=2**22 + 12345)
        self.start()
        self.assertEqual(self.spawned, [])

    def test_a_session_another_machine_opened_does_not_restart_it(self) -> None:
        self.listener("1.0.0")
        with mock.patch("ide_agent_tabs.net.rex_inbox.started_by_peer", return_value=True):
            self.start()
        self.assertEqual(self.spawned, [])


if __name__ == "__main__":
    unittest.main()
