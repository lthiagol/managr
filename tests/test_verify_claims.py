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
import subprocess
import sys
import tempfile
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
        stack.enter_context(mock.patch.object(vc, "PREFLIGHTED", None))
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


class TestScheduler(unittest.TestCase):
    """The pty runs never overlap: a guard passes when its suite fails, so a
    pty test that times out under load would be a false pass."""

    def test_the_pty_runs_never_overlap_and_the_rest_run_in_parallel(self):
        import shutil
        import subprocess
        import tempfile
        import threading
        import time

        lock = threading.Lock()
        state = {"pty": 0, "pty_max": 0, "other": 0, "other_max": 0}
        pty_threads = set()

        def enter(kind):
            with lock:
                state[kind] += 1
                state[kind + "_max"] = max(state[kind + "_max"], state[kind])
                if kind == "pty":
                    pty_threads.add(threading.get_ident())

        def leave(kind):
            with lock:
                state[kind] -= 1

        def fake_run(command, **kwargs):
            kind = "pty" if command[-1].endswith(vc.PTY_SUITE) else "other"
            enter(kind)
            time.sleep(0.02)
            leave(kind)
            return subprocess.CompletedProcess(command, 1, "", "")

        def fake_pty(*args, **kwargs):
            enter("pty")
            time.sleep(0.02)
            leave("pty")
            return "", "", "", ""

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(vc, "RESULTS", []))
            stack.enter_context(mock.patch.dict(os.environ, {"VERIFY_JOBS": "4"}))
            stack.enter_context(mock.patch.object(vc, "copy_tree", tempfile.mkdtemp))
            stack.enter_context(mock.patch.object(vc, "break_code", lambda w, e: None))
            stack.enter_context(mock.patch.object(vc.subprocess, "run", fake_run))
            stack.enter_context(mock.patch.object(vc, "run_in_pty", fake_pty))
            stack.enter_context(mock.patch.object(vc.shutil, "rmtree", shutil.rmtree))
            # Every fake suite fails, so the unbroken run would abort: call
            # every suite green instead.
            stack.enter_context(mock.patch.object(vc, "PREFLIGHTED", None))

            def green(guards, workers):
                vc.PREFLIGHTED = set(vc.guard_suites(guards))
                return []

            stack.enter_context(mock.patch.object(vc, "preflight", green))
            with contextlib.redirect_stdout(io.StringIO()):
                vc.main()
        self.assertGreater(state["pty_max"], 0)
        self.assertEqual(state["pty_max"], 1)
        self.assertEqual(len(pty_threads), 1)
        self.assertGreater(state["other_max"], 1)

    def test_a_pty_guard_is_put_in_the_serial_lane(self):
        self.assertTrue(vc.is_pty_guard(vc.check_crlf_guard_is_real))
        self.assertTrue(vc.is_pty_guard(vc.check_multikey))
        self.assertFalse(vc.is_pty_guard(vc.check_keep_guard_is_real))

    def test_a_suite_that_calls_the_pty_driver_is_a_pty_suite(self):
        # test_config_layer.py drives a pty but was run in the parallel lane,
        # where it flaked under load: a false pass inside a guard run.
        with tempfile.TemporaryDirectory() as tests_dir:
            for name, body in (
                ("test_drives.py", "out = run_in_pty([sys.executable], [])\n"),
                ("test_plain.py", "self.assertEqual(1, 1)\n"),
            ):
                with open(os.path.join(tests_dir, name), "w") as handle:
                    handle.write(body)
            self.assertTrue(vc.is_pty_suite("test_drives.py", tests_dir))
            self.assertFalse(vc.is_pty_suite("test_plain.py", tests_dir))
        self.assertTrue(vc.is_pty_suite("test_config_layer.py"))
        self.assertFalse(vc.is_pty_suite("test_table.py"))

    def test_a_guard_on_a_pty_suite_is_serial_and_its_run_holds_the_lock(self):
        def guard():
            vc.check_revert("g", [], "test_config_layer.py", "d")

        self.assertTrue(vc.is_pty_guard(guard))
        held = []

        def fake_run(command, **kwargs):
            held.append(vc.PTY_LOCK.locked())
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(vc.subprocess, "run", fake_run):
            vc.run_tests("test_config_layer.py")
            vc.run_tests("test_table.py")
        self.assertEqual(held, [True, False])

    def test_the_summary_keeps_mains_order(self):
        import time

        def slow():
            time.sleep(0.1)
            vc.report("first", True)

        def fast():
            vc.report("second", True)

        with contextlib.redirect_stdout(io.StringIO()):
            results = vc.run_guards([slow, fast], 4)
        self.assertEqual([name for name, _, _ in results], ["first", "second"])

    def test_the_suite_stops_at_its_first_failure(self):
        import shutil
        import tempfile

        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        os.mkdir(os.path.join(work, "tests"))
        with open(os.path.join(work, "tests", "test_two.py"), "w") as handle:
            handle.write(
                "import sys, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_a(self): self.fail()\n"
                "    def test_b(self): self.fail()\n"
                "if __name__ == '__main__':\n"
                "    s = unittest.TestLoader().loadTestsFromModule(sys.modules['__main__'])\n"
                "    r = unittest.TextTestRunner().run(s)\n"
                "    sys.exit(0 if r.wasSuccessful() else 1)\n"
            )
        passed, output = vc.run_tests("test_two.py", cwd=work)
        self.assertFalse(passed)
        self.assertIn("Ran 1 test", output)


    def _suite(self, body):
        import shutil
        import tempfile

        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        os.mkdir(os.path.join(work, "tests"))
        with open(os.path.join(work, "tests", "test_ok.py"), "w") as handle:
            handle.write(
                "import sys, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_a(self): pass\n"
                "    def test_b(self): pass\n"
                "if __name__ == '__main__':\n" + body
            )
        return vc.run_tests("test_ok.py", cwd=work)

    # A guard passes when its suite fails: a runner that failed a passing
    # suite would turn every guard into a false pass.
    def test_a_passing_suite_passes_under_unittest_main(self):
        passed, output = self._suite("    unittest.main()\n")
        self.assertTrue(passed, output)
        self.assertIn("Ran 2 tests", output)

    def test_a_passing_suite_passes_under_its_own_runner(self):
        passed, output = self._suite(
            "    s = unittest.TestLoader().loadTestsFromModule(sys.modules['__main__'])\n"
            "    r = unittest.TextTestRunner().run(s)\n"
            "    sys.exit(0 if r.wasSuccessful() else 1)\n"
        )
        self.assertTrue(passed, output)
        self.assertIn("Ran 2 tests", output)


