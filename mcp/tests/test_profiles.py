from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any

from ide_agent_tabs.launch_plan import LaunchRequest, plan_launch
from ide_agent_tabs.profiles import (
    BUILTIN_PROFILES,
    CLAUDE_TAB_SETTINGS_FILE,
    CODEX_TAB_ARGS,
    AgentProfile,
    ConfigError,
    check_env,
    claude_tab_settings,
    find_profile,
    launch_of,
    read_terminal_settings,
    resolve_settings,
)
from ide_agent_tabs.request import validate_open
from support import temp_home

DIR = os.path.realpath(tempfile.gettempdir())


class ProfileTest(unittest.TestCase):
    def test_caller_env_wins_over_profile_env(self) -> None:
        profile = AgentProfile("p", "P", "p", env={"A": "profile", "B": "profile"})
        launch = launch_of(profile, None, [], {"A": "caller", "C": "caller"})
        self.assertEqual(launch.env, {"A": "caller", "B": "profile", "C": "caller"})

    def test_reserved_names_are_refused_in_env(self) -> None:
        for name in ("IDE_AGENT_TABS_ID", "ide_agent_tabs_agent", "JEDITERM_SOURCE", "JEDITERM_SOURCE_ARGS"):
            with self.subTest(name=name), self.assertRaisesRegex(ConfigError, name):
                check_env({name: "x"}, "env")
        for name in ("", " ", "A B", "A\tB", "A B"):
            with self.subTest(name=name), self.assertRaises(ConfigError):
                check_env({name: "x"}, "env")
        for env in ({"A": "x" * 30_001}, {"A": "a\0b"}, {f"V{i}": "" for i in range(65)}):
            with self.subTest(size=len(env)), self.assertRaises(ConfigError):
                check_env(env, "env")
        check_env({"CLAUDE_CODE_USE_BEDROCK": "1"}, "env")

    def test_the_local_codex_profiles_name_their_backend(self) -> None:
        local = [p for p in BUILTIN_PROFILES if p.name.startswith("codex-")]
        self.assertEqual(
            [(p.name, p.label, p.command, p.model_flag, p.prompt_flag) for p in local],
            [
                ("codex-lmstudio", "Codex - LM Studio", "codex", "-m", None),
                ("codex-ollama", "Codex - Ollama", "codex", "-m", None),
            ],
        )
        self.assertEqual(local[0].args, (*CODEX_TAB_ARGS, "--oss", "--local-provider", "lmstudio"))
        self.assertEqual(local[1].args, (*CODEX_TAB_ARGS, "--oss", "--local-provider", "ollama"))

    def test_codex_local_names_the_ollama_profile_unless_a_profile_has_that_name(self) -> None:
        found = find_profile(BUILTIN_PROFILES, "codex-local")
        self.assertEqual(found.name if found else None, "codex-ollama")
        self.assertIsNone(find_profile(BUILTIN_PROFILES, "codex-nothing"))
        custom = resolve_settings('{"codex-local": {"command": "old"}}', '{"defaultAgent": "codex-local"}')
        self.assertEqual((custom.default_agent.name, custom.default_agent.command), ("codex-local", "old"))
        builtin = resolve_settings(None, '{"defaultAgent": "codex-local"}')
        self.assertEqual(builtin.default_agent.name, "codex-ollama")

    def test_a_custom_profile_overrides_a_local_codex_profile_in_place(self) -> None:
        settings = resolve_settings('{"codex-lmstudio": {"label": "LM", "command": "codex", "args": ["--oss"]}}', None)
        names = [p.name for p in settings.profiles]
        self.assertEqual(names[-2:], ["codex-lmstudio", "codex-ollama"])
        self.assertEqual((settings.profiles[-2].label, settings.profiles[-2].args), ("LM", ("--oss",)))

    def test_a_model_for_a_profile_without_a_model_flag_is_an_error_never_ignored(self) -> None:
        base = LaunchRequest(args=[], env={}, launch_via="direct", ori=None, platform="linux")
        bare = AgentProfile("bare", "Bare", "bare")
        with self.assertRaisesRegex(ConfigError, "bare has no model option"):
            plan_launch(bare, base._replace(model="x"))
        claude = next(p for p in BUILTIN_PROFILES if p.name == "claude")
        with self.assertRaisesRegex(ValueError, "model"):
            plan_launch(claude, base._replace(model="two words"))


