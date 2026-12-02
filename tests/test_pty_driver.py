"""Tests for the pty driver itself: it waits on the screen, never past it.

A guard passes when its suite fails, so a driver that goes on without what
it waited for would turn a slow machine into a false pass. These pin the
two waits with a fake child that draws slowly, or never.

Run: python3 tests/test_pty_driver.py
"""

import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from support import FRAME_START, run_in_pty  # noqa: E402

# Raw mode, the first frame, then a marker for each key, each one late: a
# driver that sends the next key before the previous frame misses the last.
SLOW = r'''
import os, sys, time, tty
tty.setraw(0)
os.write(1, %r)
for _ in range(3):
    key = os.read(0, 1)
    time.sleep(0.3)
    os.write(1, b"DREW-" + key + b"\r\n")
''' % FRAME_START

NEVER = "import time\ntime.sleep(30)\n"


class TestPtyDriver(unittest.TestCase):
    def test_each_key_waits_for_the_previous_frame(self):
        out, _, _, _ = run_in_pty(
            [sys.executable, "-c", SLOW], keys=[b"a", b"b", b"c"], tail=0
        )
        for key in "abc":
            self.assertIn("DREW-" + key, out)

    def test_a_child_that_never_draws_times_out_loudly(self):
        start = time.monotonic()
        with self.assertRaises(TimeoutError) as caught:
            run_in_pty([sys.executable, "-c", NEVER], keys=[b"a"], wait_timeout=1.0)
        self.assertIn("the first frame", str(caught.exception))
        self.assertLess(time.monotonic() - start, 10)


if __name__ == "__main__":
    unittest.main()
