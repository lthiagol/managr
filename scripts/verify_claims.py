#!/usr/bin/env python3
"""Independently verify the fixes, by breaking the code on purpose.

This does not trust anyone's report -- not the agent's, not the tests'. Every
fix gets a revert-check: the code is reverted in a scratch copy of the tree
and the copied test suite has to fail. A guard that stays green when the bug
is back proves nothing.

The copy has to be the working directory when the tests run: a test computes
ROOT from its own __file__, so running it from anywhere else exercises the
original source and proves nothing.

    python3 scripts/verify_claims.py
"""

import concurrent.futures
import inspect
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))

# The checks below look at the text the terminal shows, not at the bytes:
# the overlay is coloured, and a check for a piece of text must not fail
# because of an escape sequence in the middle of it.
from support import run_in_pty, visible  # noqa: E402

RESULTS = []

# The guards run in worker threads. Each one reports into its own list (so
# the summary keeps main()'s order whatever finishes first) and prints its
# line as it finishes, under a lock so two lines never interleave.
_LOCAL = threading.local()
_PRINT_LOCK = threading.Lock()

# A guard PASSES when its suite FAILS, so a pty test that times out under
# load would be a false pass. The pty runs therefore never overlap: they go
# to one serial lane, and this lock holds the line even for a guard put in
# the wrong lane.
PTY_SUITE = "test_overlay_pty.py"
PTY_LOCK = threading.Lock()
# What drives a pty, in a guard's own source or in a suite's file.
PTY_MARKERS = ("drive(", "run_in_pty(", "PtySession(")


# Set once the run is interrupted: a suite killed by the same Ctrl-C exits
# non-zero, and a guard reading that as "the suite failed as it should" would
# print a PASS it never earned.
_STOP = threading.Event()


def say(text):
    with _PRINT_LOCK:
        print(text, flush=True)


def report(name, ok, detail=""):
    if _STOP.is_set():
        return
    sink = getattr(_LOCAL, "results", None)
    (RESULTS if sink is None else sink).append((name, ok, detail))
    say("  %s %s%s" % ("PASS" if ok else "FAIL", name, ("  -- " + detail) if detail else ""))


def jobs():
    """Workers for the parallel lane: VERIFY_JOBS, else one per core but one,
    which is left to the pty lane. VERIFY_JOBS=1 runs everything serially."""
    value = os.environ.get("VERIFY_JOBS", "")
    if value.strip():
        return max(1, int(value))
    return max(1, (os.cpu_count() or 1) - 1)


_PTY_SUITES = {}
_PTY_SUITES_LOCK = threading.Lock()


def is_pty_suite(suite, tests_dir=None):
    """Whether a suite drives a pty, read from the suite's own file.

    Not a list of names: test_config_layer.py drove a pty from the parallel
    lane, flaked under load, and inside a guard run that flake is a false
    pass. Any suite that calls the pty driver is a pty suite.
    """
    path = os.path.join(tests_dir or os.path.join(ROOT, "tests"), suite)
    with _PTY_SUITES_LOCK:
        if path not in _PTY_SUITES:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    text = handle.read()
                _PTY_SUITES[path] = any(marker in text for marker in PTY_MARKERS)
            except OSError:
                # A suite that cannot be read is not known to be safe.
                _PTY_SUITES[path] = True
        return _PTY_SUITES[path]


def is_pty_guard(guard):
    """Whether a guard runs a pty: a pty suite, or a pty of its own."""
    try:
        source = inspect.getsource(guard)
    except (OSError, TypeError):
        # A guard whose source cannot be read is not known to be safe.
        return True
    if any(marker in source for marker in PTY_MARKERS):
        return True
    return any(is_pty_suite(suite) for suite in SUITE_NAME.findall(source))


def _run_one(guard):
    _LOCAL.results = []
    try:
        guard()
    except Exception as error:  # a guard that crashes is a failed guard
        report(getattr(guard, "__name__", repr(guard)), False, "crashed: %r" % (error,))
    finally:
        results, _LOCAL.results = _LOCAL.results, None
    return results


def run_guards(guards, workers):
    """Run every guard; return their results in the order of `guards`.

    With one worker everything runs in order on this thread. Otherwise the pty
    guards share one serial lane and the rest share `workers` threads; the
    guards work in their own scratch copies and in subprocesses, so the
    threads share nothing but the print lock.
    """
    _STOP.clear()
    if workers <= 1:
        return [r for guard in guards for r in _run_one(guard)]
    serial = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    parallel = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        futures = [
            (serial if is_pty_guard(guard) else parallel).submit(_run_one, guard)
            for guard in guards
        ]
        return [r for future in futures for r in future.result()]
    except BaseException:
        # Ctrl-C (or anything else) stops the run: the queued guards are
        # dropped, and the ones already running report nothing.
        _STOP.set()
        serial.shutdown(wait=True, cancel_futures=True)
        parallel.shutdown(wait=True, cancel_futures=True)
        raise
    finally:
        serial.shutdown()
        parallel.shutdown()


# The suites preflight ran green. None until preflight runs: a guard called on
# its own (a single-guard run) then preflights its suite on demand. Once set,
# a guard whose suite is not in it fails, however that suite was named: the
# scan in guard_suites only finds quoted names, so this is what closes it.
PREFLIGHTED = None
_ON_DEMAND = {}
_ON_DEMAND_LOCK = threading.Lock()

SUITE_NAME = re.compile(r"""["'](test_[a-z_]+\.py)["']""")


def guard_suites(guards):
    """The suites the guards run, in first-named order."""
    suites = []
    for guard in guards:
        try:
            source = inspect.getsource(guard)
        except (OSError, TypeError):
            continue
        for suite in SUITE_NAME.findall(source):
            if suite not in suites:
                suites.append(suite)
    return suites


def preflight(guards, workers):
    """Run every suite the guards name, unbroken; return the red ones.

    A guard passes when its suite fails, so a suite that is already red (a
    broken runner, the environment, load) would make every guard on it a
    false pass. A pty suite still runs alone: run_tests holds PTY_LOCK.
    """
    global PREFLIGHTED
    suites = guard_suites(guards)
    PREFLIGHTED = set()
    if not suites:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        outcomes = list(pool.map(run_tests, suites))
    red = []
    for suite, (passed, output) in zip(suites, outcomes):
        if not passed:
            red.append(suite)
            say(output[-2000:])
        else:
            PREFLIGHTED.add(suite)
    return red


def suite_is_green(suite):
    """Whether `suite` passed unbroken: from preflight, or, in a single-guard
    run where preflight never ran, from one unbroken run of it, cached."""
    if PREFLIGHTED is not None:
        return suite in PREFLIGHTED
    with _ON_DEMAND_LOCK:
        if suite not in _ON_DEMAND:
            passed, output = run_tests(suite)
            if not passed:
                say(output[-2000:])
            _ON_DEMAND[suite] = passed
        return _ON_DEMAND[suite]


def run_tests(suite, cwd=None):
    """Run a test file. With `cwd`, run it from there so that the test's own
    ROOT resolves to the copy, not to the original source tree."""
    if cwd:
        path = os.path.join("tests", suite)
    else:
        path = os.path.join(ROOT, "tests", suite)
    # Fail fast: one failure is all a guard needs. Most suites build their own
    # TextTestRunner and ignore `-f`, so the runner's default is changed
    # before the suite runs, as itself, under __main__.
    command = [sys.executable, "-c", FAILFAST, path]
    lock = PTY_LOCK if is_pty_suite(suite) else _NO_LOCK
    with lock:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            cwd=cwd or os.path.join(ROOT),
        )
    return proc.returncode == 0, proc.stdout + proc.stderr


FAILFAST = r'''
import os, runpy, sys, unittest
_init = unittest.TextTestRunner.__init__
def _failfast(self, *args, **kwargs):
    _init(self, *args, **kwargs)
    self.failfast = True
unittest.TextTestRunner.__init__ = _failfast
path = sys.argv[1]
sys.argv = [path]
sys.path[0] = os.path.dirname(os.path.abspath(path))
runpy.run_path(path, run_name="__main__")
'''


class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_NO_LOCK = _NoLock()


def copy_tree():
    """A scratch copy of the plugin, to break on purpose.

    The compiled caches are left out: a stale `.pyc` whose recorded
    timestamp and size still match the broken file is used instead of the
    file, and the suite then passes for the wrong reason.
    """
    work = tempfile.mkdtemp(prefix="managr-verify-")
    ignore = shutil.ignore_patterns("__pycache__")
    for name in ("src", "tests", "bin", "scripts"):
        shutil.copytree(
            os.path.join(ROOT, name), os.path.join(work, name), ignore=ignore
        )
    shutil.copy2(
        os.path.join(ROOT, "herdr-plugin.toml"), os.path.join(work, "herdr-plugin.toml")
    )
    return work


def break_code(work, edits):
    """Break the code in a copy. Returns None, or why it could not."""
    for relpath, old, new in edits:
        target = os.path.join(work, relpath)
        with open(target, "r", encoding="utf-8") as handle:
            text = handle.read()
        if old not in text:
            return "could not find the code to revert in %s" % relpath
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(text.replace(old, new, 1))
    return None


def check_revert(name, edits, suite, description):
    """Break the code in a copy and confirm the copied suite catches it.

    `edits` is a list of (relative path, old, new). Every one of them has to
    apply: a revert that does not match anything would leave the code
    untouched, and the suite would pass for the wrong reason. `description`
    names what was reverted, and the report says so.
    """
    if not suite_is_green(suite):
        # A guard passes when its suite fails: on a suite not known to be
        # green unbroken, a pass would prove nothing.
        report(name, False, "suite %s was not preflighted" % suite)
        return
    work = copy_tree()
    try:
        problem = break_code(work, edits)
        if problem is not None:
            report(name, False, problem)
            return
        passed, output = run_tests(suite, cwd=work)
        if passed:
            report(name, False, "the suite still passed, so the guard is fake")
            say(output[-2000:])
        else:
            report(name, True, "%s: the suite failed as it should" % description)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def drive(keys, columns=100, rows=30):
    """Run the overlay in a pty, send `keys`, return (output, stderr)."""
    driver = r'''
import os, sys
sys.path.insert(0, "__SRC__")
from managr import keymap as km, overlay as ov, tree as tr
kmk = km.Keymap(prefix="C-a", bindings={
    "focus_pane_left": km.Binding("focus_pane_left", "focus left", "h"),
    "split_vertical": km.Binding("split_vertical", "split right", "v"),
})
tree = tr.build(keymap=kmk, labels={})
class C:
    def __init__(self): self.calls = []
    def call(self, m, p=None):
        self.calls.append((m, p))
        # Report as it happens: a keep=true action never returns, so printing
        # after run() would never happen.
        sys.stderr.write("CALL " + m + "\n")
        sys.stderr.flush()
        return {"type": "pane_focus_direction", "focus": {"changed": True}}
ctx = __import__("managr.actions", fromlist=["Context"]).Context(C())
ov.Overlay(tree, ctx).run()
sys.stderr.write("CALLS=" + repr(ctx.client.calls) + "\n")
'''.replace("__SRC__", os.path.join(ROOT, "src"))

    with PTY_LOCK:
        output, stderr, _during, _after = run_in_pty(
            [sys.executable, "-c", driver],
            keys,
            rows=rows,
            columns=columns,
            timeout=5,
            tail=0,
            cwd=ROOT,
        )
    return output, stderr


# -- the fixes, checked by reverting them ---------------------------------

# A reader that decodes a whole read as one key: the bug the KeyReader was
# written to fix.
NAIVE_READER = '''class KeyReader:
    """The reader before the fix: the whole read is one key."""

    def __init__(self, fd, escape_timeout=ESC_TIMEOUT):
        self.fd = fd
        self.escape_timeout = escape_timeout
        self._buffer = b""

    def feed(self, data):
        self._buffer += data

    def keys(self):
        if not self._buffer:
            return
        key = decode(self._buffer)
        self._buffer = b""
        yield key

    def next_key(self):
        if not self._buffer:
            return None
        key = decode(self._buffer)
        self._buffer = b""
        return key


'''


def check_multikey():
    """Two keys in one write must both be handled."""
    out, err = drive([b"pv"])
    calls = "pane.split" in err
    report(
        "two keys in one read are both handled",
        calls,
        "pane.split was not called" if not calls else "pane.split was called",
    )


def check_keep_open():
    """A `keep = true` action must leave the overlay open."""
    out, err = drive([b"n", b"h"])
    called = "pane.focus_direction" in err
    # If the overlay had closed on the first action, the process would have
    # exited and the nav layer would not still be rendered.
    seen = visible(out)
    still_open = "╭─ navigation " in seen and "focus left" in seen
    report(
        "a keep=true action leaves the overlay open",
        called and still_open,
        "the action ran and the overlay stayed on the nav layer"
        if (called and still_open)
        else "called=%s still_open=%s" % (called, still_open),
    )


def check_restore_guard_is_real():
    """Remove the terminal restore and confirm the test catches it."""
    check_revert(
        "removing the terminal restore fails the pty tests",
        [(
            "src/managr/overlay.py",
            "termios.tcsetattr(fd, when, old)",
            "pass  # restore removed on purpose",
        )],
        "test_overlay_pty.py",
        "the restore",
    )


def check_crlf_guard_is_real():
    """Revert NL to a bare newline and confirm the staircase test catches it."""
    check_revert(
        "reverting CRLF fails the pty tests",
        [("src/managr/overlay.py", 'NL = "\\r\\n"', 'NL = "\\n"')],
        "test_overlay_pty.py",
        "the CRLF",
    )


def check_keep_guard_is_real():
    """Revert the keep fix and confirm its test catches it."""
    check_revert(
        "reverting the keep fix fails the layer tests",
        [(
            "src/managr/overlay.py",
            "if outcome.close or not (outcome.keep_open or item.keep):",
            "if outcome.close or not outcome.keep_open:",
        )],
        "test_layers.py",
        "the keep check",
    )


def check_keyreader_guard_is_real():
    """Put the naive reader back and confirm the decoding tests catch it."""
    path = os.path.join("src", "managr", "overlay.py")
    with open(os.path.join(ROOT, path), "r", encoding="utf-8") as handle:
        text = handle.read()
    start = text.index("class KeyReader:")
    end = text.index("class Overlay:")
    check_revert(
        "reverting the key reader fails the layer tests",
        [(path, text[start:end], NAIVE_READER)],
        "test_layers.py",
        "the key reader",
    )


def check_signal_guard_is_real():
    """Stop installing the signal handler and confirm the pty test catches it."""
    check_revert(
        "removing the signal handler fails the pty tests",
        [(
            "src/managr/overlay.py",
            "        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):\n"
            "            try:\n"
            "                signal.signal(signum, handler)\n"
            "            except (OSError, ValueError):\n"
            "                pass\n",
            "        for signum in ():\n"
            "            try:\n"
            "                signal.signal(signum, handler)\n"
            "            except (OSError, ValueError):\n"
            "                pass\n",
        )],
        "test_overlay_pty.py",
        "the signal handler",
    )


def check_blocking_handler_guard_is_real():
    """Write to the terminal from the signal handler and confirm it hangs."""
    check_revert(
        "a blocking signal handler fails the pty tests",
        [(
            "src/managr/overlay.py",
            "        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):\n"
            "            try:\n"
            "                signal.signal(signum, signal.SIG_DFL)\n"
            "            except (OSError, ValueError):\n"
            "                pass\n"
            "\n"
            "    def _clear_screen(self):",
            "        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):\n"
            "            try:\n"
            "                signal.signal(signum, signal.SIG_DFL)\n"
            "            except (OSError, ValueError):\n"
            "                pass\n"
            "        self.out.write(\"\\x1b[0m\\x1b[2J\\x1b[H\")\n"
            "        self.out.flush()\n"
            "\n"
            "    def _clear_screen(self):",
        )],
        "test_overlay_pty.py",
        "the blocking handler",
    )


def check_dirty_decoder_guard_is_real():
    """Leave the decoder dirty after a control key and confirm it is caught."""
    check_revert(
        "a dirty decoder after a control key fails the layer tests",
        [(
            "src/managr/overlay.py",
            "                # A control key interrupts a half-decoded character. The\n"
            "                # decoder still holds the bytes of it, and the *next*\n"
            "                # keystroke would decode to garbage and be dropped.\n"
            "                self._reset_partial()\n",
            "",
        )],
        "test_layers.py",
        "the decoder reset",
    )


def check_swallowed_escape_guard_is_real():
    """Swallow an escape behind a half character and confirm it is caught."""
    check_revert(
        "a swallowed escape fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            if byte == ESC_BYTES:\n"
            "                # An escape sequence part-way through the buffer, behind a\n"
            "                # half-decoded character. The character is garbage now; drop\n"
            "                # it and let the escape branch decode the sequence.\n"
            "                self._reset_partial()\n"
            "                return self._escape_key()\n",
            "",
        )],
        "test_layers.py",
        "the escape branch",
    )


def check_csi_final_guard_is_real():
    """Accept any byte as the end of a CSI sequence and confirm it is caught."""
    check_revert(
        "a loose CSI final byte fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        if byte in CSI_FINALS or byte == b\"~\":\n"
            "            return index\n"
            "        # A byte that cannot end a sequence: this is not a CSI sequence at\n"
            "        # all, so the \"[\" was a literal \"[\" the user typed.\n"
            "        return None\n",
            "        return index\n",
        )],
        "test_layers.py",
        "the CSI final byte",
    )


def check_user_items_guard_is_real():
    """Drop a user's items for an unredefined layer and confirm it is caught."""
    check_revert(
        "dropping a user's items fails the layer tests",
        [(
            "src/managr/tree.py",
            "                if layer_id not in user_order:\n"
            "                    items[layer_id] = entries\n",
            "                if False:\n"
            "                    items[layer_id] = entries\n",
        )],
        "test_layers.py",
        "the user items",
    )


def check_layer_key_guard_is_real():
    """Overwrite a redefined layer's key and confirm it is caught."""
    check_revert(
        "dropping a layer's key fails the layer tests",
        [(
            "src/managr/tree.py",
            "            if \"key\" in layer.given:\n"
            "                fields[\"key\"] = layer.key\n",
            "            fields[\"key\"] = layer.key\n",
        )],
        "test_layers.py",
        "the layer key",
    )


def check_custom_reference_guard_is_real():
    """Leave the custom commands out of the reference view."""
    check_revert(
        "leaving out the custom commands fails the layer tests",
        [(
            "src/managr/tree.py",
            "    for entry in keymap.custom:\n",
            "    for entry in []:\n",
        )],
        "test_layers.py",
        "the custom commands",
    )