class ClaudeTabSettingsTest(unittest.TestCase):
    def test_a_claude_command_gets_the_settings_file_after_its_profile_args(self) -> None:
        base = LaunchRequest(args=[], env={}, launch_via="direct", ori=None, platform="linux", prompt="hi", claude_settings="/h/s.json")
        claude = next(p for p in BUILTIN_PROFILES if p.name == "claude")
        plan = plan_launch(claude, base._replace(model="opus", args=["--resume", "abc"]))
        self.assertEqual(plan.launch.args, ["--settings", "/h/s.json", "--model", "opus", "--resume", "abc"])
        bypass = claude._replace(args=("--permission-mode", "bypassPermissions"))
        self.assertEqual(plan_launch(bypass, base).launch.args, ["--permission-mode", "bypassPermissions", "--settings", "/h/s.json"])
        for command in ("/usr/local/bin/claude", r"C:\Users\a b\.local\bin\claude.exe", "CLAUDE.CMD"):
            with self.subTest(command=command):
                self.assertEqual(plan_launch(claude._replace(command=command), base).launch.args, ["--settings", "/h/s.json"])
        ori = plan_launch(claude, base._replace(launch_via="ori", ori={"agents": ["claude"]}))
        self.assertEqual((ori.via, ori.launch.args), ("ori", ["claude", "--settings", "/h/s.json"]))

    def test_other_agents_and_a_missing_settings_file_get_no_flag(self) -> None:
        base = LaunchRequest(args=[], env={}, launch_via="direct", ori=None, platform="linux", claude_settings="/h/s.json")
        claude = next(p for p in BUILTIN_PROFILES if p.name == "claude")
        for name in ("copilot", "pi"):
            profile = next(p for p in BUILTIN_PROFILES if p.name == name)
            self.assertNotIn("--settings", plan_launch(profile, base).launch.args, name)
        self.assertEqual(plan_launch(claude._replace(command="claude-wrapper"), base).launch.args, [])
        self.assertEqual(plan_launch(claude, base._replace(claude_settings=None)).launch.args, [])

    def tab_settings(self) -> tuple[str, dict[str, Any]]:
        home = temp_home(self)
        ours = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/py", "args": ["hook", "claude", "Stop"]}]}]}}
        path = os.path.join(home, "mcp", CLAUDE_TAB_SETTINGS_FILE)
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(ours, f)
        return path, ours

    def merged(self, args: list[str]) -> tuple[list[str], dict[str, Any]]:
        i = args.index("--settings")
        with open(args[i + 1], encoding="utf-8") as f:
            return args[:i] + args[i + 2 :], json.load(f)

    def test_the_agents_json_override_with_its_own_settings_file_gets_one_merged_file(self) -> None:
        settings, ours = self.tab_settings()
        work = temp_home(self)
        user = {
            "permissions": {"allow": ["Bash(git *)"]},
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}], "PreToolUse": [{"hooks": []}]},
        }
        with open(os.path.join(work, "mine.json"), "w", encoding="utf-8") as f:
            json.dump(user, f)
        claude = next(p for p in BUILTIN_PROFILES if p.name == "claude")
        override = claude._replace(args=("--permission-mode", "bypassPermissions", "--settings", os.path.join(work, "mine.json")))
        base = LaunchRequest(args=[], env={}, launch_via="direct", ori=None, platform="linux", prompt="hi", claude_settings=settings)
        args = plan_launch(override, base._replace(model="opus")).launch.args
        self.assertEqual(args.count("--settings"), 1)
        rest, merged = self.merged(args)
        self.assertEqual(rest, ["--permission-mode", "bypassPermissions", "--model", "opus"])
        self.assertEqual(merged["permissions"], user["permissions"])
        self.assertEqual(merged["hooks"]["Stop"], [*user["hooks"]["Stop"], *ours["hooks"]["Stop"]])
        self.assertEqual(merged["hooks"]["PreToolUse"], user["hooks"]["PreToolUse"])
        again = plan_launch(override, base._replace(model="opus")).launch.args
        self.assertEqual(again, args, "the same settings give the same file")
        relative = claude._replace(args=("--settings=mine.json",))
        rest, merged = self.merged(plan_launch(relative, base._replace(cwd=work)).launch.args)
        self.assertEqual((rest, merged["permissions"]), ([], user["permissions"]))

    def test_inline_json_in_the_request_merges_and_the_request_wins_over_the_profile(self) -> None:
        settings, ours = self.tab_settings()
        claude = next(p for p in BUILTIN_PROFILES if p.name == "claude")
        profile = claude._replace(args=("--settings", '{"model": "profile"}'))
        base = LaunchRequest(
            args=["--settings", '{"model": "request"}'], env={}, launch_via="direct", ori=None, platform="linux", claude_settings=settings
        )
        rest, merged = self.merged(plan_launch(profile, base).launch.args)
        self.assertEqual((rest, merged), ([], {"model": "request", "hooks": ours["hooks"]}))

    def test_settings_that_cannot_be_merged_stay_as_given(self) -> None:
        settings, _ = self.tab_settings()
        claude = next(p for p in BUILTIN_PROFILES if p.name == "claude")
        base = LaunchRequest(args=[], env={}, launch_via="direct", ori=None, platform="linux", claude_settings=settings)
        for value in ("/missing/x.json", "relative.json", "{not json", '{"hooks": []}', '{"hooks": {"Stop": {}}}', "[]"):
            with self.subTest(value=value):
                self.assertEqual(plan_launch(claude, base._replace(args=["--settings", value])).launch.args, ["--settings", value])

    def test_the_settings_path_needs_a_recorded_interpreter_and_the_file(self) -> None:
        home = temp_home(self)
        windows = sys.platform == "win32"
        settings = os.path.join(home, "mcp", CLAUDE_TAB_SETTINGS_FILE)
        os.makedirs(os.path.join(home, "mcp"))
        self.assertIsNone(claude_tab_settings(home, windows))
        with open(settings, "w", encoding="utf-8") as f:
            f.write("{}")
        self.assertIsNone(claude_tab_settings(home, windows))
        with open(os.path.join(home, "mcp", "python.json"), "w", encoding="utf-8") as f:
            json.dump({"python": sys.executable}, f)
        self.assertEqual(claude_tab_settings(home, windows), settings)
        os.remove(settings)
        self.assertIsNone(claude_tab_settings(home, windows))


