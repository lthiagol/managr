#!/usr/bin/env python3
"""Drive the real overlay against the real Herdr server, through a pty.

This is the end-to-end check the unit tests cannot make: the overlay renders,
reads keys, and executes a real socket call that really moves focus in the
running session.

    python3 scripts/live_check.py
"""

import ast
import io
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
sys.path.insert(0, os.path.join(ROOT, "src"))

# The checks below are about what the user *sees*, and the overlay is
# coloured, so `visible` strips the colour before anything is searched for.
from support import run_in_pty, visible  # noqa: E402
from managr import keymap as keymap_mod  # noqa: E402
from managr import navigatr as navigatr_mod  # noqa: E402
from managr import overlay as overlay_mod  # noqa: E402
from managr import tree as tree_mod  # noqa: E402
from managr.actions import Context  # noqa: E402
from managr.client import HerdrClient, default_socket_path  # noqa: E402

DRIVER = r'''
import os, sys
sys.path.insert(0, "__SRCPATH__")
from managr import client as client_mod, keymap as keymap_mod, overlay as overlay_mod, tree as tree_mod
from managr.actions import Context

class LoggingClient(client_mod.HerdrClient):
    """The real client, with every call written down."""

    def __init__(self, *args, **kwargs):
        client_mod.HerdrClient.__init__(self, *args, **kwargs)
        self.calls = []

    def call(self, method, params=None):
        self.calls.append((method, params))
        return client_mod.HerdrClient.call(self, method, params)

km = keymap_mod.build(labels={})
tree = tree_mod.build(keymap=km, labels={})
client = LoggingClient()
ctx = Context(client)
ctx.refresh()
sys.stderr.write("START_PANE=" + str(ctx.pane_id) + "\n")
surface = overlay_mod.Overlay(tree, ctx)
code = surface.run()
sys.stderr.write("EXIT=" + str(code) + "\n")
sys.stderr.write("CALLS=" + repr(client.calls) + "\n")
'''.replace("__SRCPATH__", os.path.join(ROOT, "src"))


def socket_call(method, params=None):
    """The `result` of one socket call. A rejected call raises HerdrError."""
    client = HerdrClient(default_socket_path())
    try:
        return client.call(method, params)
    finally:
        client.close()


def focused_pane():
    result = socket_call("pane.current") or {}
    return (result.get("pane") or {}).get("pane_id")


def focused_workspace():
    result = socket_call("workspace.list") or {}
    spaces = result.get("workspaces") or []
    for space in spaces:
        if space.get("focused"):
            return space.get("workspace_id")
    return None


def is_focused_space(row):
    return row.kind == navigatr_mod.WORKSPACE and row.current


def cursor_moves_to(tree, client, is_target):
    """How many `j` presses reach the first row `is_target` matches, or None.

    The overlay is driven the way the check drives it: `j` on the root opens
    the navigatr through the overlay's own key handling. So the cursor is
    where that open leaves it, not assumed to be the first row, and the
    rows are the overlay's own: its folds and its filter apply, and a row
    counts only when the cursor can stop on it.

    Counting the unfolded tree is the bug this replaces: the overlay folds
    every space but the focused one, so the rows under a folded space are
    not moves at all, and the jump overshoots onto a pane.
    """
    surface = overlay_mod.Overlay(tree, Context(client), out=io.StringIO())
    surface.handle(overlay_mod.Key("char", "j"))
    if surface.navigatr is None:
        return None
    items = surface._navigatr_visible()
    stops = [
        index for index, row in enumerate(items) if surface._navigatr_selectable(row)
    ]
    cursor = surface.navigatr.cursor
    targets = [index for index in stops if is_target(items[index])]
    if cursor not in stops or not targets:
        return None
    moves = stops.index(targets[0]) - stops.index(cursor)
    # The check only presses `j`, so a target above the cursor is out of reach.
    return moves if moves >= 0 else None


def focused_workspace_row():
    """How many `j` presses reach the focused space in the places navigatr, or None."""
    tree = tree_mod.build(keymap=keymap_mod.build(labels={}), labels={})
    client = HerdrClient(default_socket_path())
    try:
        return cursor_moves_to(tree, client, is_focused_space)
    finally:
        client.close()