def check_duplicate_keys_guard_is_real():
    """Stop reporting duplicate keys and confirm the test catches it."""
    check_revert(
        "not reporting duplicate keys fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            if item.key in lookup:\n"
            "                duplicates.append(item.key)\n"
            "                continue\n",
            "            if item.key in lookup:\n"
            "                continue\n",
        )],
        "test_layers.py",
        "the duplicate keys",
    )


def check_reference_key_guard_is_real():
    """Hardcode the reference key and confirm the test catches it."""
    check_revert(
        "hardcoding the reference key fails the layer tests",
        [(
            "src/managr/tree.py",
            "    reference_key = settings.get(\"reference_key\") or \"\"\n",
            "    reference_key = \"?\"\n",
        )],
        "test_layers.py",
        "the reference key",
    )


def check_unlisted_reference_key_guard_is_real():
    """Keep the reference key when the root does not list it.

    A layer that takes "?" keeps it. A tree that still hands out the key
    the root does not list sends the press to the reference view, ahead of
    the layer that owns the key.
    """
    check_revert(
        "a reference key the root does not list still reaches the overlay",
        [(
            "src/managr/tree.py",
            "        reference_key=reference_key if reference_listed else \"\",\n",
            "        reference_key=reference_key,\n",
        )],
        "test_layers.py",
        "the reference key kept when the root does not list it",
    )


def check_unreachable_warning_guard_is_real():
    """Stop warning about unreachable items and confirm the test catches it."""
    check_revert(
        "not warning about unreachable items fails the layer tests",
        [(
            "src/managr/tree.py",
            "    _warn_unreachable(layers, order, synthetic)\n",
            "",
        )],
        "test_layers.py",
        "the unreachable warning",
    )


def check_live_check_guard_is_real():
    """Let a silent no-op pass the live check and confirm the test catches it."""
    check_revert(
        "a silent no-op passing the live check fails its own check",
        [(
            "scripts/live_check.py",
            "    return False, \"no feedback for a no-op action\"",
            "    return True, \"no feedback for a no-op action\"",
        )],
        "test_layers.py",
        "the live check status",
    )


def check_live_count_guard_is_real():
    """Count the unfolded tree in the live check and confirm the test catches it.

    The overlay folds every space but the focused one, so the rows under a
    folded space are not moves: counting them overshoots onto a pane.
    """
    check_revert(
        "counting the unfolded tree fails the live check's count",
        [(
            "scripts/live_check.py",
            "    items = surface._navigatr_visible()",
            "    items = surface.navigatr.rows",
        )],
        "test_live_check.py",
        "the navigatr count of the live check",
    )


def check_live_restore_guard_is_real():
    """Leave a moved pane where the jump put it and confirm the test catches it."""
    check_revert(
        "a jump that leaves the pane moved passes the live check",
        [(
            "scripts/live_check.py",
            "    if pane and (space_restored or now_pane != pane):",
            "    if False:",
        )],
        "test_live_check.py",
        "the focus restore of the live check",
    )


def check_live_outside_guard_is_real():
    """Call a workspace change during a no-op a failure, and confirm the test catches it."""
    check_revert(
        "a focus change outside the check is not a skip",
        [(
            "scripts/live_check.py",
            "    return bool(space_before and space_after and space_before != space_after)",
            "    return False",
        )],
        "test_live_check.py",
        "the outside-focus SKIP of the live check",
    )


def check_live_count_from_cursor_guard_is_real():
    """Count from the first row when the navigatr opens on the current pane."""
    check_revert(
        'a live check that counts from the first row',
        [
            ('scripts/live_check.py', '    return targets[0] - surface.navigatr.cursor', '    return targets[0]'),
        ],
        'test_live_check.py',
        'the count of the live check from the cursor',
    )


def check_live_jump_skip_guard_is_real():
    """Skip a navigatr jump's focus move without checking the overlay's call, and confirm the test catches it."""
    check_revert(
        "a jump that skips without checking the overlay's call passes the live check",
        [(
            "scripts/live_check.py",
            "    if moved_outside and asked_for_space and not asked_for_pane:",
            "    if moved_outside:",
        )],
        "test_live_check.py",
        "the jump verdict of the live check",
    )


def check_anti_wrap_guard_is_real():
    """Let a line be as wide as the terminal and confirm the test catches it.

    A line of exactly `cols` columns leaves the cursor in the last column,
    and the next character wraps it to column 0 of a new row: everything
    after it lands a column to the left.
    """
    check_revert(
        "removing the anti-wrap cap fails the pty tests",
        [(
            "src/managr/overlay.py",
            "width = max(1, columns - 1)",
            "width = columns",
        )],
        "test_overlay_pty.py",
        "the anti-wrap cap",
    )


def check_measured_columns_guard_is_real():
    """Hardcode the column widths and confirm the layout tests catch it."""
    check_revert(
        "hardcoded column widths fail the layout tests",
        [(
            "src/managr/table.py",
            "    width = 0\n"
            "    for row in grid:\n"
            "        if position < len(row):\n"
            "            width = max(width, visible_width(row[position]))\n"
            "    return width\n",
            "    return 8\n",
        )],
        "test_table.py",
        "the measured column widths",
    )


def check_column_padding_guard_is_real():
    """Stop padding the columns and confirm the layout tests catch it.

    Without the padding the columns are ragged: the chord starts in a
    different column on every row, which is the bug the table was written
    to fix.
    """
    check_revert(
        "unpadded columns fail the layout tests",
        [(
            "src/managr/table.py",
            "    if align == \"right\":\n"
            "        return \" \" * pad + text\n"
            "    return text + \" \" * pad\n",
            "    return text\n",
        )],
        "test_table.py",
        "the column padding",
    )


def check_note_priority_guard_is_real():
    """Drop the chord before the note again and confirm the test catches it.

    A note says "press this in herdr", so it means nothing without the
    chord to press: dropping the chord and keeping the note leaves the
    user with an instruction and no key.
    """
    check_revert(
        "dropping the chord before the note fails the layout tests",
        [(
            "src/managr/overlay.py",
            "    table.Column(name=\"chord\", optional=True, priority=1, min_width=1),\n"
            "    table.Column(name=\"note\", optional=True, priority=0, min_width=1),\n",
            "    table.Column(name=\"chord\", optional=True, priority=0, min_width=1),\n"
            "    table.Column(name=\"note\", optional=True, priority=1, min_width=1),\n",
        )],
        "test_layers.py",
        "the note priority",
    )


def check_input_budget_guard_is_real():
    """Truncate the prompt and the buffer separately again.

    They are two halves of one line, so they share one budget: truncated
    separately they give a line up to 2*width+1 columns wide, which wraps
    the cursor and lands the next line in the middle of a row.
    """
    check_revert(
        "a prompt and a buffer truncated separately fail the layout tests",
        [(
            "src/managr/overlay.py",
            "        prompt = truncate(self.input_prompt, max(1, width // 2))\n"
            "        room = width - table.visible_width(prompt) - 1\n"
            "        buffer = truncate(self.input_buffer, max(0, room))\n"
            "        return prompt, \" \" if room > 0 else \"\", buffer\n",
            "        prompt = truncate(self.input_prompt, width)\n"
            "        buffer = truncate(self.input_buffer, width)\n"
            "        return prompt, \" \", buffer\n",
        ), (
            "src/managr/overlay.py",
            "self._line(\"enter to confirm · esc to cancel\", self.palette.hint, inner)",
            "self.palette.hint + \"enter to confirm · esc to cancel\" + self.palette.reset",
        )],
        "test_layers.py",
        "the input budget",
    )


def check_chord_alignment_guard_is_real():
    """Make the columns ragged again and confirm the pty test catches it.

    The chord used to start in a different column on every row, because
    the description was as long as it liked. The guard only means
    something when the sample holds more than one chord.
    """
    check_revert(
        "a ragged chord column fails the pty tests",
        [(
            "src/managr/table.py",
            "    if align == \"right\":\n"
            "        return \" \" * pad + text\n"
            "    return text + \" \" * pad\n",
            "    return text\n",
        )],
        "test_overlay_pty.py",
        "the chord alignment",
    )


def check_width_measurement_guard_is_real():
    """Break `visible_width` and confirm the layout tests catch it.

    The table test measures the width itself: a test that asks the code
    under test how wide its own output is proves nothing.
    """
    check_revert(
        "a broken visible_width fails the layout tests",
        [(
            "src/managr/table.py",
            "    width = 0\n"
            "    for char in strip_ansi(text):\n"
            "        width += char_width(char)\n"
            "    return width\n",
            "    return 1\n",
        )],
        "test_table.py",
        "the independent width measurement",
    )


def check_control_char_guard_is_real():
    """Let the control characters through again and confirm it is caught.

    The cells hold text the user wrote: a stray escape makes the terminal
    wait for a final byte and swallow the rest of the line, and a
    vertical tab moves the cursor.
    """
    check_revert(
        "control characters in user data fail the layout tests",
        [(
            "src/managr/table.py",
            "    text = text.replace(\"\\r\\n\", \" \").replace(\"\\r\", \" \").replace(\"\\n\", \" \")\n"
            "    return _clean(text)\n",
            "    return text.replace(\"\\r\\n\", \" \").replace(\"\\r\", \" \").replace(\"\\n\", \" \")\n",
        )],
        "test_layers.py",
        "the control characters",
    )


def check_frame_budget_guard_is_real():
    """Draw the frame outside the anti-wrap budget and confirm it is caught.

    The frame's borders are part of the line, so they have to fit inside the
    `cols - 1` budget. A frame that claims the content's columns pushes the
    right border past the edge of the terminal, and every line after it
    lands a column to the left.
    """
    check_revert(
        "a frame outside the anti-wrap budget fails the pty tests",
        [(
            "src/managr/overlay.py",
            "        inner = width - 2 if frame else width",
            "        inner = width",
        )],
        "test_overlay_pty.py",
        "the frame's budget",
    )


def check_accent_guard_is_real():
    """Stop reading Herdr's config and confirm the test catches it."""
    check_revert(
        "an accent that ignores Herdr's config fails the visuals tests",
        [(
            "src/managr/visuals.py",
            "    offer(\"the plugin's accent setting\", settings.get(\"accent\"))\n"
            "    offer(\"Herdr's theme.custom.accent\", _dig(herdr, \"theme\", \"custom\", \"accent\"))\n"
            "    offer(\"Herdr's ui.accent\", _dig(herdr, \"ui\", \"accent\"))\n",
            "    offer(\"the plugin's accent setting\", settings.get(\"accent\"))\n",
        )],
        "test_visuals.py",
        "the accent from Herdr's config",
    )


def check_contrast_guard_is_real():
    """Use an unreadable accent and confirm the test catches it.

    The popup is drawn over whatever the terminal shows, and the plugin
    cannot know what that is. An accent that fails against both a dark and
    a light background is unreadable on either.
    """
    check_revert(
        "an unreadable accent fails the visuals tests",
        [(
            "src/managr/visuals.py",
            "        if contrast(rgb, DARK_BACKGROUND) >= MINIMUM_CONTRAST:\n"
            "            accent, source = rgb, label\n"
            "            break\n"
            "        if contrast(rgb, LIGHT_BACKGROUND) >= MINIMUM_CONTRAST:\n"
            "            accent, source = rgb, label\n"
            "            break\n",
            "        accent, source = rgb, label\n"
            "        break\n",
        )],
        "test_visuals.py",
        "the contrast guard",
    )


def check_glyph_width_guard_is_real():
    """Count the Nerd Font glyph as two columns and confirm it is caught.

    An icon that took two columns would push every row one column to the
    right, and the right border of the frame with it.
    """
    check_revert(
        "a two-column glyph fails the layout tests",
        [(
            "src/managr/table.py",
            "    if 0xE000 <= ord(char) <= 0xF8FF:\n"
            "        # The private use area, which is where the Nerd Font icons live: one\n"
            "        # column, even when the font draws them double width. A terminal\n"
            "        # that cannot draw the glyph shows a box, which is one column too.\n"
            "        return 1\n",
            "    if 0xE000 <= ord(char) <= 0xF8FF:\n"
            "        return 2\n",
        )],
        "test_table.py",
        "the one-column glyph",
    )


def check_icons_guard_is_real():
    """Ignore the `icons` setting and confirm the test catches it."""
    check_revert(
        "ignoring the icons setting fails the visuals tests",
        [(
            "src/managr/visuals.py",
            "        return bool(self.settings.get(\"icons\", True))",
            "        return True",
        )],
        "test_visuals.py",
        "the icons setting",
    )


# -- the scrolling and the filter -------------------------------------------

# The keys that scroll. `j` and `k` are not among them: they are actions in
# the panes and the navigation layers.
SCROLL_KEYS = (
    "SCROLL_KEYS = {\n"
    "    \"up\": (-1, False),\n"
    "    \"down\": (1, False),\n"
    "    \"pageup\": (-1, True),\n"
    "    \"pagedown\": (1, True),\n"
    "    \"ctrl-d\": (1, True),\n"
    "    \"ctrl-u\": (-1, True),\n"
    "}\n"
)

# The table with no keys in it: every scroll key is then not one of them.
SCROLL_KEYS_OFF = "SCROLL_KEYS = {}\n"

# The filter that narrows the rows.
FILTER_NARROWS = (
    "        query = self._query().lower()\n"
    "        if not query:\n"
    "            return list(layer.items)"
)


def check_scroll_guard_is_real():
    """Take the scroll away and confirm the tests catch it.

    A layer that does not fit on the screen used to be cut off: the rows
    that fell off the bottom were simply gone.
    """
    check_revert(
        "an overlay that does not scroll fails the layer tests",
        [(
            "src/managr/overlay.py",
            SCROLL_KEYS,
            SCROLL_KEYS_OFF,
        )],
        "test_layers.py",
        "the scroll keys",
    )


def check_scroll_clamp_guard_is_real():
    """Let the window move past either end and confirm it is caught."""
    check_revert(
        "a window that scrolls past the end fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        self.scroll = max(0, min(start + delta, limit))",
            "        self.scroll = start + delta",
        )],
        "test_layers.py",
        "the scroll clamp",
    )


def check_row_budget_guard_is_real():
    """Guess the row budget again and confirm the tests catch it.

    The budget is computed from the chrome, so the overlay uses the rows it
    has. A magic constant leaves rows on the screen.
    """
    check_revert(
        "a magic row budget fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        used = chrome_rows + (FRAME_ROWS if frame else PLAIN_ROWS)\n"
            "        used += self._detail_rows(rows)\n"
            "        return max(0, rows - used)",
            "        return max(1, rows - 6)",
        )],
        "test_layers.py",
        "the row budget",
    )


def check_row_budget_overflow_guard_is_real():
    """Draw more rows than fit and confirm the tests catch it.

    A row over the bottom border pushes that border off the screen.
    """
    check_revert(
        "rows drawn over the bottom border fail the layer tests",
        [(
            "src/managr/overlay.py",
            "        used = chrome_rows + (FRAME_ROWS if frame else PLAIN_ROWS)\n"
            "        used += self._detail_rows(rows)\n"
            "        return max(0, rows - used)",
            "        used = chrome_rows + (FRAME_ROWS if frame else PLAIN_ROWS)\n"
            "        used += self._detail_rows(rows)\n"
            "        return max(0, rows - used + 5)",
        )],
        "test_layers.py",
        "the row budget overflow",
    )


def check_frame_height_guard_is_real():
    """Fill the screen with the frame and confirm the tests catch it.

    Every line the overlay writes ends with a newline, so the last newline
    leaves the cursor on the row *after* the last line. A frame that fills
    the screen exactly scrolls by one row, and the top border -- the
    breadcrumb -- goes off the top of the screen.
    """
    check_revert(
        "a frame that is one row too tall fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        used = chrome_rows + (FRAME_ROWS if frame else PLAIN_ROWS)\n"
            "        used += self._detail_rows(rows)\n"
            "        return max(0, rows - used)",
            "        used = chrome_rows + (2 if frame else 1)\n"
            "        used += self._detail_rows(rows)\n"
            "        return max(0, rows - used)",
        )],
        "test_layers.py",
        "the row the cursor needs",
    )


def check_frame_height_pty_guard_is_real():
    """Fill the screen with the frame and confirm the pty test catches it.

    The same bug, seen end to end: the frame is drawn on a real terminal,
    the last newline scrolls it, and the breadcrumb goes off the top.
    """
    check_revert(
        "a frame that is one row too tall fails the pty tests",
        [(
            "src/managr/overlay.py",
            "        used = chrome_rows + (FRAME_ROWS if frame else PLAIN_ROWS)\n"
            "        used += self._detail_rows(rows)\n"
            "        return max(0, rows - used)",
            "        used = chrome_rows + (2 if frame else 1)\n"
            "        used += self._detail_rows(rows)\n"
            "        return max(0, rows - used)",
        )],
        "test_overlay_pty.py",
        "the row the cursor needs, in a pty",
    )


def check_position_guard_is_real():
    """Stop saying where we are in the list and confirm it is caught."""
    check_revert(
        "a frame that does not say where we are fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        if not self._view_total or self._view_total <= self._view_budget:\n"
            "            return \"\"",
            "        return \"\"",
        )],
        "test_layers.py",
        "the position indicator",
    )


def check_position_budget_guard_is_real():
    """Let the position push the border past the edge and confirm it is caught."""
    check_revert(
        "a position that widens the border fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        fill = max(1, inner - lead_width - badge_width - spacer)\n",
            "        fill = max(1, inner - lead_width)\n",
        )],
        "test_layers.py",
        "the position's width budget",
    )


def check_root_border_guard_is_real():
    """Put the root's crumb back in the border and confirm the tests catch it.

    Herdr's popup frame already says "Managr", so the root's border is a
    plain rule. A crumb for the root is the same word twice.
    """
    check_revert(
        "a root border that names managr fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        parts = []\n"
            "        if self.navigatr is not None:\n"
            "            parts.append(AGENTS_TITLE",
            "        parts = [self.tree.root.title]\n"
            "        if self.navigatr is not None:\n"
            "            parts.append(AGENTS_TITLE",
        )],
        "test_layers.py",
        "the root's crumb, the word the frame already says",
    )


def check_empty_border_guard_is_real():
    """Give an empty border its gap back and confirm the tests catch it.

    With no text the rule has to run straight from the corner to the badge.
    A gap around nothing is a border that is missing its word.
    """
    check_revert(
        "a border with no text and a gap around it fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        lead = [hint, FRAME_HORIZONTAL, reset, \" \", shown, \" \"] if shown else []\n"
            "        lead_width = table.visible_width(shown) + 3 if shown else 0\n",
            "        lead = [hint, FRAME_HORIZONTAL, reset, \" \", shown, \" \"]\n"
            "        lead_width = table.visible_width(shown) + 3\n",
        )],
        "test_layers.py",
        "the gap around an empty border",
    )


