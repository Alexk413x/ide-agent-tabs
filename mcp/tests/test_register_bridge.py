from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

from config_support import calls, read_json, read_text, write
from ide_agent_tabs import sync
from ide_agent_tabs.agent_config import PYTHON_FLAGS
from ide_agent_tabs.copilot_config import server_entry
from ide_agent_tabs.register import (
    AGENTS,
    RegisterContext,
    agent_status,
    agy_argv,
    bridge_argv,
    entry_signature,
    goose_entry,
    grok_table,
    hermes_entry,
    opencode_entry,
    pi_entry,
    qwen_entry,
    refresh_registrations,
    register_agents,
    server_argv,
    unregister_agents,
)
from ide_agent_tabs.server_copy import bridge_copy_path, write_port
from ide_agent_tabs.sync import read_sync_state, sync_hook
from test_register import Setup
from test_sync import Home

WINDOWS = sys.platform == "win32"
CODEX_REGISTERS = not WINDOWS


def registrable(s: Setup) -> list[str]:
    return [a for a in AGENTS if CODEX_REGISTERS or a != "codex"]


def stored_command(s: Setup, agent: str) -> list[str]:
    if agent == "codex":
        servers = read_json(os.path.join(s.env["CODEX_HOME"], "fake-mcp.json"))["ide-agent-tabs"]
        return [servers["command"], *servers["args"]]
    if agent in ("hermes", "goose", "grok"):
        return [read_text(s.file(agent))]
    entry = read_json(s.file(agent))
    entry = entry["mcp"] if agent == "opencode" else entry["mcpServers"]
    entry = entry["ide-agent-tabs"]
    return entry["command"] if isinstance(entry["command"], list) else [entry["command"], *entry["args"]]


class BridgeArguments(unittest.TestCase):
    def test_the_bridge_entry_runs_the_copy_with_the_port_the_home_and_the_agent(self) -> None:
        s = Setup(self)
        os.makedirs(s.ctx.home)
        write_port(s.ctx.home, 47912)
        python = s.ctx.python.replace("\\", "/") if WINDOWS else s.ctx.python
        stub = bridge_copy_path(s.ctx.home, s.ctx.platform)
        home = s.ctx.home.replace("\\", "/") if WINDOWS else s.ctx.home
        for agent in AGENTS:
            expected = [python, *PYTHON_FLAGS, stub, "--port", "47912", "--home", home, "--agent", agent, "--fallback", "stdio"]
            if agent == "copilot":
                expected += ["--cwd-from", "IDE_AGENT_TABS_CWD"]
            if agent == "codex":
                expected += ["--owner", "self"]
            self.assertEqual(bridge_argv(s.ctx, agent), expected, agent)

    def test_the_port_falls_back_to_the_plugin_option_and_then_the_default(self) -> None:
        s = Setup(self)

        def port(ctx: RegisterContext) -> str:
            argv = bridge_argv(ctx, "pi")
            return argv[argv.index("--port") + 1]

        self.assertEqual(port(s.ctx), "47828")
        optioned = s.ctx._replace(env={**s.env, "CLAUDE_PLUGIN_OPTION_SERVER_PORT": "47999"})
        self.assertEqual(port(optioned), "47999")
        os.makedirs(s.ctx.home)
        write_port(s.ctx.home, 47912)
        self.assertEqual(port(optioned), "47912")


