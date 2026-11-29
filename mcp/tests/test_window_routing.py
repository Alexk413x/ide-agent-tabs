from __future__ import annotations

import math
import os
import unittest
from typing import Any, ClassVar

from ide_agent_tabs.service import ToolError, focused_at_of
from support import settled
from test_ide_launch import CODE, STUDIO, Setup, later

VS_CODE = "Visual Studio Code"
NAME = "VS Code"
CALLER = "caller-tab"


def vscode_registers_later(holder: dict[str, Setup]) -> Any:
    return lambda folder: later(0.02, lambda: holder["t"].add_ide("code-new", VS_CODE, [folder]))


class FocusedAtTest(unittest.TestCase):
    def test_a_finite_non_negative_number_is_kept_and_anything_else_is_zero(self) -> None:
        self.assertEqual(focused_at_of({"focusedAt": 1700000000123}), 1700000000123.0)
        self.assertEqual(focused_at_of({"focusedAt": 12.5}), 12.5)
        self.assertEqual(focused_at_of({"focusedAt": 0}), 0.0)
        for bad in (-1, -0.5, "5", None, True, False, [], {}, math.nan, math.inf, -math.inf):
            with self.subTest(value=bad):
                self.assertEqual(focused_at_of({"focusedAt": bad}), 0.0)
        self.assertEqual(focused_at_of({}), 0.0)