def check_arrow_keys_guard_is_real():
    """Let the arrows run an action and confirm the tests catch it.

    The arrows scroll because `j` and `k` are actions: an arrow that ran an
    action would fire a verb the user never asked for.
    """
    check_revert(
        "an arrow key that runs an action fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        move = self._move_cursor if self.navigatr is not None else self._scroll\n",
            "        if key.name in (\"up\", \"down\"):\n"
            "            self.handle(Key(\"char\", \"j\"))\n"
            "            return True\n"
            "        move = self._move_cursor if self.navigatr is not None else self._scroll\n",
        )],
        "test_layers.py",
        "the arrow keys",
    )


def check_filter_guard_is_real():
    """Make the filter do nothing and confirm the tests catch it."""
    check_revert(
        "a filter that hides nothing fails the layer tests",
        [(
            "src/managr/overlay.py",
            FILTER_NARROWS,
            "        return list(layer.items)",
        )],
        "test_layers.py",
        "the filter",
    )


def check_filter_owns_the_keys_guard_is_real():
    """Let the layer's keys through while the filter is open."""
    check_revert(
        "a filter that does not own the keys fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        if self.filtering:\n"
            "            # While the filter is open it owns the keys: a letter is part of\n"
            "            # the query, not a command.\n"
            "            self._handle_filter(key)\n"
            "            return\n",
            "",
        )],
        "test_layers.py",
        "the filter's key priority",
    )


def check_group_heading_guard_is_real():
    """Keep the headings whose group has nothing in it."""
    check_revert(
        "a heading with no rows under it fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            matched = [item for item in group if self._matches(item, query)]\n"
            "            if not matched:\n"
            "                continue",
            "            matched = [item for item in group if self._matches(item, query)]",
        )],
        "test_layers.py",
        "the group headings",
    )


def check_group_heading_once_guard_is_real():
    """Repeat the heading for every row of its group.

    The heading heads the group: it is shown once, not once per row under
    it. A heading repeated for every row is a screen full of the same word.
    """
    check_revert(
        "a heading shown once per row fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            if heading is not None:\n"
            "                kept.append(heading)\n"
            "            kept.extend(matched)",
            "            if heading is not None:\n"
            "                kept.extend([heading] * len(matched))\n"
            "            kept.extend(matched)",
        )],
        "test_layers.py",
        "the heading shown once",
    )


def check_detail_budget_guard_is_real():
    """Draw the detail region where the budget gave it no room.

    The render and the budget have to agree on whether the region is there.
    Drawn over rows the list was given, it pushes the cursor's row off the
    bottom of the window.
    """
    check_revert(
        "a detail region drawn where the budget left it no room fails the navigatr tests",
        [(
            "src/managr/overlay.py",
            "        if self._detail_rows(rows) == 0:\n"
            "            return []\n",
            "",
        )],
        "test_layers.py",
        "the detail region at a small height",
    )


def check_input_cursor_guard_is_real():
    """Indent the input line for the cursor only, and confirm the tests catch it.

    The cursor is put by the same text the line is drawn with. Indenting
    only the measured copy puts the cursor two columns past the text.
    """
    check_revert(
        "a cursor put past the typed text fails the input state tests",
        [(
            "src/managr/overlay.py",
            "            prompt, separator, buffer = self._input_line(inner)\n"
            "            return prompt + separator + buffer\n",
            "            prompt, separator, buffer = self._input_line(inner)\n"
            "            return ROW_INDENT + prompt + separator + buffer\n",
        )],
        "test_layers.py",
        "the cursor on the input line",
    )


def check_input_badge_guard_is_real():
    """Leave the position of the previous layer in the frame.

    While a value is being typed there is no list on the screen, so the
    badge of the layer we came from is a lie.
    """
    check_revert(
        "a stale position in the input state fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            self._view_total = 0\n"
            "            self._view_budget = 0\n"
            "            self._view_first = 0\n"
            "            return self._input_body(layer, inner)",
            "            return self._input_body(layer, inner)",
        )],
        "test_layers.py",
        "the position in the input state",
    )


def check_filter_scroll_guard_is_real():
    """Swallow the scroll keys while the filter is open.

    A filter that matches thirty rows is still thirty rows: the user has
    to be able to reach the last one without accepting the filter first.
    """
    check_revert(
        "a filter that swallows the scroll keys fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        # The scroll keys, before the query: they move the window over the\n"
            "        # rows the query matches.\n"
            "        if self._scroll_by_key(key):\n"
            "            return\n",
            "",
        )],
        "test_layers.py",
        "the scroll keys while filtering",
    )


def check_escape_clears_the_filter_guard_is_real():
    """Leave the filter in force when Escape is pressed.

    A filter that is in force is the last thing the user asked for, so
    Escape undoes it before it undoes anything else.
    """
    check_revert(
        "an escape that keeps the filter fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            if self.filter_query:\n"
            "                self._clear_filter()\n"
            "                return\n",
            "",
        )],
        "test_layers.py",
        "escape clearing the filter",
    )


def check_footer_hint_guard_is_real():
    """Say "esc close" while Escape clears the filter.

    The footer is the only place the user can read what the keys do, so a
    hint that says the wrong thing is a hint that lies.
    """
    check_revert(
        "a footer that lies about escape fails the layer tests",
        [
            (
                "src/managr/overlay.py",
                "        elif self.filter_query:\n"
                "            options = [[\"esc clear filter\", \"⌫ up\"], [\"esc clear filter\"]]\n",
                "        elif self.filter_query:\n"
                "            options = [[\"esc close\", \"⌫ up\"]]\n",
            ),
            (
                "src/managr/overlay.py",
                "            if self.filter_query:\n"
                "                options = [[\"esc clear filter\", reference], [\"esc clear filter\"]]\n",
                "            if self.filter_query:\n"
                "                options = [[\"esc close\", reference]]\n",
            ),
        ],
        "test_layers.py",
        "the footer's hint about escape",
    )


def check_filter_reset_guard_is_real():
    """Keep the filter when another layer is entered."""
    check_revert(
        "a filter that follows the user into the next layer fails the tests",
        [(
            "src/managr/overlay.py",
            "        self.scroll = 0\n"
            "        self.filtering = False\n"
            "        self.filter_draft = \"\"\n"
            "        self.filter_query = \"\"\n",
            "        self.scroll = 0\n",
        )],
        "test_layers.py",
        "the filter reset",
    )


def check_filter_key_guard_is_real():
    """Take the filter key from a layer that binds it."""
    check_revert(
        "a layer that loses its own key fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        item = lookup.get(pressed)\n"
            "        if item is None:\n"
            "            if pressed == FILTER_KEY:",
            "        if pressed == FILTER_KEY:\n"
            "            self._start_filter()\n"
            "            return\n"
            "        item = lookup.get(pressed)\n"
            "        if item is None:\n"
            "            if pressed == FILTER_KEY:",
        )],
        "test_layers.py",
        "the filter key",
    )


def check_scroll_pty_guard_is_real():
    """Take the scroll away and confirm the pty test catches it."""
    check_revert(
        "an overlay that does not scroll fails the pty tests",
        [(
            "src/managr/overlay.py",
            SCROLL_KEYS,
            SCROLL_KEYS_OFF,
        )],
        "test_overlay_pty.py",
        "the scroll keys, in a pty",
    )


def check_filter_pty_guard_is_real():
    """Make the filter do nothing and confirm the pty test catches it."""
    check_revert(
        "a filter that hides nothing fails the pty tests",
        [(
            "src/managr/overlay.py",
            FILTER_NARROWS,
            "        return list(layer.items)",
        )],
        "test_overlay_pty.py",
        "the filter, in a pty",
    )


def check_accent_chain_guard_is_real():
    """Stop the accent chain at the first unreadable candidate.

    The candidates are a chain: one that cannot be read is refused, but the
    chain goes on, because a readable candidate later in the list is better
    than the built-in accent.
    """
    check_revert(
        "an unreadable accent that ends the chain fails the visuals tests",
        [(
            "src/managr/visuals.py",
            "        # Keep looking. The candidates are a chain, and one that cannot be\n"
            "        # read is refused -- but a later one may be perfectly readable, and\n"
            "        # the user should get the best accent available rather than the\n"
            "        # built-in one.\n"
            "        continue\n",
            "        break\n",
        )],
        "test_visuals.py",
        "the accent chain",
    )


def check_bundled_defaults_guard_is_real():
    """Hardcode the defaults again, instead of reading the bundled file.

    The bundled file has to differ from the hardcoded copy for this to mean
    anything, so the file is changed in the copy as well: a setting whose
    value lives in the file has to come from the file.
    """
    check_revert(
        "hardcoded defaults fail the visuals tests",
        [(
            "src/managr/visuals.py",
            "    data = _read_toml(bundled_path(SETTINGS_FILE))\n"
            "    defaults = {}\n"
            "    for key in KNOWN_SETTINGS:\n"
            "        value = data.get(key)\n"
            "        if isinstance(value, (str, bool, int, float)):\n"
            "            defaults[key] = value\n",
            "    data = {}\n"
            "    defaults = {\"accent\": \"\", \"icons\": True, \"frame\": True, \"theme\": \"\"}\n",
        ), (
            "src/managr/data/visuals.toml",
            "icons = true",
            "icons = false",
        )],
        "test_visuals.py",
        "the bundled defaults",
    )


def check_glyph_measurement_guard_is_real():
    """Make the module under-count a wide character.

    The visuals test measures the width of the glyph and of the row itself,
    so a glyph that really takes two columns is caught even when the
    module's own ruler says one. A test that asked the module under test
    how wide its own output is would have called this one column and
    passed.
    """
    check_revert(
        "a two-column glyph the module under-counts fails the visuals tests",
        [(
            "src/managr/table.py",
            "    if unicodedata.east_asian_width(char) in (\"W\", \"F\"):\n"
            "        # East Asian wide and fullwidth forms take two columns.\n"
            "        return 2\n",
            "    if unicodedata.east_asian_width(char) in (\"W\", \"F\"):\n"
            "        return 1\n",
        ), (
            "src/managr/data/icons.toml",
            "panes = \"\ueb7f\"",
            "panes = \"\u65e5\"",
        )],
        "test_visuals.py",
        "the measured glyph width",
    )


def check_unknown_setting_guard_is_real():
    """Ignore a setting the plugin does not know, without a word."""
    check_revert(
        "a silently ignored setting fails the visuals tests",
        [(
            "src/managr/merge.py",
            "        if key not in known:\n"
            "            unknown_setting(plugin, path, key)\n"
            "            continue\n",
            "        if key not in known:\n"
            "            continue\n",
        )],
        "test_visuals.py",
        "the unknown setting warning",
    )


# -- the navigatr -----------------------------------------------------------


def check_navigatr_tree_guard_is_real():
    """Build an empty tree and confirm the tests catch it.

    The navigatr's tree is the feature: an empty one shows nothing, and
    the user cannot go anywhere.
    """
    check_revert(
        "an empty navigatr tree fails the layer tests",
        [(
            "src/managr/navigatr.py",
            "    return rows\n",
            "    return []\n",
        )],
        "test_layers.py",
        "the navigatr's tree",
    )


def check_navigatr_cursor_guard_is_real():
    """Let the cursor point past the end of the list."""
    check_revert(
        'a cursor that leaves the list fails the layer tests',
        [
            ('src/managr/overlay.py', '            max(0, min(self.navigatr.cursor, len(visible) - 1)) if visible else 0\n', '            self.navigatr.cursor\n'),
        ],
        'test_layers.py',
        "the cursor's clamp",
    )


def check_navigatr_jump_guard_is_real():
    """Jump to the agent by name instead of by its pane.

    `agent.focus` takes the agent's pane: the parameter name was read off
    the live server, where a call with the wrong name is rejected with
    `missing field`.
    """
    check_revert(
        "a jump with the wrong parameter fails the layer tests",
        [(
            "src/managr/navigatr.py",
            "        method, params = _focus(actions_mod.FOCUS_AGENT, pane_id)\n",
            '        method, params = _focus(actions_mod.FOCUS_AGENT, pane_id)\n'
            '        params = {"target": str(agent.get("agent") or pane_id)}\n',
        )],
        "test_layers.py",
        "the jump's parameter",
    )


def check_navigatr_key_guard_is_real():
    """Stop opening the navigatr from the root layer."""
    check_revert(
        "a root that cannot open the navigatr fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        if item.action == tree_mod.NAVIGATR_ACTION:\n"
            "            # The navigatr. It is listed in the root, so the key is\n"
            "            # discoverable, and a layer that binds the key itself keeps it\n"
            "            # -- exactly like the filter key: the key is only taken when\n"
            "            # nothing else wants it.\n"
            "            self._open_navigatr()\n"
            "            return\n",
            "",
        )],
        "test_layers.py",
        "the navigatr's key",
    )


def check_navigatr_row_guard_is_real():
    """Draw every row at the same indentation: the tree is a flat list again."""
    check_revert(
        'a tree whose names do not march with the depth fails the layer tests',
        [
            ('src/managr/overlay.py', '            "  " * self._display_depth(row),\n', '            "",\n'),
        ],
        'test_layers.py',
        'the indentation of the tree',
    )


def check_navigatr_status_guard_is_real():
    """Stop padding the state word, so the states of a list are ragged."""
    check_revert(
        'a state word that is not padded into a column fails the layer tests',
        [
            ('src/managr/overlay.py', '(" %s" % category.ljust(STATUS_WORD_WIDTH), 2, False, colour, True)', '(" %s" % category, 2, False, colour, True)'),
        ],
        'test_layers.py',
        'the state column',
    )


def check_navigatr_listed_guard_is_real():
    """Take the navigatr out of the root.

    It used to be a hidden key: a constant in the overlay that the root
    did not show. A key that does something and is nowhere on the screen is
    a key the user cannot find.
    """
    check_revert(
        "a root that does not list the navigatr fails the layer tests",
        [(
            "src/managr/tree.py",
            "    root.items.append(Item(key=key, desc=desc, action=action, layer=\"root\", value=value))\n",
            "    pass\n",
        )],
        "test_layers.py",
        "the navigatr in the root",
    )


def check_navigatr_shadowing_guard_is_real():
    """Let the navigatr take a key that a layer already has.

    The layer's own binding wins, exactly like the filter's key, and the
    root does not list an entry that would promise the key.
    """
    check_revert(
        "a navigatr that takes a layer's key fails the layer tests",
        [(
            "src/managr/tree.py",
            "    if key in taken or key in reserved:\n",
            "    if False:\n",
        )],
        "test_layers.py",
        "the navigatr's shadowing rule",
    )


def check_navigatr_filter_guard_is_real():
    """Make the filter hide nothing in the navigatr.

    The filter matches the whole row: the space name, the tab name, the
    pane name and the agent name. A filter that only matched one field
    would hide most of the tree.
    """
    check_revert(
        "a filter that hides nothing in the navigatr fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        rows = self._folded_rows(self.navigatr.rows)\n"
            "        keep = [query in row.search.lower() for row in rows]\n",
            "        rows = list(self._folded_rows(self.navigatr.rows))\n"
            "        keep = [True for row in rows]\n",
        )],
        "test_layers.py",
        "the navigatr's filter",
    )


def check_navigatr_failure_guard_is_real():
    """Let a failed list call out of the navigatr.

    The socket can be gone and the server busy. The overlay has to say so
    and stay usable -- the user still has to be able to press Escape.
    """
    check_revert(
        "a failed list call that crashes the overlay fails the layer tests",
        [(
            "src/managr/client.py",
            "        return None, failure(exc, what)\n",
            "        raise\n",
        )],
        "test_layers.py",
        "the navigatr's failure handling",
    )


def check_navigatr_every_render_guard_is_real():
    """Fetch the session on every render.

    A render happens on every keystroke, so this would be a socket round
    trip per keystroke: the overlay would feel like it is lagging.
    """
    check_revert(
        "a session fetched on every render fails the layer tests",
        [(
            "src/managr/overlay.py",
            "    def render(self):\n"
            "        rows, inner, frame = self._layout()\n",
            "    def render(self):\n"
            "        if self.navigatr is not None:\n"
            "            self.navigatr = navigatr_mod.fetch(self.context.client)\n"
            "        rows, inner, frame = self._layout()\n",
        )],
        "test_layers.py",
        "the navigatr's fetch",
    )


def check_navigatr_band_guard_is_real():
    """Take the band off the row under the cursor."""
    check_revert(
        'a cursor row with no band fails the layer tests',
        [
            ('src/managr/overlay.py', '        return self._band(\n            table.truncate(line, room, close=not on_band), width, on_band\n        )\n', '        return table.truncate(line, room)\n'),
        ],
        'test_layers.py',
        'the band under the cursor row',
    )


def check_navigatr_last_child_guard_is_real():
    """Decide the last child of a space over the tabs alone.

    The loose panes are children of the space too, so the tabs and the
    loose panes have to be counted together: otherwise two rows claim to
    be the end of the branch.
    """
    check_revert(
        "a space with two last children fails the layer tests",
        [(
            "src/managr/navigatr.py",
            "        children = len(space_tabs) + len(loose)\n",
            "        children = len(space_tabs)\n",
        )],
        "test_layers.py",
        "the last child of a space",
    )


def check_navigatr_current_marker_guard_is_real():
    """Draw the row the session is on like any other row."""
    check_revert(
        'a current row that is not marked fails the layer tests',
        [
            ('src/managr/overlay.py', '        if here:\n            return self._here_colour()\n', ''),
        ],
        'test_layers.py',
        'the colour of the row the session is on',
    )


def check_navigatr_band_background_guard_is_real():
    """Close the fold marker's colour inside the band row, and the band ends there."""
    check_revert(
        'a band that ends inside the cursor row fails the layer tests',
        [
            ('src/managr/overlay.py', '                glyph, self._row_colour(self.palette.hint, on_band), close\n', '                glyph, self._row_colour(self.palette.hint, on_band)\n'),
        ],
        'test_layers.py',
        'the band under the cursor row',
    )


def check_agents_band_background_guard_is_real():
    """Close the colours of the state painted in front of an agent's name, and the band ends there."""
    check_revert(
        'a band that ends inside the cursor row of the agents list fails the layer tests',
        [
            ('src/managr/overlay.py', '            self._paint(part[0], part[3], close) for part in kept if part[2]\n', '            self._paint(part[0], part[3]) for part in kept if part[2]\n'),
        ],
        'test_layers.py',
        'the band under the cursor row of the agents list',
    )


