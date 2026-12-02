"""End-to-end test of the overlay through a real pty.

A Herdr popup has no pane id, so there is no socket method that can send it
keystrokes -- `pane.send_input` cannot reach one. That makes a pty the only
way to test the thing that actually matters: that the overlay puts the
terminal into raw mode, decodes keystrokes, renders, and exits cleanly.

The client is faked, so nothing here touches a running Herdr.

Run: python3 tests/test_overlay_pty.py
"""

import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from support import (  # noqa: E402
    ANSI,
    FRAME_START,
    PtySession,
    after_scroll,
    display_width,
    run_in_pty,
)

# The shared state file lives under the config dir, and the config dir is
# computed from `HERDR_CONFIG_PATH`. The tests drive the real overlay, so
# they get their own config dir: without this they would write to the
# user's own `~/.config/herdr/plugins/`.
_STATE_DIR = None
_STATE_CONFIG = None


def setUpModule():
    global _STATE_DIR, _STATE_CONFIG
    _STATE_DIR = tempfile.mkdtemp(prefix="managr-pty-")
    _STATE_CONFIG = os.path.join(_STATE_DIR, "config.toml")
    with open(_STATE_CONFIG, "w", encoding="utf-8") as handle:
        handle.write('[keys]\nprefix = "ctrl+a"\n')
    os.environ["HERDR_CONFIG_PATH"] = _STATE_CONFIG


def tearDownModule():
    if _STATE_DIR:
        shutil.rmtree(_STATE_DIR, ignore_errors=True)


def _syscall_of(pid):
    """The syscall number a process is in, or None (Linux /proc only).

    /proc/<pid>/syscall reads "<number> <args...>" while the process is in a
    syscall, "-1 <sp> <pc>" when it is not, and "running" when it is on a CPU.
    A process idle in read(2) and one blocked in write(2) both use no CPU, so
    idleness cannot tell them apart; the syscall number can.
    """
    with open("/proc/%d/syscall" % pid, encoding="utf-8") as handle:
        first = handle.read().split()[0]
    return int(first) if first.lstrip("-").isdigit() else None


# A standalone driver: build the tree with a fixed keymap, use a fake client,
# and run the overlay. Kept separate from the overlay module so the test does
# not have to patch anything.
DRIVER = r'''
import os, sys
sys.path.insert(0, "__SRCPATH__")
from managr import keymap as keymap_mod, overlay as overlay_mod, tree as tree_mod

class FakeClient:
    def __init__(self):
        self.calls = []
    def call(self, method, params=None):
        self.calls.append((method, params))
        if method == "pane.current":
            return {"pane": {"pane_id": "w1:p1", "tab_id": "w1:t1", "workspace_id": "w1"}}
        if method == "tab.list":
            return {"tabs": [{"tab_id": "w1:t1", "label": "one"}]}
        return {}

km = keymap_mod.Keymap(prefix="C-a", bindings={
    "focus_pane_left": keymap_mod.Binding("focus_pane_left", "focus left", "h"),
    "split_vertical": keymap_mod.Binding("split_vertical", "split right", "v"),
    "close_pane": keymap_mod.Binding("close_pane", "close pane", "x"),
    "help": keymap_mod.Binding("help", "help", "?"),
})
tree = tree_mod.build(keymap=km, labels={})
client = FakeClient()
ctx = __import__("managr.actions", fromlist=["Context"]).Context(
    client, workspace_id="w1", tab_id="w1:t1", pane_id="w1:p1")
surface = overlay_mod.Overlay(tree, ctx)
code = surface.run()
sys.stderr.write("EXIT=" + str(code) + "\n")
sys.stderr.write("CALLS=" + repr(client.calls) + "\n")
'''.replace("__SRCPATH__", os.path.join(ROOT, "src"))


def run_with_keys(keys, timeout=6.0, columns=80, rows=24):
    """Run the driver in a pty, send `keys`, return (output, stderr)."""
    output, stderr, _during, _after = _run(
        keys, timeout, columns=columns, rows=rows
    )
    return output, stderr


def last_frame(output):
    """The last frame the overlay drew: the screen as it is now.

    The overlay clears the screen before every frame, so the frames can be
    told apart. The last one is what the user is looking at.
    """
    return output.split("\x1b[H\x1b[2J")[-1]


def _run(keys, timeout=6.0, record_termios=False, columns=80, rows=24, driver=None):
    """Run the driver in a pty, send `keys`.

    Returns (output, stderr, during, after). With `record_termios` the
    pty's line discipline is read while the overlay runs and after it
    exits: that is the only honest way to tell whether the overlay put the
    terminal back.
    """
    return run_in_pty(
        [sys.executable, "-c", driver or DRIVER],
        keys,
        rows=rows,
        columns=columns,
        timeout=timeout,
        record_termios=record_termios,
    )


