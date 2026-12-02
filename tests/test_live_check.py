"""Tests for the live check's own arithmetic: no server, fake lists.

The live check opens the places tree, folds every space (`x`) and presses
`j`/`k` to reach the focused space, and counts the presses itself. The
count has to be the overlay's: an open space is a heading the cursor passes
over, and the cursor starts where the keys before leave it. A wrong count
lands on another row, and `enter` then focuses the wrong place. The focus restore, the
outside-focus SKIP and the navigatr jump's verdict are decided here too, so
they are tested here.

Run: python3 tests/test_live_check.py
"""

import io
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import live_check  # noqa: E402
from support import snapshot_of  # noqa: E402

from managr import actions as actions_mod  # noqa: E402
from managr import keymap as keymap_mod  # noqa: E402
from managr import navigatr as navigatr_mod  # noqa: E402
from managr import overlay as overlay_mod  # noqa: E402
from managr import tree as tree_mod  # noqa: E402


def space(workspace_id, focused=False):
    return {"workspace_id": workspace_id, "label": workspace_id, "focused": focused}


def tab(tab_id, workspace_id, focused=False):
    return {"tab_id": tab_id, "label": tab_id, "focused": focused, "workspace_id": workspace_id}


def pane(pane_id, tab_id, workspace_id, focused=False):
    return {
        "pane_id": pane_id,
        "focused": focused,
        "workspace_id": workspace_id,
        "tab_id": tab_id,
    }


def session(focused):
    """Three spaces, each with a tab and two panes, and `focused` is focused.

    The focused space's first pane is the focused pane, as on a live server:
    the navigatr opens with the cursor on it.

    The spaces before the focused one hold panes, so a count of the unfolded
    tree is much larger than the overlay's count. The lists are the ones the
    navigatr reads, keyed by the method that returns them.
    """
    names = ["w1", "w2", "w3"]
    workspaces = [space(name, focused=(name == focused)) for name in names]
    tabs = [tab(name + ":t1", name, focused=(name == focused)) for name in names]
    panes = []
    for name in names:
        panes.append(pane(name + ":p1", name + ":t1", name, focused=(name == focused)))
        panes.append(pane(name + ":p2", name + ":t1", name))
    return {
        "workspace.list": {"workspaces": workspaces},
        "tab.list": {"tabs": tabs},
        "pane.list": {"panes": panes},
        "agent.list": {"agents": []},
    }


class FakeSession:
    """A client with a session in it. It answers the list calls only."""

    def __init__(self, session_lists):
        self.session = session_lists

    def call(self, method, params=None):
        if method == "session.snapshot":
            return snapshot_of(self.session)
        return self.session.get(method, {})


def fake_keymap():
    return keymap_mod.Keymap(
        prefix="C-a",
        bindings={
            "focus_pane_left": keymap_mod.Binding("focus_pane_left", "focus left", "h"),
        },
    )


def tree():
    return tree_mod.build(keymap=fake_keymap(), labels={})


def open_navigatr(focused):
    """The overlay after the check's own first keys: the navigatr, every space folded."""
    surface = overlay_mod.Overlay(tree(), actions_mod.Context(FakeSession(session(focused))), out=io.StringIO())
    for key in live_check.OPEN_KEYS:
        surface.handle(overlay_mod.Key("char", key.decode()))
    return surface


def count(focused):
    return live_check.cursor_moves_to(tree(), FakeSession(session(focused)), is_focused_space)


def is_focused_space(row):
    return row.kind == navigatr_mod.WORKSPACE and row.current


class TestTheCountIsTheOverlays(unittest.TestCase):
    """The moves to the focused space are the overlay's cursor moves."""

    def test_the_fold_leaves_the_cursor_on_the_focused_space(self):
        # The navigatr opens on the focused pane, and `x` folds it into its
        # space: nothing to press, however many spaces are above it.
        self.assertEqual(count("w3"), 0)

    def test_an_open_space_is_not_a_stop(self):
        # Without the fold the space is a heading: no count of j/k reaches it.
        surface = overlay_mod.Overlay(
            tree(), actions_mod.Context(FakeSession(session("w3"))), out=io.StringIO()
        )
        surface.handle(overlay_mod.Key("char", "j"))
        rows = surface._navigatr_visible()
        space = next(i for i, row in enumerate(rows) if is_focused_space(row))
        self.assertFalse(surface._is_stop(rows[space]))

    def test_the_overlay_cursor_lands_on_the_focused_space(self):
        # Press the counted keys on the overlay the user opens: the cursor
        # has to be on the focused space, not on a pane below it.
        moves = count("w3")
        surface = open_navigatr("w3")
        key = "j" if moves >= 0 else "k"
        for _ in range(abs(moves)):
            surface.handle(overlay_mod.Key("char", key))
        items = surface._navigatr_visible()
        landed = items[surface.navigatr.cursor]
        self.assertTrue(is_focused_space(landed), landed.label)
        self.assertEqual(landed.params.get("workspace_id"), "w3")

    def test_the_focused_space_first_is_no_move(self):
        self.assertEqual(count("w1"), 0)

    def test_with_no_focused_pane_the_cursor_is_on_the_space(self):
        # A session that reports no focused pane or tab: the deepest current
        # row is the space itself, so there is nothing to press.
        lists = session("w2")
        for entry in lists["pane.list"]["panes"] + lists["tab.list"]["tabs"]:
            entry["focused"] = False
        self.assertEqual(
            live_check.cursor_moves_to(tree(), FakeSession(lists), is_focused_space), 0
        )

    def test_no_focused_space_is_no_count(self):
        self.assertIsNone(count(None))

    def test_a_navigatr_that_does_not_open_is_no_count(self):
        # A root without the navigatr's key cannot be counted: no answer, not a crash.
        empty = tree_mod.build(keymap=fake_keymap(), labels={})
        empty.root.items = [item for item in empty.root.items if item.key != "j"]
        self.assertIsNone(live_check.cursor_moves_to(empty, FakeSession(session("w3")), is_focused_space))