def check_navigatr_cut_band_guard_is_real():
    """Close the colour run when a row is cut, and the band ends there."""
    check_revert(
        'a band that ends at the cut of a row fails the layer tests',
        [
            ('src/managr/overlay.py', '        return self._band(\n            table.truncate(line, room, close=not on_band), width, on_band\n        )\n', '        return self._band(table.truncate(line, room), width, on_band)\n'),
        ],
        'test_layers.py',
        'the band under the cursor row',
    )


def check_session_data_colour_guard_is_real():
    """Let the agent's name in a pane row colour the overlay."""
    check_revert(
        "a colour in the session's own data fails the layer tests",
        [
            ('src/managr/overlay.py', '                        "  %s" % self._plain_text(row.desc),\n', '                        "  %s" % row.desc,\n'),
        ],
        'test_layers.py',
        'a colour in the description',
    )


def check_session_data_path_guard_is_real():
    """Let the path in the detail region colour the overlay.

    The path is made of the names of the space, the tab and the pane,
    and the directory is the pane's: the session's own data, and it is
    written to the terminal like the label is.
    """
    check_revert(
        "a colour in the path of the detail region fails the layer tests",
        [(
            "src/managr/overlay.py",
            "self._line(row.path, self.palette.hint, inner, outside=True)",
            "self._line(row.path, self.palette.hint, inner)",
        ), (
            "src/managr/overlay.py",
            "self._line(row.cwd, self.palette.chord, inner, outside=True)",
            "self._line(row.cwd, self.palette.chord, inner)",
        )],
        "test_layers.py",
        "a colour in the path or the directory",
    )


def check_cursor_hidden_guard_is_real():
    """Leave the terminal's cursor under the frame.

    Every line the overlay writes ends with a newline, so the cursor is
    parked on the row *after* the frame: outside the panel, where it
    blinks as a block under the window and reads as a piece of the
    overlay that was left behind.
    """
    check_revert(
        "a cursor parked under the frame fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        self.out.write(SHOW_CURSOR if typing else HIDE_CURSOR)",
            "        pass",
        )],
        "test_layers.py",
        "the cursor under the frame",
    )


def check_agents_number_slot_guard_is_real():
    """Give the number of the agents list no slot of its own.

    The status is a column -- that is what makes it scannable -- and a
    row with no number in it must not shift the rest of the row. The
    tenth agent and the ones after it have no number to press, and the
    column moved two columns to the left after the ninth one.
    """
    check_revert(
        "a status column that moves after the ninth agent fails the layer tests",
        [(
            "src/managr/overlay.py",
            '        number_slot = self._paint(\n'
            '            "%s " % number if number else "  ",\n'
            "            self._row_colour(self.palette.chord, on_band),\n"
            "            close,\n"
            "        )\n",
            '        number_slot = self._paint(\n'
            '            "%s " % number if number else "",\n'
            "            self._row_colour(self.palette.chord, on_band),\n"
            "            close,\n"
            "        )\n",
        )],
        "test_layers.py",
        "the number of the agents list",
    )


def check_cursor_placed_guard_is_real():
    """Show the cursor without putting it where the user is typing.

    Every line the overlay writes ends with a newline, so a cursor that
    is only *shown* blinks under the frame -- outside the panel, where
    it reads as a piece of the overlay that was left behind. It has to
    be put on the line the user is typing on.
    """
    check_revert(
        "a cursor that is shown but not placed fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        if typing:\n"
            "            # The cursor belongs on the line the user is typing on, not\n"
            "            # under the frame.\n"
            "            self.out.write(self._cursor_home(inner, layer, frame))\n",
            "        if False:\n"
            "            self.out.write(self._cursor_home(inner, layer, frame))\n",
        )],
        "test_layers.py",
        "the cursor on the typing line",
    )


def check_agents_data_colour_guard_is_real():
    """Let the agents list colour itself with the session's own data.

    The agents list has its own composer, with its own label and its
    own description. The escape sequences have to be stripped out of
    those too: a program running in a pane can put them in the name of
    an agent.
    """
    check_revert(
        "a colour in the agents list fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        label = self._plain_text(row.label)\n"
            "        # The description is where the agent is:",
            "        label = str(row.label)\n"
            "        # The description is where the agent is:",
        )],
        "test_layers.py",
        "a colour in the agents list",
    )


def check_tab_heading_guard_is_real():
    """Draw the tab that is its space's only child."""
    check_revert(
        'a lone tab that is drawn fails the layer tests',
        [
            ('src/managr/overlay.py', '            if hide_lone and self._hides_tab(row):\n                continue\n', ''),
        ],
        'test_layers.py',
        'the hidden lone tab',
    )


def check_navigatr_tier_colour_guard_is_real():
    """Draw the three tiers of the tree in the same colour.

    The space is the section title and is in the accent, the tab is the
    group heading and is muted, and the pane is the item the user jumps
    to and is in the plain colour. Without that the three of them are a
    wall of labels in the same colour, and the eye has to work out the
    structure of the tree row by row.
    """
    check_revert(
        "a tree whose tiers are all in the same colour fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        if row.kind == navigatr_mod.WORKSPACE:\n"
            "            # A space is a section: the loudest thing on its own branch.\n"
            "            return self.palette.accent + self.palette.bold\n",
            "",
        )],
        "test_layers.py",
        "the three tiers of the tree",
    )


def check_navigatr_filter_structure_guard_is_real():
    """Let the filter drop the headings.

    A space or a tab row is a heading, and it is shown when one of the
    rows under it survived the filter: a tree without its headings is a
    list, and the list is what the agents navigatr is for.
    """
    check_revert(
        "a filter that drops the headings fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            for index in range(len(rows) - 1, -1, -1):\n"
            "                parent = self._navigatr_parent(rows, index)\n"
            "                if parent >= 0 and keep[index]:\n"
            "                    keep[parent] = True\n",
            "            pass\n",
        )],
        "test_layers.py",
        "the filter keeps the structure",
    )


def check_navigatr_number_slot_guard_is_real():
    """Leave the number of a space undrawn.

    The number is in a column of its own, in front of the tree's
    markers. It used to sit at the front of the label, and it pushed
    the name of a space two columns to the right of the name of the tab
    under it: the tree's names no longer marched with its depth.
    """
    check_revert(
        "a space without a number in it fails the layer tests",
        [(
            "src/managr/overlay.py",
            '        number_slot = self._paint(\n'
            '            "%s " % number if number else "  ",\n'
            "            self._row_colour(self.palette.chord, on_band),\n"
            "            close,\n"
            "        )\n",
            '        number_slot = self._paint(\n'
            '            "  ",\n'
            "            self._row_colour(self.palette.chord, on_band),\n"
            "            close,\n"
            "        )\n",
        )],
        "test_layers.py",
        "the number of a space",
    )


def check_navigatr_escape_guard_is_real():
    """Leave the navigatr even when a filter is in force.

    A filter in force is the last thing the user asked for, so Escape
    clears it and stays, exactly as it does in a layer.
    """
    check_revert(
        "an escape that ignores the filter fails the layer tests",
        [(
            "src/managr/overlay.py",
            '        if key.name == "esc":\n'
            "            if self.filter_query:\n"
            "                self._clear_filter()\n"
            "                return\n"
            "            if self._rearranging:\n"
            "                self._stop_rearranging()\n"
            "                return\n"
            "            self._close_navigatr()\n"
            "            return\n",
            '        if key.name == "esc":\n'
            "            self._close_navigatr()\n"
            "            return\n",
        )],
        "test_layers.py",
        "escape in the navigatr",
    )


def check_navigatr_orphan_guard_is_real():
    """Drop a tab whose space is gone.

    The four list calls are four round trips, and the space can be closed
    between two of them. The tab is still a place the user can go.
    """
    check_revert(
        "a tab whose space is gone and dropped fails the layer tests",
        [(
            "src/managr/navigatr.py",
            "    orphan_tabs = [\n"
            '        tab for tab in tabs if _id(tab, "workspace_id") not in listed_space_ids\n'
            "    ]\n",
            "    orphan_tabs = []\n",
        )],
        "test_layers.py",
        "a tab whose space is gone",
    )


def check_navigatr_key_length_guard_is_real():
    """List a navigatr entry whose key cannot be pressed.

    The overlay's keyspace is single characters, so a key of two
    characters is an entry that promises a key no keypress could ever
    reach -- the same lie as an entry that promises a key a layer
    already took.
    """
    check_revert(
        "a navigatr key that cannot be pressed fails the layer tests",
        [(
            "src/managr/tree.py",
            "    if _unpressable(key):\n",
            "    if False:\n",
        )],
        "test_layers.py",
        "the navigatr key's length",
    )


def check_reference_key_length_guard_is_real():
    """List a reference entry whose key cannot be pressed."""
    check_revert(
        "a reference key that cannot be pressed fails the layer tests",
        [(
            "src/managr/tree.py",
            "    if _unpressable(key):\n",
            "    if False:\n",
        )],
        "test_layers.py",
        "the reference key's length",
    )


def check_navigatr_warning_once_guard_is_real():
    """Print the shadowing warning on every build of the tree.

    The tree is built once per popup, so the user would see it every time
    they opened the overlay.
    """
    check_revert(
        "a warning printed on every build fails the layer tests",
        [(
            "src/managr/tree.py",
            "    merge_mod.warn_once(PLUGIN, message)\n",
            '    sys.stderr.write("%s: %s\\n" % (PLUGIN, message))\n',
        )],
        "test_layers.py",
        "the warning that is printed once",
    )


def check_navigatr_status_drop_guard_is_real():
    """Give up the state before cutting a long title."""
    check_revert(
        'a state dropped for the tail of a title fails the layer tests',
        [
            ('src/managr/overlay.py', 'self._fit_row(prefix, label, parts, room, floor=TREE_LABEL_FLOOR)', 'self._fit_row(prefix, label, parts, room)'),
        ],
        'test_layers.py',
        'the label floor',
    )


def check_navigatr_numbered_spaces_guard_is_real():
    """The spaces are numbered, and a number jumps to one.

    The number is in a column of its own, in front of the tree's
    markers: it used to sit at the front of the LABEL, where it pushed
    the name of a space two columns to the right of the name of the tab
    under it, and the tree's names stopped marching with its depth.
    """
    check_revert(
        "the spaces are not numbered fails the layer tests",
        [(
            "src/managr/overlay.py",
            '        number_slot = self._paint(\n'
            '            "%s " % number if number else "  ",\n',
            '        number_slot = self._paint(\n'
            '            "  ",\n',
        )],
        "test_layers.py",
        "the numbering of the spaces",
    )
    check_revert(
        "a number does not move the cursor fails the layer tests",
        [(
            "src/managr/overlay.py",
            '            if key.char in "123456789":\n',
            '            if False:\n',
        )],
        "test_layers.py",
        "the cursor a number moves",
    )


def check_navigatr_label_colour_guard_is_real():
    """Draw the colour a pane title asks for.

    The tree draws the session's own data now, and a program running in a
    pane could colour the overlay.
    """
    check_revert(
        "a colour in a pane title fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        label = self._plain_text(row.label)\n",
            "        label = str(row.label)\n",
        )],
        "test_layers.py",
        "the colour runs in a label",
    )


# -- the two navigatrs ------------------------------------------------------
#
# The places tree and the agents list. The checks below break them on
# purpose: an agent that is a row of its own again, a list that is not
# sorted by attention, a row that says nothing about what is inside it, a
# key that cannot be pressed, and a "working" agent drawn as an unknown
# one.


def check_agent_fold_guard_is_real():
    """Bring the agent row back.

    The agent is folded into the pane that hosts it: `agent.focus` and
    `pane.focus` land on the same pane, so a fourth level of the tree says
    the same thing twice and takes the room the counts need.

    The revert puts the agent back as a row of its own, under the pane
    that hosts it, and leaves the pane's row as it is. The tree is four
    levels deep again, so the layer tests that say the tree is spaces, tabs
    and panes have to fail. The pane's description is left intact on
    purpose: emptying it is the other guard's job, and a revert that does
    both proves only the second one.
    """
    check_revert(
        "an agent that is a row of its own again fails the layer tests",
        [(
            "src/managr/navigatr.py",
            "        under.extend(tab_rows)\n",
            "        under.extend(tab_rows)\n"
            "        for pane_row in [row for row in tab_rows if row.kind == PANE]:\n"
            "            if pane_row.desc:\n"
            "                under.append(\n"
            "                    Row(\n"
            "                        kind=AGENT,\n"
            "                        label=pane_row.desc,\n"
            '                        method="agent.focus",\n'
            '                        params={"target": pane_row.params.get("pane_id", "")},\n'
            "                        depth=3,\n"
            "                        status=pane_row.status,\n"
            "                    )\n"
            "                )\n",
        )],
        "test_layers.py",
        "the agent folded into the pane's row",
    )


def check_navigatr_agent_description_guard_is_real():
    """Empty the pane row's description.

    The pane's row says which agent is in it: a row that says nothing
    about what is inside it is a row the user cannot read.
    """
    check_revert(
        "a pane row that says nothing about the agent in it fails the layer tests",
        [(
            "src/managr/navigatr.py",
            '        desc=", ".join(names),\n',
            '        desc="",\n',
        )],
        "test_layers.py",
        "the agent in the pane's row",
    )


def check_navigatr_counts_guard_is_real():
    """Take the counts from the server instead of from the lists."""
    check_revert(
        "counts that come from the server's own fields fail the layer tests",
        [
            ('src/managr/navigatr.py', '                (len(space_tabs), "tab"),\n                (space_panes, "pane"),\n', '                (int(space.get("tab_count") or 0), "tab"),\n                (int(space.get("pane_count") or 0), "pane"),\n'),
        ],
        'test_layers.py',
        'the counts computed from the lists',
    )


def check_navigatr_number_order_guard_is_real():
    """Cut the label before the dependent elements are given up.

    The number is in a column of its own now, so it is never given up.
    The dependent elements -- the status and the description -- are: they
    go first, and the label is cut last of all. A row that cuts its
    label while it still has a status is a row the user cannot read.
    """
    check_revert(
        "a row that cuts its label instead of giving up the parts fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        while kept and measure() > width:\n"
            "            # The part with the highest priority is the one that goes.\n"
            "            worst = max(kept, key=lambda part: part[1])\n"
            "            kept.remove(worst)\n",
            "        # The dependent elements are never given up.\n",
        )],
        "test_layers.py",
        "the order the row gives things up in",
    )


def check_agents_location_order_guard_is_real():
    """Give up the location of an agent after its status word.

    The location -- the space and the tab the agent is in -- is a
    dependent element, and it is the first of the agent's row to go: the
    word is eight columns and the glyph is one, and the name of the agent
    is the row.
    """
    check_revert(
        "an agent row that keeps its location too long fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            parts.append(\n"
            "                (\n"
            '                    "%s " % category.ljust(STATUS_WORD_WIDTH),\n'
            "                    1,\n",
            "            parts.append(\n"
            "                (\n"
            '                    "%s " % category.ljust(STATUS_WORD_WIDTH),\n'
            "                    2,\n",
        ), (
            "src/managr/overlay.py",
            "            parts.append(\n"
            "                (\n"
            "                    desc,\n"
            "                    2,\n",
            "            parts.append(\n"
            "                (\n"
            "                    desc,\n"
            "                    0,\n",
        )],
        "test_layers.py",
        "the order the agents row gives things up in",
    )


def check_agents_flat_drawing_guard_is_real():
    """Give the agents list a kind glyph and a branch marker.

    The list is flat: every row is an agent, so saying so on every row is
    noise, and a tree's branch markers on a list that is not a tree say
    that there is a tree.
    """
    check_revert(
        "an agents row with a kind glyph and a branch marker fails the layer tests",
        [(
            "src/managr/overlay.py",
            '        prefix = "%s%s" % (ROW_INDENT, number_slot)\n',
            '        prefix = "%s%s%s %s " % (\n'
            "            ROW_INDENT,\n"
            "            number_slot,\n"
            "            DEFAULT_COLLAPSED,\n"
            "            self.visuals.group_icon(row.kind),\n"
            "        )\n",
        )],
        "test_layers.py",
        "the flat drawing of the agents list",
    )


def check_navigatr_pane_once_guard_is_real():
    """Draw the pane that names another space's tab twice.

    A pane belongs to the tab it names, wherever that tab lives. Drawing
    it again as a loose pane of the space it claims puts the same
    destination in the tree twice and counts it in two spaces.
    """
    check_revert(
        "a pane that is drawn twice fails the layer tests",
        [(
            "src/managr/navigatr.py",
            '            if _id(pane, "workspace_id") == space_id\n'
            '            and _id(pane, "tab_id") not in every_tab_id\n',
            '            if _id(pane, "workspace_id") == space_id\n',
        )],
        "test_layers.py",
        "a pane drawn once",
    )


def check_navigatr_status_separator_guard_is_real():
    """Drop the state word, so a status with no glyph says nothing."""
    check_revert(
        'a status with no glyph and no word fails the layer tests',
        [
            ('src/managr/overlay.py', '                parts.append(\n                    (" %s" % category.ljust(STATUS_WORD_WIDTH), 2, False, colour, True)\n                )\n', ''),
        ],
        'test_layers.py',
        'the state word',
    )


def check_navigatr_description_column_guard_is_real():
    """Put the agent's name back after the pane's title, where it is ragged."""
    check_revert(
        'an agent drawn after its name instead of in the column fails the layer tests',
        [
            ('src/managr/overlay.py', '                        self._row_colour(self.palette.hint, on_band),\n                        True,\n', '                        self._row_colour(self.palette.hint, on_band),\n                        False,\n'),
        ],
        'test_layers.py',
        'the agent column of the places tree',
    )


def check_overlay_context_refresh_guard_is_real():
    """Stop re-reading the context after an action.

    The context is a snapshot of where the overlay was opened. An action
    that moves the focus leaves it stale, and "split right" after "focus
    right" split the pane that was focused when the overlay opened.
    """
    check_revert(
        "a context that is not re-read fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        self.context.refresh()\n",
            "        pass\n",
        )],
        "test_layers.py",
        "the context re-read after every action",
    )


def check_overlay_leaves_context_guard_is_real():
    """Never close the overlay when the context moved.

    A popup is session-modal: it takes every keystroke wherever it was
    opened. So an overlay left open on the old workspace holds the
    keyboard there, and the plugin cannot be opened again on the new one.
    """
    check_revert(
        "an overlay that stays open on the old workspace fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        return after != before\n",
            "        return False\n",
        )],
        "test_layers.py",
        "the overlay closing itself when the workspace or the tab moved",
    )