def focus_moved_outside(space_before, space_after):
    """True when the workspace changed while a key was pressed.

    A `focus_direction` never changes the workspace, so a change of
    workspace during the no-op check was made by something else -- the user,
    or another tool -- and the check cannot say what its key did.
    """
    return bool(space_before and space_after and space_before != space_after)


def focus_calls_to_restore(space, pane, now_space, now_pane):
    """The socket calls that put the focus back where the check found it.

    The space goes first: going to a space focuses a pane of its own, so the
    pane is put back after it, even when it already looks right. Returns []
    when the focus is where it was.
    """
    calls = []
    space_restored = False
    if space and now_space != space:
        calls.append(("workspace.focus", {"workspace_id": space}))
        space_restored = True
    if pane and (space_restored or now_pane != pane):
        calls.append(("pane.focus", {"pane_id": pane}))
    return calls


def overlay_calls(stderr):
    """The socket calls the overlay made, from the driver's CALLS line, or []."""
    for line in stderr.splitlines():
        if line.startswith("CALLS="):
            try:
                return list(ast.literal_eval(line[len("CALLS="):]))
            except (ValueError, SyntaxError):
                return []
    return []


def jump_verdict(space_before, pane_before, space_after, pane_after, calls):
    """What the navigatr jump check makes of the focus after the jump.

    "ok": the focus did not move. "skip": the workspace changed, and the
    overlay's own calls show it asked for the space that was focused before
    the jump and asked for no pane -- so the focus was moved afterwards by
    something outside the check, and the overlay did what it should. "fail":
    anything else, including a pane.focus, which is the overlay's own move.
    """
    if space_before == space_after and pane_before == pane_after:
        return "ok"
    moved_outside = bool(space_before and space_after and space_before != space_after)
    asked_for_space = any(
        method == "workspace.focus" and (params or {}).get("workspace_id") == space_before
        for method, params in calls
    )
    asked_for_pane = any(method == "pane.focus" for method, _params in calls)
    if moved_outside and asked_for_space and not asked_for_pane:
        return "skip"
    return "fail"


def put_focus_back(calls):
    for method, params in calls:
        socket_call(method, params)


def run_overlay(keys, timeout=25.0):
    """Run the overlay against the live server; return (output, stderr).

    The window is the size of a popup, and the keys are sent slowly: each
    one waits for the frame before it to be drawn.

    The deadline stops the keys, not the read: a long run of keys is cut
    short at `timeout`, and no output is read after the last key.
    """
    deadline = time.time() + timeout

    def paced():
        for key in keys:
            if time.time() > deadline:
                break
            yield key

    output, stderr, _during, _after = run_in_pty(
        [sys.executable, "-c", DRIVER],
        paced(),
        rows=30,
        columns=100,
        timeout=10.0,
        pre_wait=1.0,
        key_gap=0.7,
        tail=0,
        cwd=ROOT,
    )
    return output, stderr


def check_no_op_feedback(before, after, output):
    """Did the overlay report what happened?  Returns (ok, message).

    A direction with no neighbour must say so rather than fail silently:
    the user pressed a key and needs to know it registered. The check lives
    in a function so it can be exercised without a running Herdr -- a
    warning that never reaches the exit status is not a check.
    """
    reported = "nothing that way" in visible(output)
    if before != after:
        if reported:
            return False, (
                "focus moved %s -> %s but the overlay said 'nothing that way'"
                % (before, after)
            )
        return True, "focus moved %s -> %s" % (before, after)
    if reported:
        return True, "the no-op was reported ('nothing that way')"
    return False, "no feedback for a no-op action"