# The session moves while the overlay sits idle: the first read of the
# focused place is where it was opened, every later one is another workspace
# (a click on it in Herdr, no key pressed in the overlay).
MOVES_WHILE_IDLE = DRIVER.replace(
    """        if method == "pane.current":
            return""",
    """        if method == "pane.current":
            if sum(1 for call in self.calls if call[0] == "pane.current") > 1:
                return {"pane": {"pane_id": "w2:p1", "tab_id": "w2:t1", "workspace_id": "w2"}}
            return""",
)


class TestOverlayPty(unittest.TestCase):
    def test_the_overlay_closes_when_the_workspace_moves_while_idle(self):
        # No key is pressed: the overlay notices on its own.
        assert MOVES_WHILE_IDLE != DRIVER
        _out, err, _during, _after = _run([], timeout=5.0, driver=MOVES_WHILE_IDLE)
        self.assertIn("EXIT=0", err)

    def test_the_overlay_stays_open_while_idle_in_its_place(self):
        _out, err, _during, _after = _run([], timeout=2.5)
        self.assertNotIn("EXIT=", err)

    def test_renders_the_root_layer_then_exits_on_escape(self):
        out, err = run_with_keys([b"\x1b"])
        self.assertIn("layers", out)
        self.assertIn("navigation", out)
        self.assertIn("panes", out)
        self.assertIn("EXIT=0", err)

    def test_entering_a_layer_and_going_back(self):
        out, err = run_with_keys([b"p", b"\x1b", b"\x1b"])
        # The panes layer has items the root does not.
        self.assertIn("split right", out)
        self.assertIn("close pane", out)
        self.assertIn("EXIT=0", err)

    def test_an_action_is_executed_over_the_socket(self):
        out, err = run_with_keys([b"p", b"v"])
        self.assertIn("pane.split", err)
        self.assertIn("'direction': 'right'", err)
        self.assertIn("EXIT=0", err)

    def test_control_c_exits(self):
        out, err = run_with_keys([b"\x03"])
        self.assertIn("EXIT=0", err)

    def test_two_keys_in_one_read_are_both_handled(self):
        # A read from the terminal can return more than one keystroke.
        # Decoding the whole read as one key loses both of them: "pv" used to
        # arrive as a single unknown key, so the layer never opened and the
        # split never happened.
        out, err = run_with_keys([b"pv"])
        self.assertIn("pane.split", err)
        self.assertIn("'direction': 'right'", err)
        self.assertIn("EXIT=0", err)

    def test_the_terminal_is_restored_on_exit(self):
        # The overlay must put the tty back, otherwise the user's shell ends up
        # in raw mode after the popup closes.
        #
        # This has to be checked on the pty's line discipline, not on the
        # output. The restore block writes "\x1b[0m" whether or not
        # tcsetattr ran, so an assertion on the output passes even with the
        # restore deleted. The slave fd is kept open in the parent so it can
        # be inspected after the child has exited.
        import termios

        out, err, during, after = _run([b"\x1b"], record_termios=True)
        self.assertIn("EXIT=0", err)
        self.assertFalse(
            during[3] & termios.ICANON,
            "the overlay never entered raw mode, so the restore proves nothing",
        )
        self.assertTrue(
            after[3] & termios.ICANON,
            "the terminal was left in raw mode after the overlay exited",
        )

    def test_every_line_ends_with_crlf(self):
        # Raw mode clears OPOST, so ONLCR is off and a bare "\n" does not
        # return the cursor to column 0. Without explicit CRLF the overlay
        # renders as a diagonal staircase: each line starts where the previous
        # one ended. This is the regression guard for that.
        out, err = run_with_keys([b"p", b"\x1b", b"\x1b"])
        without_crlf = out.replace("\r\n", "")
        self.assertNotIn(
            "\n", without_crlf, "the overlay wrote a bare newline; the output would staircase"
        )
        self.assertIn("\r\n", out)

    def test_no_line_is_wider_than_the_terminal(self):
        # A line exactly as wide as the terminal leaves the cursor in the
        # last column, and the next character wraps it to column 0 of a new
        # row: every line after it lands a column to the left and the whole
        # layout falls apart. Every line has to be one column short of the
        # terminal's width.
        #
        # The frame's borders are part of the line, so they are part of the
        # budget: the frame has to fit *inside* it. 53 columns is the
        # default -- the popup asks for 70% of an 80 column terminal.
        for columns in (20, 40, 53, 80):
            out, err = run_with_keys([b"n", b"\x1b", b"\x1b"], columns=columns)
            self.assertIn("navigation", out)
            plain = [ANSI.sub("", line) for line in out.split("\r\n")]
            # The frame has to be there, or this test is not testing it.
            self.assertTrue(
                any(line.startswith("╭") for line in plain),
                "no frame was drawn at %d columns" % columns,
            )
            for line in out.split("\r\n"):
                self.assertLessEqual(
                    display_width(line),
                    columns - 1,
                    "a line is %d columns wide in a %d column terminal: %r"
                    % (display_width(line), columns, line),
                )

    def test_the_right_border_is_at_the_same_column_on_every_line(self):
        # The frame is only a frame if its right edge does not wander.
        for columns in (20, 40, 53, 80):
            out, err = run_with_keys([b"n", b"\x1b", b"\x1b"], columns=columns)
            edges = set()
            for line in out.split("\r\n"):
                plain = ANSI.sub("", line)
                if plain.startswith("│") and plain.endswith("│"):
                    edges.add(plain.rindex("│"))
                elif plain.startswith("╭") or plain.startswith("╰"):
                    edges.add(plain.rindex("╮" if plain.startswith("╭") else "╯"))
            self.assertTrue(edges, "no framed line at %d columns" % columns)
            self.assertEqual(
                len(edges), 1, "the right border moves: %r" % sorted(edges)
            )

    def test_the_chord_column_lines_up(self):
        # The chord used to start in a different column on every row,
        # because the description was as long as it liked.
        #
        # The sample has to hold more than one chord. With a single chord
        # the assertion below holds for any layout at all, so the test
        # could not fail: the ragged layout it guards against passed it.
        out, err = run_with_keys([b"p", b"\x1b", b"\x1b"], columns=80)
        columns = []
        for line in out.split("\r\n"):
            plain = ANSI.sub("", line)
            if "C-a" in plain:
                columns.append(plain.index("C-a"))
        self.assertTrue(columns, "no chord was rendered")
        self.assertGreaterEqual(
            len(columns),
            2,
            "the sample holds %d chord(s), so it cannot fail" % len(columns),
        )
        self.assertEqual(len(set(columns)), 1, "the chords do not line up")