def check_status_colour_guard_is_real():
    """Draw every status in the same colour.

    The status is the thing the eye should go to: a blocked agent wants
    the user now, so it is in the error colour, and the quiet ones are
    muted so that they do not shout.
    """
    check_revert(
        "a status that is not coloured by severity fails the visuals tests",
        [(
            "src/managr/visuals.py",
            '            "blocked": self.palette.err,\n',
            "",
        )],
        "test_visuals.py",
        "the colour of a status",
    )


def check_navigatr_description_guard_is_real():
    """Leave the counts of a space out of the detail region."""
    check_revert(
        'a space whose counts are nowhere fails the layer tests',
        [
            ('src/managr/overlay.py', '        elif row.kind in (navigatr_mod.WORKSPACE, navigatr_mod.TAB) and row.desc:\n', '        elif False:\n'),
        ],
        'test_layers.py',
        'the counts in the detail region',
    )


def check_agents_sort_guard_is_real():
    """Leave the agents list in the order the list came in.

    The list is sorted by attention: a blocked agent wants the user now,
    so it is at the top.
    """
    check_revert(
        "an agents list that is not sorted by attention fails the layer tests",
        [(
            "src/managr/navigatr.py",
            "    ordered.sort(key=lambda pair: pair[0])\n",
            "",
        )],
        "test_layers.py",
        "the attention order of the agents list",
    )


def check_agents_flat_guard_is_real():
    """Give the agents list a tree.

    The list is flat: no indentation, no branch markers, and every row at
    the same depth.
    """
    check_revert(
        "an agents list that is not flat fails the layer tests",
        [(
            "src/managr/navigatr.py",
            "            params=params,\n"
            "            depth=0,\n"
            "            current=bool(agent.get(\"focused\")),\n",
            "            params=params,\n"
            "            depth=1,\n"
            "            current=bool(agent.get(\"focused\")),\n",
        )],
        "test_layers.py",
        "the flat agents list",
    )


def check_working_category_guard_is_real():
    """Fold "working" back into the unknown category.

    Herdr reports five agent states, and "working" is one of them: an
    agent that is busy is not an agent whose state is unknown.
    """
    check_revert(
        "a working agent drawn as an unknown one fails the layer tests",
        [(
            "src/managr/navigatr.py",
            '    ("working", ("working", "running", "busy")),\n',
            "",
        )],
        "test_layers.py",
        "the working category",
    )


def check_agents_listed_guard_is_real():
    """Take the agents list out of the root.

    A key that does something and is nowhere on the screen is a key the
    user cannot find.
    """
    check_revert(
        "a root that does not list the agents list fails the layer tests",
        [(
            "src/managr/tree.py",
            "    root.items.append(Item(key=key, desc=desc, action=action, layer=\"root\", value=value))\n",
            "    pass\n",
        )],
        "test_layers.py",
        "the agents list in the root",
    )


def check_agents_key_length_guard_is_real():
    """List an agents entry whose key cannot be pressed.

    The overlay's keyspace is single characters, so a key of two
    characters is an entry that promises a key no keypress could ever
    reach -- the same lie as an entry that promises a key a layer
    already took.
    """
    check_revert(
        "an agents key that cannot be pressed fails the layer tests",
        [(
            "src/managr/tree.py",
            "    if _unpressable(key):\n",
            "    if False:\n",
        )],
        "test_layers.py",
        "the agents key's length",
    )


def check_agents_key_shadowing_guard_is_real():
    """Let the agents list take a key that is already taken.

    The layer's own binding wins, exactly like the filter's key, and the
    root does not list an entry that would promise the key.
    """
    check_revert(
        "an agents list that takes a key that is taken fails the layer tests",
        [(
            "src/managr/tree.py",
            "    if key in taken or key in reserved:\n",
            "    if False:\n",
        )],
        "test_layers.py",
        "the agents list's shadowing rule",
    )


def check_agents_numbering_guard_is_real():
    """Stop numbering the agents.

    Every row of the agents list is an agent, so every row is numbered,
    and the numbers follow the filter: a number must always name a row
    the user can see.
    """
    check_revert(
        "an agents list that is not numbered fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        agents = self._is_agents()\n",
            "        agents = False\n",
        )],
        "test_layers.py",
        "the numbering of the agents",
    )


def check_agents_open_guard_is_real():
    """Stop opening the agents list from the root.

    The agents list is a mode like the navigatr, and the root lists it,
    so the key that opens it is discoverable.
    """
    check_revert(
        "a root that cannot open the agents list fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        if item.action == tree_mod.AGENTS_ACTION:\n"
            "            # The agents list. The same mode with a different list: the\n"
            "            # same keys, the same footer, and the agents of the session\n"
            "            # the ones that want attention first.\n"
            "            self._open_navigatr(navigatr_mod.AGENTS)\n"
            "            return\n",
            "",
        )],
        "test_layers.py",
        "the agents list's key",
    )


def check_tui_directory_guard_is_real():
    """Start the program without going to the pane's directory first.

    The program shows what the user was working in: lazygit shows the
    repository of the pane. The plugin's own directory is a different
    repository, and the test runs the program from a directory that only
    the pane has.
    """
    check_revert(
        "a TUI started without the pane's directory fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            os.chdir(handover.cwd)\n",
            "",
        )],
        "test_layers.py",
        "the directory the program is started in",
    )


def check_tui_pwd_guard_is_real():
    """Move PWD to the start directory, not only the working directory.

    yazi opens in $PWD, and chdir() leaves PWD at the plugin root the pane
    runs from, so yazi showed the plugin's own repository while lazygit showed
    the pane's. The entry test runs the tool with PWD at the plugin root and
    reads the PWD the tool sees.
    """
    check_revert(
        "a TUI whose PWD is left at the plugin root fails the entry tests",
        [(
            "bin/managr",
            '        os.environ["PWD"] = cwd\n',
            "",
        )],
        "test_entrypoint.py",
        "the PWD the program is started with",
    )


def check_tui_exec_guard_is_real():
    """Do not replace the overlay with the program.

    The overlay is a popup and a second popup is refused, so the program
    has to *be* the overlay's process. Without the exec nothing runs and
    the overlay returns its own exit code; the pty run sees neither the
    program nor the end of the overlay.
    """
    check_revert(
        "an overlay that does not exec the program fails the pty tests",
        [(
            "src/managr/overlay.py",
            "            os.execvp(handover.argv[0], list(handover.argv))\n",
            "            pass\n",
        )],
        "test_overlay_pty.py",
        "the exec that replaces the overlay",
    )


def check_tui_popup_guards_are_real():
    """Break what makes a tool's popup its own.

    The overlay has to start the launcher (else the key closes the overlay
    and nothing opens), and the launcher has to hand the tool the pane's
    directory (else lazygit shows the plugin's own repository).
    """
    check_revert(
        "an overlay that never starts the launcher fails the pty tests",
        [(
            "src/managr/overlay.py",
            "            if self._handover.pane and self._spawn_launcher(self._handover):\n",
            "            if False and self._spawn_launcher(self._handover):\n",
        )],
        "test_overlay_pty.py",
        "the launcher the overlay starts as it closes",
    )
    check_revert(
        "a pane opened without the start directory fails the entry tests",
        [(
            "src/managr/tuipopup.py",
            "    env = {START_DIR_ENV: cwd}\n",
            "    env = {}\n",
        )],
        "test_entrypoint.py",
        "the start directory passed to the tool's popup",
    )
    check_revert(
        "a failed launch that posts nothing fails the entry tests",
        [(
            "src/managr/tuipopup.py",
            '        client.call("notification.show", {"title": message})\n',
            "        pass\n",
        )],
        "test_entrypoint.py",
        "the notification for a popup that did not open",
    )
    check_revert(
        "a failing tui that exits without waiting for a key fails the entry tests",
        [(
            "bin/managr",
            "                os.read(0, 1)\n",
            "                pass\n",
        )],
        "test_entrypoint.py",
        "the key a failing tui waits for",
    )


def check_tui_custom_guards_are_real():
    """Break what puts a user's [[tui]] entry in the generic popup.

    The entry has to be sent to `tui-custom` (else it takes the in-overlay
    hand-over), the launcher has to be given its argv (else the generic pane
    does not know what to run), and the pane has to run it in the start
    directory with PWD moved.
    """
    check_revert(
        "a user entry with no pane of its own fails the pty tests",
        [(
            "src/managr/tuipopup.py",
            "    return CUSTOM_PANE\n\n\ndef spawn_launcher",
            '    return ""\n\n\ndef spawn_launcher',
        )],
        "test_overlay_pty.py",
        "the generic pane a user's entry opens in",
    )
    check_revert(
        "a launcher not given the argv fails the pty tests",
        [(
            "src/managr/overlay.py",
            "                handover.title, handover.cwd, argv=handover.argv\n",
            "                handover.title, handover.cwd\n",
        )],
        "test_overlay_pty.py",
        "the argv handed to the launcher",
    )
    check_revert(
        "a generic pane opened without the argv fails the entry tests",
        [(
            "src/managr/tuipopup.py",
            "        env[ARGV_ENV] = json.dumps(list(argv))\n",
            "        pass\n",
        )],
        "test_entrypoint.py",
        "the argv passed to the generic popup",
    )
    check_revert(
        "a custom tool whose PWD is left at the plugin root fails the entry tests",
        [(
            "bin/managr",
            "        # yazi starts in $PWD, not getcwd(): see cmd_tui.\n"
            '        os.environ["PWD"] = cwd\n',
            "",
        )],
        "test_entrypoint.py",
        "the PWD the custom tool is started with",
    )
    check_revert(
        "a custom tool that does not decode a bad argv fails the entry tests",
        [(
            "src/managr/tuipopup.py",
            "    if not isinstance(argv, list) or not argv or not argv[0]:\n",
            "    if False:\n",
        )],
        "test_entrypoint.py",
        "the check on the custom pane's argv",
    )


def check_tui_signals_guard_is_real():
    """Give the program back SIGPIPE and SIGXFSZ, for both entry points.

    CPython ignores both, and an ignored disposition survives exec. The
    bundled tool and the custom one each reset them before the exec; the
    test runs a tool that reports "Broken pipe" if it inherits the ignore.
    """
    check_revert(
        "a bundled tool that inherits an ignored SIGPIPE fails the entry tests",
        [(
            "bin/managr",
            'managr: %s is not installed" % args.name)\n    _default_signals()\n',
            'managr: %s is not installed" % args.name)\n',
        )],
        "test_entrypoint.py",
        "the signal reset before the bundled tool's exec",
    )
    check_revert(
        "a custom tool that inherits an ignored SIGPIPE fails the entry tests",
        [(
            "bin/managr",
            'managr: %s is not installed" % argv[0])\n    _default_signals()\n',
            'managr: %s is not installed" % argv[0])\n',
        )],
        "test_entrypoint.py",
        "the signal reset before the custom tool's exec",
    )


def check_tui_split_guard_is_real():
    """Split downwards instead of to the right.

    The uppercase key is "the same program, to the right of this pane".
    """
    check_revert(
        "a TUI split in the wrong direction fails the layer tests",
        [(
            "src/managr/actions.py",
            '                {"direction": "right", "target_pane_id": "$pane_id", "cwd": "$cwd", "focus": True},\n',
            '                {"direction": "down", "target_pane_id": "$pane_id", "cwd": "$cwd", "focus": True},\n',
        )],
        "test_layers.py",
        "the direction of the TUI split",
    )


def check_wide_character_guard_is_real():
    """Under-count a wide character and confirm the layer tests catch it.

    A CJK title is one character and two columns, so a ruler that counts
    characters calls a row narrower than it is, and the row runs past the
    edge of the frame.
    """
    check_revert(
        "a wide character the module under-counts fails the layer tests",
        [(
            "src/managr/table.py",
            "    if unicodedata.east_asian_width(char) in (\"W\", \"F\"):\n"
            "        # East Asian wide and fullwidth forms take two columns.\n"
            "        return 2\n",
            "    if unicodedata.east_asian_width(char) in (\"W\", \"F\"):\n"
            "        return 1\n",
        )],
        "test_layers.py",
        "the column width of a wide character",
    )


# -- the API completeness pass ----------------------------------------------
#
# The action map is data now, so a tool can ask what an action would do
# without doing it, and check it against the schema. The checks below break
# the map on purpose: a method Herdr does not have, a parameter the schema
# does not define, and a hint row that Herdr can now reach.


def check_api_method_guard_is_real():
    """Give an action a method that does not exist and confirm the tests catch it.

    Herdr does not forbid extra fields, so a wrong parameter name is
    accepted and ignored. A wrong *method* is refused -- but only if
    somebody checks, and until now nobody did.
    """
    check_revert(
        "an action with a method that does not exist fails the api tests",
        [(
            "src/managr/actions.py",
            'Call("pane.close", {"pane_id": "$pane_id"})',
            'Call("pane.closee", {"pane_id": "$pane_id"})',
        )],
        "test_api_check.py",
        "the action map's methods",
    )


def check_api_parameter_guard_is_real():
    """Give an action a parameter the schema does not define."""
    check_revert(
        "an action with a parameter the schema does not define fails the api tests",
        [(
            "src/managr/actions.py",
            'Call("pane.rename", {"pane_id": "$pane_id", "label": "$value"})',
            'Call("pane.rename", {"pane_id": "$pane_id", "name": "$value"})',
        )],
        "test_api_check.py",
        "the action map's parameters",
    )


def check_split_list_guard_is_real():
    """Give the navigatr its own copy of the split directions.

    The placeholder and the navigatr both read SPLIT_DIRECTIONS, and a copy
    in one module can get a value the other never sees: the placeholder then
    sends a split that api_check never measured.
    """
    check_revert(
        "a navigatr copy of the split directions fails the api tests",
        [(
            "src/managr/navigatr.py",
            "SPLIT_DIRECTIONS = actions_mod.SPLIT_DIRECTIONS",
            'SPLIT_DIRECTIONS = ("right", "down", "left")',
        )],
        "test_api_check.py",
        "the split directions",
    )

def check_unreachable_guard_is_real():
    """Forget that a method Herdr has is not a way into copy mode.

    The hint rows are claims about Herdr's API, and a claim that is not
    measured is a claim that rots: when Herdr grows a method for one of
    them, the row has to stop being a hint row.
    """
    check_revert(
        "a hint row whose method Herdr has fails the api tests",
        [(
            "src/managr/actions.py",
            '            "pane.resize": "a one-shot resize, not the interactive mode",\n',
            "",
        )],
        "test_api_check.py",
        "the unreachable list",
    )



# -- the custom layer -------------------------------------------------------
#
# The custom layer lists the user's own commands and the actions of every
# installed plugin. The checks below break it on purpose: a layer that is
# not filled, a list fetched on every render, a shell command that does not
# run, a popup command that is not refused, a qualified plugin action id
# split at the wrong dot, a scroll that cannot reach the last row, an
# entry key pool that takes the filter's key, and a plugin action reported
# as though it had run.


def check_custom_layer_guard_is_real():
    """Leave the custom layer empty and confirm the tests catch it."""
    check_revert(
        "a custom layer that is not filled fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        self._reset_view()\n"
            "        if layer_id == custom_mod.LAYER_ID:\n"
            "            self._open_custom()\n",
            "        self._reset_view()\n",
        )],
        "test_layers.py",
        "the custom layer",
    )


def check_custom_fetch_guard_is_real():
    """Fetch the plugins' actions on every render.

    A render happens on every keystroke, so this would be a socket round
    trip per keystroke: the overlay would feel like it is lagging.
    """
    check_revert(
        "a plugin list fetched on every render fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        items = self._visible_items(layer)\n"
            "        lines = self._layer_chrome(layer, inner, items)\n",
            "        items = self._visible_items(layer)\n"
            "        self._open_custom()\n"
            "        lines = self._layer_chrome(layer, inner, items)\n",
        )],
        "test_layers.py",
        "the custom layer's fetch",
    )


def check_shell_command_guard_is_real():
    """Do not run the user's shell command."""
    check_revert(
        "a shell command that does not run fails the layer tests",
        [(
            "src/managr/actions.py",
            '    command = str(getattr(entry, "command", "") or "")\n',
            '    command = ""\n',
        )],
        "test_layers.py",
        "the shell command",
    )


def check_window_command_guard_is_real():
    """Do not say that a popup command cannot be run from the overlay.

    The overlay IS a popup, and a popup is a singleton in Herdr: the
    command has to be pressed in Herdr, and the user has to be told so.
    """
    check_revert(
        "a popup command that is not refused fails the layer tests",
        [(
            "src/managr/actions.py",
            "    return Outcome(\n"
            '        "a %s command cannot be run from here: %s; press %s in herdr"\n'
            "        % (kind, reason, chord),\n"
            "        keep_open=True,\n"
            '        kind="err",\n'
            "    )\n",
            '    return Outcome("", keep_open=True)\n',
        )],
        "test_layers.py",
        "the popup command",
    )


def check_ui_busy_guard_is_real():
    """Bring the dead `ui_busy` branch back.

    `plugin.action.invoke` cannot answer `ui_busy`: in 0.9.5 that error
    comes from `plugin.pane.open`, and the refusal of a plugin action
    that wants a popup of its own happens inside the action's own
    process, while the invoke itself succeeds. So the branch was dead
    code, and a message that reads a meaning into the code is a message
    about something that cannot happen.
    """
    check_revert(
        "a ui_busy branch that is not there fails the layer tests",
        [(
            "src/managr/actions.py",
            "    call = action.calls[0]\n"
            "    ctx.client.call(call.method, _resolve(call.params, ctx, value))\n",
            "    call = action.calls[0]\n"
            "    try:\n"
            "        ctx.client.call(call.method, _resolve(call.params, ctx, value))\n"
            "    except HerdrError as exc:\n"
            "        if exc.code == \"ui_busy\":\n"
            "            return Outcome(\n"
            "                \"close the overlay first -- that action wants a popup of its own\",\n"
            "                keep_open=True,\n"
            "                kind=\"err\",\n"
            "            )\n"
            "        raise\n",
        )],
        "test_layers.py",
        "the dead ui_busy branch",
    )


