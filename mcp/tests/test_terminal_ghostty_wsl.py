from __future__ import annotations

import sys
import unittest
from typing import Any
from unittest import mock

from ide_agent_tabs.spec import LaunchSpec
from ide_agent_tabs.terminals import ghostty
from ide_agent_tabs.terminals.driver import OpenOptions, TerminalContext
from support import temp_home

SPEC = LaunchSpec("tab-1", "claude", "/work/app", "claude", [], {}, "hi")
WSL = {"WSL_DISTRO_NAME": "Ubuntu"}


class AdapterTest(unittest.TestCase):
    def adapter(self, env: dict[str, str], nvidia: bool = True, wsl: bool = True) -> dict[str, str]:
        with mock.patch.object(ghostty, "is_wsl", lambda *_a, **_k: wsl):
            return ghostty.wsl_adapter_env(env, lambda path: nvidia and path == ghostty.WSL_NVIDIA_LIBRARY)

    def test_wsl_with_an_nvidia_gpu_selects_it(self) -> None:
        self.assertEqual(self.adapter(WSL), {"MESA_D3D12_DEFAULT_ADAPTER_NAME": "NVIDIA"})

    def test_an_adapter_the_user_chose_is_kept(self) -> None:
        self.assertEqual(self.adapter({**WSL, "MESA_D3D12_DEFAULT_ADAPTER_NAME": "Intel"}), {})

    def test_nothing_is_set_without_an_nvidia_gpu_or_outside_wsl(self) -> None:
        self.assertEqual(self.adapter(WSL, nvidia=False), {})
        self.assertEqual(self.adapter({}, wsl=False), {})

    @unittest.skipUnless(sys.platform.startswith("linux"), "Ghostty starts as a process only on Linux")
    def test_the_started_ghostty_gets_the_adapter(self) -> None:
        home = temp_home(self)
        started: list[dict[str, str]] = []

        def start(_exe: str, _args: Any, env: dict[str, str], _settle: float) -> None:
            started.append(dict(env))

        ctx = TerminalContext(home, "/p", "", {"SHELL": "/bin/bash", **WSL})
        with (
            mock.patch.object(ghostty, "_find_on_linux", lambda _ctx: "/usr/bin/ghostty"),
            mock.patch.object(ghostty, "start_detached", start),
            mock.patch.object(ghostty, "write_new_private_file", lambda _f, _c: None),
            mock.patch.object(ghostty, "wsl_adapter_env", lambda _env: {"MESA_D3D12_DEFAULT_ADAPTER_NAME": "NVIDIA"}),
        ):
            ghostty.ghostty.open(ctx, SPEC, "Claude", OpenOptions())
        self.assertEqual(started[0]["MESA_D3D12_DEFAULT_ADAPTER_NAME"], "NVIDIA")