def main():
    socket_path = default_socket_path()
    if not os.path.exists(socket_path):
        print("SKIP: no herdr socket at %s" % socket_path)
        return 0

    before = focused_pane()
    space_before = focused_workspace()
    print("focused pane before: %s" % before)

    # n = navigation layer, h = focus pane left, esc = up a level, esc = close
    out, err = run_overlay([b"n", b"h", b"\x1b", b"\x1b"])
    after = focused_pane()
    space_after = focused_workspace()

    print("focused pane after:  %s" % after)
    print("stderr: %s" % err.strip().replace("\n", " | "))

    ok = True
    if "START_PANE" not in err:
        print("FAIL: the overlay never started")
        ok = False
    if "EXIT=0" not in err:
        print("FAIL: the overlay did not exit cleanly")
        ok = False
    seen = visible(out)
    if "╭─ navigation " not in seen:
        print("FAIL: the navigation layer did not render")
        ok = False
    if "focus pane left" not in seen:
        print("FAIL: the items did not render")
        ok = False
    if out.replace("\r\n", "").count("\n"):
        print("FAIL: a bare newline was written; the output would staircase")
        ok = False
    if "unreachable" in err or "Broken pipe" in err:
        print("FAIL: the socket call failed")
        ok = False

    # A direction with no neighbour must say so rather than fail silently.
    # A silent no-op is a real failure, not a warning: the user pressed a
    # key and got nothing back.
    if focus_moved_outside(space_before, space_after):
        print(
            "SKIP: focus changed outside the check (workspace %s -> %s)"
            % (space_before, space_after)
        )
    else:
        feedback_ok, feedback = check_no_op_feedback(before, after, out)
        print("%s: %s" % ("OK" if feedback_ok else "FAIL", feedback))
        if not feedback_ok:
            ok = False
        # The key moved the pane, in the same space: the check leaves the
        # focus where the user had it.
        put_focus_back(focus_calls_to_restore(space_before, before, space_after, after))

    # The navigatr: the tree of the live session, drawn in the overlay.
    ok = check_navigatr(ok)

    print("\n%s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def check_navigatr(ok):
    """Drive the navigatr against the running session.

    The tree has to hold the real spaces, the cursor has to be on the
    screen, and Escape has to go back to the root layer without closing
    the overlay. The jump goes to the space that is already focused, so it
    changes nothing -- and if it did, the focus is put back.
    """
    index = focused_workspace_row()
    if index is None:
        print("SKIP: the navigatr check (no focused workspace)")
        return ok

    before_space = focused_workspace()
    before_pane = focused_pane()
    out, err = run_overlay([b"j"] + [b"j"] * index + [b"\r"])
    seen = visible(out)

    if "╭─ places " not in seen:
        print("FAIL: the navigatr did not render")
        ok = False
    if ">" not in seen:
        print("FAIL: the navigatr has no visible cursor")
        ok = False
    if "esc back" not in seen:
        print("FAIL: the navigatr's footer does not say what escape does")
        ok = False

    # The jump has to be a real socket call, with the parameter name the
    # server wants.
    if "workspace.focus" not in err:
        print("FAIL: the jump did not call workspace.focus")
        ok = False
    if "'workspace_id'" not in err:
        print("FAIL: the jump did not send a workspace_id")
        ok = False

    # The jump went to the space that was already focused, so neither the
    # space nor the pane can have moved. If they did, the overlay's own calls
    # decide whose doing it was (jump_verdict). Only a move the overlay made
    # is put back: when something else moved the focus, restoring it would
    # move the user's focus a second time. A pane row that the count reached
    # by mistake is a pane.focus, and that is a FAIL here.
    after_space = focused_workspace()
    after_pane = focused_pane()
    verdict = jump_verdict(
        before_space, before_pane, after_space, after_pane, overlay_calls(err)
    )
    if verdict == "skip":
        print(
            "SKIP: focus changed outside the check (workspace %s -> %s)"
            % (before_space, after_space)
        )
    elif verdict == "fail":
        print("FAIL: the jump moved the focus")
        ok = False
        put_focus_back(
            focus_calls_to_restore(before_space, before_pane, after_space, after_pane)
        )

    # And Escape goes back to the root layer, with the overlay still open.
    out, err = run_overlay([b"j", b"\x1b", b"\x1b"])
    frames = out.split("\x1b[H\x1b[2J")
    last = visible(frames[-1]) if frames else ""
    # The breadcrumb, not the word: the root lists the navigatr as its
    # "places" entry, so the word is on the screen even when the overlay is
    # not in it. The root's own border is a plain rule, so a border with a
    # crumb in it is the navigatr still open.
    if "╭─ places " in last:
        print("FAIL: escape did not leave the navigatr")
        ok = False
    if not any(re.fullmatch(r"╭─+╮", line) for line in last.split("\r\n")):
        print("FAIL: escape did not go back to the root layer")
        ok = False

    print("%s: the navigatr draws the live session" % ("OK" if ok else "FAIL"))
    return ok


if __name__ == "__main__":
    raise SystemExit(main())
