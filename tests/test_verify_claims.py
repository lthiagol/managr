"""Tests for the guard runner in scripts/verify_claims.py.

The runner has to run every guard and count every one of them: the summary
line ("N passed, M failed") comes after the last guard, and main() returns 1
when a guard failed, which is the exit status `make verify-claims` reports.

Every guard is replaced by a stub, so no code is broken and main() takes
milliseconds. check_revert is not a guard: it is the helper the guards call to
break the code, so it is left alone.

Run: python3 tests/test_verify_claims.py
"""

import contextlib
import io
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import verify_claims as vc  # noqa: E402


def guard_names():
    return sorted(
        name
        for name, value in vars(vc).items()
        if name.startswith("check_") and name != "check_revert" and callable(value)
    )


def run_main(outcomes):
    """Run main() with each guard replaced by a stub that reports outcomes[name].

    Return (what main() returned, what it printed, the guards that ran)."""
    ran = []

    def make_stub(name):
        def stub():
            ran.append(name)
            vc.report(name, outcomes[name])

        return stub

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(vc, "RESULTS", []))
        for name in guard_names():
            stack.enter_context(mock.patch.object(vc, name, make_stub(name)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = vc.main()
    return status, out.getvalue(), ran


class TestGuardRunner(unittest.TestCase):

    def setUp(self):
        self.names = guard_names()
        # The vacuous case (no guards found) would pass the checks below.
        self.assertIn("check_typed_number_guard_is_real", self.names)

    def test_every_guard_runs_and_the_summary_counts_them_all(self):
        status, out, ran = run_main({name: True for name in self.names})
        self.assertEqual(sorted(ran), self.names)
        self.assertIn("%d passed, 0 failed" % len(self.names), out)
        self.assertEqual(status, 0)

    def test_a_failing_guard_fails_the_run_and_is_counted(self):
        # check_typed_number_guard_is_real is the last guard main() runs. A
        # summary printed before it would count one guard too few.
        outcomes = {name: True for name in self.names}
        outcomes["check_typed_number_guard_is_real"] = False
        status, out, ran = run_main(outcomes)
        self.assertEqual(sorted(ran), self.names)
        self.assertEqual(status, 1)
        self.assertIn("%d passed, 1 failed" % (len(self.names) - 1), out)
        self.assertIn("failed: check_typed_number_guard_is_real", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