class BridgeRegistration(unittest.TestCase):
    def test_every_agent_registers_the_bridge_in_its_own_format_by_default(self) -> None:
        s = Setup(self)
        names = registrable(s)
        report = register_agents(s.ctx, names)
        self.assertEqual(report["errors"], [])
        self.assertTrue(os.path.isfile(bridge_copy_path(s.ctx.home, s.ctx.platform)))
        for a in report["agents"]:
            self.assertTrue(a["ok"] and a["registered"] and a["stable"], a)
            self.assertEqual(a["path"], bridge_copy_path(s.ctx.home, s.ctx.platform), a["agent"])
        argv = {agent: bridge_argv(s.ctx, agent) for agent in names}
        copilot_entry = read_json(s.file("copilot"))["mcpServers"]["ide-agent-tabs"]
        self.assertEqual(copilot_entry, server_entry(argv["copilot"], s.ctx.home, True))
        self.assertEqual(
            copilot_entry["env"],
            {
                "IDE_AGENT_TABS_ID": "${IDE_AGENT_TABS_ID}",
                "IDE_AGENT_TABS_AGENT": "${IDE_AGENT_TABS_AGENT}",
                "IDE_AGENT_TABS_CWD": "${IDE_AGENT_TABS_CWD}",
                "IDE_AGENT_TABS_HOME": s.ctx.home,
            },
        )
        agy = agy_argv(argv["agy"], s.ctx.platform)
        self.assertEqual(read_json(s.file("agy"))["mcpServers"]["ide-agent-tabs"], {"command": agy[0], "args": agy[1:]})
        self.assertEqual(read_json(s.file("opencode"))["mcp"]["ide-agent-tabs"], opencode_entry(argv["opencode"]))
        self.assertEqual(read_json(s.file("pi"))["mcpServers"]["ide-agent-tabs"], pi_entry(argv["pi"]))
        self.assertEqual(read_json(s.file("qwen"))["mcpServers"]["ide-agent-tabs"], qwen_entry(argv["qwen"]))
        self.assertEqual(read_text(s.file("grok")), "\n".join(grok_table(argv["grok"])) + "\n")
        hermes = read_text(s.file("hermes"))
        self.assertIn(f"    command: {argv['hermes'][0]}\n", hermes)
        self.assertIn(hermes_entry(argv["hermes"])["args"][3], hermes)
        goose = read_text(s.file("goose"))
        self.assertIn(f"    cmd: {goose_entry(argv['goose'])['cmd']}\n", goose)
        self.assertIn("      - --agent\n      - goose\n      - --fallback\n      - stdio\n", goose)
        if CODEX_REGISTERS:
            self.assertEqual(stored_command(s, "codex"), argv["codex"])
            self.assertEqual(argv["codex"][argv["codex"].index("--agent") + 1], "codex")
            self.assertNotIn("--tab", argv["codex"])

    def test_the_http_setting_registers_the_standalone_server_and_a_later_register_switches_the_form(self) -> None:
        s = Setup(self, transport="http")
        names = registrable(s)
        self.assertEqual(register_agents(s.ctx, names)["errors"], [])
        for agent in ("pi", "opencode", "agy"):
            self.assertNotIn("bridge.py", " ".join(stored_command(s, agent)), agent)
        self.assertEqual(stored_command(s, "pi"), server_argv(s.ctx))
        s.set_transport("pipe")
        before = agent_status(s.ctx, "pi")
        self.assertTrue(before["registered"] and not before["stable"])
        self.assertEqual(register_agents(s.ctx, names)["errors"], [])
        for agent in names:
            self.assertTrue(agent_status(s.ctx, agent)["stable"], agent)
        self.assertEqual(stored_command(s, "pi"), bridge_argv(s.ctx, "pi"))
        s.set_transport("http")
        self.assertEqual(register_agents(s.ctx, names)["errors"], [])
        self.assertEqual(stored_command(s, "pi"), server_argv(s.ctx))
        self.assertEqual(read_json(s.file("copilot"))["mcpServers"]["ide-agent-tabs"], server_entry(server_argv(s.ctx), s.ctx.home))

    def test_a_changed_port_makes_the_entry_unstable_until_it_is_registered_again(self) -> None:
        s = Setup(self, installed=("pi",))
        self.assertEqual(register_agents(s.ctx, ["pi"])["errors"], [])
        self.assertTrue(agent_status(s.ctx, "pi")["stable"])
        write_port(s.ctx.home, 47912)
        self.assertFalse(agent_status(s.ctx, "pi")["stable"])
        self.assertEqual(refresh_registrations(s.ctx), (["pi"], []))
        self.assertIn("47912", stored_command(s, "pi"))
        self.assertEqual(refresh_registrations(s.ctx), ([], []))

    def test_unregister_removes_the_bridge_entry_and_the_standalone_entry(self) -> None:
        s = Setup(self)
        names = registrable(s)
        register_agents(s.ctx, names)
        removed = unregister_agents(s.ctx, names)
        self.assertEqual(removed["errors"], [])
        self.assertTrue(all(a["ok"] and not a["registered"] for a in removed["agents"]))
        s.set_transport("http")
        register_agents(s.ctx, names)
        s.set_transport("pipe")
        removed = unregister_agents(s.ctx, names)
        self.assertEqual(removed["errors"], [])
        self.assertTrue(all(a["ok"] and not a["registered"] for a in removed["agents"]))
        for agent in names:
            self.assertNotIn("ide-agent-tabs", read_text(s.file(agent)) if os.path.exists(s.file(agent)) else "", agent)
        if CODEX_REGISTERS:
            self.assertEqual([c["args"][:2] for c in calls(s.bin) if c["args"][1] == "remove"], [["mcp", "remove"]] * 2)


