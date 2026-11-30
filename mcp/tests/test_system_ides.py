from __future__ import annotations

import unittest
from collections.abc import Mapping, Sequence
from typing import Any
from unittest import mock

from ide_agent_tabs import service
from ide_agent_tabs.ide_installs import DiscoveryContext, DiscoveryFs, IdeInstall
from ide_agent_tabs.service import SystemIdes
from ide_agent_tabs.wsl_editors import REMOTE_KIND
from test_wsl_editors import ANTIGRAVITY, CLI_JS, ENV, PROGRAM, ROOT, SCRIPT, FakePaths, Files, antigravity_files

CODE = IdeInstall("vscode", "VS Code", "vscode", "/usr/bin/code")
REMOTE = ANTIGRAVITY._replace(kind=REMOTE_KIND)


def discovery(files: Files) -> DiscoveryContext:
    return DiscoveryContext("linux", ENV, "/home/me", "x64", DiscoveryFs(files.exists, lambda _folder: [], files.read_text))


class Spawned:
    def __init__(self) -> None:
        self.detached: list[tuple[Any, dict[str, str], str | None]] = []
        self.ide: list[tuple[Any, ...]] = []

    def spawn_detached(self, command: Sequence[str], env: Mapping[str, str] | None, cwd: str | None = None) -> None:
        self.detached.append((list(command), dict(env or {}), cwd))

    def spawn_ide(self, *args: Any) -> None:
        self.ide.append(args)


def ides(env: Mapping[str, str] = ENV) -> SystemIdes:
    found = SystemIdes("linux", env)
    found._paths = FakePaths()
    return found


class DiscoverTest(unittest.TestCase):
    def test_outside_wsl_the_installs_pass_through_untouched(self) -> None:
        files = antigravity_files()
        with (
            mock.patch.object(service, "system_discovery", lambda *_a: discovery(files)),
            mock.patch.object(service, "discover_ides", lambda _ctx: [CODE]),
            mock.patch.object(service, "is_wsl", lambda *_a: False),
            mock.patch.object(service, "wsl_installs", side_effect=AssertionError("the WSL installs were read")),
        ):
            self.assertEqual(ides().discover(), [CODE])

    def test_inside_wsl_the_installs_go_through_wsl_installs_with_the_windows_profile_and_the_discovery_file_system(self) -> None:
        files = antigravity_files()
        asked: list[tuple[Any, ...]] = []

        def wsl_installs(*args: Any) -> list[IdeInstall]:
            asked.append(args)
            return [REMOTE]

        with (
            mock.patch.object(service, "system_discovery", lambda *_a: discovery(files)),
            mock.patch.object(service, "discover_ides", lambda _ctx: [CODE]),
            mock.patch.object(service, "is_wsl", lambda *_a: True),
            mock.patch.object(service, "wsl_installs", wsl_installs),
        ):
            found = ides()
            self.assertEqual(found.discover(), [REMOTE])
        [(installs, profile, paths, read_text, exists)] = asked
        self.assertEqual(installs, [CODE])
        self.assertIs(profile, service.windows_profile)
        self.assertIs(paths, found._paths)
        self.assertEqual((read_text(SCRIPT), exists(PROGRAM), exists("/nowhere")), (files.read_text(SCRIPT), True, False))


class LaunchTest(unittest.TestCase):
    def launch(self, install: IdeInstall, folder: str, env: Mapping[str, str], files: Files, spawned: Spawned | None = None) -> Spawned:
        spawned = spawned or Spawned()
        with (
            mock.patch.object(service, "system_discovery", lambda *_a: discovery(files)),
            mock.patch.object(service, "spawn_detached", spawned.spawn_detached),
            mock.patch.object(service, "spawn_ide", spawned.spawn_ide),
        ):
            ides(env).launch(install, folder)
        return spawned

    def test_a_remote_install_spawns_the_remote_wsl_command_in_the_editor_folder(self) -> None:
        spawned = self.launch(REMOTE, "/home/me/app", {**ENV, "PATH": "/usr/bin", "WSLENV": "FOO/p"}, antigravity_files())
        self.assertEqual(spawned.ide, [])
        [(argv, env, cwd)] = spawned.detached
        self.assertEqual(
            argv,
            [
                PROGRAM,
                "C:/Users/me/AppData/Local/Programs/Antigravity IDE/resources/app/out/cli.js",
                "--new-window",
                "--folder-uri",
                "vscode-remote://wsl+Ubuntu-24.04/home/me/app",
            ],
        )
        self.assertEqual(cwd, ROOT)
        self.assertEqual(env["ELECTRON_RUN_AS_NODE"], "1")
        self.assertEqual(env["WSLENV"], "ELECTRON_RUN_AS_NODE/w:FOO/p")
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_the_added_names_win_over_the_launch_environment(self) -> None:
        spawned = self.launch(REMOTE, "/home/me/app", {**ENV, "ELECTRON_RUN_AS_NODE": "0"}, antigravity_files())
        self.assertEqual(spawned.detached[0][1]["ELECTRON_RUN_AS_NODE"], "1")

    def test_a_remote_install_with_no_windows_program_spawns_nothing(self) -> None:
        spawned = Spawned()
        with self.assertRaises(ValueError):
            self.launch(REMOTE, "/home/me/app", ENV, Files(SCRIPT, CLI_JS, texts={SCRIPT: ""}), spawned)
        self.assertEqual((spawned.detached, spawned.ide), ([], []))

    def test_a_plain_install_goes_through_the_ide_launcher(self) -> None:
        spawned = self.launch(CODE, "/home/me/app", ENV, Files())
        self.assertEqual(spawned.detached, [])
        self.assertEqual(len(spawned.ide), 1)


if __name__ == "__main__":
    unittest.main()
