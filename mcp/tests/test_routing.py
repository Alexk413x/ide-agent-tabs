from __future__ import annotations

import unittest

from ide_agent_tabs.routing import IdeCandidate, Project, choose_ide, rank_windows, same_folder


def window(
    ide_id: str, started_at: float = 1, path: str | None = "/work", focused: bool = False, focused_at: float = 0.0, name: str = "work"
) -> IdeCandidate:
    projects = [Project(name, path, focused)] if path is not None else []
    return IdeCandidate(ide_id, started_at, projects, focused_at)


def winner(candidates: list[IdeCandidate], caller: str | None = None, target: str = "/work/src") -> tuple[str, str, int]:
    ranked = rank_windows(candidates, target, False, caller)
    assert ranked is not None
    return ranked.candidate.id, ranked.tie, ranked.depth


class RankWindowsTest(unittest.TestCase):
    def test_no_windows_rank_nothing(self) -> None:
        self.assertIsNone(rank_windows([], "/work", False))

    def test_the_callers_window_wins_over_a_focused_and_a_newer_window(self) -> None:
        windows = [
            window("old", 1),
            window("focused", 2, focused=True, focused_at=900),
            window("newest", 3, focused_at=100),
        ]
        self.assertEqual(winner(windows, "old"), ("old", "caller", 1))

    def test_without_a_caller_the_focused_window_wins(self) -> None:
        windows = [window("a", 3, focused_at=900), window("b", 1, focused=True), window("c", 2)]
        self.assertEqual(winner(windows), ("b", "focused", 1))

    def test_with_none_focused_the_window_focused_last_wins(self) -> None:
        windows = [window("a", 3), window("b", 1, focused_at=200), window("c", 2, focused_at=100)]
        self.assertEqual(winner(windows), ("b", "focused-last", 1))

    def test_with_everything_equal_the_newest_window_wins_and_no_rule_is_named(self) -> None:
        windows = [window("a", 1), window("b", 3), window("c", 2)]
        self.assertEqual(winner(windows), ("b", "", 1))

    def test_a_single_window_names_no_rule(self) -> None:
        self.assertEqual(winner([window("a", focused=True, focused_at=5)], "a"), ("a", "", 1))

    def test_a_deeper_project_beats_the_caller_and_focus(self) -> None:
        windows = [window("shallow", 1, "/work", True, 900), window("deep", 2, "/work/src", False, 0, "src")]
        self.assertEqual(winner(windows, "shallow"), ("deep", "", 2))

    def test_the_caller_is_not_named_when_a_deeper_project_decides(self) -> None:
        windows = [window("caller", 1, "/work"), window("deep", 2, "/work/src", name="src"), window("other", 3, "/work")]
        self.assertEqual(winner(windows, "caller"), ("deep", "", 2))

    def test_a_window_holding_the_path_beats_a_window_that_does_not(self) -> None:
        windows = [window("elsewhere", 9, "/other", True, 900), window("holder", 1, "/work")]
        self.assertEqual(winner(windows, "elsewhere"), ("holder", "", 1))

    def test_windows_that_do_not_hold_the_path_follow_the_same_order(self) -> None:
        def order(candidates: list[IdeCandidate], caller: str | None = None) -> tuple[str, str, int]:
            return winner(candidates, caller, "/work")

        far = [window("a", 3, "/x", False, 900), window("b", 1, "/y", True), window("c", 2, "/z", False, 100)]
        self.assertEqual(order(far, "c"), ("c", "caller", -1))
        self.assertEqual(order(far), ("b", "focused", -1))
        self.assertEqual(order([far[0], far[2]]), ("a", "focused-last", -1))
        self.assertEqual(order([window("a", 1, "/x"), window("b", 2, "/y")]), ("b", "", -1))

    def test_a_window_with_no_project_ranks_after_one_that_holds_the_path(self) -> None:
        self.assertEqual(winner([window("empty", 9, None, focused_at=900), window("holder", 1)]), ("holder", "", 1))

    def test_focus_is_the_focus_of_the_deepest_matching_project(self) -> None:
        both = IdeCandidate("multi", 1, [Project("w", "/work", True), Project("s", "/work/src", False)])
        other = window("other", 2, "/work/src", True, name="s")
        self.assertEqual(winner([both, other]), ("other", "focused", 2))

    def test_a_window_with_two_projects_at_one_depth_uses_the_focused_one(self) -> None:
        both = IdeCandidate("multi", 1, [Project("a", "/work", False), Project("b", "/work", True)])
        ranked = rank_windows([both], "/work", False)
        assert ranked is not None and ranked.project is not None
        self.assertEqual(ranked.project.name, "b")

    def test_same_folder_ignores_separators_and_case_on_windows_only(self) -> None:
        self.assertTrue(same_folder("/work/app", "/work/app/", False))
        self.assertFalse(same_folder("/work", "/work/app", False))
        self.assertFalse(same_folder("/work/app", "/work", False))
        self.assertFalse(same_folder("/Work", "/work", False))
        self.assertTrue(same_folder("C:\\Work\\App", "c:/work/app", True))


class ChooseIdeTest(unittest.TestCase):
    def reason(self, candidates: list[IdeCandidate], caller: str | None = None, target: str = "/work") -> str:
        choice = choose_ide(candidates, target, False, caller)
        assert choice is not None
        return f"{choice.name}: {choice.reason}"

    def test_a_tie_between_windows_names_the_rule_that_decided(self) -> None:
        windows = [window("a", 3), window("b", 1, focused=True), window("c", 2, focused_at=500)]
        self.assertEqual(self.reason(windows, "a"), "a: open project work contains the path; the caller's IDE")
        self.assertEqual(self.reason(windows), "b: open project work contains the path; the focused window")
        self.assertEqual(self.reason(windows[::2]), "c: open project work contains the path; the window focused last")
        self.assertEqual(self.reason([window("a", 1), window("b", 2)]), "b: open project work contains the path")

    def test_a_single_matching_window_names_no_rule(self) -> None:
        self.assertEqual(self.reason([window("a", focused=True)]), "a: open project work contains the path")

    def test_without_a_matching_project_the_same_order_applies(self) -> None:
        windows = [window("a", 3, "/x"), window("b", 1, "/y", True), window("c", 2, "/z", focused_at=500)]
        self.assertEqual(self.reason(windows, "c"), "c: no open project contains the path; the caller's IDE")
        self.assertEqual(self.reason(windows), "b: no open project contains the path; the focused window")
        self.assertEqual(self.reason([windows[0], windows[2]]), "c: no open project contains the path; the window focused last")
        self.assertEqual(self.reason([windows[0], window("d", 1, "/w")]), "a: no open project contains the path; most recently started IDE")

    def test_a_window_with_no_project_is_never_chosen(self) -> None:
        self.assertIsNone(choose_ide([window("empty", path=None, focused_at=9)], "/work", False))

    def test_the_caller_routing_setting_still_picks_the_callers_ide(self) -> None:
        windows = [window("a", 3, focused=True), window("b", 1, "/y")]
        choice = choose_ide(windows, "/work", False, "b", "caller")
        assert choice is not None
        self.assertEqual((choice.name, choice.reason), ("b", "tabRouting is caller; the caller's IDE"))


if __name__ == "__main__":
    unittest.main()
