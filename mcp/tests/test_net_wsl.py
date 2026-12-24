from __future__ import annotations

import json
import os
import subprocess
import unittest
from collections.abc import Callable, Mapping
from typing import Any
from unittest import mock

from ide_agent_tabs.net import cli as net_cli
from ide_agent_tabs.net import link, wsl
from ide_agent_tabs.net.cli import Services
from ide_agent_tabs.net.cli import main as net_main
from ide_agent_tabs.net.policy import load_network_config
from outbound_support import write_config
from support import temp_home

PROFILE = "C:\\Users\\me"
HOME_WINDOWS = PROFILE + "\\.ide-agent-tabs"
PYTHON_WINDOWS = "C:\\Python\\python.exe"
SCRIPT_WINDOWS = "C:\\Plugin\\launch\\agent_tabs.py"
WSLPATH = "/usr/bin/wslpath"
CMD = "/mnt/c/Windows/System32/cmd.exe"


def completed(stdout: str = "", code: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([], code, stdout.encode("utf-8"), b"")


class FakeRun:
    def __init__(self, answers: Mapping[tuple[str, str], str] | None = None, stdout: str = "", code: int = 0) -> None:
        self.answers = dict(answers or {})
        self.stdout = stdout
        self.code = code
        self.error: Exception | None = None
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((command, kwargs))
        if self.error is not None:
            raise self.error
        if len(command) == 3 and command[0] == WSLPATH:
            found = self.answers.get((command[1], command[2]))
            return completed(found, 0) if found is not None else completed("", 1)
        return completed(self.stdout, self.code)


class TablePaths(wsl.Paths):
    def __init__(self) -> None:
        super().__init__(FakeRun())
        self.table: dict[str, str] = {}

    def link(self, windows: str, local: str) -> None:
        self.table[windows] = local

    def to_wsl(self, windows_path: str) -> str | None:
        return self.table.get(windows_path)

    def to_windows(self, wsl_path: str) -> str | None:
        return next((windows for windows, local in self.table.items() if local == wsl_path), None)


class IsWslTest(unittest.TestCase):
    def test_other_platforms_are_not_wsl(self) -> None:
        self.assertFalse(wsl.is_wsl({"WSL_DISTRO_NAME": "Ubuntu"}, "win32"))
        self.assertFalse(wsl.is_wsl({"WSL_DISTRO_NAME": "Ubuntu"}, "darwin"))

    def test_the_distribution_variable_marks_wsl(self) -> None:
        self.assertTrue(wsl.is_wsl({"WSL_DISTRO_NAME": "Ubuntu"}, "linux"))

    def test_the_kernel_release_marks_wsl(self) -> None:
        for release, expected in (("5.15.153.1-Microsoft-standard-WSL2", True), ("6.8.0-generic", False), ("", False)):
            with self.subTest(release=release), mock.patch("platform.release", return_value=release):
                self.assertEqual(wsl.is_wsl({}, "linux"), expected)

    def test_an_empty_distribution_variable_falls_back_to_the_kernel(self) -> None:
        with mock.patch("platform.release", return_value="5.15-microsoft-standard-WSL2"):
            self.assertTrue(wsl.is_wsl({"WSL_DISTRO_NAME": ""}, "linux"))
        with mock.patch("platform.release", return_value="6.8.0-generic"):
            self.assertFalse(wsl.is_wsl({"WSL_DISTRO_NAME": ""}, "linux"))

    def test_the_distribution_variable_decides_without_reading_the_kernel(self) -> None:
        with mock.patch("platform.release", side_effect=AssertionError("not needed")):
            self.assertTrue(wsl.is_wsl({"WSL_DISTRO_NAME": "Ubuntu"}, "linux"))

    def test_interop_needs_one_of_the_binfmt_files(self) -> None:
        with mock.patch.object(wsl.os.path, "exists", lambda path: path.endswith("WSLInterop-late")):
            self.assertTrue(wsl.interop_enabled())
        with mock.patch.object(wsl.os.path, "exists", lambda _path: False):
            self.assertFalse(wsl.interop_enabled())


class KeepInteropTest(unittest.TestCase):
    def _kept(self, env: dict[str, str], exists: bool = True, platform: str = "linux") -> dict[str, str]:
        lasting = os.path.join(temp_home(self), "1_interop")
        if exists:
            with open(lasting, "w", encoding="utf-8"):
                pass
        wsl.keep_interop(env, lasting, platform)
        return {name: "lasting" if value == lasting else value for name, value in env.items()}

    def test_the_lasting_socket_is_the_one_wsl_keeps_for_the_distribution(self) -> None:
        env = {"WSL_DISTRO_NAME": "Ubuntu"}
        with mock.patch.object(wsl.os.path, "exists", return_value=True):
            wsl.keep_interop(env, platform="linux")
        self.assertEqual(env["WSL_INTEROP"], "/run/WSL/1_interop")

    def test_a_shell_socket_gives_way_to_the_lasting_one(self) -> None:
        env = {"WSL_DISTRO_NAME": "Ubuntu", "WSL_INTEROP": "/run/WSL/123_interop"}
        self.assertEqual(self._kept(env)["WSL_INTEROP"], "lasting")

    def test_a_process_without_a_socket_gets_the_lasting_one(self) -> None:
        self.assertEqual(self._kept({"WSL_DISTRO_NAME": "Ubuntu"})["WSL_INTEROP"], "lasting")

    def test_a_distribution_without_the_lasting_socket_keeps_the_inherited_one(self) -> None:
        env = {"WSL_DISTRO_NAME": "Ubuntu", "WSL_INTEROP": "/run/WSL/123_interop"}
        self.assertEqual(self._kept(env, exists=False)["WSL_INTEROP"], "/run/WSL/123_interop")

    def test_a_machine_outside_wsl_is_left_alone(self) -> None:
        self.assertEqual(self._kept({"WSL_DISTRO_NAME": "Ubuntu"}, platform="darwin"), {"WSL_DISTRO_NAME": "Ubuntu"})


class GuestLabelTest(unittest.TestCase):
    def test_labels_are_lowercase_and_safe(self) -> None:
        cases = {
            "Ubuntu": "wsl-ubuntu",
            "Ubuntu-22.04": "wsl-ubuntu-22-04",
            "My Distro_2": "wsl-my-distro-2",
            "--Debian--": "wsl-debian",
            "Ünï": "wsl-n",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(wsl.guest_label({"WSL_DISTRO_NAME": name}), expected)

    def test_an_empty_name_gives_wsl(self) -> None:
        for env in ({}, {"WSL_DISTRO_NAME": ""}, {"WSL_DISTRO_NAME": "..."}):
            with self.subTest(env=env):
                self.assertEqual(wsl.guest_label(env), "wsl")

    def test_the_label_fits_32_characters_and_never_ends_with_a_dash(self) -> None:
        label = wsl.guest_label({"WSL_DISTRO_NAME": "a" * 60})
        self.assertEqual(label, "wsl-" + "a" * 28)
        self.assertEqual(len(label), 32)
        cut = wsl.guest_label({"WSL_DISTRO_NAME": "a" * 27 + "." + "b" * 10})
        self.assertEqual(cut, "wsl-" + "a" * 27)

    def test_the_label_passes_the_hub_label_rule(self) -> None:
        self.assertRegex(wsl.guest_label({"WSL_DISTRO_NAME": "Ubuntu 24.04 LTS"}), r"[a-z0-9-]{1,32}")


class PathsTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(wsl, "_tool", lambda names, fallback: WSLPATH)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_to_wsl_converts_a_windows_path_and_caches_it(self) -> None:
        run = FakeRun({("-u", "C:\\work"): "/mnt/c/work\n"})
        paths = wsl.Paths(run)
        self.assertEqual(paths.to_wsl("C:\\work"), "/mnt/c/work")
        self.assertEqual(paths.to_wsl("C:\\work"), "/mnt/c/work")
        self.assertEqual(len(run.calls), 1)
        self.assertEqual(run.calls[0][0], [WSLPATH, "-u", "C:\\work"])
        self.assertEqual(run.calls[0][1]["timeout"], wsl.TOOL_TIMEOUT_S)

    def test_to_wsl_ignores_a_path_that_is_not_a_windows_path(self) -> None:
        run = FakeRun()
        paths = wsl.Paths(run)
        for path in ("/home/me", "relative\\path", "\\\\server\\share", ""):
            with self.subTest(path=path):
                self.assertIsNone(paths.to_wsl(path))
        self.assertEqual(run.calls, [])

    def test_to_windows_converts_a_guest_path(self) -> None:
        paths = wsl.Paths(FakeRun({("-w", "/mnt/c/work"): "C:\\work"}))
        self.assertEqual(paths.to_windows("/mnt/c/work"), "C:\\work")

    def test_a_failed_conversion_gives_none_and_is_cached(self) -> None:
        run = FakeRun()
        paths = wsl.Paths(run)
        self.assertIsNone(paths.to_wsl("D:\\gone"))
        self.assertIsNone(paths.to_wsl("D:\\gone"))
        self.assertEqual(len(run.calls), 1)

    def test_a_tool_that_cannot_start_gives_none(self) -> None:
        for error in (OSError("no exec"), subprocess.TimeoutExpired("wslpath", 10)):
            with self.subTest(error=type(error).__name__):
                run = FakeRun()
                run.error = error
                self.assertIsNone(wsl.Paths(run).to_wsl("C:\\work"))

    def test_empty_output_gives_none(self) -> None:
        paths = wsl.Paths(FakeRun({("-u", "C:\\work"): "  \n"}))
        self.assertIsNone(paths.to_wsl("C:\\work"))

    def test_a_missing_wslpath_gives_none_without_running(self) -> None:
        run = FakeRun()
        with mock.patch.object(wsl, "_tool", lambda names, fallback: None):
            self.assertIsNone(wsl.Paths(run).to_windows("/mnt/c/work"))
        self.assertEqual(run.calls, [])


class WindowsProfileTest(unittest.TestCase):
    def setUp(self) -> None:
        for patcher in (
            mock.patch.object(wsl, "_profile", wsl._Profile()),
            mock.patch.object(wsl, "_tool", lambda names, fallback: CMD),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = 100.0

    def clock(self) -> float:
        return self.now

    def test_the_profile_is_the_last_output_line_and_is_remembered(self) -> None:
        run = FakeRun(stdout="Active code page: 65001\r\nC:\\Users\\me\r\n")
        self.assertEqual(wsl.windows_profile(run, self.clock), PROFILE)
        self.assertEqual(wsl.windows_profile(run, self.clock), PROFILE)
        self.assertEqual(len(run.calls), 1)
        command, kwargs = run.calls[0]
        self.assertEqual(command[0], CMD)
        self.assertEqual(kwargs["cwd"], os.path.dirname(CMD))

    def test_a_failure_is_not_retried_before_the_retry_delay(self) -> None:
        run = FakeRun(stdout="not a path", code=0)
        self.assertIsNone(wsl.windows_profile(run, self.clock))
        self.now += wsl.PROFILE_RETRY_S - 1
        self.assertIsNone(wsl.windows_profile(run, self.clock))
        self.assertEqual(len(run.calls), 1)
        run.stdout = PROFILE
        self.now += 2
        self.assertEqual(wsl.windows_profile(run, self.clock), PROFILE)
        self.assertEqual(len(run.calls), 2)

    def test_a_nonzero_exit_gives_none(self) -> None:
        self.assertIsNone(wsl.windows_profile(FakeRun(stdout=PROFILE, code=1), self.clock))

    def test_a_tool_error_gives_none(self) -> None:
        run = FakeRun()
        run.error = subprocess.TimeoutExpired("cmd.exe", 10)
        self.assertIsNone(wsl.windows_profile(run, self.clock))

    def test_a_missing_cmd_gives_none_without_running(self) -> None:
        run = FakeRun(stdout=PROFILE)
        with mock.patch.object(wsl, "_tool", lambda names, fallback: None):
            self.assertIsNone(wsl.windows_profile(run, self.clock))
        self.assertEqual(run.calls, [])


class HostHomeTest(unittest.TestCase):
    def test_the_environment_names_the_host_home(self) -> None:
        paths = TablePaths()
        paths.link(HOME_WINDOWS, "/mnt/c/Users/me/.ide-agent-tabs")
        env = {wsl.HOST_HOME_ENV: "/mnt/c/Users/me/.ide-agent-tabs"}
        self.assertEqual(wsl.host_home(env, paths), ("/mnt/c/Users/me/.ide-agent-tabs", HOME_WINDOWS))

    def test_an_environment_home_with_no_windows_path_gives_none(self) -> None:
        self.assertIsNone(wsl.host_home({wsl.HOST_HOME_ENV: "/elsewhere"}, TablePaths()))

    def test_the_windows_profile_names_the_host_home(self) -> None:
        paths = TablePaths()
        paths.link(PROFILE, "/mnt/c/Users/me")
        with mock.patch.object(wsl, "windows_profile", lambda run: PROFILE):
            self.assertEqual(wsl.host_home({}, paths), ("/mnt/c/Users/me/.ide-agent-tabs", HOME_WINDOWS))

    def test_no_profile_or_no_conversion_gives_none(self) -> None:
        paths = TablePaths()
        with mock.patch.object(wsl, "windows_profile", lambda run: None):
            self.assertIsNone(wsl.host_home({}, paths))
        with mock.patch.object(wsl, "windows_profile", lambda run: PROFILE):
            self.assertIsNone(wsl.host_home({}, paths))


class HostCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = temp_home(self, "iat-wsl-")
        self.home = os.path.join(self.root, "home")
        self.paths = TablePaths()
        self.paths.link(HOME_WINDOWS, self.home)
        self.env: dict[str, str] = {wsl.HOST_HOME_ENV: self.home}
        os.makedirs(os.path.join(self.home, "mcp", "py"))
        os.makedirs(os.path.join(self.home, "net"))

    def put(self, *parts: str, text: str = "") -> str:
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def config(self, **network: Any) -> None:
        self.put("home", "config.json", text=json.dumps({"network": network}))

    def python(self, present: bool = True) -> str:
        local = self.put("python", "python.exe") if present else os.path.join(self.root, "python", "missing.exe")
        self.paths.link(PYTHON_WINDOWS, local)
        self.put("home", "mcp", "python.json", text=json.dumps({"python": PYTHON_WINDOWS}))
        return local

    def launcher_file(self, version: str, script: str = SCRIPT_WINDOWS, exists: bool = True) -> None:
        self.put("home", "net", "launcher.py", text=f"VERSION = {version!r}\nLAUNCH_SCRIPT = {script!r}\n")
        self.paths.link(script, self.put("plugin", "agent_tabs.py") if exists else os.path.join(self.root, "plugin", "missing.py"))

    def copied(self, version: str, build: str = "b1") -> str:
        self.put("home", "mcp", "py", build, "launch", "agent_tabs.py")
        self.put("home", "mcp", "py", "current.json", text=json.dumps({"build": build, "version": version}))
        return f"{HOME_WINDOWS}\\mcp\\py\\{build}\\launch\\agent_tabs.py"

    def find(self) -> wsl.Host | None:
        return wsl.find_host(self.env, self.paths)


class FindHostTest(HostCase):
    def test_a_complete_host_is_found(self) -> None:
        self.config(network="lan")
        python = self.python()
        self.launcher_file("0.15.0")
        self.assertEqual(self.find(), wsl.Host(self.home, HOME_WINDOWS, python, SCRIPT_WINDOWS, "0.15.0", "lan", True))

    def test_the_network_mode_is_reported(self) -> None:
        self.python()
        self.launcher_file("0.15.0")
        for mode, expected in (("lan", "lan"), ("tailscale", "tailscale"), ("off", "off"), ("bogus", "off"), (None, "off")):
            with self.subTest(mode=mode):
                self.config(network=mode)
                host = self.find()
                assert host is not None
                self.assertEqual(host.network, expected)

    def test_the_link_is_on_unless_the_host_turns_it_off(self) -> None:
        self.python()
        self.launcher_file("0.15.0")
        for value, expected in ((None, True), (True, True), (False, False), ("no", True)):
            with self.subTest(wslLink=value):
                self.config(network="lan", **({} if value is None else {"wslLink": value}))
                host = self.find()
                assert host is not None
                self.assertEqual(host.link, expected)

    def test_a_missing_or_malformed_config_gives_none(self) -> None:
        self.python()
        self.launcher_file("0.15.0")
        self.assertIsNone(self.find())
        for text in ("{", "[]", json.dumps({"other": 1}), json.dumps({"network": "lan"})):
            with self.subTest(text=text):
                self.put("home", "config.json", text=text)
                self.assertIsNone(self.find())

    def test_a_missing_python_record_gives_none(self) -> None:
        self.config(network="lan")
        self.launcher_file("0.15.0")
        self.assertIsNone(self.find())

    def test_a_python_that_is_not_on_disk_gives_none(self) -> None:
        self.config(network="lan")
        self.python(present=False)
        self.launcher_file("0.15.0")
        self.assertIsNone(self.find())

    def test_a_python_record_of_the_wrong_type_gives_none(self) -> None:
        self.config(network="lan")
        self.launcher_file("0.15.0")
        self.put("home", "mcp", "python.json", text=json.dumps({"python": 5}))
        self.assertIsNone(self.find())

    def test_no_launcher_gives_none(self) -> None:
        self.config(network="lan")
        self.python()
        self.assertIsNone(self.find())

    def test_a_launcher_script_that_is_not_on_disk_is_ignored(self) -> None:
        self.config(network="lan")
        self.python()
        self.launcher_file("0.15.0", exists=False)
        self.assertIsNone(self.find())

    def test_a_launcher_record_with_a_bad_literal_is_ignored(self) -> None:
        self.config(network="lan")
        self.python()
        self.put("home", "net", "launcher.py", text="VERSION = 15\nLAUNCH_SCRIPT = not_a_string\n")
        self.assertIsNone(self.find())

    def test_the_copied_server_is_a_launcher(self) -> None:
        self.config(network="lan")
        self.python()
        script = self.copied("0.15.1")
        host = self.find()
        assert host is not None
        self.assertEqual((host.launcher, host.version), (script, "0.15.1"))

    def test_a_copied_server_without_its_launch_file_is_ignored(self) -> None:
        self.config(network="lan")
        self.python()
        self.put("home", "mcp", "py", "current.json", text=json.dumps({"build": "b1", "version": "0.15.1"}))
        self.assertIsNone(self.find())

    def test_the_newest_version_wins(self) -> None:
        self.config(network="lan")
        self.python()
        script = self.copied("0.15.2")
        self.launcher_file("0.15.0")
        host = self.find()
        assert host is not None
        self.assertEqual((host.launcher, host.version), (script, "0.15.2"))
        self.launcher_file("0.16.0")
        host = self.find()
        assert host is not None
        self.assertEqual((host.launcher, host.version), (SCRIPT_WINDOWS, "0.16.0"))

    def test_the_launcher_environment_variable_overrides_discovery(self) -> None:
        self.config(network="lan")
        python = self.python()
        self.env[wsl.HOST_LAUNCHER_ENV] = "C:\\dev\\agent_tabs.py"
        self.assertEqual(self.find(), wsl.Host(self.home, HOME_WINDOWS, python, "C:\\dev\\agent_tabs.py", wsl.LINK_SINCE, "lan", True))

    def test_the_host_home_environment_variable_picks_the_home(self) -> None:
        self.config(network="lan")
        self.python()
        self.launcher_file("0.15.0")
        self.env[wsl.HOST_HOME_ENV] = os.path.join(self.root, "elsewhere")
        self.assertIsNone(self.find())

    def test_no_host_home_gives_none(self) -> None:
        self.env.clear()
        with mock.patch.object(wsl, "windows_profile", lambda run: None):
            self.assertIsNone(self.find())

    def test_the_launcher_variable_is_read_from_the_process_environment_by_default(self) -> None:
        self.config(network="lan")
        python = self.python()
        with mock.patch.dict(os.environ, {wsl.HOST_HOME_ENV: self.home, wsl.HOST_LAUNCHER_ENV: "C:\\dev\\a.py"}):
            host = wsl.find_host(None, self.paths)
        assert host is not None
        self.assertEqual((host.python, host.launcher), (python, "C:\\dev\\a.py"))


class NewestTest(unittest.TestCase):
    def test_no_launcher_gives_none(self) -> None:
        self.assertIsNone(wsl._newest([]))

    def test_the_highest_version_wins_and_a_tie_keeps_the_first(self) -> None:
        self.assertEqual(wsl._newest([("a", "0.15.0"), ("b", "0.15.10"), ("c", "0.15.9")]), ("b", "0.15.10"))
        self.assertEqual(wsl._newest([("a", "0.15.0"), ("b", "0.15.0")]), ("a", "0.15.0"))


class GuestFoldersTest(unittest.TestCase):
    def test_windows_folders_become_guest_folders_and_the_rest_are_dropped(self) -> None:
        paths = TablePaths()
        paths.link("C:\\work", "/mnt/c/work")
        paths.link("D:\\data", "/mnt/d/data")
        paths.link("E:\\odd", "relative/odd")
        folders = ["C:\\work", "/already/posix", "D:\\data", "F:\\unknown", "E:\\odd"]
        self.assertEqual(wsl.to_guest_folders(folders, paths), ["/mnt/c/work", "/mnt/d/data"])

    def test_no_folders_give_an_empty_list(self) -> None:
        self.assertEqual(wsl.to_guest_folders([], TablePaths()), [])

    def test_the_default_paths_convert_only_windows_folders(self) -> None:
        run = FakeRun({("-u", "C:\\work"): "/mnt/c/work"})
        with mock.patch.object(wsl, "_paths", wsl.Paths(run)), mock.patch.object(wsl, "_tool", lambda names, fallback: WSLPATH):
            self.assertEqual(wsl.to_guest_folders(["C:\\work", "/posix"]), ["/mnt/c/work"])
        self.assertEqual(len(run.calls), 1)


class WslLinkConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)

    def test_the_link_is_on_by_default(self) -> None:
        self.assertTrue(load_network_config(self.home)[0].wsl_link)
        write_config(self.home, network="lan", bind="192.168.1.5")
        config, warnings = load_network_config(self.home)
        self.assertTrue(config.wsl_link)
        self.assertEqual(warnings, [])

    def test_the_link_can_be_turned_off_or_on(self) -> None:
        for value in (False, True):
            with self.subTest(wslLink=value):
                write_config(self.home, network="lan", bind="192.168.1.5", wslLink=value)
                config, warnings = load_network_config(self.home)
                self.assertEqual((config.wsl_link, config.network, warnings), (value, "lan", []))

    def test_an_invalid_type_turns_the_network_off_with_a_warning(self) -> None:
        for value in ("no", 0, 1, [], {}):
            with self.subTest(wslLink=value):
                write_config(self.home, network="lan", bind="192.168.1.5", wslLink=value)
                config, warnings = load_network_config(self.home)
                self.assertEqual(config.network, "off")
                self.assertEqual(len(warnings), 1)
                self.assertIn("network.wslLink must be true or false", warnings[0])
                self.assertIn("the network is off", warnings[0])


class WslCommandCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = temp_home(self)
        self.out: list[str] = []
        self.err: list[str] = []
        self.remote = False
        self.services = Services(
            home=self.home,
            out=self.out.append,
            err=self.err.append,
            env={},
            is_remote_origin=lambda _home: self.remote,
            start_wait_s=0.1,
            stop_wait_s=0.1,
        )

    def patch(self, target: object, name: str, value: Any) -> None:
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def on_wsl(self, host: wsl.Host | None = None, interop: bool = True, status: Any = None) -> None:
        self.patch(wsl, "is_wsl", lambda *a, **k: True)
        self.patch(wsl, "interop_enabled", lambda: interop)
        self.patch(wsl, "find_host", lambda *a, **k: host)
        self.patch(wsl, "guest_label", lambda *a, **k: "wsl-ubuntu")
        self.patch(link, "local_status", self.status_of(status))

    def on_windows(self, status: Any = None) -> None:
        self.patch(wsl, "is_wsl", lambda *a, **k: False)
        self.patch(net_cli, "_on_windows", lambda: True)
        self.patch(link, "local_status", self.status_of(status))

    def status_of(self, status: Any) -> Callable[[str], dict[str, Any]]:
        def local_status(_home: str) -> dict[str, Any]:
            if status is None:
                raise link.LinkError("the Agent Tabs server is not running on this machine")
            return dict(status)

        return local_status

    def run_net(self, *args: str) -> int:
        return net_main(list(args), self.services)

    def network_section(self) -> dict[str, Any]:
        with open(os.path.join(self.home, "config.json"), encoding="utf-8") as f:
            return json.load(f)["network"]


class WslToggleTest(WslCommandCase):
    def test_off_writes_the_setting_and_says_what_changes(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5")
        self.assertEqual(self.run_net("wsl", "off"), 0)
        self.assertIs(self.network_section()["wslLink"], False)
        self.assertEqual(self.network_section()["network"], "lan")
        self.assertEqual(len(self.out), 1)
        self.assertIn("The WSL link is off", self.out[0])

    def test_on_writes_the_setting(self) -> None:
        write_config(self.home, wslLink=False)
        self.assertEqual(self.run_net("wsl", "on"), 0)
        self.assertIs(self.network_section()["wslLink"], True)
        self.assertIn("The WSL link is on", self.out[0])

    def test_a_remote_session_cannot_change_it(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5")
        self.remote = True
        self.assertEqual(self.run_net("wsl", "off"), 1)
        self.assertNotIn("wslLink", self.network_section())
        self.assertEqual(self.out, [])
        self.assertEqual(len(self.err), 1)

    def test_a_remote_session_can_read_the_status(self) -> None:
        self.remote = True
        self.patch(wsl, "is_wsl", lambda *a, **k: False)
        self.assertEqual(self.run_net("wsl", "status"), 0)

    def test_an_unknown_action_is_a_usage_error(self) -> None:
        self.assertNotEqual(self.run_net("wsl", "sideways"), 0)
        self.assertFalse(os.path.exists(os.path.join(self.home, "config.json")))


class WslGuestStatusTest(WslCommandCase):
    def host(self, **changes: Any) -> wsl.Host:
        fields: dict[str, Any] = {
            "home": "/mnt/c/Users/me/.ide-agent-tabs",
            "home_windows": HOME_WINDOWS,
            "python": "/mnt/c/py/python.exe",
            "launcher": SCRIPT_WINDOWS,
            "version": "0.15.0",
            "network": "lan",
            "link": True,
        }
        fields.update(changes)
        return wsl.Host(**fields)

    def status_line(self) -> str:
        self.assertEqual(self.run_net("wsl", "status"), 0)
        self.assertEqual(len(self.out), 1)
        return self.out[0]

    def test_a_distribution_with_its_own_network_does_not_use_the_link(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5")
        self.on_wsl(self.host())
        self.assertIn("has its own network turned on", self.status_line())

    def test_a_guest_that_turned_the_link_off_says_so(self) -> None:
        write_config(self.home, wslLink=False)
        self.on_wsl(self.host())
        self.assertIn("wsl link: off", self.status_line())

    def test_missing_interop_is_reported(self) -> None:
        self.on_wsl(self.host(), interop=False)
        self.assertIn("interop is off", self.status_line())

    def test_a_missing_host_is_reported(self) -> None:
        self.on_wsl(None)
        self.assertIn("no Windows host found", self.status_line())

    def test_a_host_with_the_network_off_is_reported(self) -> None:
        self.on_wsl(self.host(network="off"))
        line = self.status_line()
        self.assertIn("network is off on the Windows host", line)
        self.assertIn(HOME_WINDOWS, line)

    def test_a_host_with_the_link_off_is_reported(self) -> None:
        self.on_wsl(self.host(link=False))
        self.assertIn("off on the Windows host", self.status_line())

    def test_a_guest_without_a_running_link_is_not_linked_yet(self) -> None:
        self.on_wsl(self.host(), status=None)
        line = self.status_line()
        self.assertIn("not linked yet", line)
        self.assertIn("host network: lan", line)

    def test_a_server_that_holds_no_guest_link_is_not_linked_yet(self) -> None:
        self.on_wsl(self.host(), status={"role": None})
        self.assertIn("not linked yet", self.status_line())

    def test_a_connected_guest_shows_the_label_and_host_version(self) -> None:
        self.on_wsl(self.host(network="tailscale"), status={"role": "guest", "connected": True, "hostVersion": "0.15.3"})
        line = self.status_line()
        self.assertIn("linked to the Windows host as wsl-ubuntu", line)
        self.assertIn("host network: tailscale", line)
        self.assertIn("host version 0.15.3", line)

    def test_a_disconnected_guest_shows_the_problem(self) -> None:
        self.on_wsl(self.host(), status={"role": "guest", "connected": False, "problem": "the relay did not start: boom"})
        self.assertIn("not linked: the relay did not start: boom", self.status_line())


class WslHostStatusTest(WslCommandCase):
    def test_a_host_with_the_link_off_says_so(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5", wslLink=False)
        self.on_windows()
        self.assertEqual(self.run_net("wsl", "status"), 0)
        self.assertIn("wsl link: off", self.out[0])

    def test_a_host_with_the_network_off_prints_no_guest_line(self) -> None:
        self.on_windows()
        self.assertEqual(self.run_net("wsl", "status"), 0)
        self.assertEqual(self.out, ["wsl link: not used on this platform"])

    def test_a_host_lists_the_linked_guests(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5")
        self.on_windows({"role": "host", "guests": ["wsl-debian", "wsl-ubuntu"]})
        self.assertEqual(self.run_net("wsl", "status"), 0)
        self.assertEqual(self.out, ["wsl guests: wsl-debian, wsl-ubuntu"])

    def test_a_host_with_no_guests_or_no_server_says_none(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5")
        for status in (None, {"role": "host", "guests": []}):
            with self.subTest(status=status):
                self.out.clear()
                self.on_windows(status)
                self.assertEqual(self.run_net("wsl", "status"), 0)
                self.assertEqual(self.out, ["wsl guests: none linked"])

    def test_the_status_is_the_default_action(self) -> None:
        write_config(self.home, network="lan", bind="192.168.1.5")
        self.on_windows({"role": "host", "guests": ["wsl-ubuntu"]})
        self.assertEqual(self.run_net("wsl"), 0)
        self.assertEqual(self.out, ["wsl guests: wsl-ubuntu"])

    def test_another_platform_prints_that_the_link_is_unused(self) -> None:
        self.patch(wsl, "is_wsl", lambda *a, **k: False)
        self.patch(net_cli, "_on_windows", lambda: False)
        self.assertEqual(self.run_net("wsl", "status"), 0)
        self.assertEqual(self.out, ["wsl link: not used on this platform"])


if __name__ == "__main__":
    unittest.main()