class TestOverlayScrollingPty(unittest.TestCase):
    """The reference view has more rows than the screen has lines.

    The rows that fell off the bottom used to be simply gone, and the
    layers that overflow are the ones that hurt. This drives the real
    overlay in a real pty, at a height where the list does not fit, and
    checks that the last row can be reached.
    """

    # A keymap with more bindings than the screen has lines, so the
    # reference view cannot fit.
    DRIVER = r'''
import os, sys
sys.path.insert(0, "__SRCPATH__")
from managr import keymap as keymap_mod, overlay as overlay_mod, tree as tree_mod

bindings = {}
for index in range(40):
    action = "focus_pane_%02d" % index
    bindings[action] = keymap_mod.Binding(action, "focus pane %02d" % index, "f%02d" % index)
km = keymap_mod.Keymap(prefix="C-a", bindings=bindings)
tree = tree_mod.build(keymap=km, labels={})
# The last row of the reference view, so the test does not have to guess it.
sys.stderr.write("LAST=" + tree.reference.items[-1].desc + "\n")
sys.stderr.write("COUNT=" + str(len(tree.reference.items)) + "\n")

class FakeClient:
    def call(self, method, params=None):
        return {}

ctx = __import__("managr.actions", fromlist=["Context"]).Context(FakeClient())
overlay_mod.Overlay(tree, ctx).run()
'''.replace("__SRCPATH__", os.path.join(ROOT, "src"))

    def _run_driver(self, keys, rows=14, columns=53, timeout=20.0):
        out, err, _during, _after = run_in_pty(
            [sys.executable, "-c", self.DRIVER],
            keys,
            rows=rows,
            columns=columns,
            timeout=timeout,
        )
        return out, err

    def test_the_last_row_of_the_reference_view_can_be_reached(self):
        # "?" opens the reference view, then the page keys scroll it.
        out, err = self._run_driver([b"?"] + [b"\x1b[6~"] * 8 + [b"\x03"])
        match = re.search(r"LAST=(.*)", err)
        self.assertIsNotNone(match, "the overlay never started: %r" % err)
        last = match.group(1).strip()
        self.assertTrue(last, "the reference view has no rows")
        frame = ANSI.sub("", last_frame(out))
        self.assertIn(last, frame)
        # The first row is gone: the window really moved.
        self.assertNotIn("focus pane 00", frame)

    def test_the_position_is_shown_in_the_frame(self):
        out, err = self._run_driver([b"?"] + [b"\x03"])
        frame = ANSI.sub("", last_frame(out))
        self.assertRegex(frame, r"\d+/\d+", "the frame does not say where we are")

    def test_the_reference_view_still_fits_the_screen(self):
        out, err = self._run_driver([b"?"] + [b"\x03"])
        frame = ANSI.sub("", last_frame(out))
        lines = [line for line in frame.split("\r\n") if line]
        # The frame's bottom border is on the screen: a row drawn over it
        # would push it off.
        self.assertTrue(lines[-1].startswith("╰"), "the bottom border is gone: %r" % lines[-1])
        # One row short of the screen: every line ends with a newline, so
        # the last one puts the cursor past the last row, and a frame that
        # fills the screen scrolls by one.
        self.assertLessEqual(len(lines), 13)

    def test_the_breadcrumb_is_on_the_screen(self):
        # The breadcrumb is in the top border, so it is the first thing
        # that goes when the frame is a row too tall: the frame scrolls,
        # and the top of it leaves the screen.
        #
        # The scroll is modelled here: the bytes the overlay wrote still
        # hold the whole frame, and it is the terminal that scrolls.
        out, err = self._run_driver([b"?"] + [b"\x03"])
        frame = ANSI.sub("", last_frame(out))
        lines = [line for line in frame.split("\r\n") if line]
        visible = after_scroll(lines, 14)
        self.assertTrue(
            visible and visible[0].startswith("╭"),
            "the top border scrolled off the screen: %r" % (visible[:1],),
        )
        self.assertIn(
            "all bindings", visible[0], "the breadcrumb is not in the top border"
        )

    def test_the_right_border_stays_in_its_column_while_scrolling(self):
        # The position sits in the bottom border, so the border has to keep
        # its width: a border that moves shifts every row after it.
        out, err = self._run_driver([b"?"] + [b"\x1b[6~"] * 3 + [b"\x03"])
        edges = set()
        for line in out.split("\r\n"):
            plain = ANSI.sub("", line)
            if plain.startswith("│") and plain.endswith("│"):
                edges.add(plain.rindex("│"))
            elif plain.startswith("╭") or plain.startswith("╰"):
                edges.add(plain.rindex("╮" if plain.startswith("╭") else "╯"))
        self.assertTrue(edges, "no framed line was drawn")
        self.assertEqual(len(edges), 1, "the right border moves: %r" % sorted(edges))

    def test_no_line_is_wider_than_the_terminal_while_scrolling(self):
        out, err = self._run_driver([b"?"] + [b"\x1b[6~"] * 3 + [b"\x03"])
        for line in out.split("\r\n"):
            self.assertLessEqual(
                display_width(line),
                52,
                "a line is %d columns wide in a 53 column terminal: %r"
                % (display_width(line), line),
            )

    def test_the_filter_narrows_the_layer(self):
        # The filter is driven end to end: "/" opens it, the letters are
        # the query, and Enter accepts it.
        out, err = run_with_keys([b"p", b"/", b"split", b"\r", b"\x03"], timeout=8.0)
        frame = ANSI.sub("", last_frame(out))
        self.assertIn("split right", frame)
        self.assertNotIn("close pane", frame)

    def test_every_line_ends_with_crlf_while_filtering(self):
        out, err = run_with_keys([b"p", b"/", b"split", b"\r", b"\x03"], timeout=8.0)
        self.assertNotIn("\n", out.replace("\r\n", ""))


