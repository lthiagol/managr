"""What the test suites and the live scripts share.

Written once, so a fix to the pty loop, the width measure or the overlay
harness lands in every caller. The scripts import this file the way they
import `src`: by putting `tests/` on the path first.

Nothing here is a test. The width measure in particular is kept apart from
`table.visible_width` on purpose: a test that asks the code under test how
wide its own output is proves nothing.
"""

import contextlib
import fcntl
import io
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
import unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from managr import actions as actions_mod  # noqa: E402
from managr import overlay as overlay_mod  # noqa: E402


# The escape sequences a terminal program writes: CSI, OSC and the two-byte
# ones. The checks look at the text the terminal shows, not at the bytes.
ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)


def visible(text):
    """`text` without the escape sequences: what the terminal shows."""
    return ANSI.sub("", text)


def display_width(text):
    """The number of terminal columns `text` occupies, measured here.

    A character is not a column: a CJK title is one character and two
    columns, and a combining mark takes no column of its own.
    """
    plain = ANSI.sub("", text)
    width = 0
    for char in plain:
        if unicodedata.combining(char):
            continue
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def snapshot_of(session):
    """The `session.snapshot` reply that the four list replies in `session` make up.

    A fake holds the session as the four list calls answer it. The navigatrs
    read it in one call, so a fake answers that call with the same four lists.
    """
    snapshot = {}
    for call in (
        actions_mod.LIST_WORKSPACES,
        actions_mod.LIST_ALL_TABS,
        actions_mod.LIST_PANES,
        actions_mod.LIST_AGENTS,
    ):
        reply = session.get(call.method) or {}
        snapshot[call.result_key] = reply.get(call.result_key, [])
    return {"type": "session_snapshot", "snapshot": snapshot}


def stderr_of(call, *args, **kwargs):
    """What `call` writes to stderr."""
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        call(*args, **kwargs)
    return buffer.getvalue()


def after_scroll(lines, rows):
    """What the terminal shows after the overlay wrote `lines`.

    Every line the overlay writes ends with a newline, so the cursor ends
    up on the row *after* the last line. When that row is past the bottom
    of the screen, the terminal scrolls by one row and the top line goes
    off the top.

    A test that only looks at the bytes the overlay wrote cannot see
    this: the frame is all there, and it is the terminal that scrolls.
    """
    if len(lines) >= rows:
        return lines[len(lines) - rows + 1 :]
    return lines


# -- the overlay harness ----------------------------------------------------


def make_overlay(
    tree,
    client=None,
    rows=None,
    columns=None,
    layer_id=None,
    visuals=None,
    out=None,
    **context
):
    """An Overlay on `tree`, sized `columns` x `rows` when both are given.

    `layer_id` opens that layer, the way the overlay does when a key enters
    it: the stack is the path below the root. Keyword arguments other than
    these go to the Context (`workspace_id`, `cwd`, ...).
    """
    overlay = overlay_mod.Overlay(
        tree,
        actions_mod.Context(client, **context),
        out=out,
        visuals=visuals,
    )
    if rows is not None and columns is not None:
        overlay._size = lambda: (columns, rows)
    if layer_id is not None:
        overlay.layer_id = layer_id
        overlay.stack = [] if layer_id == "root" else [layer_id]
    return overlay


def render_raw(overlay):
    """What the overlay writes for one frame, escape sequences and all."""
    out = io.StringIO()
    overlay.out = out
    overlay.render()
    return out.getvalue()


def screen_of(overlay):
    """What is on screen after one frame, without the escape sequences."""
    return visible(render_raw(overlay))


def border_lines(screen):
    """The top and bottom border lines of a screen: the frame's two edges.

    A body row starts with the frame's vertical bar, so the corner is what
    picks out a border. The text is in the lines; the colour is not.
    """
    return [
        line
        for line in ANSI.sub("", screen).split("\r\n")
        if line[:1] in ("╭", "╰")
    ]


# -- the pty ----------------------------------------------------------------


def _set_size(fd, rows, columns):
    """Give a pty a window size. Not fatal: the overlay has a fallback."""
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    except Exception:  # noqa: BLE001 - not fatal, the overlay has a fallback
        pass


class PtySession:
    """A child process on a pty we hold the master of.

    The child's stdin and stdout are the slave; stderr is a pipe unless
    `stderr` says otherwise. The slave is closed here unless `keep_slave`
    is set: the line discipline belongs to the pty, and a test that reads
    the terminal's mode needs the slave open while the child runs.
    """

    def __init__(
        self, argv, rows=24, columns=80, cwd=None, stderr=subprocess.PIPE, keep_slave=False
    ):
        self.master, slave = pty.openpty()
        _set_size(slave, rows, columns)
        self.proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=slave,
            stderr=stderr,
            cwd=cwd,
            close_fds=True,
        )
        self.slave = slave if keep_slave else None
        if not keep_slave:
            os.close(slave)

    def send(self, key):
        """Write one key. False when the child has already gone."""
        try:
            os.write(self.master, key)
            return True
        except OSError:
            return False

    def drain(self, quiet=0.05):
        """Read what the child wrote, until `quiet` seconds pass with nothing.

        The pty's buffer is small: a child that is never read blocks on its
        next write and stops answering keys, so the output is read as it
        comes, not only at the end.
        """
        output = b""
        while select.select([self.master], [], [], quiet)[0]:
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
        return output

    def wait(self, timeout):
        """Wait for the child; kill it if it does not end in `timeout`."""
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def close(self):
        """Close the pty. Returns what the child wrote to stderr (a pipe only)."""
        for fd in (self.slave, self.master):
            if fd is not None:
                os.close(fd)
        self.slave = None
        stderr = ""
        if self.proc.stderr is not None:
            stderr = self.proc.stderr.read().decode("utf-8", "replace")
            self.proc.stderr.close()
        return stderr


def run_in_pty(
    argv,
    keys=(),
    rows=24,
    columns=80,
    timeout=6.0,
    pre_wait=0.4,
    key_gap=0.25,
    tail=0.3,
    cwd=None,
    record_termios=False,
):
    """Run `argv` in a pty, send `keys` one at a time, return what it did.

    Returns (output, stderr, during, after). `during` and `after` are the
    pty's termios while the child ran and after it exited, when
    `record_termios` is set; both are read while the master is still open,
    because on Linux tcgetattr on the slave fails with EIO once the master
    is closed. Otherwise they are None.

    The sleeps are arguments because the callers differ on them: the
    overlay needs `pre_wait` to enter raw mode, and a key is sent only
    after the previous frame is drawn (`key_gap`). `tail` is how long the
    output is read after the last key (0 for none).
    """
    session = PtySession(
        argv, rows=rows, columns=columns, cwd=cwd, keep_slave=record_termios
    )
    output = b""
    time.sleep(pre_wait)
    during = None
    if record_termios:
        during = termios.tcgetattr(session.slave)
    for key in keys:
        if not session.send(key):
            break
        time.sleep(key_gap)
        output += session.drain()
    if tail:
        output += session.drain(tail)
    session.wait(timeout)
    after = None
    if record_termios:
        after = termios.tcgetattr(session.slave)
    stderr = session.close()
    return output.decode("utf-8", "replace"), stderr, during, after
