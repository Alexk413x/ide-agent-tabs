from __future__ import annotations

import unittest
from typing import Any

from ide_agent_tabs import wsl_editors
from ide_agent_tabs.ide_installs import IdeInstall
from ide_agent_tabs.net.wsl import Paths
from ide_agent_tabs.wsl_editors import REMOTE_KIND, electron_of, is_remote_cli, remote_wsl_launch, windows_scripts, wsl_installs

ROOT = "/mnt/c/Users/me/AppData/Local/Programs/Antigravity IDE"
SCRIPT = f"{ROOT}/bin/antigravity-ide"
PROGRAM = f"{ROOT}/Antigravity IDE.exe"
CLI_JS = f"{ROOT}/resources/app/out/cli.js"
CODE_SCRIPT = "/mnt/c/Users/me/AppData/Local/Programs/Microsoft VS Code/bin/code"
SCRIPT_TEXT = '#!/usr/bin/env sh\nAPP_NAME="antigravity-ide"\nNAME="Antigravity IDE"\nELECTRON="$VSCODE_PATH/$NAME.exe"\n'
ANTIGRAVITY = IdeInstall("antigravity", "Antigravity IDE", "vscode", SCRIPT)
ENV = {"WSL_DISTRO_NAME": "Ubuntu-24.04"}