class BridgeMigration(unittest.TestCase):
    def test_a_refresh_moves_an_entry_that_runs_the_standalone_server_to_the_bridge(self) -> None:
        s = Setup(self, transport="http")
        names = [a for a in registrable(s) if a != "codex"]
        self.assertEqual(register_agents(s.ctx, names)["errors"], [])
        self.assertEqual(refresh_registrations(s.ctx), ([], []), "the standalone form is current while the setting is http")
        s.set_transport("pipe")
        refreshed, errors = refresh_registrations(s.ctx)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(refreshed), sorted(names))
        for agent in names:
            self.assertTrue(agent_status(s.ctx, agent)["stable"], agent)
        self.assertEqual(refresh_registrations(s.ctx), ([], []))

    def test_an_entry_that_runs_another_server_stays_as_it_is(self) -> None:
        s = Setup(self, installed=("pi",))
        text = json.dumps({"mcpServers": {"ide-agent-tabs": {"command": "uvx", "args": ["someone-else"]}}}, indent=2)
        write(s.file("pi"), text)
        register_agents(s.ctx, [])
        self.assertEqual(refresh_registrations(s.ctx), ([], []))
        self.assertEqual(read_text(s.file("pi")), text)

    # The editor search also looks in /Applications, so a real VS Code there would be run.
    @mock.patch.object(sync, "find_editor_clis", new=lambda *_: [])  # pyright: ignore[reportUnknownLambdaType]
    def test_the_sync_hook_rewrites_entries_when_the_transport_changes_and_then_stays_quiet(self) -> None:
        h = Home(self)
        s = Setup(self, installed=("pi",), transport="http")
        ctx = s.ctx
        write(os.path.join(ctx.home, "config.json"), json.dumps({"sharedTransport": "http"}))
        self.assertEqual(register_agents(ctx, ["pi"])["errors"], [])
        self.assertEqual(entry_signature(ctx), "stdio")
        self.assertIsNone(sync_hook(ctx, h.bundle))
        state = read_sync_state(ctx.home)
        assert state is not None
        self.assertEqual(state["entries"], "stdio")
        self.assertEqual(stored_command(s, "pi"), server_argv(ctx))
        s.set_transport("pipe")
        self.assertIsNone(sync_hook(ctx, h.bundle))
        self.assertEqual(stored_command(s, "pi"), bridge_argv(ctx, "pi"))
        state = read_sync_state(ctx.home)
        assert state is not None
        self.assertEqual(state["entries"], "bridge:47828")
        before = read_text(os.path.join(ctx.home, "synced.json"))
        self.assertIsNone(sync_hook(ctx, h.bundle))
        self.assertEqual(read_text(os.path.join(ctx.home, "synced.json")), before)


if __name__ == "__main__":
    unittest.main()
