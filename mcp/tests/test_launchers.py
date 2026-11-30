from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest
from typing import Any

from ide_agent_tabs.profiles import AgentProfile, launch_of
from ide_agent_tabs.spec import launch_spec, posix_spec, power_shell_spec
from ide_agent_tabs.terminals.shell import LoginShell, argv_mode_command, surface_argv
from support import ROOT, temp_home

LAUNCH_DIR = os.path.join(ROOT, "claude-plugin", "dist", "launch")
WINDOWS = sys.platform == "win32"
LINUX = sys.platform == "linux"

PROBE = """import json, os, sys
with open(os.environ["PROBE_OUT"], "w", encoding="utf-8") as f:
    json.dump({
        "args": sys.argv[1:],
        "cwd": os.getcwd(),
        "id": os.environ.get("IDE_AGENT_TABS_ID"),
        "agent": os.environ.get("IDE_AGENT_TABS_AGENT"),
        "spec": os.environ.get("IDE_AGENT_TABS_SPEC"),
        "extra": os.environ.get("IAT_EXTRA"),
    }, f)
"""

PROMPT = "Say \"hi\" & run $(whoami); `tick` 'quote' --flag é ✓ 🙂 2024-01-01T00:00:00\nsecond line"
CALLER_ARGS = [
    "--plugin-dir",
    "C:\\Program Files\\a b",
    "say \"hi\" $(whoami) `t` 'q'",
    "é ✓",
    "2026-09-26",
    "",
    "C:\\dir with space\\",
    'x\\"y z',
    '{"a": 1}',
]
EXTRA = "value with spaces & $(x)"


def on_path(name: str) -> str | None:
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(folder.strip('"'), name)
        if folder.strip() and os.path.isfile(candidate):
            return candidate
    return None


def find_bash() -> str | None:
    if not WINDOWS:
        return "/bin/bash" if os.path.exists("/bin/bash") else None
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(folder.strip('"'), "bash.exe")
        # System32 and WindowsApps hold the WSL bash, which can't run a Windows Python.
        if folder.strip() and os.path.isfile(candidate) and not re.search(r"System32|WindowsApps", candidate, re.IGNORECASE):
            return candidate
    return None


BASH_ENV = {**os.environ, "MSYS_NO_PATHCONV": "1", "MSYS2_ARG_CONV_EXCL": "*"}


class LauncherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work = temp_home(self, "iat launch ")
        self.probe = os.path.join(self.work, "probe.py")
        with open(self.probe, "w", encoding="utf-8") as f:
            f.write(PROBE)
        self.profile = AgentProfile("probe", "Probe", sys.executable, ("-I", "-S", self.probe), "--prompt")

    def launch(self, out: str, with_prompt: bool) -> Any:
        return launch_of(self.profile, PROMPT if with_prompt else None, CALLER_ARGS, {"PROBE_OUT": out, "IAT_EXTRA": EXTRA})

    def expected(self, with_prompt: bool) -> dict[str, Any]:
        return {
            "args": [*CALLER_ARGS, *(["--prompt", PROMPT] if with_prompt else [])],
            "id": "tab-1",
            "agent": "probe",
            "spec": None,
            "extra": EXTRA,
        }

    def read_probe(self, out: str) -> dict[str, Any]:
        with open(out, encoding="utf-8") as f:
            got: dict[str, Any] = json.load(f)
        return got

    def run_power_shell(self, shell: str) -> None:
        exe = on_path(shell) if WINDOWS else None
        if exe is None:
            self.skipTest(f"{shell} not found")
        for with_prompt in (True, False):
            with self.subTest(with_prompt=with_prompt):
                out = os.path.join(self.work, f"ps-{shell}-{with_prompt}.json")
                spec_file = os.path.join(self.work, f"ps-{shell}-{with_prompt}.spec.json")
                pid_file = os.path.join(self.work, f"ps-{shell}-{with_prompt}.pid")
                with open(spec_file, "w", encoding="utf-8") as f:
                    f.write(power_shell_spec(launch_spec("tab-1", self.work, self.launch(out, with_prompt), pid_file)))
                launcher = os.path.join(LAUNCH_DIR, "agent-launch.ps1")
                result = subprocess.run(
                    [exe, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", launcher, spec_file],
                    capture_output=True,
                    check=False,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                    stdin=subprocess.DEVNULL,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                got = self.read_probe(out)
                self.assertEqual(os.path.normcase(os.path.realpath(got.pop("cwd"))), os.path.normcase(os.path.realpath(self.work)))
                self.assertEqual(got, self.expected(with_prompt))
                self.assertFalse(os.path.exists(spec_file), "the launcher deletes its spec")
                with open(pid_file, encoding="utf-8") as f:
                    self.assertRegex(f.read(), r"\A\d+\Z")

    def test_the_power_shell_launcher_passes_the_prompt_and_args_intact_in_pwsh(self) -> None:
        self.run_power_shell("pwsh.exe")

    def test_the_power_shell_launcher_passes_the_prompt_and_args_intact_in_windows_power_shell(self) -> None:
        self.run_power_shell("powershell.exe")

    def run_batch_agent(self, shell: str) -> None:
        exe = on_path(shell) if WINDOWS else None
        if exe is None:
            self.skipTest(f"{shell} not found")
        batch = os.path.join(self.work, "fake agent.cmd")
        with open(batch, "w", encoding="utf-8") as f:
            f.write(f'@echo off\r\n"{sys.executable}" -I -S "{self.probe}" %*\r\n')
        profile = AgentProfile("probe", "Probe", batch, (), "--prompt")
        # A line break cannot cross cmd.exe, so the launcher turns it into a space.
        prompt = 'he said "hi & echo x>canary-prompt & rem \nsecond line'
        args = [
            "a&echo x>canary-amp",
            "x|y",
            '"quoted & amp"',
            "100%PATH%",
            "%",
            "^caret",
            "a<b>c",
            "trailing\\",
            "",
            'q\\"uote & echo x>canary-quote',
            "!x!",
            "(a),b;c=d",
        ]
        out = os.path.join(self.work, f"batch-{shell}.json")
        spec_file = os.path.join(self.work, f"batch-{shell}.spec.json")
        pid_file = os.path.join(self.work, f"batch-{shell}.pid")
        with open(spec_file, "w", encoding="utf-8") as f:
            f.write(power_shell_spec(launch_spec("tab-1", self.work, launch_of(profile, prompt, args, {"PROBE_OUT": out}), pid_file)))
        launcher = os.path.join(LAUNCH_DIR, "agent-launch.ps1")
        result = subprocess.run(
            [exe, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", launcher, spec_file],
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([name for name in os.listdir(self.work) if name.startswith("canary")], [], "no argument ran as a command")
        self.assertEqual(self.read_probe(out)["args"], [*args, "--prompt", prompt.replace("\n", " ")])

    def test_a_batch_agent_gets_hostile_args_intact_and_runs_nothing_else_in_pwsh(self) -> None:
        self.run_batch_agent("pwsh.exe")

    def test_a_batch_agent_gets_hostile_args_intact_and_runs_nothing_else_in_windows_power_shell(self) -> None:
        self.run_batch_agent("powershell.exe")

    def test_the_posix_launcher_passes_the_prompt_and_args_intact(self) -> None:
        bash = find_bash()
        if bash is None:
            self.skipTest("no bash found")
        for with_prompt in (True, False):
            with self.subTest(with_prompt=with_prompt):
                out = os.path.join(self.work, f"sh-{with_prompt}.json")
                spec_file = os.path.join(self.work, f"sh-{with_prompt}.spec")
                with open(spec_file, "wb") as f:
                    f.write(posix_spec(launch_spec("tab-1", self.work, self.launch(out, with_prompt))))
                env = {**BASH_ENV, "IDE_AGENT_TABS_LAUNCHER": os.path.join(LAUNCH_DIR, "agent-launch.sh"), "IDE_AGENT_TABS_SPEC": spec_file}
                result = subprocess.run(
                    [bash, "--noprofile", "--norc", "-c", '. "$IDE_AGENT_TABS_LAUNCHER"'],
                    env=env,
                    capture_output=True,
                    check=False,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                    stdin=subprocess.DEVNULL,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                got = self.read_probe(out)
                got.pop("cwd")
                self.assertEqual(got, self.expected(with_prompt))
                self.assertFalse(os.path.exists(spec_file), "the launcher deletes its spec")

    def test_the_posix_launcher_runs_in_argv_mode_and_writes_its_shell_pid(self) -> None:
        bash = find_bash()
        if bash is None:
            self.skipTest("no bash found")
        out = os.path.join(self.work, "argv.json")
        spec_file = os.path.join(self.work, "argv.spec")
        pid_file = os.path.join(self.work, "argv.pid")
        with open(spec_file, "wb") as f:
            f.write(posix_spec(launch_spec("tab-1", self.work, self.launch(out, True), pid_file)))
        command = argv_mode_command(LoginShell("/bin/bash", "posix"), os.path.join(LAUNCH_DIR, "agent-launch.sh"), spec_file)
        script, positional = command[4], command[5:]
        once = re.sub(r"; exec .*\Z", lambda _: '; printf %s "$$"', script)
        result = subprocess.run(
            [bash, "--noprofile", "--norc", "-c", once, *positional],
            env=BASH_ENV,
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        got = self.read_probe(out)
        got.pop("cwd")
        self.assertEqual(got, self.expected(True))
        self.assertFalse(os.path.exists(spec_file), "the launcher deletes its spec")
        with open(pid_file, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), result.stdout)

    @unittest.skipUnless(LINUX, "the WSL wrapper runs only inside a Linux distribution")
    def test_the_wsl_wrapper_starts_the_posix_launcher_and_writes_its_shell_pid(self) -> None:
        bash = find_bash()
        if bash is None:
            self.skipTest("no bash found")
        out = os.path.join(self.work, "wsl.json")
        spec_file = os.path.join(self.work, "wsl.spec")
        pid_file = os.path.join(self.work, "wsl.pid")
        with open(spec_file, "wb") as f:
            f.write(posix_spec(launch_spec("tab-1", self.work, self.launch(out, True), pid_file)))
        result = subprocess.run(
            ["/bin/sh", os.path.join(LAUNCH_DIR, "agent-launch.wsl"), bash, os.path.join(LAUNCH_DIR, "agent-launch.sh"), spec_file],
            env={**os.environ, "HOME": self.work},
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        got = self.read_probe(out)
        got.pop("cwd")
        self.assertEqual(got, self.expected(True))
        self.assertFalse(os.path.exists(spec_file), "the launcher deletes its spec")
        with open(pid_file, encoding="utf-8") as f:
            self.assertRegex(f.read(), r"\A\d+\n\Z")


RECORDER = """#!/bin/sh
{ printf '%s\\n' "$IDE_AGENT_TABS_LAUNCHER" "$IDE_AGENT_TABS_SPEC"; for a in "$@"; do printf 'arg:%s\\n' "$a"; done; } > "$RECORD_OUT"
"""

STAND_IN_LAUNCHER = """printf '%s\\n%s\\n' "$IDE_AGENT_TABS_LAUNCHER" "$IDE_AGENT_TABS_SPEC" > "$RECORD_OUT"
"""


@unittest.skipIf(WINDOWS or not os.path.exists("/bin/sh"), "the WSL wrapper runs under a POSIX sh")
class WslWrapperTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work = temp_home(self, "iatwsl")
        self.wrapper = os.path.join(LAUNCH_DIR, "agent-launch.wsl")
        self.out = os.path.join(self.work, "out.txt")
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": self.work, "RECORD_OUT": self.out}

    def fake_shell(self, name: str) -> str:
        folder = os.path.join(self.work, name + "-dir")
        os.mkdir(folder)
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(RECORDER)
        os.chmod(path, 0o755)
        return path

    def run_wrapper(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", self.wrapper, *args],
            env=self.env,
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            stdin=subprocess.DEVNULL,
        )

    def lines(self) -> list[str]:
        with open(self.out, encoding="utf-8") as f:
            return f.read().splitlines()

    def test_it_runs_the_login_shell_with_the_surface_argv_and_the_launcher_and_spec_in_the_environment(self) -> None:
        launcher, spec = os.path.join(self.work, "agent-launch.sh"), os.path.join(self.work, "t.spec")
        for name, kind in (("bash", "posix"), ("zsh", "posix"), ("fish", "fish")):
            with self.subTest(shell=name):
                shell = self.fake_shell(name)
                result = self.run_wrapper(shell, launcher, spec)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = [f"arg:{a}" for a in surface_argv(LoginShell(shell, kind))[1:]]
                self.assertEqual(self.lines(), [launcher, spec, *expected])

    @unittest.skipUnless(LINUX, "the WSL wrapper runs only inside a Linux distribution")
    def test_it_sources_the_launcher_in_a_real_login_shell(self) -> None:
        bash = find_bash()
        if bash is None:
            self.skipTest("no bash found")
        launcher = os.path.join(self.work, "stand-in.sh")
        with open(launcher, "w", encoding="utf-8") as f:
            f.write(STAND_IN_LAUNCHER)
        spec = os.path.join(self.work, "t.spec")
        result = self.run_wrapper(bash, launcher, spec)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lines(), [launcher, spec])

    def test_it_refuses_a_shell_path_that_is_not_absolute_or_holds_other_characters(self) -> None:
        for shell in ("", "bash", "/bin/ba sh", "/bin/bash;id", "/bin/$(id)", "/bin/ba'sh", '/bin/ba"sh'):
            with self.subTest(shell=shell):
                result = self.run_wrapper(shell, "/l.sh", "/t.spec")
                self.assertEqual(result.returncode, 1)
                self.assertIn("unsafe shell path", result.stderr)
        self.assertFalse(os.path.exists(self.out))

    def test_it_refuses_a_missing_launcher_or_spec(self) -> None:
        shell = self.fake_shell("bash")
        for args in ((shell,), (shell, "/l.sh"), (shell, "", "/t.spec")):
            with self.subTest(args=args):
                self.assertEqual(self.run_wrapper(*args).returncode, 1)
        self.assertFalse(os.path.exists(self.out))


if __name__ == "__main__":
    unittest.main()