class OpenRequestTest(unittest.TestCase):
    def test_open_requests_follow_the_ide_rules(self) -> None:
        ok = validate_open({"path": DIR, "prompt": "  ", "args": ["--yolo"], "env": {"A": "b"}, "agent": "codex"})
        self.assertEqual((ok.path, ok.agent, ok.args, ok.env, ok.prompt), (os.path.normpath(DIR), "codex", ["--yolo"], {"A": "b"}, None))
        self.assertEqual(validate_open({"path": DIR, "prompt": "hi"}).prompt, "hi")

        bad: list[dict[str, Any]] = [
            {"path": ""},
            {"path": "relative/dir"},
            {"path": os.path.join(DIR, "surely-absent-iat-dir")},
            {"path": DIR, "prompt": "x" * 30_001},
            {"path": DIR, "prompt": "a\0b"},
            {"path": DIR, "args": ["a"] * 65},
            {"path": DIR, "args": ["x" * 30_001]},
            {"path": DIR, "args": ["a\0"]},
            {"path": DIR, "env": {"IDE_AGENT_TABS_ID": "x"}},
            {"path": DIR, "agent": " "},
            {"path": DIR, "ide": ""},
            {"path": DIR, "focus": "yes"},
            {"path": DIR, "newWindow": "yes"},
            {"path": DIR, "newWindow": 1},
            {"path": DIR, "via": "teleport"},
        ]
        for given in bad:
            with self.subTest(given=str(given)[:80]), self.assertRaises(ConfigError):
                validate_open(given)

    def test_an_ori_agent_name_opens_its_base_agent_through_ori(self) -> None:
        for given in ({"path": DIR, "agent": "ori:claude"}, {"path": DIR, "agent": "ori:claude", "via": "ori"}):
            request = validate_open(given)
            self.assertEqual((request.agent, request.via), ("claude", "ori"))
        self.assertEqual(validate_open({"path": DIR, "agent": "claude"}).via, None)
        with self.assertRaisesRegex(ConfigError, '^agent ori:claude opens through Ori, so via must be "ori" or left out$'):
            validate_open({"path": DIR, "agent": "ori:claude", "via": "direct"})
        with self.assertRaisesRegex(ConfigError, "^agent ori: names no agent after ori:$"):
            validate_open({"path": DIR, "agent": "ori:"})

    def test_show_ori_agents_defaults_to_off_and_takes_only_a_boolean(self) -> None:
        self.assertFalse(read_terminal_settings({}, []).show_ori_agents)
        self.assertTrue(read_terminal_settings({"showOriAgents": True}, []).show_ori_agents)
        warnings: list[str] = []
        self.assertFalse(read_terminal_settings({"showOriAgents": "yes"}, warnings).show_ori_agents)
        self.assertEqual(warnings, ["Ignoring showOriAgents in config.json: it must be true or false"])

    def test_the_local_toggles_default_to_off_and_take_only_a_boolean(self) -> None:
        for key, field in (("showLmStudioAgents", "show_lmstudio_agents"), ("showOllamaAgents", "show_ollama_agents")):
            with self.subTest(key=key):
                self.assertFalse(getattr(read_terminal_settings({}, []), field))
                self.assertTrue(getattr(read_terminal_settings({key: True}, []), field))
                warnings: list[str] = []
                self.assertFalse(getattr(read_terminal_settings({key: "yes"}, warnings), field))
                self.assertEqual(warnings, [f"Ignoring {key} in config.json: it must be true or false"])

    def test_the_windows_terminal_profile_is_unset_by_default_and_takes_a_name_or_guid_without_unsafe_characters(self) -> None:
        self.assertIsNone(read_terminal_settings({}, []).windows_terminal_profile)
        for value in ("Ubuntu", "Ubuntu-22.04", "{2c4de342-38b7-51cf-b940-2309a097f518}"):
            with self.subTest(value=value):
                self.assertEqual(read_terminal_settings({"windowsTerminalProfile": value}, []).windows_terminal_profile, value)
        for quiet in ("", "   ", "auto"):
            warnings: list[str] = []
            self.assertIsNone(read_terminal_settings({"windowsTerminalProfile": quiet}, warnings).windows_terminal_profile)
            self.assertEqual(warnings, [])
        for bad in ("Ubuntu 22", "a;b", 'a"b', "a\nb", "-p", "x" * 81, 5, ["Ubuntu"]):
            with self.subTest(bad=bad):
                warnings = []
                self.assertIsNone(read_terminal_settings({"windowsTerminalProfile": bad}, warnings).windows_terminal_profile)
                self.assertEqual(len(warnings), 1)
                self.assertTrue(warnings[0].startswith("Ignoring windowsTerminalProfile in config.json: "))

    def test_start_ide_is_unset_by_default_and_takes_the_name_of_a_known_ide(self) -> None:
        self.assertIsNone(read_terminal_settings({}, []).start_ide)
        for value in ("antigravity", "vscode", "android-studio", "IntelliJ IDEA"):
            with self.subTest(value=value):
                warnings: list[str] = []
                self.assertEqual(read_terminal_settings({"startIde": value}, warnings).start_ide, value)
                self.assertEqual(warnings, [])

    def test_a_blank_or_auto_start_ide_means_unset_without_a_warning(self) -> None:
        for value in ("", "   ", "auto"):
            with self.subTest(value=value):
                warnings: list[str] = []
                self.assertIsNone(read_terminal_settings({"startIde": value}, warnings).start_ide)
                self.assertEqual(warnings, [])

    def test_an_unknown_or_non_string_start_ide_warns_and_stays_unset(self) -> None:
        for value in ("notepad", 5, True, ["vscode"], {"name": "vscode"}):
            with self.subTest(value=value):
                warnings: list[str] = []
                self.assertIsNone(read_terminal_settings({"startIde": value}, warnings).start_ide)
                self.assertEqual(warnings, ["Ignoring startIde in config.json: it must be an IDE name such as vscode, antigravity or idea"])

    def test_tab_host_is_unset_by_default_and_takes_a_terminal_driver_or_an_ide_name(self) -> None:
        self.assertIsNone(read_terminal_settings({}, []).tab_host)
        for value in (
            "windows-terminal",
            "ghostty",
            "iterm2",
            "kitty",
            "wezterm",
            "tmux",
            "rex",
            "vscode",
            "cursor",
            "antigravity",
            "idea",
        ):
            with self.subTest(value=value):
                warnings: list[str] = []
                self.assertEqual(read_terminal_settings({"tabHost": value}, warnings).tab_host, value)
                self.assertEqual(warnings, [])

    def test_a_blank_or_auto_tab_host_means_unset_without_a_warning(self) -> None:
        for value in ("", "   ", "auto"):
            with self.subTest(value=value):
                warnings: list[str] = []
                self.assertIsNone(read_terminal_settings({"tabHost": value}, warnings).tab_host)
                self.assertEqual(warnings, [])

    def test_an_unknown_or_non_string_tab_host_warns_and_stays_unset(self) -> None:
        for value in ("notepad", 5, True, ["rex"]):
            with self.subTest(value=value):
                warnings: list[str] = []
                self.assertIsNone(read_terminal_settings({"tabHost": value}, warnings).tab_host)
                self.assertEqual(len(warnings), 1)
                self.assertTrue(warnings[0].startswith("Ignoring tabHost in config.json: it must be "))
                self.assertIn("windows-terminal, ghostty, iterm2, kitty, wezterm, tmux, rex", warnings[0])

    def test_tab_routing_takes_fixed_and_warns_when_tab_host_is_unset(self) -> None:
        warnings: list[str] = []
        settings = read_terminal_settings({"tabRouting": "fixed", "tabHost": "rex"}, warnings)
        self.assertEqual((settings.tab_routing, settings.tab_host, warnings), ("fixed", "rex", []))
        for config in ({"tabRouting": "fixed"}, {"tabRouting": "fixed", "tabHost": "auto"}):
            with self.subTest(config=config):
                warnings = []
                self.assertEqual(read_terminal_settings(config, warnings).tab_routing, "fixed")
                self.assertEqual(
                    warnings, ['tabRouting is "fixed" in config.json but tabHost is not set; new tabs follow the project order']
                )

    def test_a_tab_host_with_a_project_tab_routing_is_kept_without_a_warning(self) -> None:
        warnings: list[str] = []
        settings = read_terminal_settings({"tabHost": "tmux"}, warnings)
        self.assertEqual((settings.tab_routing, settings.tab_host, warnings), ("project", "tmux", []))

    def test_focus_passes_through_only_when_the_caller_gives_it(self) -> None:
        self.assertIsNone(validate_open({"path": DIR}).focus)
        self.assertIs(validate_open({"path": DIR, "focus": True}).focus, True)
        self.assertIs(validate_open({"path": DIR, "focus": False}).focus, False)

    def test_new_window_is_false_unless_the_caller_passes_true(self) -> None:
        self.assertIs(validate_open({"path": DIR}).new_window, False)
        self.assertIs(validate_open({"path": DIR, "newWindow": False}).new_window, False)
        self.assertIs(validate_open({"path": DIR, "newWindow": True}).new_window, True)


if __name__ == "__main__":
    unittest.main()