class NamedIdeWindowOrderTest(unittest.TestCase):
    def two_windows(self, **second: Any) -> Setup:
        t = Setup(self, [CODE], caller_tab=CALLER)
        t.add_ide("code-1", VS_CODE, [t.work], 1000)
        t.add_ide("code-2", VS_CODE, [t.work], 2000, **second)
        return t

    def open(self, t: Setup) -> dict[str, Any]:
        return t.service.open_tab({"path": t.work, "ide": "vscode"})

    def test_the_callers_window_wins_over_a_focused_and_a_newer_window(self) -> None:
        t = Setup(self, [CODE], caller_tab=CALLER)
        t.add_ide("code-1", VS_CODE, [t.work], 1000, tabs=[CALLER])
        t.add_ide("code-2", VS_CODE, [t.work], 2000, focused=True, focused_at=9000)
        opened = self.open(t)
        self.assertEqual(opened["ide"], "code-1")
        self.assertEqual(opened["reason"], f"{NAME} is running; an open project contains the path; the caller's window")

    def test_without_a_caller_the_focused_window_wins_over_a_newer_window(self) -> None:
        t = Setup(self, [CODE])
        t.add_ide("code-1", VS_CODE, [t.work], 1000, focused=True)
        t.add_ide("code-2", VS_CODE, [t.work], 2000, focused_at=9000)
        opened = self.open(t)
        self.assertEqual(opened["ide"], "code-1")
        self.assertEqual(opened["reason"], f"{NAME} is running; an open project contains the path; the focused window")

    def test_with_none_focused_the_window_focused_last_wins_over_a_newer_window(self) -> None:
        t = Setup(self, [CODE])
        t.add_ide("code-1", VS_CODE, [t.work], 1000, focused_at=5000)
        t.add_ide("code-2", VS_CODE, [t.work], 2000, focused_at=4000)
        opened = self.open(t)
        self.assertEqual(opened["ide"], "code-1")
        self.assertEqual(opened["reason"], f"{NAME} is running; an open project contains the path; the window focused last")

    def test_with_everything_equal_the_newest_window_wins(self) -> None:
        opened = self.open(self.two_windows())
        self.assertEqual(opened["ide"], "code-2")
        self.assertEqual(opened["reason"], f"{NAME} is running; an open project contains the path")

    def test_a_bad_focused_at_counts_as_never_focused(self) -> None:
        for bad in (-5, "9000", None, True):
            with self.subTest(focused_at=bad):
                t = Setup(self, [CODE])
                t.add_ide("code-1", VS_CODE, [t.work], 1000, focused_at=4000)
                t.add_ide("code-2", VS_CODE, [t.work], 2000, focused_at=bad)
                self.assertEqual(self.open(t)["ide"], "code-1")

    def test_a_deeper_project_beats_the_callers_window_and_focus(self) -> None:
        t = Setup(self, [CODE], caller_tab=CALLER)
        inner = os.path.join(t.work, "inner")
        os.mkdir(inner)
        t.add_ide("code-1", VS_CODE, [t.work], 3000, tabs=[CALLER], focused=True, focused_at=9000)
        t.add_ide("code-2", VS_CODE, [inner], 1000)
        opened = t.service.open_tab({"path": inner, "ide": "vscode"})
        self.assertEqual(opened["ide"], "code-2")
        self.assertEqual(opened["reason"], f"{NAME} is running; an open project contains the path")

    def test_windows_that_hold_no_project_for_the_path_follow_the_same_order(self) -> None:
        cases: list[tuple[dict[str, Any], str, str]] = [
            ({"tabs": [CALLER]}, "code-1", "the caller's window"),
            ({"focused": True}, "code-2", "the focused window"),
            ({"focused_at": 7000}, "code-2", "the window focused last"),
        ]
        for extra, expected, reason in cases:
            with self.subTest(expected=reason):
                t = Setup(self, [CODE], caller_tab=CALLER)
                t.add_ide("code-1", VS_CODE, [t.other], 3000, **(extra if expected == "code-1" else {}))
                t.add_ide("code-2", VS_CODE, [t.other], 1000, **(extra if expected == "code-2" else {}))
                opened = self.open(t)
                self.assertEqual(opened["ide"], expected)
                self.assertEqual(opened["reason"], f"{NAME} is running; no open project contains the path; {reason}")

    def test_windows_that_hold_no_project_and_no_signal_use_the_most_recent(self) -> None:
        t = Setup(self, [CODE])
        t.add_ide("code-1", VS_CODE, [t.other], 1000)
        t.add_ide("code-2", VS_CODE, [t.other], 2000)
        opened = self.open(t)
        self.assertEqual((opened["ide"], opened["reason"]), ("code-2", f"{NAME} is running; most recently started"))

    def test_an_unnamed_open_uses_focused_at_too(self) -> None:
        t = Setup(self, [CODE])
        t.add_ide("code-1", VS_CODE, [t.work], 1000, focused_at=5000)
        t.add_ide("code-2", VS_CODE, [t.work], 2000)
        opened = t.service.open_tab({"path": t.work})
        self.assertEqual(opened["ide"], "code-1")
        self.assertRegex(opened["reason"], r"contains the path; the window focused last\Z")