class TestSignalRestoresTerminal(unittest.TestCase):
    """A signal must not leave the tty in raw mode.

    `finally` does not run when a process is killed by a signal, so the
    terminal restore has to happen in the signal handler too.
    """

    DRIVER = r'''
import os, sys, termios, time
sys.path.insert(0, "__SRCPATH__")
from managr import keymap as keymap_mod, overlay as overlay_mod, tree as tree_mod

km = keymap_mod.Keymap(prefix="C-a", bindings={})
tree = tree_mod.build(keymap=km, labels={})

class FakeClient:
    def call(self, method, params=None):
        return {}

ctx = __import__("managr.actions", fromlist=["Context"]).Context(FakeClient())
surface = overlay_mod.Overlay(tree, ctx)
surface.run()
'''.replace("__SRCPATH__", os.path.join(ROOT, "src"))

    def test_sigterm_leaves_the_terminal_restored(self):
        import termios as termios_mod

        session = PtySession(
            [sys.executable, "-c", self.DRIVER], stderr=subprocess.DEVNULL
        )
        master, proc = session.master, session.proc

        # Keep reading, or the pty buffer fills and the overlay blocks on
        # write -- which is exactly what made the first version of this test
        # hang instead of failing.

        def drain():
            while proc.poll() is None:
                try:
                    if not select.select([master], [], [], 0.1)[0]:
                        continue
                    if not os.read(master, 65536):
                        return
                except OSError:
                    return

        # The first frame is drawn after raw mode is on; a fixed sleep was
        # too short under load, the same flake as test_config_layer's.
        session.read_until(lambda seen: FRAME_START in seen, 10, "the first frame")
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()

        during = termios_mod.tcgetattr(master)
        self.assertFalse(during[3] & termios_mod.ICANON, "the overlay never entered raw mode")

        proc.terminate()
        proc.wait(timeout=10)

        after = termios_mod.tcgetattr(master)
        self.assertTrue(
            after[3] & termios_mod.ICANON,
            "the terminal was left in raw mode after SIGTERM",
        )
        session.close()

    def test_sigterm_does_not_block_when_the_terminal_is_not_read(self):
        # The overlay writes to the pty. If nobody reads it, the pty's
        # output queue fills up and the overlay blocks in the middle of a
        # render. The signal handler must not write to the terminal either:
        # a write blocks exactly the same way, and a signal handler that
        # blocks means the process ignores SIGTERM and needs SIGKILL.
        import fcntl
        import struct
        import termios as termios_mod

        # The slave stays open here: the line discipline belongs to the pty,
        # and the output queue is how the test sees that the child is
        # blocked writing.
        session = PtySession(
            [sys.executable, "-c", self.DRIVER],
            stderr=subprocess.DEVNULL,
            keep_slave=True,
        )
        master, slave, proc = session.master, session.slave, session.proc
        try:
            # Let the overlay enter raw mode and render first. Writing to a
            # pty that still has pending input makes tcsetattr block on
            # macOS, and the test would be measuring the wrong thing.
            session.read_until(lambda seen: FRAME_START in seen, 10, "the first frame")

            # Fill the pty's output queue from this side, so the overlay's
            # next render cannot get out and the overlay blocks in the
            # middle of a write.
            os.set_blocking(slave, False)
            while True:
                try:
                    os.write(slave, b" " * 256)
                except BlockingIOError:
                    break
            os.set_blocking(slave, True)

            def feed():
                for _ in range(20):
                    try:
                        os.write(master, b"p")
                    except OSError:
                        return
                    time.sleep(0.05)

            feeder = threading.Thread(target=feed, daemon=True)
            feeder.start()
            time.sleep(1.0)

            if sys.platform.startswith("linux"):
                # Linux reports the pty's output queue as 0, so the queue
                # cannot show the overlay is blocked. Ask the kernel which
                # syscall the overlay is in: idle in read(2) would pass a
                # CPU-idleness check, and only write(2) proves the block.
                import platform

                write_number = {"aarch64": 64, "x86_64": 1}.get(platform.machine())
                if write_number is None:
                    self.skipTest("no write(2) number known for %s" % platform.machine())
                self.assertEqual(
                    _syscall_of(proc.pid),
                    write_number,
                    "the overlay is not blocked in write(2)",
                )
            else:
                queued = struct.unpack(
                    "i", fcntl.ioctl(slave, termios_mod.TIOCOUTQ, b"\0" * 4)
                )[0]
                self.assertGreater(queued, 0, "the pty's output queue was empty")

            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                self.fail(
                    "the overlay ignored SIGTERM: the signal handler blocked on a write"
                )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            session.close()