def check_plugin_action_started_guard_is_real():
    """Say the plugin action ran.

    `plugin.action.invoke` launches the action's own process and returns:
    the log record it hands back says "running", and the outcome only
    turns up later in the plugin log. So the overlay cannot claim the
    action ran.
    """
    check_revert(
        "a plugin action reported as ran fails the layer tests",
        [(
            "src/managr/actions.py",
            '    return Outcome(("started %s" % title).strip(), keep_open=True)\n',
            '    return Outcome(("ran %s" % title).strip(), keep_open=True)\n',
        )],
        "test_layers.py",
        "the plugin action's message",
    )


def check_dotted_plugin_id_guard_is_real():
    """Split the qualified plugin action id at the first dot again.

    Herdr's plugin ids may hold dots and its action ids may not, so the
    first dot is not the separator: "example.worktree-bootstrap.bootstrap"
    is the plugin "example.worktree-bootstrap" and the action
    "bootstrap", and the server refuses the action id the first dot
    would give.
    """
    check_revert(
        "a qualified id split at the first dot fails the layer tests",
        [(
            "src/managr/custom.py",
            "    text = str(action_id or \"\")\n"
            "    if \".\" not in text:\n"
            "        return \"\", text\n",
            "    text = str(action_id or \"\")\n"
            "    if \".\" not in text:\n"
            "        return \"\", text\n"
            "    plugin_id, _, action = text.partition(\".\")\n"
            "    return plugin_id, action\n"
            "    text = str(action_id or \"\")\n"
            "    if \".\" not in text:\n"
            "        return \"\", text\n",
        )],
        "test_layers.py",
        "the qualified plugin action id",
    )


def check_custom_scroll_budget_guard_is_real():
    """Leave the custom layer's own lines out of the scroll's budget.

    They are rows on the screen too, so a budget that does not count
    them is a budget that is too large, and the last rows of the layer
    can never be scrolled into view.
    """
    check_revert(
        "a scroll budget that ignores the custom layer's lines fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        chrome = self._layer_chrome(layer, inner, items)\n"
            "        body = self._layer_rows(layer, inner, items)\n"
            "        return body, self._budget(rows, len(chrome), frame)\n",
            "        chrome = self._chrome_lines(layer.hint, inner, items)\n"
            "        body = self._layer_rows(layer, inner, items)\n"
            "        return body, self._budget(rows, len(chrome), frame)\n",
        )],
        "test_layers.py",
        "the custom layer's scroll budget",
    )


def check_entry_key_pool_guard_is_real():
    """Put the filter's key in the pool of the entry keys.

    The overlay looks the item up before the filter, so an entry that
    owns "/" would run when the user asked for the filter.
    """
    check_revert(
        "an entry key pool with the filter's key fails the layer tests",
        [(
            "src/managr/custom.py",
            '    "!#$%&()*+,-.:;<=>@[\\\\]^_`{|}~"\n',
            '    "!#$%&()*+,-.:;<=>@[\\\\]^_`{|}~/"\n',
        )],
        "test_layers.py",
        "the pool of the entry keys",
    )


def check_shell_context_guard_is_real():
    """Do not give the shell command Herdr's context.

    Herdr's docs promise a custom command six variables, and the overlay
    is the server's child, so it has to set them itself.
    """
    check_revert(
        "a shell command without Herdr's context fails the layer tests",
        [(
            "src/managr/actions.py",
            '        ("HERDR_ACTIVE_PANE_ID", ctx.pane_id),\n',
            "",
        )],
        "test_layers.py",
        "the shell command's context",
    )


def check_layer_glyph_guard_is_real():
    """Take the config layer's glyph away.

    Every layer row in the root has one; the config layer (once "custom")
    used to be the only one without it.
    """
    check_revert(
        "a layer without a glyph fails the visual tests",
        [(
            "src/managr/data/icons.toml",
            "config = \"\uf013\"\n",
            "",
        )],
        "test_visuals.py",
        "the config layer's glyph",
    )


def check_key_overflow_guard_is_real():
    """Do not say how many entries the layer ran out of keys for.

    The pool of keys is finite, and the entries past the end are listed
    but cannot be run.
    """
    check_revert(
        "a silent key overflow fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        if self.custom_unkeyed:\n",
            "        if False:\n",
        )],
        "test_layers.py",
        "the overflow of the entry keys",
    )


def check_overflow_width_guard_is_real():
    """Let the overflow line run past the edge of the terminal.

    A line as wide as the terminal leaves the cursor in the last column,
    and the next character wraps it: every line after it lands a column
    to the left.
    """
    check_revert(
        "an overflow line that is too wide fails the layer tests",
        [(
            "src/managr/overlay.py",
            "                self._line(\n"
            "                    \"%d %s have no key: they cannot be run from here\"\n"
            "                    % (\n"
            "                        self.custom_unkeyed,\n"
            "                        \"entry\" if self.custom_unkeyed == 1 else \"entries\",\n"
            "                    ),\n"
            "                    self.palette.hint,\n"
            "                    inner,\n"
            "                )\n",
            "                self.palette.hint\n"
            "                + \"%d %s have no key: they cannot be run from here\"\n"
            "                % (\n"
            "                    self.custom_unkeyed,\n"
            "                    \"entry\" if self.custom_unkeyed == 1 else \"entries\",\n"
            "                )\n"
            "                + self.palette.reset\n",
        )],
        "test_layers.py",
        "the width of the overflow line",
    )


def check_plugin_action_id_guard_is_real():
    """Invoke the plugin action with the wrong id."""
    check_revert(
        "a plugin action invoked with the wrong id fails the layer tests",
        [(
            "src/managr/actions.py",
            '                {"action_id": "$plugin_action_id", "plugin_id": "$plugin_id"},\n',
            '                {"action_id": "$plugin_id", "plugin_id": "$plugin_action_id"},\n',
        )],
        "test_layers.py",
        "the plugin action's ids",
    )


def check_custom_items_guard_is_real():
    """Put the fetched rows in place of the user's own items.

    The custom layer's rows are fetched, not declared: a user who gave the
    layer items of their own keeps them.
    """
    check_revert(
        "a custom layer that drops the user's items fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        custom_rows = list(self.custom_base_items) + [\n",
            "        custom_rows = [\n",
        )],
        "test_layers.py",
        "the user's items for the custom layer",
    )


def check_custom_taken_keys_guard_is_real():
    """Give the custom layer's entries the keys its own items hold.

    The user's item on "a" is theirs. An entry that is given "a" as well
    runs the plugin action when the user presses it, and the two rows answer
    to one key.
    """
    check_revert(
        "a plugin action that takes the user's own key fails the layer tests",
        [(
            "src/managr/custom.py",
            "    free = [key for key in ENTRY_KEYS if key not in taken]\n",
            "    free = list(ENTRY_KEYS)\n",
        )],
        "test_layers.py",
        "the keys the user's own items hold",
    )


def check_typed_number_guard_is_real():
    """Let a typed word for a number raise.

    The overlay said "raised ValueError" about a key the user had pressed. The
    answer is a refusal the user can read.
    """
    check_revert(
        "a typed word for a number that raises fails the layer tests",
        [(
            "src/managr/actions.py",
            "    except (TypeError, ValueError):\n        return None\n",
            "    except (TypeError, ValueError):\n        raise\n",
        )],
        "test_layers.py",
        "a typed word for a number is refused",
    )


def check_fold_toggle_key_guard_is_real():
    """Unbind space from the fold."""
    check_revert(
        'a space key that does not fold fails the layer tests',
        [
            ('src/managr/overlay.py', 'FOLD_KEYS = {" ": "toggle", "x": "all", "h": "left", "l": "right"}', 'FOLD_KEYS = {"x": "all", "h": "left", "l": "right"}'),
        ],
        'test_layers.py',
        'space folds the row',
    )


def check_fold_all_opens_tabs_guard_is_real():
    """Open every space with x but leave the tabs folded."""
    check_revert(
        'an x that leaves the tabs folded fails the layer tests',
        [
            ('src/managr/overlay.py', '                    for r in self.navigatr.rows\n                    if r.kind == navigatr_mod.TAB\n', '                    for r in self.navigatr.rows\n                    if False\n'),
        ],
        'test_layers.py',
        'x opens the tabs too',
    )


def check_fold_left_parent_guard_is_real():
    """Make left on a folded row fold that row again, not its parent."""
    check_revert(
        'a left that does not fold the parent fails the layer tests',
        [
            ('src/managr/overlay.py', '        if key is None or (action == "left" and folded):\n', '        if key is None:\n'),
        ],
        'test_layers.py',
        'left folds the parent',
    )


def check_stops_panes_guard_is_real():
    """Let the cursor stop on every row."""
    check_revert(
        'a cursor that stops on the open headings fails the layer tests',
        [
            ('src/managr/overlay.py', '        key = self._fold_key_of(row)\n        return key is None or key in self._folded\n', '        return True\n'),
        ],
        'test_layers.py',
        'the cursor stops on panes and folded rows',
    )


def check_move_skips_guard_is_real():
    """Let j and k land on any row."""
    check_revert(
        'a j that lands on a heading fails the layer tests',
        [
            ('src/managr/overlay.py', '            while 0 <= index < len(items) and not self._is_stop(items[index]):\n', '            while False:\n'),
        ],
        'test_layers.py',
        'j and k pass over the headings',
    )


def check_snap_cursor_guard_is_real():
    """Leave the cursor on a heading after a number or a fold."""
    check_revert(
        'a cursor left on a heading fails the layer tests',
        [
            ('src/managr/overlay.py', '        self._snap_cursor(visible)\n', ''),
        ],
        'test_layers.py',
        'the cursor goes on to a stop',
    )


def check_single_tab_hidden_guard_is_real():
    """Draw a single-pane tab."""
    check_revert(
        'a single-pane tab that is drawn fails the layer tests',
        [
            ('src/managr/overlay.py', '            row.kind == navigatr_mod.TAB\n            and (row.lone or row.single)\n', '            row.kind == navigatr_mod.TAB\n            and row.lone\n'),
        ],
        'test_layers.py',
        "a single-pane tab is its pane's row",
    )


def check_single_pane_depth_guard_is_real():
    """Leave the pane of a single tab at its own depth."""
    check_revert(
        "a single tab's pane that does not move up fails the layer tests",
        [
            ('src/managr/overlay.py', '            row.kind == navigatr_mod.PANE\n            and (row.lone or row.single)\n', '            row.kind == navigatr_mod.PANE\n            and row.lone\n'),
        ],
        'test_layers.py',
        "a single tab's pane moves up",
    )


def check_single_label_guard_is_real():
    """Name a single tab's pane without its tab."""
    check_revert(
        "a merged row without the tab's name fails the layer tests",
        [
            ('src/managr/overlay.py', '            return "%s · %s" % (self._plain_text(row.tab_label), label)\n', '            return label\n'),
        ],
        'test_layers.py',
        'the merged row names the tab',
    )


def check_lone_not_single_guard_is_real():
    """Mark a lone tab's pane as single too."""
    check_revert(
        'a lone tab named on its pane fails the layer tests',
        [
            ('src/managr/navigatr.py', '            if not lone and len(tab_panes) == 1:\n', '            if len(tab_panes) == 1:\n'),
        ],
        'test_layers.py',
        'a lone tab is not named',
    )


def check_rearrange_cursor_guard_is_real():
    """Keep the cursor's index when the rearranging starts."""
    check_revert(
        'a cursor that moves to another row on r fails the layer tests',
        [
            ('src/managr/overlay.py', '        self._carried = None\n        self._put_cursor_on(row)\n        self.message = "enter picks', '        self._carried = None\n        self.message = "enter picks'),
        ],
        'test_layers.py',
        'the cursor stays on its row on r',
    )


def check_left_top_quiet_guard_is_real():
    """Report an error for left on a top-level folded space."""
    check_revert(
        'a left at the top that complains fails the layer tests',
        [
            ('src/managr/overlay.py', '            if parent < 0 and action == "left":\n                return\n', ''),
        ],
        'test_layers.py',
        'left at the top is quiet',
    )


def check_parent_display_depth_guard_is_real():
    """Find a row's parent by its data depth."""
    check_revert(
        'a parent found past a hidden tab fails the layer tests',
        [
            ('src/managr/overlay.py', '        depth = self._display_depth(rows[index])\n', '        depth = rows[index].depth\n'),
            ('src/managr/overlay.py', '            if self._display_depth(rows[candidate]) < depth:\n', '            if rows[candidate].depth < depth:\n'),
        ],
        'test_layers.py',
        'the parent of a merged row is its space',
    )


def check_live_fold_first_guard_is_real():
    """Count the live jump without folding the spaces."""
    check_revert(
        'a live check that does not fold first fails the live check tests',
        [
            ('scripts/live_check.py', 'OPEN_KEYS = [b"j", b"x"]', 'OPEN_KEYS = [b"j"]'),
        ],
        'test_live_check.py',
        'the live check folds the spaces',
    )


def check_idle_close_guard_is_real():
    """Never check the session while the overlay sits idle."""
    check_revert(
        'an overlay that does not look while idle fails the pty tests',
        [
            ('src/managr/overlay.py', '                    self._check_while_idle()\n', '                    pass\n'),
        ],
        'test_overlay_pty.py',
        'the overlay closes when the workspace moves while idle',
    )


def check_idle_close_compare_guard_is_real():
    """Read the session while idle and do not close on a move."""
    check_revert(
        'an idle read that does not close fails the pty tests',
        [
            ('src/managr/overlay.py', '        if self._left_the_context():\n            self.running = False\n\n    def _left_the_context', '        self._left_the_context()\n\n    def _left_the_context'),
        ],
        'test_overlay_pty.py',
        'an idle move closes the overlay',
    )


def check_open_on_here_guard_is_real():
    """Open the navigatr on the first row."""
    check_revert(
        'a navigatr that does not open on the current pane fails the layer tests',
        [
            ('src/managr/overlay.py', '            if here >= 0:\n                self.navigatr.cursor = here\n', '            pass\n'),
        ],
        'test_layers.py',
        'the cursor starts where the session is',
    )


def check_childless_marker_guard_is_real():
    """Give a row with nothing under it a fold marker."""
    check_revert(
        'a fold marker on an empty row fails the layer tests',
        [
            ('src/managr/overlay.py', '        if id(row) in self._childless:\n            return None\n', ''),
        ],
        'test_layers.py',
        'no marker on a leaf',
    )


def check_here_deepest_guard_is_real():
    """Mark the first current row instead of the deepest."""
    check_revert(
        'a here mark on the space instead of the pane fails the layer tests',
        [
            ('src/managr/overlay.py', '            if row.current:\n                here = index\n', '            if row.current and here < 0:\n                here = index\n'),
        ],
        'test_layers.py',
        'the deepest current row',
    )


def check_tally_order_guard_is_real():
    """Count the states in the alphabet's order."""
    check_revert(
        'a tally that is not in the attention order fails the layer tests',
        [
            ('src/managr/navigatr.py', '        for category in ATTENTION_ORDER\n        if counts.get(category)\n', '        for category in sorted(counts)\n        if counts.get(category)\n'),
        ],
        'test_layers.py',
        "the tally's order",
    )


def check_lone_pane_depth_guard_is_real():
    """Leave the panes of a hidden tab at their own depth."""
    check_revert(
        'a pane of a hidden tab that does not move up fails the layer tests',
        [
            ('src/managr/overlay.py', '            return max(0, row.depth - 1)\n', '            return row.depth\n'),
        ],
        'test_layers.py',
        'the panes of a lone tab move up',
    )


def check_lone_tab_rearranging_guard_is_real():
    """Hide the lone tab while rearranging too."""
    check_revert(
        'a lone tab hidden while rearranging fails the layer tests',
        [
            ('src/managr/overlay.py', '        return not self._rearranging\n', '        return True\n'),
        ],
        'test_layers.py',
        'the lone tab is a drop target',
    )


def check_lone_empty_tab_guard_is_real():
    """Hide a lone tab that has no pane."""
    check_revert(
        'a lone tab with no pane that is hidden fails the layer tests',
        [
            ('src/managr/navigatr.py', '            lone=lone and bool(tab_panes),\n', '            lone=lone,\n'),
        ],
        'test_layers.py',
        'nothing is dropped',
    )


def check_open_tab_tally_guard_is_real():
    """Draw the tally on every tab."""
    check_revert(
        'an open tab with a tally fails the layer tests',
        [
            ('src/managr/overlay.py', '        elif row.kind == navigatr_mod.WORKSPACE or key in self._folded:\n', '        elif row.kind in (navigatr_mod.WORKSPACE, navigatr_mod.TAB):\n'),
        ],
        'test_layers.py',
        'the tally of a folded tab',
    )


def check_no_subtitle_guard_is_real():
    """Put the subtitle back on the places tree."""
    check_revert(
        'a places tree with a subtitle fails the layer tests',
        [
            ('src/managr/overlay.py', '            return AGENTS_HINT if self._is_agents() else ""\n', '            return AGENTS_HINT if self._is_agents() else "the spaces, tabs and panes"\n'),
        ],
        'test_layers.py',
        'no subtitle',
    )


def check_opens_expanded_guard_is_real():
    """Open the navigatr with the spaces folded."""
    check_revert(
        'a navigatr that opens folded fails the layer tests',
        [
            ('src/managr/overlay.py', '        return self._folds.get(key, False)\n', '        return self._folds.get(key, row.kind == navigatr_mod.WORKSPACE)\n'),
        ],
        'test_layers.py',
        'the tree opens expanded',
    )


def check_agents_here_guard_is_real():
    """Draw the focused agent like any other agent."""
    check_revert(
        'a focused agent that is not marked fails the layer tests',
        [
            ('src/managr/overlay.py', 'self._here_colour() if row.current else ""', '""'),
        ],
        'test_layers.py',
        "the focused agent's colour",
    )