class TestPreflight(unittest.TestCase):

    def test_a_red_suite_aborts_before_any_guard_runs(self):
        names = guard_names()
        calls = []

        def fake_run_tests(suite, cwd=None):
            calls.append((suite, cwd))
            return suite != "test_table.py", "boom"

        with mock.patch.object(vc, "guard_suites", lambda g: ["test_layers.py", "test_table.py"]), \
                mock.patch.object(vc, "run_tests", fake_run_tests):
            status, out, ran = run_main({name: True for name in names})
        self.assertEqual(status, 1)
        self.assertEqual(ran, [])
        self.assertIn("abort", out)
        self.assertIn("test_table.py", out)
        self.assertEqual(sorted(calls), [("test_layers.py", None), ("test_table.py", None)])

    def test_the_suites_are_found_in_the_guards(self):
        suites = vc.guard_suites([vc.check_crlf_guard_is_real, vc.check_keep_guard_is_real])
        self.assertIn(vc.PTY_SUITE, suites)
        self.assertEqual(len(suites), len(set(suites)))


class TestNotPreflighted(unittest.TestCase):
    """A guard passes when its suite fails, so a suite not known green
    unbroken must fail the guard, however the suite was named."""

    def _check(self, preflighted, run_tests):
        out = io.StringIO()
        with mock.patch.object(vc, "PREFLIGHTED", preflighted), \
                mock.patch.object(vc, "_ON_DEMAND", {}), \
                mock.patch.object(vc, "RESULTS", []), \
                mock.patch.object(vc, "copy_tree", mock.Mock(side_effect=AssertionError)), \
                mock.patch.object(vc, "run_tests", run_tests), \
                contextlib.redirect_stdout(out):
            vc.check_revert("g", [], "test_flags2.py", "d")
            return list(vc.RESULTS), out.getvalue()

    def test_a_suite_preflight_did_not_run_fails_the_guard(self):
        run = mock.Mock(return_value=(False, ""))
        results, out = self._check({"test_layers.py"}, run)
        self.assertEqual([(n, ok) for n, ok, _ in results], [("g", False)])
        self.assertIn("suite test_flags2.py was not preflighted", out)
        run.assert_not_called()

    def test_a_single_guard_run_preflights_its_suite_on_demand(self):
        run = mock.Mock(return_value=(False, "red"))
        results, out = self._check(None, run)
        self.assertEqual([(n, ok) for n, ok, _ in results], [("g", False)])
        run.assert_called_once_with("test_flags2.py")


class TestInterrupt(unittest.TestCase):

    def test_ctrl_c_drops_the_queue_and_reports_nothing_more(self):
        import threading
        import time

        ran = []
        started = threading.Event()

        def interrupt():
            started.wait(2)
            raise KeyboardInterrupt

        def running():
            started.set()
            time.sleep(0.3)
            vc.report("running", True)

        def make_queued(i):
            def queued():
                ran.append(i)
                time.sleep(0.05)
                vc.report("queued%d" % i, True)
            return queued

        guards = [interrupt, running] + [make_queued(i) for i in range(20)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(KeyboardInterrupt):
                vc.run_guards(guards, 2)
        self.addCleanup(vc._STOP.clear)
        self.assertLess(len(ran), 20)
        self.assertNotIn("PASS", out.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