class TestNavigatrPty(unittest.TestCase):
    """The navigatr, end to end, in a real pty.

    The unit tests drive the overlay's state machine; this one drives the
    real thing through a terminal: the tree is drawn, the cursor is on the
    screen, and the jump goes out over the socket.
    """

    DRIVER = r'''
import os, sys
sys.path.insert(0, "__SRCPATH__")
from managr import keymap as keymap_mod, overlay as overlay_mod, tree as tree_mod

class FakeClient:
    def __init__(self):
        self.calls = []
    def lists(self):
        return {
            "workspaces": [
                {"workspace_id": "w1", "label": "dev", "focused": True},
                {"workspace_id": "w2", "label": "ops", "focused": False},
            ],
            "tabs": [
                {"tab_id": "w1:t1", "label": "code", "focused": True, "workspace_id": "w1"},
                {"tab_id": "w2:t1", "label": "main", "focused": False, "workspace_id": "w2"},
            ],
            "panes": [
                {"pane_id": "w1:p1", "focused": True, "workspace_id": "w1",
                 "tab_id": "w1:t1", "agent": "opencode", "agent_status": "idle",
                 "cwd": "/tmp/dev", "terminal_title_stripped": "OC | dev"},
                {"pane_id": "w2:p1", "focused": False, "workspace_id": "w2",
                 "tab_id": "w2:t1", "cwd": "/tmp/ops", "terminal_title_stripped": "bash"},
            ],
            "agents": [
                {"agent": "opencode", "agent_status": "idle", "pane_id": "w1:p1",
                 "terminal_title_stripped": "OC | dev"},
            ],
        }
    def call(self, method, params=None):
        self.calls.append((method, params))
        lists = self.lists()
        if method == "session.snapshot":
            return {"snapshot": lists}
        if method == "workspace.list":
            return {"workspaces": lists["workspaces"]}
        if method == "tab.list":
            return {"tabs": lists["tabs"]}
        if method == "pane.list":
            return {"panes": lists["panes"]}
        if method == "agent.list":
            return {"agents": lists["agents"]}
        return {}

km = keymap_mod.Keymap(prefix="C-a", bindings={})
tree = tree_mod.build(keymap=km, labels={})
client = FakeClient()
ctx = __import__("managr.actions", fromlist=["Context"]).Context(client)
overlay_mod.Overlay(tree, ctx).run()
sys.stderr.write("CALLS=" + repr(client.calls) + "\n")
'''.replace("__SRCPATH__", os.path.join(ROOT, "src"))

    def _run_driver(self, keys, rows=24, columns=80, timeout=20.0):
        out, err, _during, _after = run_in_pty(
            [sys.executable, "-c", self.DRIVER],
            keys,
            rows=rows,
            columns=columns,
            timeout=timeout,
        )
        return out, err

    def test_the_navigatr_draws_the_tree_of_the_session(self):
        out, err = self._run_driver([b"j", b"\x03"])
        frame = ANSI.sub("", last_frame(out))
        self.assertIn("dev", frame)
        self.assertIn("code", frame)
        self.assertIn("OC | dev", frame)
        self.assertIn("opencode", frame)
        self.assertIn("ops", frame)
        self.assertIn("╭─ places ", frame)

    def test_the_cursor_is_on_the_screen(self):
        # The cursor is the band: a background colour on one row.
        out, err = self._run_driver([b"j", b"\x03"])
        self.assertIn("\x1b[48;", last_frame(out), "the cursor is not visible")

    def test_the_names_open_outward_in_a_real_terminal(self):
        # Each level is indented further: the tree's names are not all in
        # one column, at a narrow width or a wide one.
        for columns in (40, 80):
            out, err = self._run_driver([b"j", b"x", b"x", b"\x03"], columns=columns)
            frame = ANSI.sub("", last_frame(out))
            starts = set()
            for line in frame.split("\r\n"):
                for name in ("ops", "bash"):
                    if name in line and line.startswith("│"):
                        starts.add(line.index(name))
            self.assertEqual(
                len(starts), 2, "the tree does not open at %d columns: %r" % (columns, starts)
            )

    def test_the_root_lists_the_navigatr_with_its_key(self):
        # The key that opens the navigatr used to be a hidden constant.
        # It is in the root now, with the key beside it.
        out, err = self._run_driver([b"\x03"])
        frame = ANSI.sub("", last_frame(out))
        self.assertIn("places", frame, "the root does not list the navigatr")
        rows = [line for line in frame.split("\r\n") if "places" in line]
        self.assertTrue(rows)
        # The key is in the row, at the start of it.
        self.assertRegex(rows[0], r"\bj\b")

    def test_escape_leaves_the_navigatr_and_the_overlay_stays_open(self):
        out, err = self._run_driver([b"j", b"\x1b", b"\x03"])
        frames = out.split("\x1b[H\x1b[2J")
        # The last frame is the one the user is left looking at: the root
        # layer again, because Escape left the navigatr.
        after = ANSI.sub("", frames[-1])
        # The root's border is a plain rule: no breadcrumb, so no title and
        # no "places". The hint does not name the navigatr either: the root
        # lists it as an entry, so the word is on the screen -- but the
        # overlay is not in it.
        self.assertRegex(after, r"(?m)^╭─+╮")
        self.assertNotIn("╭─ places", after)
        self.assertNotIn("the spaces, tabs and panes", after)
        # And the overlay is still running: the process only stopped
        # because the test sent ctrl-c.
        self.assertNotIn("Traceback", err)

    def test_enter_jumps_and_closes_the_overlay(self):
        # `x` folds every space, so a space is a stop, and `1` puts the
        # cursor on the first one.
        out, err = self._run_driver([b"j", b"x", b"1", b"\r", b"\x03"])
        self.assertIn("'workspace.focus'", err)
        self.assertIn("'workspace_id': 'w1'", err)

    def test_every_line_ends_with_crlf(self):
        out, err = self._run_driver([b"j", b"\x03"])
        self.assertNotIn("\n", out.replace("\r\n", ""))

    def test_no_line_is_wider_than_the_terminal(self):
        for columns in (20, 40, 53, 80):
            out, err = self._run_driver([b"j", b"\x03"], columns=columns)
            for line in out.split("\r\n"):
                self.assertLessEqual(
                    display_width(line),
                    columns - 1,
                    "a line is %d columns wide in a %d column terminal: %r"
                    % (display_width(line), columns, line),
                )

    def test_the_right_border_is_at_the_same_column_on_every_line(self):
        for columns in (20, 40, 53, 80):
            out, err = self._run_driver([b"j", b"\x03"], columns=columns)
            edges = set()
            for line in out.split("\r\n"):
                plain = ANSI.sub("", line)
                if plain.startswith("│") and plain.endswith("│"):
                    edges.add(plain.rindex("│"))
                elif plain.startswith("╭") or plain.startswith("╰"):
                    edges.add(plain.rindex("╮" if plain.startswith("╭") else "╯"))
            self.assertTrue(edges, "no framed line at %d columns" % columns)
            self.assertEqual(
                len(edges), 1, "the right border moves at %d columns: %r"
                % (columns, sorted(edges))
            )

    def test_the_agents_list_draws_the_agents_of_the_session(self):
        # The second navigatr: the same program, a flat list.
        out, err = self._run_driver([b"a", b"\x03"])
        frame = ANSI.sub("", last_frame(out))
        self.assertIn("╭─ agents ", frame)
        self.assertIn("opencode", frame)
        # The status is a glyph and a word.
        self.assertIn("●", frame)
        self.assertIn("idle", frame)
        # And the footer says which keys do what.
        self.assertIn("1-9 agent", frame)

    def test_enter_on_an_agent_jumps_to_its_pane(self):
        # `agent.focus` takes the agent's pane: the parameter name was read
        # off the live server.
        out, err = self._run_driver([b"a", b"\r", b"\x03"])
        self.assertIn("'agent.focus'", err)
        self.assertIn("'target': 'w1:p1'", err)

    def test_no_line_is_wider_than_the_terminal_in_the_agents_list(self):
        for columns in (20, 40, 53, 80):
            out, err = self._run_driver([b"a", b"\x03"], columns=columns)
            for line in out.split("\r\n"):
                self.assertLessEqual(
                    display_width(line),
                    columns - 1,
                    "a line is %d columns wide in a %d column terminal: %r"
                    % (display_width(line), columns, line),
                )