def main():
    print("independent verification of the fixes, by breaking the code", flush=True)
    # Looked up when main() runs, not when the module loads, so a test can
    # replace a guard with a stub.
    guards = [
        check_multikey,
        check_flag_one_line_guard_is_real,
        check_disabled_tool_guard_is_real,
        check_flag_reload_guard_is_real,
        check_new_table_placement_guard_is_real,
        check_foreign_form_guard_is_real,
        check_multiline_array_guard_is_real,
        check_keep_open,
        check_restore_guard_is_real,
        check_crlf_guard_is_real,
        check_keep_guard_is_real,
        check_keyreader_guard_is_real,
        check_signal_guard_is_real,
        check_blocking_handler_guard_is_real,
        check_dirty_decoder_guard_is_real,
        check_swallowed_escape_guard_is_real,
        check_csi_final_guard_is_real,
        check_user_items_guard_is_real,
        check_layer_key_guard_is_real,
        check_custom_reference_guard_is_real,
        check_duplicate_keys_guard_is_real,
        check_reference_key_guard_is_real,
        check_unlisted_reference_key_guard_is_real,
        check_unreachable_warning_guard_is_real,
        check_live_check_guard_is_real,
        check_live_count_guard_is_real,
        check_live_restore_guard_is_real,
        check_live_outside_guard_is_real,
        check_live_count_from_cursor_guard_is_real,
        check_live_jump_skip_guard_is_real,
        check_anti_wrap_guard_is_real,
        check_measured_columns_guard_is_real,
        check_column_padding_guard_is_real,
        check_note_priority_guard_is_real,
        check_input_budget_guard_is_real,
        check_chord_alignment_guard_is_real,
        check_width_measurement_guard_is_real,
        check_control_char_guard_is_real,
        check_frame_budget_guard_is_real,
        check_accent_guard_is_real,
        check_contrast_guard_is_real,
        check_glyph_width_guard_is_real,
        check_icons_guard_is_real,
        check_scroll_guard_is_real,
        check_scroll_clamp_guard_is_real,
        check_row_budget_guard_is_real,
        check_row_budget_overflow_guard_is_real,
        check_frame_height_guard_is_real,
        check_frame_height_pty_guard_is_real,
        check_position_guard_is_real,
        check_position_budget_guard_is_real,
        check_detail_budget_guard_is_real,
        check_input_cursor_guard_is_real,
        check_arrow_keys_guard_is_real,
        check_filter_guard_is_real,
        check_filter_owns_the_keys_guard_is_real,
        check_group_heading_guard_is_real,
        check_group_heading_once_guard_is_real,
        check_input_badge_guard_is_real,
        check_filter_scroll_guard_is_real,
        check_escape_clears_the_filter_guard_is_real,
        check_footer_hint_guard_is_real,
        check_filter_reset_guard_is_real,
        check_filter_key_guard_is_real,
        check_scroll_pty_guard_is_real,
        check_filter_pty_guard_is_real,
        check_accent_chain_guard_is_real,
        check_bundled_defaults_guard_is_real,
        check_glyph_measurement_guard_is_real,
        check_unknown_setting_guard_is_real,
        check_navigatr_tree_guard_is_real,
        check_navigatr_cursor_guard_is_real,
        check_navigatr_jump_guard_is_real,
        check_navigatr_key_guard_is_real,
        check_navigatr_row_guard_is_real,
        check_navigatr_status_guard_is_real,
        check_navigatr_listed_guard_is_real,
        check_navigatr_shadowing_guard_is_real,
        check_navigatr_filter_guard_is_real,
        check_navigatr_failure_guard_is_real,
        check_navigatr_every_render_guard_is_real,
        check_navigatr_band_guard_is_real,
        check_navigatr_band_background_guard_is_real,
        check_agents_band_background_guard_is_real,
        check_navigatr_cut_band_guard_is_real,
        check_session_data_colour_guard_is_real,
        check_session_data_path_guard_is_real,
        check_cursor_hidden_guard_is_real,
        check_cursor_placed_guard_is_real,
        check_agents_number_slot_guard_is_real,
        check_agents_data_colour_guard_is_real,
        check_tab_heading_guard_is_real,
        check_navigatr_tier_colour_guard_is_real,
        check_navigatr_filter_structure_guard_is_real,
        check_navigatr_number_slot_guard_is_real,
        check_navigatr_last_child_guard_is_real,
        check_navigatr_current_marker_guard_is_real,
        check_navigatr_escape_guard_is_real,
        check_navigatr_orphan_guard_is_real,
        check_navigatr_key_length_guard_is_real,
        check_reference_key_length_guard_is_real,
        check_navigatr_warning_once_guard_is_real,
        check_navigatr_status_drop_guard_is_real,
        check_navigatr_numbered_spaces_guard_is_real,
        check_navigatr_label_colour_guard_is_real,
        check_agent_fold_guard_is_real,
        check_navigatr_agent_description_guard_is_real,
        check_navigatr_counts_guard_is_real,
        check_navigatr_number_order_guard_is_real,
        check_agents_location_order_guard_is_real,
        check_agents_flat_drawing_guard_is_real,
        check_navigatr_pane_once_guard_is_real,
        check_navigatr_status_separator_guard_is_real,
        check_navigatr_description_column_guard_is_real,
        check_overlay_context_refresh_guard_is_real,
        check_overlay_leaves_context_guard_is_real,
        check_status_colour_guard_is_real,
        check_navigatr_description_guard_is_real,
        check_agents_sort_guard_is_real,
        check_agents_flat_guard_is_real,
        check_working_category_guard_is_real,
        check_agents_listed_guard_is_real,
        check_agents_key_length_guard_is_real,
        check_agents_key_shadowing_guard_is_real,
        check_agents_numbering_guard_is_real,
        check_agents_open_guard_is_real,
        check_tui_directory_guard_is_real,
        check_tui_exec_guard_is_real,
        check_tui_pwd_guard_is_real,
        check_tui_split_guard_is_real,
        check_tui_popup_guards_are_real,
        check_tui_custom_guards_are_real,
        check_tui_signals_guard_is_real,
        check_wide_character_guard_is_real,
        check_api_method_guard_is_real,
        check_api_parameter_guard_is_real,
        check_split_list_guard_is_real,
        check_unreachable_guard_is_real,
        check_custom_layer_guard_is_real,
        check_custom_fetch_guard_is_real,
        check_shell_command_guard_is_real,
        check_window_command_guard_is_real,
        check_ui_busy_guard_is_real,
        check_plugin_action_started_guard_is_real,
        check_dotted_plugin_id_guard_is_real,
        check_custom_scroll_budget_guard_is_real,
        check_entry_key_pool_guard_is_real,
        check_shell_context_guard_is_real,
        check_layer_glyph_guard_is_real,
        check_key_overflow_guard_is_real,
        check_overflow_width_guard_is_real,
        check_plugin_action_id_guard_is_real,
        check_custom_items_guard_is_real,
        check_config_path_guard_is_real_here,
        check_xdg_config_path_guard_is_real,
        check_accent_config_guard_is_real,
        check_unknown_field_guard_is_real,
        check_explain_count_guard_is_real,
        check_plugin_id_guard_is_real,
        check_renamed_binding_guard_is_real,
        check_fold_guard_is_real,
        check_navigatr_footer_guard_is_real,
        check_tab_move_index_guard_is_real,
        check_pane_move_guard_is_real,
        check_move_tab_guard_is_real,
        check_manifest_guard_is_real,
        check_request_id_guard_is_real,
        check_dead_code_guard_is_real,
        check_custom_taken_keys_guard_is_real,
        check_typed_number_guard_is_real,
        check_root_footer_guard_is_real,
        check_hint_fit_guard_is_real,
        check_root_section_guard_is_real,
        check_shift_note_guard_is_real,
        check_tool_popup_guard_is_real,
        check_hunk_guards_are_real,
        check_filter_key_taken_guard_is_real,
        check_reference_slash_guard_is_real,
        check_reference_hint_guard_is_real,
        check_places_title_guard_is_real,
        check_root_border_guard_is_real,
        check_empty_border_guard_is_real,
        check_root_context_render_guard_is_real,
        check_root_context_failure_guard_is_real,
        check_root_context_ladder_guard_is_real,
        check_root_context_focus_guard_is_real,
        check_root_context_open_guard_is_real,
        check_root_context_escape_guard_is_real,
        check_root_context_action_guard_is_real,
        check_root_context_drop_guard_is_real,
        check_root_context_baseline_guard_is_real,
        check_root_context_unknown_place_guard_is_real,
        check_fold_toggle_key_guard_is_real,
        check_fold_all_opens_tabs_guard_is_real,
        check_fold_left_parent_guard_is_real,
        check_open_on_here_guard_is_real,
        check_idle_close_guard_is_real,
        check_idle_close_compare_guard_is_real,
        check_stops_panes_guard_is_real,
        check_move_skips_guard_is_real,
        check_snap_cursor_guard_is_real,
        check_single_tab_hidden_guard_is_real,
        check_single_pane_depth_guard_is_real,
        check_single_label_guard_is_real,
        check_lone_not_single_guard_is_real,
        check_rearrange_cursor_guard_is_real,
        check_left_top_quiet_guard_is_real,
        check_parent_display_depth_guard_is_real,
        check_live_fold_first_guard_is_real,
        check_childless_marker_guard_is_real,
        check_here_deepest_guard_is_real,
        check_tally_order_guard_is_real,
        check_lone_pane_depth_guard_is_real,
        check_lone_tab_rearranging_guard_is_real,
        check_lone_empty_tab_guard_is_real,
        check_open_tab_tally_guard_is_real,
        check_no_subtitle_guard_is_real,
        check_opens_expanded_guard_is_real,
        check_agents_here_guard_is_real,
        check_snapshot_one_call_guard_is_real,
        check_snapshot_fallback_guard_is_real,
        check_preflight_guard_is_real,
        check_not_preflighted_guard_is_real,
        check_pty_suite_guard_is_real,
        check_pty_wait_timeout_guard_is_real,
        check_pty_key_wait_guard_is_real,
    ]
    red = preflight(guards, jobs())
    if red:
        print("\nabort: the unbroken suite is red, so no guard can be trusted: %s"
              % ", ".join(red))
        return 1
    RESULTS.extend(run_guards(guards, jobs()))
    # The summary is after the last guard, so it counts them all, and the
    # exit status is the one `make verify-claims` reports.
    failed = [name for name, ok, _ in RESULTS if not ok]
    print("\n%d passed, %d failed" % (len(RESULTS) - len(failed), len(failed)))
    for name in failed:
        print("  failed: %s" % name)
    return 1 if failed else 0


def check_root_footer_guard_is_real():
    """Name the TUI keys in a layer's footer, where `l` resizes a pane.

    The footer names only the keys that work on the screen it is drawn on.
    The panes layer binds `l`, so a footer that offered `l/b/y tui` there
    would promise a program the key does not run.
    """
    check_revert(
        "a layer footer that names the tui keys fails the layer tests",
        [(
            "src/managr/overlay.py",
            '            options = [["esc back", "⌫ up", filter_hint], ["esc back", "⌫ up"], ["esc back"]]\n',
            '            options = [["esc back", "⌫ up", filter_hint, "l/b/y tui"], '
            '["esc back", "⌫ up", filter_hint], ["esc back", "⌫ up"], ["esc back"]]\n',
        )],
        "test_layers.py",
        "the TUI keys in a layer's footer",
    )


def check_hint_fit_guard_is_real():
    """Cut a layer's hint by characters instead of by whole phrases.

    A hint cut in the middle of a phrase says less than the phrases before
    it, and it can end in a word that is not one. The fit keeps whole
    phrases, or drops the hint.
    """
    check_revert(
        "a hint cut by characters fails the layer tests",
        [(
            "src/managr/overlay.py",
            '    phrases = HINT_PHRASE.split(hint)\n'
            '    for count in range(len(phrases) - 1, 0, -1):\n'
            '        text = ", ".join(phrases[:count])\n'
            '        if table.visible_width(text) <= room:\n'
            '            return text\n'
            '    return ""\n',
            '    return table.truncate(hint, room)\n',
        )],
        "test_layers.py",
        "the hint cut by characters",
    )


def check_root_section_guard_is_real():
    """Draw a section that has nothing in it.

    A heading with no rows under it is a heading to nowhere. A section the
    filter emptied is not drawn, and neither is one the user's file left
    without entries.
    """
    check_revert(
        "a root section with nothing in it fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        for title, block in blocks:\n"
            "            if not block:\n"
            "                continue\n",
            "        for title, block in blocks:\n",
        )],
        "test_layers.py",
        "the empty section of the root",
    )


def check_shift_note_guard_is_real():
    """Say "shift = in a split" when a split is not the shifted key.

    The heading says the splits once only when every split is its key in
    upper case. A split the user moved has to be said in its own cell.
    """
    check_revert(
        "a shift note that ignores the splits fails the layer tests",
        [(
            "src/managr/overlay.py",
            "            if entry.split_key != entry.key.upper():\n"
            "                return False\n",
            "",
        )],
        "test_layers.py",
        "the rule that the heading says the shifted splits",
    )


def check_tool_popup_guard_is_real():
    """Shrink one tool's popup in the manifest.

    The tools keep their own size whatever the overlay is, so the pin is
    on their panes: a tool that is 60% is a change of the design.
    """
    check_revert(
        "a tool popup that is not seventy percent fails the entrypoint tests",
        [(
            "herdr-plugin.toml",
            'id = "tui-btop"\ntitle = "btop"\nplacement = "popup"\nwidth = "70%"\n',
            'id = "tui-btop"\ntitle = "btop"\nplacement = "popup"\nwidth = "60%"\n',
        )],
        "test_entrypoint.py",
        "the width of the btop popup",
    )


def check_hunk_guards_are_real():
    """Break what keeps hunk's own popup and its subcommand.

    hunk needs `diff`: its titled pane runs `hunk diff`, so the bundled entry
    has to be matched by its command, not by its name (else `hunk diff` goes to
    the generic pane), and `tui hunk` has to run that command (else the pane
    runs a bare `hunk`, which prints its usage).
    """
    check_revert(
        "a bundled hunk whose command is matched by name alone fails the entrypoint tests",
        [(
            "src/managr/tuipopup.py",
            "    if entry.name in PANES and tuple(entry.command) == COMMANDS[entry.name]:\n",
            "    if entry.name in PANES and tuple(entry.command) == (entry.name,):\n",
        )],
        "test_entrypoint.py",
        "the bundled command that keeps a tool's own popup",
    )
    check_revert(
        "a titled hunk pane that runs a bare hunk fails the entrypoint tests",
        [(
            "bin/managr",
            "    argv = list(tuipopup.COMMANDS.get(args.name, (args.name,)))\n",
            "    argv = [args.name]\n",
        )],
        "test_entrypoint.py",
        "the command the titled pane runs",
    )


def check_filter_key_taken_guard_is_real():
    """Name "/filter" in a layer that binds "/".

    The filter takes "/" only when nothing in the layer binds it, so a footer
    that offers "/filter" there promises a filter the key does not start.
    """
    check_revert(
        "a footer that offers /filter over a layer's own / fails the layer tests",
        [(
            "src/managr/overlay.py",
            "        return FILTER_KEY in self._key_lookup()[0]\n",
            "        return False\n",
        )],
        "test_layers.py",
        "the filter's key when a layer binds it",
    )


def check_reference_slash_guard_is_real():
    """Name "/filter" when the reference key is "/".

    The root's reference view is looked at before the filter, so a reference
    key of "/" keeps the key, and the footer must not offer the filter.
    """
    check_revert(
        "a footer that offers /filter over a reference key of / fails the layer tests",
        [(
            "src/managr/overlay.py",
            '        if self.layer_id == "root" and self.tree.reference_key == FILTER_KEY:\n'
            "            return True\n",
            "",
        )],
        "test_layers.py",
        "the reference key that is the filter's key",
    )


def check_reference_hint_guard_is_real():
    """Name the reference view on the root when a layer has taken its key.

    "?" enters the layer, not the reference view, so the footer must not say
    "? all bindings" there.
    """
    check_revert(
        "a root footer that names a reference view its key does not open fails the layer tests",
        [(
            "src/managr/overlay.py",
            '        if self.layer_id == "root" and self.tree.reference_key and not self.filtering:\n'
            '            reference = "%s all bindings" % self.tree.reference_key\n',
            '        if self.layer_id == "root" and not self.filtering:\n'
            '            reference = "%s all bindings" % (self.tree.reference_key or "?")\n',
        )],
        "test_layers.py",
        "the reference hint when a layer takes its key",
    )


def check_places_title_guard_is_real():
    """Title the places navigatr "navigatr" again.

    The root calls the navigatr "places", and the breadcrumb says the same
    word: the one the user reads is the one they are looking for.
    """
    check_revert(
        "a breadcrumb that says navigatr fails the layer tests",
        [(
            "src/managr/tree.py",
            'NAVIGATR_TITLE = "places"\n',
            'NAVIGATR_TITLE = "navigatr"\n',
        )],
        "test_layers.py",
        "the one title for the places navigatr, read by the root and the breadcrumb",
    )


# -- the shape pass ----------------------------------------------------------
#
# The checks below are the guards the shape pass added: the layer-state
# window, the one answer for the config path, the one merge rule, the
# published heartbeat, the count in `make explain`, the plugin id, the
# manifest, the missing-label warning, and the dead code that is gone.


def check_config_path_guard_is_real_here():
    """Hardcode the config path again (this plugin)."""
    check_revert(
        "a hardcoded config path fails the shared tests",
        [(
            "src/managr/keymap.py",
            '    return os.path.join(config_dir(), "config.toml")\n',
            '    return os.path.expanduser("~/.config/herdr/config.toml")\n',
        )],
        "test_shared.py",
        "the one answer for the config path",
    )


def check_xdg_config_path_guard_is_real():
    """Ignore XDG_CONFIG_HOME when the installer looks for the config."""
    check_revert(
        "an installer that ignores XDG_CONFIG_HOME fails the configure tests",
        [(
            "scripts/configure.py",
            "    return keymap.user_config_path()\n",
            '    return os.environ.get("HERDR_CONFIG_PATH") or os.path.expanduser("~/.config/herdr/config.toml")\n',
        )],
        "test_configure.py",
        "the installer's config path under XDG",
    )


def check_accent_config_guard_is_real():
    """Read the accent from a hardcoded config file again."""
    check_revert(
        "an accent from a hardcoded config fails the shared tests",
        [(
            "src/managr/visuals.py",
            "    return keymap_mod.user_config_path()\n",
            '    return os.path.join(os.path.expanduser("~"), ".config", "herdr", "config.toml")\n',
        )],
        "test_shared.py",
        "the accent's config file",
    )


def check_unknown_field_guard_is_real():
    """Ignore an unknown field of a layer in silence."""
    check_revert(
        "a silently ignored layer field fails the shared tests",
        [(
            "src/managr/tree.py",
            "            if setting not in known:\n"
            "                merge_mod.unknown_field(\n"
            "                    PLUGIN, path, setting, what, name or None\n"
            "                )\n",
            "            if setting not in known:\n"
            "                pass\n",
        )],
        "test_shared.py",
        "the unknown field warning",
    )


def check_explain_count_guard_is_real():
    """Count the internal runners as Herdr actions again."""
    check_revert(
        "an overcounted explain fails the entry point tests",
        [(
            "bin/managr",
            "    public = actions_mod.public_executors()\n",
            "    public = actions_mod.EXECUTORS\n",
        )],
        "test_entrypoint.py",
        "the count in explain",
    )