class NewWindowTest(unittest.TestCase):
    def test_a_new_window_starts_at_the_path_and_the_tab_opens_in_the_new_endpoint(self) -> None:
        holder: dict[str, Setup] = {}
        t = Setup(self, [CODE], timeout_s=5, register=vscode_registers_later(holder))
        holder["t"] = t
        t.add_ide("code-1", VS_CODE, [t.other], focused=True)
        t.add_ide("code-2", VS_CODE, [os.path.dirname(t.work)], 5000)
        opened = t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": True})
        self.assertEqual((opened["ide"], opened["reason"]), ("code-new", "started VS Code"))
        self.assertEqual(t.launches, [("vscode", t.work)])
        self.assertEqual([o[0] for o in t.opens], ["code-new"])
        self.assertEqual(t.terminal.opens, [])

    def test_a_window_with_exactly_that_folder_takes_the_tab_with_a_note_and_nothing_starts(self) -> None:
        t = Setup(self, [CODE])
        t.add_ide("code-1", VS_CODE, [t.other], 9000, focused=True)
        t.add_ide("code-2", VS_CODE, [t.work], 1000)
        opened = t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": True})
        self.assertEqual(opened["ide"], "code-2")
        self.assertEqual(t.launches, [])
        self.assertEqual([o[0] for o in t.opens], ["code-2"])
        self.assertEqual(
            opened["note"],
            f"A {NAME} window already has {t.work} open, and editors focus that window instead of opening a second one.",
        )

    def test_several_windows_with_that_folder_follow_the_window_order(self) -> None:
        t = Setup(self, [CODE], caller_tab=CALLER)
        t.add_ide("code-1", VS_CODE, [t.work], 1000, tabs=[CALLER])
        t.add_ide("code-2", VS_CODE, [t.work], 2000, focused=True)
        self.assertEqual(t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": True})["ide"], "code-1")

    def test_a_window_that_holds_only_a_parent_or_a_child_of_the_folder_does_not_count(self) -> None:
        for held in (lambda t: os.path.dirname(t.work), lambda t: os.path.join(t.work, "child")):
            with self.subTest():
                t = Setup(self, [CODE], timeout_s=0.1)
                folder = held(t)
                if not os.path.isdir(folder):
                    os.mkdir(folder)
                t.add_ide("code-1", VS_CODE, [folder])
                t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": True})
                self.assertEqual(t.launches, [("vscode", t.work)])

    def test_the_product_is_the_named_ide_first(self) -> None:
        t = Setup(self, [CODE, STUDIO], timeout_s=0.1, caller_tab=CALLER, config={"startIde": "vscode"})
        t.add_ide("code-1", VS_CODE, [t.other], tabs=[CALLER])
        t.service.open_tab({"path": t.work, "ide": "Android Studio", "newWindow": True})
        self.assertEqual(t.launches, [("android-studio", t.work)])

    def test_the_product_is_the_callers_ide_when_no_ide_is_named(self) -> None:
        t = Setup(self, [CODE, STUDIO], timeout_s=0.1, caller_tab=CALLER, config={"startIde": "android-studio"})
        t.add_ide("code-1", VS_CODE, [t.other], tabs=[CALLER])
        t.add_ide("studio-1", "Android Studio", [t.work], 9000, focused=True)
        t.service.open_tab({"path": t.work, "newWindow": True})
        self.assertEqual(t.launches, [("vscode", t.work)])

    def test_the_product_is_the_start_ide_setting_without_a_caller_ide(self) -> None:
        t = Setup(self, [CODE, STUDIO], timeout_s=0.1, config={"startIde": "android-studio"})
        t.add_ide("code-1", VS_CODE, [t.other])
        t.service.open_tab({"path": t.work, "newWindow": True})
        self.assertEqual(t.launches, [("android-studio", t.work)])

    def test_the_product_is_the_best_ranked_running_ide_without_a_caller_or_a_setting(self) -> None:
        t = Setup(self, [CODE, STUDIO], timeout_s=0.1)
        t.add_ide("studio-1", "Android Studio", [t.other], 9000)
        t.add_ide("code-1", VS_CODE, [t.other], 1000, focused=True)
        t.service.open_tab({"path": t.work, "newWindow": True})
        self.assertEqual(t.launches, [("vscode", t.work)])

    def test_a_running_product_outside_the_catalog_is_not_a_choice(self) -> None:
        t = Setup(self, [CODE], timeout_s=0.1)
        t.add_ide("odd-1", "Odd Editor", [t.other], 9000, focused=True)
        t.add_ide("code-1", VS_CODE, [t.other], 1000)
        t.service.open_tab({"path": t.work, "newWindow": True})
        self.assertEqual(t.launches, [("vscode", t.work)])

    def test_with_no_ide_to_pick_the_call_asks_for_an_ide_name(self) -> None:
        t = Setup(self, [CODE])
        with self.assertRaisesRegex(ToolError, "pass ide with an IDE name"):
            t.service.open_tab({"path": t.work, "newWindow": True})
        self.assertEqual((t.launches, t.opens, t.terminal.opens), ([], [], []))

    def test_a_terminal_name_an_endpoint_id_and_an_unknown_name_are_refused_and_nothing_opens(self) -> None:
        t = Setup(self, [CODE])
        t.add_ide("code-1", VS_CODE, [t.work])
        for ide, message in (
            ("fake-term", "newWindow opens an IDE window and needs an IDE name"),
            ("code-1", "newWindow opens an IDE window and needs an IDE name"),
            ("notepad", "no IDE by the name notepad"),
        ):
            with self.subTest(ide=ide), self.assertRaisesRegex(ToolError, message):
                t.service.open_tab({"path": t.work, "ide": ide, "newWindow": True})
        self.assertEqual((t.launches, t.opens, t.terminal.opens), ([], [], []))

    def test_a_value_that_is_not_a_boolean_is_refused(self) -> None:
        t = Setup(self, [CODE])
        for value in ("true", 1, "yes"):
            with self.subTest(value=value), self.assertRaisesRegex(ToolError, "newWindow must be true or false"):
                t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": value})
        self.assertEqual((t.launches, t.opens), ([], []))

    def test_a_slow_start_returns_pending_in_the_background_and_opens_the_tab_later(self) -> None:
        holder: dict[str, Setup] = {}
        t = Setup(self, [CODE], timeout_s=2, register=lambda folder: later(0.4, lambda: holder["t"].add_ide("code-new", VS_CODE, [folder])))
        holder["t"] = t
        result = t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": True}, "background")
        self.assertIs(result["pending"], True)
        self.assertEqual(t.opens, [])
        settled(t.service)
        self.assertEqual([o[0] for o in t.opens], ["code-new"])


class NewWindowFallbackTest(unittest.TestCase):
    CONFIG: ClassVar[dict[str, Any]] = {"startIde": "vscode"}

    def test_an_ide_that_is_not_installed_falls_back_without_a_start(self) -> None:
        t = Setup(self, [STUDIO], config=self.CONFIG)
        t.add_ide("studio-1", "Android Studio", [t.other])
        opened = t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": True})
        self.assertEqual(t.launches, [])
        self.assertEqual(opened["ide"], "studio-1")
        self.assertEqual(opened["note"], "VS Code isn't installed, so the tab opened in Android Studio instead.")

    def test_a_failed_launch_falls_back_and_starts_once(self) -> None:
        t = Setup(self, [CODE], launch_error="spawn EACCES", config=self.CONFIG)
        opened = t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": True})
        self.assertEqual(len(t.launches), 1)
        self.assertEqual(opened["ide"], "fake-term")
        self.assertRegex(opened["note"], r"\AVS Code couldn't start: spawn EACCES, so the tab opened in Fake Terminal instead\.")

    def test_a_window_that_never_registers_falls_back_and_starts_once(self) -> None:
        t = Setup(self, [CODE], timeout_s=0.1, config=self.CONFIG)
        t.add_ide("code-1", VS_CODE, [t.other])
        opened = t.service.open_tab({"path": t.work, "ide": "vscode", "newWindow": True})
        self.assertEqual(len(t.launches), 1)
        self.assertEqual(opened["ide"], "code-1")
        self.assertRegex(opened["reason"], r"\AVS Code started but didn't register within 0\.1 s")


class WithoutNewWindowTest(unittest.TestCase):
    def test_a_named_ide_that_runs_never_starts_a_second_window(self) -> None:
        t = Setup(self, [CODE])
        t.add_ide("code-1", VS_CODE, [t.other], focused=True)
        for given in ({}, {"newWindow": False}):
            with self.subTest(given=given):
                opened = t.service.open_tab({"path": t.work, "ide": "vscode", **given})
                self.assertEqual(opened["ide"], "code-1")
        self.assertEqual(t.launches, [])

    def test_an_unnamed_open_with_a_running_ide_never_starts_a_window(self) -> None:
        t = Setup(self, [CODE], config={"startIde": "vscode"})
        t.add_ide("code-1", VS_CODE, [t.other])
        self.assertEqual(t.service.open_tab({"path": t.work, "newWindow": False})["ide"], "code-1")
        self.assertEqual(t.launches, [])


if __name__ == "__main__":
    unittest.main()