class TestTuiPty(unittest.TestCase):
    """The TUI keys, end to end, in a real pty.

    The launcher is made to fail here, so the keys take the fallback: the
    overlay is replaced by the program. The checks are about what is
    left: the fake program ran in the pane's directory, on a cooked
    terminal, as the same process (a replaced one, not a child), and the
    overlay never drew another frame or reached its own exit.
    """

    DRIVER = r'''
import fcntl, os, sys, termios
# A popup's pty is its controlling terminal, so ctrl-c there is a SIGINT to
# the foreground group. A bare pty is not, and the test would not reach the
# program.
os.setsid()
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
sys.path.insert(0, "__SRCPATH__")
from managr import keymap as keymap_mod, overlay as overlay_mod, tree as tree_mod, actions as actions_mod, tuipopup
tuipopup.spawn_launcher = __LAUNCHER__

class FakeClient:
    def call(self, method, params=None):
        return {}

with open(os.environ["TUI_OUT"] + ".managr-pid", "w") as handle:
    handle.write(str(os.getpid()))
km = keymap_mod.Keymap(prefix="C-a", bindings={})
tree = tree_mod.build(keymap=km, labels={})
ctx = actions_mod.Context(FakeClient(), workspace_id="w1", tab_id="w1:t1", pane_id="w1:p1", cwd=__CWD__)
code = overlay_mod.Overlay(tree, ctx).run()
sys.stderr.write("EXIT=" + str(code) + "\n")
'''

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = os.path.join(self.dir, "bin")
        self.empty = os.path.join(self.dir, "empty")
        self.pane_dir = os.path.join(self.dir, "project")
        self.out = os.path.join(self.dir, "ran")
        for path in (self.bin, self.empty, self.pane_dir):
            os.mkdir(path)
        # The fake records where it was started and which process it is.
        # With TUI_WAIT set it waits for a ctrl-c, which it traps and
        # reports, so the test can tell the signal reached the program.
        for name in ("lazygit", "btop", "yazi", "hunk", "lazydocker"):
            fake = os.path.join(self.bin, name)
            with open(fake, "w", encoding="utf-8") as handle:
                handle.write(
                    "#!/bin/sh\n"
                    'pwd -P > "$TUI_OUT.cwd"\n'
                    'echo $$ > "$TUI_OUT.pid"\n'
                    'echo "$0" > "$TUI_OUT.name"\n'
                    "stty -a | tr ' ' '\\n' | grep -qx icanon && printf 'COOKED\\r\\n'\n"
                    'if [ -n "$TUI_WAIT" ]; then\n'
                    "  trap 'printf \"TUI-INT\\r\\n\"; exit 0' INT\n"
                    "  sleep 2 &\n"
                    "  wait\n"
                    "fi\n"
                    'printf "TUI-RAN\\r\\n"\n'
                )
            os.chmod(fake, 0o755)
        # The fake's own directory comes first, and the rest of the PATH
        # stays: the fake calls `sleep` and `stty`.
        patcher = mock.patch.dict(
            os.environ,
            {
                "PATH": self.bin + os.pathsep + os.environ.get("PATH", ""),
                "TUI_OUT": self.out,
                "HERDR_PLUGIN_CONFIG_DIR": self.dir,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    # The launcher cannot start: the keys fall back to the exec.
    LAUNCHER = "lambda name, cwd, argv=None: False"

    def _run(self, keys):
        driver = self.DRIVER.replace("__SRCPATH__", os.path.join(ROOT, "src"))
        driver = driver.replace("__CWD__", repr(self.pane_dir))
        driver = driver.replace("__LAUNCHER__", self.LAUNCHER)
        out, err, _during, _after = _run(keys, driver=driver)
        return out, err

    def _read(self, suffix):
        with open("%s.%s" % (self.out, suffix), encoding="utf-8") as handle:
            return handle.read().strip()

    def test_each_key_runs_its_program_in_the_panes_directory_and_managr_is_gone(self):
        for key, name in (
            (b"l", "lazygit"), (b"b", "btop"), (b"y", "yazi"), (b"h", "hunk"), (b"d", "lazydocker"),
        ):
            out, err = self._run([key])
            self.assertIn("TUI-RAN", out, name)
            self.assertEqual(
                os.path.realpath(self._read("cwd")), os.path.realpath(self.pane_dir), name
            )
            self.assertEqual(os.path.basename(self._read("name")), name)
            # The program is the overlay's own process, replaced: the same
            # pid. Nothing is left that could draw the overlay again.
            self.assertEqual(self._read("pid"), self._read("managr-pid"), name)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(self._read("managr-pid")), 0)
            self.assertNotIn("EXIT=", err, "%s: the overlay came back" % name)
            after = out[out.find("TUI-RAN"):]
            self.assertNotIn("navigation", ANSI.sub("", after), name)
            self.assertNotIn("\x1b[H\x1b[2J", after, name)

    def test_the_program_gets_a_cooked_terminal_and_the_name_as_its_title(self):
        out, _err = self._run([b"l"])
        self.assertIn("COOKED", out)
        title = out.find("\x1b]2;lazygit\x07")
        self.assertGreaterEqual(title, 0, "the title escape was not written")
        self.assertLess(title, out.find("TUI-RAN"))

    def test_ctrl_c_reaches_the_program(self):
        with mock.patch.dict(os.environ, {"TUI_WAIT": "1"}):
            out, err = self._run([b"l", b"\x03"])
        self.assertIn("TUI-INT", out, "ctrl-c did not reach the program")
        self.assertNotIn("EXIT=", err)

    def test_without_the_program_the_overlay_says_so_and_stays_open(self):
        with mock.patch.dict(os.environ, {"PATH": self.empty}):
            out, err = self._run([b"l", b"\x1b"])
        self.assertIn("lazygit is not installed", ANSI.sub("", out))
        self.assertIn("EXIT=0", err)


class TestTuiPopupPty(TestTuiPty):
    """The same keys when the launcher starts: the popup is the tool's own.

    The overlay does not become the program: it ends with a clean exit and
    hands the launcher the tool's name and the pane's directory. No program
    runs in the overlay's process.
    """

    LAUNCHER = (
        "lambda name, cwd, argv=None: (open(os.environ['TUI_OUT'] + '.launch', 'w')"
        ".write(name + '|' + cwd + ('|' + ' '.join(argv) if argv is not None else '')),"
        " True)[1]"
    )

    def test_a_user_entry_asks_for_the_generic_popup_with_its_argv(self):
        # gitui is not bundled: it has no titled pane, so the launcher is
        # given its argv for the generic one, and the overlay does not exec.
        fake = os.path.join(self.bin, "gitui")
        shutil.copy(os.path.join(self.bin, "lazygit"), fake)
        with open(os.path.join(self.dir, "layers.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[tui]]\nkey = "g"\nname = "gitui"\n'
                'command = ["gitui", "--watch"]\nsplit_key = ""\n'
            )
        out, err = self._run([b"g"])
        self.assertEqual(
            self._read("launch"), "gitui|%s|gitui --watch" % self.pane_dir
        )
        self.assertIn("EXIT=0", err)
        self.assertNotIn("TUI-RAN", out)

    def test_each_key_closes_the_overlay_and_asks_for_its_tools_popup(self):
        for key, name in (
            (b"l", "lazygit"), (b"b", "btop"), (b"y", "yazi"), (b"h", "hunk"), (b"d", "lazydocker"),
        ):
            out, err = self._run([key])
            self.assertEqual(self._read("launch"), "%s|%s" % (name, self.pane_dir))
            self.assertIn("EXIT=0", err, name)
            self.assertNotIn("TUI-RAN", out, name)
            self.assertFalse(os.path.exists(self.out + ".pid"), name)

    # The base class's tests are about the exec, which this path never takes.
    test_each_key_runs_its_program_in_the_panes_directory_and_managr_is_gone = None
    test_the_program_gets_a_cooked_terminal_and_the_name_as_its_title = None
    test_ctrl_c_reaches_the_program = None


if __name__ == "__main__":
    unittest.main(verbosity=2)