def check_plugin_id_guard_is_real():
    """Ask Herdr for a plugin that does not exist again."""
    check_revert(
        "a plugin id that does not exist fails the entry point tests",
        [(
            "bin/managr",
            'PLUGIN_ID = os.environ.get("HERDR_PLUGIN_ID", "managr")\n',
            'PLUGIN_ID = os.environ.get("HERDR_PLUGIN_ID", "herdr-chord")\n',
        )],
        "test_entrypoint.py",
        "the plugin id",
    )


def check_renamed_binding_guard_is_real():
    """Forget the ids the plugin used to have.

    The binding an earlier name wrote names the action of a plugin that
    does not exist. Without the list of those ids the installer would add
    a second binding for the same key instead of replacing the old one.
    """
    check_revert(
        "a binding of an earlier plugin id is not replaced fails the configure tests",
        [(
            "scripts/configure.py",
            'LEGACY_ACTION_IDS = (\n'
            '    "herdr-chord.open",\n'
            '    "herdr-keybar.open",\n'
            '    "herdr-layers.open",\n'
            ')\n',
            'LEGACY_ACTION_IDS = ()\n',
        )],
        "test_configure.py",
        "the list of earlier plugin ids",
    )


def check_fold_guard_is_real():
    """Never fold a space or a tab."""
    check_revert(
        'a space that is never folded fails the navigatr tests',
        [
            ('src/managr/overlay.py', '            if folding and self._is_folded(row):\n', '            if False:\n'),
        ],
        'test_layers.py',
        'the folds',
    )


def check_tab_move_index_guard_is_real():
    """Put the tab one place short of where it should go.

    Herdr's `tab.move` takes the place BEFORE the tab at that index, and
    it counts the moved tab as still in the list. So the index that puts a
    tab where another one is is not the other one's index when the moved
    tab is in front of it.
    """
    check_revert(
        "a tab moved to the wrong place fails the navigatr tests",
        [(
            "src/managr/navigatr.py",
            "    insert_index = target_index if target_index <= carried_index else target_index + 1\n",
            "    insert_index = target_index\n",
        )],
        "test_layers.py",
        "the index a tab is moved to",
    )


def check_pane_move_guard_is_real():
    """Do not move the pane at all."""
    check_revert(
        "a pane that is not moved fails the navigatr tests",
        [(
            "src/managr/actions.py",
            'MOVE_PANE = Call(\n    "pane.move",\n',
            'MOVE_PANE = Call(\n    "pane.get",\n',
        )],
        "test_layers.py",
        "the pane move",
    )


def check_move_tab_guard_is_real():
    """Move the tab one place short of where it should go.

    `tab.move` puts the tab BEFORE the tab at that index, and it counts the
    moved tab as still being in the list. So the index that lands a tab one
    place along the bar is not the index of the tab it should end up at.
    The action used to send that index, and the tab did not move -- and the
    action said it had.
    """
    check_revert(
        "a tab that is not moved along fails the layer tests",
        [(
            "src/managr/actions.py",
            "    insert_index = target if target < index else target + 1\n",
            "    insert_index = target\n",
        )],
        "test_layers.py",
        "the index a tab is moved along to",
    )


def check_navigatr_footer_guard_is_real():
    """Take the fold keys and the rearranging out of the footer."""
    check_revert(
        'a footer without the fold keys fails the layer tests',
        [
            ('src/managr/overlay.py', '            "esc back · 1-9 space · space fold · x all · ←→ walk · r move · enter jump · ↑↓ j/k move",\n            "esc back · space fold · x all · ←→ walk · r move · enter jump · ↑↓ j/k move",\n            "esc back · space fold · x all · ←→ walk · r move · enter jump",\n            "esc back · space fold · x all · r move · ←→ walk",\n            "esc back · space fold · x all · r move",\n            "esc back · space fold · x all",\n', '            "esc back · enter jump · ↑↓ j/k move",\n'),
        ],
        'test_layers.py',
        'the footer',
    )


def check_manifest_guard_is_real():
    """Let the manifest describe a design the code does not have."""
    check_revert(
        "a manifest that describes another design fails the configure tests",
        [(
            "herdr-plugin.toml",
            '#   key = "prefix+space"\n',
            '#   key = "prefix+?"\n',
        )],
        "test_configure.py",
        "the manifest's trigger",
    )


def check_request_id_guard_is_real():
    """Put the old `v2-` request id back and confirm the client test catches it."""
    check_revert(
        "the request id is managr- and the response is matched on it",
        [(
            "src/managr/client.py",
            'request_id = "managr-%d" % self._next_id',
            'request_id = "v2-%d" % self._next_id',
        )],
        "test_shared.py",
        "the request id prefix",
    )


def check_dead_code_guard_is_real():
    """Bring the dead `ping` back."""
    check_revert(
        "a socket client with a dead ping fails the shared tests",
        [(
            "src/managr/client.py",
            '            return message.get("result", {})\n',
            '            return message.get("result", {})\n'
            "\n"
            "    def ping(self):\n"
            "        try:\n"
            '            self.call("ping")\n'
            "            return True\n"
            "        except (HerdrError, HerdrUnavailable):\n"
            "            return False\n",
        )],
        "test_shared.py",
        "the dead socket ping",
    )


def check_root_context_render_guard_is_real():
    """Read the session on every render.

    A render happens on every keystroke. The root's read is made when the root
    is shown, so a render that makes the four list calls again would put a
    socket round trip into every keystroke.
    """
    check_revert(
        "a render that reads the session fails the root context tests",
        [(
            "src/managr/overlay.py",
            "    def render(self):\n"
            "        rows, inner, frame = self._layout()\n",
            "    def render(self):\n"
            "        self._read_root()\n"
            "        rows, inner, frame = self._layout()\n",
        )],
        "test_layers.py",
        "the read of the session on every render",
    )


def check_root_context_failure_guard_is_real():
    """Put the error of a failed read on the root.

    A session that cannot be read leaves the root as it was: no context line,
    and the go-to rows with no summary. An error message on the root would be
    text the user cannot act on, in the place where the root is read.
    """
    check_revert(
        "a root whose read failed and names the error fails the root context tests",
        [(
            "src/managr/navigatr.py",
            "    if error:\n"
            "        return Overview()\n",
            "    if error:\n"
            "        return Overview(places=error)\n",
        )],
        "test_layers.py",
        "the error of a failed read shown on the root",
    )


def check_root_context_ladder_guard_is_real():
    """Never give up the pane and the tab of the context line.

    As the row narrows the place is given up whole, from the right: the pane,
    then the tab. A row that keeps the whole place when it no longer fits is
    cut mid-name by the frame.
    """
    check_revert(
        "a context line that keeps the pane and the tab fails the root context tests",
        [(
            "src/managr/overlay.py",
            '            options += [(kept, "none") for kept in range(len(place) - 1, 0, -1)]\n',
            '            options += [(len(place), "none")]\n',
        )],
        "test_layers.py",
        "the narrow ladder of the context line",
    )


def check_root_context_focus_guard_is_real():
    """The place is the pane that has the focus at each read, not the opened-on one.

    The overlay's context follows the focus after every action, so a root that
    kept the pane it was opened in would name a pane the user has left, and
    the line would be stale on every return to the root.
    """
    check_revert(
        "a root that names the pane the overlay was opened on fails the root context tests",
        [
            (
                "src/managr/overlay.py",
                "        self.overview = navigatr_mod.overview(self.context.client, self.context.pane_id)\n",
                "        self.overview = navigatr_mod.overview(self.context.client, self._opened_on)\n",
            ),
            (
                "src/managr/overlay.py",
                "        self.overview = navigatr_mod.Overview()\n",
                "        self.overview = navigatr_mod.Overview()\n"
                "        self._opened_on = context.pane_id\n",
            ),
        ],
        "test_layers.py",
        "the place read from the pane the overlay was opened on",
    )


def check_root_context_open_guard_is_real():
    """Read the root before the first frame, not only after a key.

    `run()` is the one place the root is read when the overlay opens. The unit
    tests read it by hand, so only the run on a pty shows a root with no line.
    """
    check_revert(
        "a first frame drawn without the root read fails the root context tests",
        [(
            "src/managr/overlay.py",
            "            tty.setraw(fd)\n            self._read_root()\n",
            "            tty.setraw(fd)\n",
        )],
        "test_layers.py",
        "the read of the root when the overlay opens",
    )


def check_root_context_escape_guard_is_real():
    """Read the session again when `esc` returns to the root from a layer.

    The root is shown again, so what it says is read again. Without the read
    the root keeps the session it had when the overlay opened.
    """
    check_revert(
        "an esc back to the root that does not read the session fails the root context tests",
        [(
            "src/managr/overlay.py",
            "        self._reset_view()\n"
            "        if self.layer_id == \"root\":\n"
            "            self._read_root()\n",
            "        self._reset_view()\n",
        )],
        "test_layers.py",
        "the read of the session on an esc back to the root",
    )


def check_root_context_action_guard_is_real():
    """Read the session again after a root action that keeps the overlay open.

    A missing program is a message, and the overlay stays on the root with the
    session it had. The root is shown again, so it is read again.
    """
    check_revert(
        "a kept-open root action that does not read the session fails the root context tests",
        [(
            "src/managr/overlay.py",
            "        if self.layer_id == \"root\":\n"
            "            # The action left the overlay open on the root, so the root is\n"
            "            # shown again and its read is taken again.\n"
            "            self._read_root()\n",
            "",
        )],
        "test_layers.py",
        "the read of the session after a root action that keeps the overlay open",
    )


def check_root_context_baseline_guard_is_real():
    """A root read checks the workspace and the tab before it moves the baseline.

    The read is the next check after an action that raised, or a jump that
    errored, after the server moved the workspace. Without the comparison in the
    read, that move becomes the baseline, and the overlay stays open on the old
    workspace's keyboard.
    """
    check_revert(
        "a root read that takes a moved workspace as its baseline fails the root context tests",
        [(
            "src/managr/overlay.py",
            "        elif self._left_the_context():\n"
            "            self.running = False\n"
            "            self.overview = navigatr_mod.Overview()\n"
            "            return\n",
            "        else:\n"
            "            self.context.refresh()\n",
        )],
        "test_layers.py",
        "the workspace and tab check of the root read",
    )


def check_root_context_unknown_place_guard_is_real():
    """A root read adopts a workspace or tab the open could not name.

    With no baseline there is nothing to compare, so the read takes the place
    that has the focus. Without that branch the comparison runs against None,
    and the first root read closes an overlay that opened fine.
    """
    check_revert(
        "a root read that compares against an unknown place closes the overlay on open",
        [(
            "src/managr/overlay.py",
            "        if self.context.workspace_id is None or self.context.tab_id is None:\n"
            "            self.context.refresh()\n"
            "        elif self._left_the_context():\n",
            "        if self._left_the_context():\n",
        )],
        "test_layers.py",
        "the adoption of an unknown workspace or tab by the root read",
    )


def check_root_context_drop_guard_is_real():
    """Drop the whole context line when even the workspace alone does not fit.

    The frame would cut a line that is too wide, so the line is left out with
    the blank line under it, rather than shown cut.
    """
    check_revert(
        "a context line cut by the frame when even the workspace does not fit fails the root context tests",
        [(
            "src/managr/overlay.py",
            "        if fit is None:\n"
            "            return \"\"\n",
            "        if fit is None:\n"
            "            fit = rungs[-1]\n",
        )],
        "test_layers.py",
        "the drop of the context line when the workspace does not fit",
    )


def check_snapshot_one_call_guard_is_real():
    """Read the session in four calls again, not in one snapshot.

    Within one view, the four lists must come from one moment of the session.
    Four list calls can straddle a change, so a revert to them fails the
    one-call pin.
    """
    check_revert(
        "a session read in four list calls fails the one-call tests",
        [(
            "src/managr/navigatr.py",
            "    try:\n"
            "        result = client.call(\n",
            "    if True:\n"
            "        return _read_four_lists(client)\n"
            "    try:\n"
            "        result = client.call(\n",
        )],
        "test_layers.py",
        "the read of the session in four list calls instead of one snapshot",
    )


def check_snapshot_fallback_guard_is_real():
    """Report the snapshot's unknown-method error instead of falling back.

    A server that predates session.snapshot must still show the session, from
    the four list calls. Without the fallback, the navigatr is empty there.
    """
    check_revert(
        "a server without session.snapshot gets an error, not the four lists, and fails the fallback tests",
        [(
            "src/managr/navigatr.py",
            "        return _read_four_lists(client)\n",
            "        return None, failure(exc, \"cannot read the session\")\n",
        )],
        "test_layers.py",
        "the fallback to the four list calls when the server does not know the snapshot",
    )


def check_preflight_guard_is_real():
    """Run every suite unbroken before any guard runs, and stop if one is red.

    A guard passes when its suite fails, so a suite that is red before any
    code is broken would turn every guard on it into a false pass.
    """
    check_revert(
        "guards that run on a red suite fail the runner tests",
        [(
            "scripts/verify_claims.py",
            "    red = preflight(guards, jobs())\n",
            "    red = []\n",
        )],
        "test_verify_claims.py",
        "the unbroken run of every suite before the guards",
    )


def check_pty_suite_guard_is_real():
    """Classify a suite by its file, so a pty suite never runs in parallel.

    test_config_layer.py drives a pty and ran in the parallel lane, where it
    flaked under load; inside a guard run that flake is a false pass.
    """
    check_revert(
        "a pty suite run in the parallel lane fails the runner tests",
        [(
            "scripts/verify_claims.py",
            "                _PTY_SUITES[path] = any(marker in text for marker in PTY_MARKERS)\n",
            "                _PTY_SUITES[path] = False\n",
        )],
        "test_verify_claims.py",
        "classifying a suite as pty by its own file",
    )


def check_not_preflighted_guard_is_real():
    """Fail a guard whose suite preflight did not run green.

    The preflight's list is a scan for quoted suite names, so a suite named
    another way would skip it; the guard must then fail, not pass.
    """
    check_revert(
        "a guard on a suite that was not preflighted fails the runner tests",
        [(
            "scripts/verify_claims.py",
            "    if not suite_is_green(suite):\n",
            "    if False:\n",
        )],
        "test_verify_claims.py",
        "the check that a guard's suite was preflighted",
    )


def check_flag_one_line_guard_is_real():
    """Look for a flag's key in the whole file, not in its own table.

    A key name is not unique in Herdr's config: `enabled` is in more than
    one table. A mutator that finds the first one edits a line that is not
    its own, and the user's setting is changed behind their back.
    """
    check_revert(
        "a flag that edits a line outside its own table fails the config layer tests",
        [(
            "src/managr/flags.py",
            "def _key_line(lines, region, key):\n"
            "    start, end = _body(region)\n",
            "def _key_line(lines, region, key):\n"
            "    start, end = 0, len(lines)\n",
        )],
        "test_config_layer.py",
        "the flag's search for its key within its own table",
    )


def check_disabled_tool_guard_is_real():
    """List a tool the config layer turned off.

    `enabled = false` is written, and the root has to stop listing the
    entry and its split key, or the toggle did nothing the user can see.
    """
    check_revert(
        "a root that lists a disabled tool fails the config layer tests",
        [(
            "src/managr/tree.py",
            "        if not entry.enabled:\n",
            "        if False:\n",
        )],
        "test_config_layer.py",
        "the root's skip of a disabled tool",
    )


def check_flag_reload_guard_is_real():
    """Write a Herdr flag and never reload the config.

    The file is written, and without the reload the setting is not live:
    the row says one thing and Herdr does another.
    """
    check_revert(
        "a Herdr flag written without a reload fails the config layer tests",
        [(
            "src/managr/overlay.py",
            "        result, problem = safe_call(\n"
            "            self.context.client, \"server.reload_config\", {}, \"cannot reload the config\"\n"
            "        )\n",
            "        result, problem = None, \"\"\n",
        )],
        "test_config_layer.py",
        "the config reload after a Herdr flag is written",
    )


def check_new_table_placement_guard_is_real():
    """Put a new table after the parent's last key it recognises.

    A dotted or quoted key after it falls under the new header and changes
    meaning: `toast.delivery` under `[ui]` becomes `ui.sound.toast.delivery`.
    """
    check_revert(
        "a table inserted inside its parent's body fails the config layer tests",
        [(
            "src/managr/flags.py",
            "                at = _region_end(lines, region)\n",
            "                at = _last_value_line(lines, region)\n",
        )],
        "test_config_layer.py",
        "the new table's place after its parent's whole body",
    )


def check_foreign_form_guard_is_real():
    """Toggle a setting spelled as a dotted key or an inline table.

    The edit adds a second definition of the table; on 3.9 nothing else
    sees it, and Herdr's config.toml is written as invalid TOML.
    """
    check_revert(
        "a toggle of a setting in a form the editor does not own fails the config layer tests",
        [(
            "src/managr/flags.py",
            "    if foreign_form(before, flag.table, flag.name):\n",
            "    if False:\n",
        )],
        "test_config_layer.py",
        "the refusal of a setting in a form the editor does not own",
    )


def check_multiline_array_guard_is_real():
    """End a multi-line array on its first element line.

    The lines after it are reported as not key/value pairs, and every
    toggle of that file is refused.
    """
    check_revert(
        "a structural check that ends an array on `\"a\",` fails the config layer tests",
        [(
            "src/managr/tomlite.py",
            "            depth += bracket_depth(line)\n",
            "            depth = 0\n",
        )],
        "test_config_layer.py",
        "the structural check's bracket depth over a multi-line array",
    )


def check_pty_wait_timeout_guard_is_real():
    """A pty wait that times out raises, never goes on with what it has.

    A guard passes when its suite fails: a test that went on with a partial
    screen would fail for the wrong reason, or pass on the wrong screen.
    """
    check_revert(
        "a pty wait that returns on timeout fails the driver tests",
        [(
            "tests/support.py",
            "                raise TimeoutError(\n",
            "                return output\n                raise TimeoutError(\n",
        )],
        "test_pty_driver.py",
        "raising TimeoutError when a pty wait runs out",
    )


def check_pty_key_wait_guard_is_real():
    """Each key waits for the previous key's frame, not for a quiet spell."""
    check_revert(
        "a key sent before the previous frame fails the driver tests",
        [(
            "tests/support.py",
            "                bool, wait_timeout, \"a frame after the key %r\" % key\n",
            "                lambda seen: True, wait_timeout, \"a frame after the key %r\" % key\n",
        )],
        "test_pty_driver.py",
        "waiting for a frame after each key",
    )


if __name__ == "__main__":
    raise SystemExit(main())