class FakePaths(Paths):
    def __init__(self) -> None:
        super().__init__(run=self.refuse)
        self.asked: list[tuple[str, str]] = []

    def refuse(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("no program may run")

    def _convert(self, flag: str, path: str) -> str | None:
        self.asked.append((flag, path))
        if flag == "-u":
            drive, rest = path[0].lower(), path[2:].replace("\\", "/")
            return f"/mnt/{drive}{rest}"
        if flag == "-m" and path.startswith("/mnt/"):
            return f"{path[5].upper()}:{path[6:]}"
        return None


class Files:
    def __init__(self, *present: str, texts: dict[str, str] | None = None) -> None:
        self.present = set(present)
        self.texts = texts or {}

    def exists(self, path: str) -> bool:
        return path in self.present

    def read_text(self, path: str) -> str | None:
        return self.texts.get(path)


def antigravity_files(*more: str) -> Files:
    return Files(SCRIPT, PROGRAM, CLI_JS, *more, texts={SCRIPT: SCRIPT_TEXT})


class ElectronTest(unittest.TestCase):
    def test_the_script_names_the_program_beside_its_bin_folder(self) -> None:
        files = antigravity_files()
        self.assertEqual(electron_of(SCRIPT, files.read_text, files.exists), (PROGRAM, CLI_JS))

    def test_a_script_without_a_name_or_without_its_program_gives_nothing(self) -> None:
        self.assertIsNone(electron_of(SCRIPT, Files(SCRIPT, PROGRAM, CLI_JS).read_text, lambda _p: True))
        missing_program = Files(SCRIPT, CLI_JS, texts={SCRIPT: SCRIPT_TEXT})
        self.assertIsNone(electron_of(SCRIPT, missing_program.read_text, missing_program.exists))
        missing_cli = Files(SCRIPT, PROGRAM, texts={SCRIPT: SCRIPT_TEXT})
        self.assertIsNone(electron_of(SCRIPT, missing_cli.read_text, missing_cli.exists))

    def test_a_remote_cli_inside_an_editor_server_is_recognized(self) -> None:
        self.assertTrue(is_remote_cli("/home/me/.antigravity-ide-server/bin/abc123/bin/remote-cli/antigravity-ide"))
        self.assertFalse(is_remote_cli(SCRIPT))
        self.assertFalse(is_remote_cli("/usr/share/code/bin/code"))


class WindowsScriptsTest(unittest.TestCase):
    def test_the_profile_gives_the_windows_locations_as_wsl_paths_of_the_sh_scripts(self) -> None:
        files = Files(SCRIPT, CODE_SCRIPT)
        found = windows_scripts("C:\\Users\\me", FakePaths(), files.exists)
        self.assertEqual(found, {"antigravity-ide": SCRIPT, "code": CODE_SCRIPT})

    def test_no_profile_gives_nothing(self) -> None:
        self.assertEqual(windows_scripts(None, FakePaths(), lambda _p: True), {})


class InstallsTest(unittest.TestCase):
    def installs(self, found: list[IdeInstall], files: Files, profile: str | None = None) -> list[IdeInstall]:
        return wsl_installs(found, lambda: profile, FakePaths(), files.read_text, files.exists)

    def test_an_editor_with_a_windows_program_becomes_a_remote_install(self) -> None:
        self.assertEqual(self.installs([ANTIGRAVITY], antigravity_files()), [ANTIGRAVITY._replace(kind=REMOTE_KIND)])

    def test_an_editor_whose_program_is_not_found_keeps_its_script(self) -> None:
        code = IdeInstall("vscode", "VS Code", "vscode", CODE_SCRIPT)
        files = Files(CODE_SCRIPT, texts={CODE_SCRIPT: 'NAME="Code"\n'})
        self.assertEqual(self.installs([code], files), [code])

    def test_a_remote_cli_is_dropped_and_the_windows_install_takes_its_place(self) -> None:
        stale = IdeInstall(
            "antigravity", "Antigravity IDE", "vscode", "/home/me/.antigravity-ide-server/bin/abc/bin/remote-cli/antigravity-ide"
        )
        found = self.installs([stale], antigravity_files(), "C:\\Users\\me")
        self.assertEqual([(i.key, i.kind, i.launcher) for i in found], [("antigravity", REMOTE_KIND, SCRIPT)])

    def test_the_windows_profile_is_not_read_when_every_editor_was_found(self) -> None:
        every = [IdeInstall(entry.key, entry.name, "vscode", f"/x/{entry.cli}") for entry in wsl_editors.IDE_CATALOG if entry.cli]

        def profile() -> str | None:
            raise AssertionError("the profile was read")

        wsl_installs(every, profile, FakePaths(), lambda _p: None, lambda _p: False)

    def test_a_jetbrains_install_passes_through(self) -> None:
        idea = IdeInstall("idea", "IntelliJ IDEA", "jetbrains", "/opt/idea/bin/idea")
        self.assertEqual(self.installs([idea], Files()), [idea])


class LaunchTest(unittest.TestCase):
    def launch(self, folder: str, env: dict[str, str] | None = None, files: Files | None = None) -> wsl_editors.RemoteLaunch:
        files = files or antigravity_files()
        return remote_wsl_launch(ANTIGRAVITY, folder, ENV if env is None else env, FakePaths(), files.read_text, files.exists)

    def test_the_program_runs_cli_js_with_the_folder_as_a_remote_uri(self) -> None:
        launch = self.launch("/home/me/Projects/app")
        self.assertEqual(
            launch.args,
            [
                PROGRAM,
                "C:/Users/me/AppData/Local/Programs/Antigravity IDE/resources/app/out/cli.js",
                "--new-window",
                "--folder-uri",
                "vscode-remote://wsl+Ubuntu-24.04/home/me/Projects/app",
            ],
        )
        self.assertEqual(launch.env, {"ELECTRON_RUN_AS_NODE": "1", "WSLENV": "ELECTRON_RUN_AS_NODE/w"})
        self.assertEqual(launch.cwd, ROOT)

    def test_spaces_and_other_characters_are_percent_encoded(self) -> None:
        self.assertTrue(self.launch("/home/me/My Proj/é#1").args[-1].endswith("/home/me/My%20Proj/%C3%A9%231"))

    def test_an_existing_wslenv_is_kept_after_the_added_name(self) -> None:
        launch = self.launch("/home/me/app", {**ENV, "WSLENV": "FOO/p:BAR"})
        self.assertEqual(launch.env["WSLENV"], "ELECTRON_RUN_AS_NODE/w:FOO/p:BAR")

    def test_a_control_character_a_relative_folder_and_a_bad_distribution_are_refused(self) -> None:
        for folder in ("/home/me/a\nb", "relative/folder", ""):
            with self.subTest(folder=folder), self.assertRaises(ValueError):
                self.launch(folder)
        for env in ({}, {"WSL_DISTRO_NAME": "bad name"}, {"WSL_DISTRO_NAME": "a;b"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                self.launch("/home/me/app", env)

    def test_an_install_without_a_windows_program_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.launch("/home/me/app", files=Files(SCRIPT, texts={SCRIPT: SCRIPT_TEXT}))