class TestAFocusChangedOutsideTheCheck(unittest.TestCase):
    """A workspace that moved during the no-op check is not the key's doing."""

    def test_a_change_of_workspace_is_outside_the_check(self):
        self.assertTrue(live_check.focus_moved_outside("w1", "w3"))

    def test_the_same_workspace_is_the_checks_own(self):
        self.assertFalse(live_check.focus_moved_outside("w1", "w1"))

    def test_an_unknown_workspace_is_not_called_outside(self):
        self.assertFalse(live_check.focus_moved_outside(None, "w3"))


class TestTheFocusIsPutBack(unittest.TestCase):
    """A jump or a move leaves the focused space and pane where they were."""

    def test_a_pane_that_moved_in_the_same_space_is_put_back(self):
        self.assertEqual(
            live_check.focus_calls_to_restore("w3", "w3:p1", "w3", "w3:p2"),
            [("pane.focus", {"pane_id": "w3:p1"})],
        )

    def test_the_space_is_put_back_before_the_pane(self):
        # Going to a space focuses a pane of its own, so the pane is put back
        # after the space, even when it looks the same.
        self.assertEqual(
            live_check.focus_calls_to_restore("w3", "w3:p1", "w1", "w1:p1"),
            [
                ("workspace.focus", {"workspace_id": "w3"}),
                ("pane.focus", {"pane_id": "w3:p1"}),
            ],
        )

    def test_nothing_is_done_when_the_focus_is_where_it_was(self):
        self.assertEqual(live_check.focus_calls_to_restore("w3", "w3:p1", "w3", "w3:p1"), [])


class TestTheJumpVerdict(unittest.TestCase):
    """The navigatr jump's verdict: SKIP only when the overlay asked for the right space.

    A workspace that moved after the overlay went to the space it was
    asked for is someone else's doing, and only that is a SKIP. Anything
    else that moved the focus is the overlay's, and a FAIL.
    """

    FOCUS_W3 = ("workspace.focus", {"workspace_id": "w3"})

    def verdict(self, calls, after=("w1", "w1:p1")):
        return live_check.jump_verdict("w3", "w3:p1", after[0], after[1], calls)

    def test_the_right_call_then_a_move_outside_is_a_skip(self):
        self.assertEqual(self.verdict([self.FOCUS_W3]), "skip")

    def test_a_workspace_id_that_is_not_the_focused_one_is_a_fail(self):
        calls = [("workspace.focus", {"workspace_id": "w1"})]
        self.assertEqual(self.verdict(calls), "fail")

    def test_a_pane_focus_is_a_fail_even_with_the_right_space(self):
        calls = [self.FOCUS_W3, ("pane.focus", {"pane_id": "w3:p2"})]
        self.assertEqual(self.verdict(calls), "fail")

    def test_a_pane_focus_alone_is_a_fail(self):
        calls = [("pane.focus", {"pane_id": "w3:p2"})]
        self.assertEqual(self.verdict(calls), "fail")

    def test_a_move_with_no_workspace_focus_call_is_a_fail(self):
        self.assertEqual(self.verdict([]), "fail")

    def test_no_move_is_neither_a_skip_nor_a_fail(self):
        self.assertEqual(self.verdict([self.FOCUS_W3], after=("w3", "w3:p1")), "ok")

    def test_a_pane_move_inside_the_same_space_is_a_fail(self):
        # The workspace did not change, so nothing outside the check can
        # explain it: it is the overlay's, whatever it called.
        self.assertEqual(self.verdict([self.FOCUS_W3], after=("w3", "w3:p2")), "fail")

    def test_the_calls_come_from_the_drivers_calls_line(self):
        stderr = "START_PANE=w3:p1\r\nEXIT=0\r\nCALLS=[('workspace.focus', {'workspace_id': 'w3'})]\r\n"
        self.assertEqual(live_check.overlay_calls(stderr), [self.FOCUS_W3])

    def test_a_missing_or_broken_calls_line_is_no_calls(self):
        self.assertEqual(live_check.overlay_calls("EXIT=0\n"), [])
        self.assertEqual(live_check.overlay_calls("CALLS=[oops\n"), [])


if __name__ == "__main__":
    # Any other test file named on the command line is run too, so
    # `python3 tests/test_keymap.py tests/test_configure.py` runs both
    # rather than ignoring the second one.
    _loader = unittest.TestLoader()
    _suite = unittest.TestSuite()
    _suite.addTests(_loader.loadTestsFromModule(sys.modules["__main__"]))
    for _name in [
        os.path.splitext(os.path.basename(a))[0]
        for a in sys.argv[1:]
        if a.endswith(".py")
    ]:
        _suite.addTests(_loader.loadTestsFromNames([_name]))
    _result = unittest.TextTestRunner(verbosity=2).run(_suite)
    sys.exit(0 if _result.wasSuccessful() else 1)
