from __future__ import annotations

import json
import os
import unittest
from typing import Any
from unittest import mock

from ide_agent_tabs import detection
from ide_agent_tabs.processes import RunResult
from ide_agent_tabs.terminals import rex
from ide_agent_tabs.terminals.driver import TerminalContext
from support import temp_home

EXE = "/usr/local/bin/rex"
REX_TERMINAL = {"id": "rex", "name": "Rex"}


def listing(*labels: object, home: dict[str, Any] | None = None, **entry: Any) -> str:
    hosts = [{"host": {"label": label, "endpoints": ["host.example"], **entry}, "from": "home", "held": False} for label in labels]
    return json.dumps({"home": home or {"label": "", "this_machine": True, "reached": True}, "hosts": hosts, "warnings": []})


class Hosts:
    def __init__(self, test: unittest.TestCase, answer: RunResult | Exception, found: str | None = EXE) -> None:
        self.home = temp_home(test)
        self.answer = answer
        self.calls: list[list[str]] = []
        patch = mock.patch.object(rex, "_find_rex", lambda _ctx: found)
        patch.start()
        test.addCleanup(patch.stop)
        wsl = mock.patch.object(rex, "is_wsl", lambda *_a, **_k: False)
        wsl.start()
        test.addCleanup(wsl.stop)

    def run(self, command: str, args: Any = (), **_options: Any) -> RunResult:
        self.calls.append([command, *args])
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def detect(self, terminals: list[dict[str, str]] | None = None) -> list[dict[str, str]]:
        env = {"PATH": "", "HOME": self.home}
        found = detection.detect(
            self.home,
            "linux",
            env,
            [REX_TERMINAL] if terminals is None else terminals,
            ori_runner=lambda _e, _a: RunResult(1, "", ""),
            rex_driver=rex.Rex(self.run),
        )
        return found["rexHosts"]


def ok(*labels: object, **kwargs: Any) -> RunResult:
    return RunResult(0, listing(*labels, **kwargs), "")


class RexHostsTest(unittest.TestCase):
    def test_each_listed_host_has_its_label_and_normalized_host_value(self) -> None:
        found = Hosts(self, ok("Office Pc", "Lab")).detect()
        self.assertEqual(found, [{"label": "Office Pc", "host": "office-pc"}, {"label": "Lab", "host": "lab"}])

    def test_the_command_is_rex_hosts_json_without_autostart_and_with_a_short_timeout(self) -> None:
        hosts = Hosts(self, ok("Office Pc"))
        hosts.detect()
        self.assertEqual(hosts.calls, [[EXE, "--autostart=false", "--timeout", "5s", "hosts", "--json"]])

    def test_a_host_marked_as_this_machine_is_left_out(self) -> None:
        text = json.dumps(
            {
                "home": {"label": "", "this_machine": True},
                "hosts": [
                    {"host": {"label": "Office Pc"}},
                    {"host": {"label": "Desk", "this_machine": True}},
                    {"host": {"label": "Laptop"}, "this_machine": True},
                ],
            }
        )
        self.assertEqual(Hosts(self, RunResult(0, text, "")).detect(), [{"label": "Office Pc", "host": "office-pc"}])

    def test_a_missing_rex_gives_an_empty_list_and_runs_nothing(self) -> None:
        hosts = Hosts(self, ok("Office Pc"), found=None)
        self.assertEqual(hosts.detect(), [])
        self.assertEqual(hosts.calls, [])

    def test_no_rex_terminal_gives_an_empty_list_and_runs_nothing(self) -> None:
        hosts = Hosts(self, ok("Office Pc"))
        self.assertEqual(hosts.detect([]), [])
        self.assertEqual(hosts.calls, [])

    def test_a_timeout_gives_an_empty_list(self) -> None:
        self.assertEqual(Hosts(self, TimeoutError("rex did not finish")).detect(), [])

    def test_a_failed_command_gives_an_empty_list(self) -> None:
        self.assertEqual(Hosts(self, RunResult(1, listing("Office Pc"), "no server")).detect(), [])
        self.assertEqual(Hosts(self, OSError("no such file")).detect(), [])

    def test_malformed_output_gives_an_empty_list(self) -> None:
        for text in ("", "not json", "[]", "null", '{"hosts": "Office Pc"}', '{"hosts": {"label": "Office Pc"}}', '{"home": {}}'):
            with self.subTest(text=text):
                self.assertEqual(Hosts(self, RunResult(0, text, "")).detect(), [])

    def test_an_entry_with_a_missing_or_wrong_field_is_skipped_and_the_rest_are_kept(self) -> None:
        text = json.dumps(
            {"hosts": ["Office Pc", None, {}, {"host": "Office Pc"}, {"host": {}}, {"host": {"label": 7}}, {"host": {"label": "Lab"}}]}
        )
        self.assertEqual(Hosts(self, RunResult(0, text, "")).detect(), [{"label": "Lab", "host": "lab"}])

    def test_unknown_keys_are_ignored(self) -> None:
        found = Hosts(self, ok("Office Pc", future={"a": 1})).detect()
        self.assertEqual(found, [{"label": "Office Pc", "host": "office-pc"}])

    def test_labels_that_do_not_normalize_to_a_valid_host_are_skipped(self) -> None:
        found = Hosts(self, ok("!!!", "", "Bad\u0007Label", "x" * 33, "Office Pc")).detect()
        self.assertEqual(found, [{"label": "Office Pc", "host": "office-pc"}])

    def test_the_first_of_two_labels_that_normalize_alike_wins(self) -> None:
        found = Hosts(self, ok("Office Pc", "office_pc", "Lab", "OFFICE-PC")).detect()
        self.assertEqual(found, [{"label": "Office Pc", "host": "office-pc"}, {"label": "Lab", "host": "lab"}])

    def test_a_written_detection_file_carries_the_hosts_and_reads_back(self) -> None:
        hosts = Hosts(self, ok("Office Pc"))
        env = {"PATH": "", "HOME": hosts.home}
        found = detection.detect(
            hosts.home, "linux", env, [REX_TERMINAL], ori_runner=lambda _e, _a: RunResult(1, "", ""), rex_driver=rex.Rex(hosts.run)
        )
        detection.write_detection(hosts.home, found)
        with open(os.path.join(hosts.home, "detected.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["rexHosts"], [{"label": "Office Pc", "host": "office-pc"}])
        read = detection.read_detection(hosts.home)
        self.assertIsNotNone(read)
        assert read is not None
        self.assertEqual(read["rexHosts"], [{"label": "Office Pc", "host": "office-pc"}])

    def test_a_file_from_an_older_server_without_the_key_still_reads(self) -> None:
        home = temp_home(self)
        old = {"version": 1, "detectedAt": "2026-01-01T00:00:00.000Z", "platform": "linux", "terminals": [], "shells": []}
        with open(os.path.join(home, "detected.json"), "w", encoding="utf-8") as f:
            json.dump(old, f)
        read = detection.read_detection(home)
        self.assertIsNotNone(read)
        assert read is not None
        self.assertNotIn("rexHosts", read)

    def test_the_driver_reports_none_for_a_missing_rex_and_a_list_otherwise(self) -> None:
        ctx = TerminalContext("/h", "/p", "", {})
        self.assertIsNone(rex.Rex(Hosts(self, ok(), found=None).run).hosts(ctx))
        self.assertEqual(rex.Rex(Hosts(self, ok("Office Pc")).run).hosts(ctx), [rex.RexHost("Office Pc", "office-pc")])


if __name__ == "__main__":
    unittest.main()
