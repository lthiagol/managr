"""The entry point must actually run.

`live_check.py` imports the library directly, so it never exercises
`bin/managr` -- the file Herdr launches. A rename that missed the entry
point (it has no `.py` extension, so a `--include='*.py'` sweep skips it) left
the whole plugin unable to start while every library test stayed green.

This runs the entry point as a subprocess, the way Herdr does.

Run: python3 tests/test_entrypoint.py
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
ENTRY = os.path.join(ROOT, "bin", "managr")


def load_entry_point():
    """The entry point as a module.

    It has no `.py` extension, so it is loaded the way Python loads a
    script: by path.
    """
    loader = importlib.machinery.SourceFileLoader("managr_entry", ENTRY)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TestEntryPoint(unittest.TestCase):
    def test_the_entry_point_exists_and_is_executable(self):
        self.assertTrue(os.path.exists(ENTRY), "%s is missing" % ENTRY)
        self.assertTrue(os.access(ENTRY, os.X_OK), "%s is not executable" % ENTRY)

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, ENTRY] + list(args),
            capture_output=True,
            text=True,
            cwd=ROOT,
        )

    def test_tree_prints_the_layers(self):
        result = self._run("tree")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("navigation", result.stdout)
        self.assertIn("panes", result.stdout)
        self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_tree_separates_each_layer_with_a_blank_line(self):
        # out.write("") writes nothing, so the layers ran together: each
        # layer, and the reference view, starts after a blank line.
        entry = load_entry_point()
        layers = entry._build_tree().layers
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            entry.cmd_tree(None)
        blanks = sum(1 for line in buffer.getvalue().splitlines() if not line.strip())
        self.assertGreaterEqual(
            blanks, len(layers) + 1,
            "the layers of `managr tree` run together: %d blank lines" % blanks,
        )

    def test_explain_lists_the_executors(self):
        result = self._run("explain")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("executable actions", result.stdout)
        self.assertNotIn("ModuleNotFoundError", result.stderr)

    def test_the_package_imports_under_its_current_name(self):
        # The entry point must import the package that actually exists. A
        # rename that misses either side fails here loudly.
        here = os.path.join(ROOT, "src")
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import managr, managr.overlay, managr.table, "
                "managr.actions, managr.client, managr.tree; "
                "print('ok')",
            ],
            capture_output=True,
            text=True,
            cwd=ROOT,
            env=dict(os.environ, PYTHONPATH=here),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_the_manifests_command_resolves_the_package(self):
        # The plugin runtime runs the manifest's pane command with the
        # plugin root as the working directory. That command is what
        # opens the popup, so it is a second thing that can break -- and
        # it is a relative path, so the working directory matters.
        with open(os.path.join(ROOT, "herdr-plugin.toml"), "r", encoding="utf-8") as handle:
            manifest = handle.read()
        self.assertIn('command = ["python3", "bin/managr", "overlay"]', manifest)
        proc = subprocess.run(
            [sys.executable, os.path.join("bin", "managr"), "overlay"],
            capture_output=True,
            text=True,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
        )
        output = proc.stdout + proc.stderr
        # The overlay needs a terminal. Reaching that message proves every
        # import resolved; a rename that missed the package dies with
        # ModuleNotFoundError long before it.
        self.assertNotIn("ModuleNotFoundError", output)
        self.assertNotIn("ImportError", output)
        self.assertIn("needs a terminal", output)

    def test_the_manifest_has_no_startup_hook(self):
        # The startup hook used to write a launcher for the popup binding.
        # The binding invokes the plugin's own action now, so the plugin
        # runtime runs the pane's command and there is nothing to write.
        with open(os.path.join(ROOT, "herdr-plugin.toml"), "r", encoding="utf-8") as handle:
            manifest = handle.read()
        self.assertNotIn("[[startup]]", manifest)


class TestTuiPanes(unittest.TestCase):
    """Each bundled TUI has a popup of its own, titled with its name."""

    TOOLS = ("lazygit", "btop", "yazi", "hunk", "lazydocker")

    def _panes(self):
        from managr import tomlite

        with open(os.path.join(ROOT, "herdr-plugin.toml"), "r", encoding="utf-8") as handle:
            data = tomlite.loads(handle.read())
        return {pane["id"]: pane for pane in data["panes"]}

    def test_the_manifest_has_one_popup_per_tool_titled_with_its_name(self):
        from managr import tuipopup

        panes = self._panes()
        for name in self.TOOLS:
            pane = panes[tuipopup.PANES[name]]
            self.assertEqual(pane["title"], name)
            self.assertEqual(pane["placement"], "popup")
            self.assertEqual(pane["command"], ["python3", "bin/managr", "tui", name])
        self.assertEqual(set(tuipopup.PANES), set(self.TOOLS))

    def test_the_tool_popups_keep_seventy_percent_whatever_the_overlay_is(self):
        # The overlay's popup may be shrunk by the user; a tool's popup is its
        # own pane, and it keeps its size. The pin is on the tools, not on a
        # ratio with the overlay.
        panes = self._panes()
        for name in self.TOOLS:
            pane = panes["tui-%s" % name]
            self.assertEqual((pane["width"], pane["height"]), ("70%", "70%"), name)

    def _tui(self, name, env_extra, path):
        env = dict(os.environ, PATH=path)
        env.pop("MANAGR_START_DIR", None)
        env.update(env_extra)
        return subprocess.run(
            [sys.executable, ENTRY, "tui", name],
            capture_output=True, text=True, cwd=ROOT, env=env,
            stdin=subprocess.DEVNULL,
        )

    def test_the_tool_runs_in_the_start_directory(self):
        import shutil
        import tempfile

        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        bindir = os.path.join(base, "bin")
        start = os.path.join(base, "project")
        os.mkdir(bindir)
        os.mkdir(start)
        fake = os.path.join(bindir, "btop")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\npwd -P > "%s/cwd"\n' % base)
        os.chmod(fake, 0o755)
        result = self._tui(
            "btop", {"MANAGR_START_DIR": start}, bindir + os.pathsep + os.environ["PATH"]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(base, "cwd"), encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), os.path.realpath(start))

    def test_the_titled_pane_runs_the_tools_own_command(self):
        # hunk needs its subcommand: `tui hunk` runs `hunk diff`, not a bare
        # `hunk`, which prints its usage and exits.
        import shutil
        import tempfile

        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        bindir = os.path.join(base, "bin")
        start = os.path.join(base, "project")
        os.mkdir(bindir)
        os.mkdir(start)
        fake = os.path.join(bindir, "hunk")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\nprintf "%%s\\n" "$@" > "%s/argv"\n' % base)
        os.chmod(fake, 0o755)
        result = self._tui(
            "hunk", {"MANAGR_START_DIR": start}, bindir + os.pathsep + os.environ["PATH"]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(base, "argv"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "diff\n")

    def test_the_tool_sees_the_start_directory_in_pwd(self):
        # yazi opens in $PWD, not in getcwd(), and the pane runs from the
        # plugin root, so PWD has to be moved along with the directory. lazygit
        # reads getcwd(), and btop may read either, so every bundled tool is
        # held to the same claim. A Python stub, not sh: a shell rewrites a
        # PWD it finds wrong, and would hide the bug.
        import json
        import shutil
        import tempfile

        from managr import tuipopup

        for name in sorted(tuipopup.PANES):
            with self.subTest(tool=name):
                base = tempfile.mkdtemp()
                self.addCleanup(shutil.rmtree, base, True)
                bindir = os.path.join(base, "bin")
                start = os.path.join(base, "project")
                os.mkdir(bindir)
                os.mkdir(start)
                fake = os.path.join(bindir, name)
                with open(fake, "w", encoding="utf-8") as handle:
                    handle.write(
                        "#!%s\nimport json, os\n"
                        "json.dump({'pwd': os.environ.get('PWD'), 'cwd': os.getcwd()}, "
                        "open(%r, 'w'))\n" % (sys.executable, os.path.join(base, "seen.json"))
                    )
                os.chmod(fake, 0o755)
                result = self._tui(
                    name,
                    {"MANAGR_START_DIR": start, "PWD": ROOT},
                    bindir + os.pathsep + os.environ["PATH"],
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                with open(os.path.join(base, "seen.json"), encoding="utf-8") as handle:
                    seen = json.load(handle)
                self.assertEqual(seen["pwd"], start)
                self.assertEqual(os.path.realpath(seen["cwd"]), os.path.realpath(start))

    def test_the_tool_does_not_inherit_an_ignored_sigpipe(self):
        # CPython ignores SIGPIPE and an ignored disposition survives exec:
        # `yes | head -1` in the tool would print "Broken pipe" on stderr.
        import shutil
        import tempfile

        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        bindir = os.path.join(base, "bin")
        start = os.path.join(base, "project")
        os.mkdir(bindir)
        os.mkdir(start)
        fake = os.path.join(bindir, "btop")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write(
                '#!/bin/sh\nyes 2>"$TUI_OUT.err" | head -1 >/dev/null\n'
                ': > "$TUI_OUT.done"\n'
            )
        os.chmod(fake, 0o755)
        out = os.path.join(base, "out")
        result = self._tui(
            "btop",
            {"MANAGR_START_DIR": start, "TUI_OUT": out},
            bindir + os.pathsep + os.environ["PATH"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.path.exists(out + ".done"))
        with open(out + ".err", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "")

    def test_a_missing_tool_says_so_and_exits_1(self):
        import tempfile

        start = tempfile.gettempdir()
        result = self._tui("yazi", {"MANAGR_START_DIR": start}, "")
        self.assertEqual(result.returncode, 1)
        self.assertIn("yazi is not installed", result.stderr)

    def test_without_a_start_directory_it_says_so_and_exits_1(self):
        result = self._tui("lazygit", {}, os.environ["PATH"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("no start directory", result.stderr)


class TestTheCustomTuiPane(unittest.TestCase):
    """A user's [[tui]] entry runs in the generic `tui-custom` popup."""

    def test_the_manifest_has_the_generic_popup(self):
        from managr import tomlite, tuipopup

        with open(os.path.join(ROOT, "herdr-plugin.toml"), "r", encoding="utf-8") as handle:
            panes = {p["id"]: p for p in tomlite.loads(handle.read())["panes"]}
        pane = panes[tuipopup.CUSTOM_PANE]
        self.assertEqual(pane["title"], "Tool")
        self.assertEqual(pane["placement"], "popup")
        self.assertEqual(pane["command"], ["python3", "bin/managr", "tui-custom"])

    def test_pane_for_sends_every_other_entry_to_the_generic_pane(self):
        from managr import actions, tuipopup

        def entry(name, command):
            return actions.Tui(key="k", name=name, command=tuple(command))

        self.assertEqual(tuipopup.pane_for(entry("yazi", ["yazi"])), "tui-yazi")
        self.assertEqual(tuipopup.pane_for(entry("hunk", ["hunk", "diff"])), "tui-hunk")
        self.assertEqual(tuipopup.pane_for(entry("lazydocker", ["lazydocker"])), "tui-lazydocker")
        # A bare `hunk` is not the bundled command: the titled pane would run
        # `hunk diff`, so a changed command goes to the generic pane.
        self.assertEqual(tuipopup.pane_for(entry("hunk", ["hunk"])), "tui-custom")
        self.assertEqual(tuipopup.pane_for(entry("hunk", ["hunk", "show"])), "tui-custom")
        self.assertEqual(tuipopup.pane_for(entry("gitui", ["gitui"])), "tui-custom")
        self.assertEqual(
            tuipopup.pane_for(entry("lazygit", ["lazygit", "--debug"])), "tui-custom"
        )
        self.assertEqual(tuipopup.pane_for(entry("x", [])), "")

    def test_open_pane_with_an_argv_opens_the_generic_pane_and_passes_it(self):
        import json

        from managr import tuipopup

        client = TestOpeningTheToolsPane.Client([])
        error = tuipopup.open_pane(
            client, "managr", "gitui", "/work", delay=0, argv=["gitui", "--watch"]
        )
        self.assertEqual(error, "")
        (method, params), = client.calls
        self.assertEqual(params["entrypoint"], "tui-custom")
        self.assertEqual(params["env"]["MANAGR_START_DIR"], "/work")
        self.assertEqual(json.loads(params["env"]["MANAGR_TUI_ARGV"]), ["gitui", "--watch"])

    def _custom(self, env_extra, path):
        env = dict(os.environ, PATH=path)
        env.pop("MANAGR_START_DIR", None)
        env.pop("MANAGR_TUI_ARGV", None)
        env.update(env_extra)
        return subprocess.run(
            [sys.executable, ENTRY, "tui-custom"],
            capture_output=True, text=True, cwd=ROOT, env=env,
            stdin=subprocess.DEVNULL,
        )

    def test_it_runs_the_argv_in_the_start_directory_with_pwd(self):
        import json
        import shutil
        import tempfile

        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        bindir = os.path.join(base, "bin")
        start = os.path.join(base, "project")
        os.mkdir(bindir)
        os.mkdir(start)
        fake = os.path.join(bindir, "gitui")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write(
                "#!%s\nimport json, os, sys\n"
                "json.dump({'pwd': os.environ.get('PWD'), 'cwd': os.getcwd(), "
                "'argv': sys.argv[1:]}, open(%r, 'w'))\n"
                % (sys.executable, os.path.join(base, "seen.json"))
            )
        os.chmod(fake, 0o755)
        result = self._custom(
            {
                "MANAGR_START_DIR": start,
                "MANAGR_TUI_ARGV": json.dumps(["gitui", "--watch", "a b"]),
                "PWD": ROOT,
            },
            bindir + os.pathsep + os.environ["PATH"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(base, "seen.json"), encoding="utf-8") as handle:
            seen = json.load(handle)
        self.assertEqual(seen["argv"], ["--watch", "a b"])
        self.assertEqual(seen["pwd"], start)
        self.assertEqual(os.path.realpath(seen["cwd"]), os.path.realpath(start))

    def test_the_custom_tool_does_not_inherit_an_ignored_sigpipe(self):
        # The same claim as the bundled tool's: see TestTuiPanes.
        import json
        import shutil
        import tempfile

        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        bindir = os.path.join(base, "bin")
        start = os.path.join(base, "project")
        os.mkdir(bindir)
        os.mkdir(start)
        fake = os.path.join(bindir, "gitui")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write(
                '#!/bin/sh\nyes 2>"$TUI_OUT.err" | head -1 >/dev/null\n'
                ': > "$TUI_OUT.done"\n'
            )
        os.chmod(fake, 0o755)
        out = os.path.join(base, "out")
        result = self._custom(
            {
                "MANAGR_START_DIR": start,
                "MANAGR_TUI_ARGV": json.dumps(["gitui"]),
                "TUI_OUT": out,
            },
            bindir + os.pathsep + os.environ["PATH"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.path.exists(out + ".done"))
        with open(out + ".err", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "")

    def test_a_bad_argv_or_missing_program_fails_with_a_message(self):
        import tempfile

        start = tempfile.gettempdir()
        for raw in ("", "not json", "[]", '"gitui"', "[1]", '[""]'):
            with self.subTest(argv=raw):
                result = self._custom(
                    {"MANAGR_START_DIR": start, "MANAGR_TUI_ARGV": raw}, os.environ["PATH"]
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("no command", result.stderr)
        result = self._custom(
            {"MANAGR_START_DIR": start, "MANAGR_TUI_ARGV": '["gitui"]'}, ""
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("gitui is not installed", result.stderr)


class TestTuiFailureWaits(unittest.TestCase):
    """A failing `tui` holds the popup open until a key, so it can be read."""

    def _spawn(self, name, env):
        import pty

        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(ROOT)
            os.execve(sys.executable, [sys.executable, ENTRY, "tui", name], env)
        return pid, fd

    def _read_until(self, fd, text, timeout=5.0):
        import select
        import time

        data = b""
        end = time.time() + timeout
        while text.encode() not in data and time.time() < end:
            if select.select([fd], [], [], 0.1)[0]:
                try:
                    chunk = os.read(fd, 1024)
                except OSError:
                    break
                if not chunk:
                    break
                data += chunk
        return data.decode("utf-8", "replace")

    def _alive(self, pid):
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0

    def test_a_missing_tool_waits_for_a_key_then_exits_1(self):
        import tempfile
        import time

        env = dict(os.environ, PATH="", MANAGR_START_DIR=tempfile.gettempdir())
        pid, fd = self._spawn("yazi", env)
        shown = self._read_until(fd, "press any key")
        self.assertIn("yazi is not installed", shown)
        self.assertIn("press any key", shown)
        time.sleep(0.3)
        self.assertTrue(self._alive(pid), "it exited before a key was pressed")
        os.write(fd, b"x")
        status = None
        for _ in range(50):
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, 9)
            self.fail("it did not exit after a key")
        self.assertEqual(os.WEXITSTATUS(status), 1)
        os.close(fd)

    def test_a_missing_directory_waits_too(self):
        import time

        env = dict(os.environ)
        env.pop("MANAGR_START_DIR", None)
        pid, fd = self._spawn("lazygit", env)
        shown = self._read_until(fd, "press any key")
        self.assertIn("no start directory", shown)
        time.sleep(0.3)
        self.assertTrue(self._alive(pid))
        os.write(fd, b"x")
        time.sleep(0.5)
        os.close(fd)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

    def test_a_tool_that_quits_closes_at_once(self):
        import shutil
        import tempfile
        import time

        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        fake = os.path.join(base, "btop")
        with open(fake, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexit 0\n")
        os.chmod(fake, 0o755)
        env = dict(os.environ, PATH=base + os.pathsep + os.environ["PATH"], MANAGR_START_DIR=base)
        pid, fd = self._spawn("btop", env)
        for _ in range(50):
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, 9)
            self.fail("a tool that quit left the popup waiting")
        os.close(fd)
        self.assertEqual(os.WEXITSTATUS(status), 0)


class TestOpeningTheToolsPane(unittest.TestCase):
    """The launcher opens the pane once the overlay's popup is gone."""

    class Client:
        def __init__(self, errors):
            self.errors = list(errors)
            self.calls = []

        def call(self, method, params=None):
            self.calls.append((method, params))
            if self.errors:
                raise self.errors.pop(0)
            return {}

    def test_it_opens_the_named_pane_as_a_popup_with_the_start_directory(self):
        from managr import tuipopup

        client = self.Client([])
        self.assertEqual(tuipopup.open_pane(client, "managr", "yazi", "/work", delay=0), "")
        self.assertEqual(
            client.calls,
            [(
                "plugin.pane.open",
                {
                    "plugin_id": "managr",
                    "entrypoint": "tui-yazi",
                    "placement": "popup",
                    "focus": True,
                    "env": {"MANAGR_START_DIR": "/work"},
                },
            )],
        )

    def test_it_waits_while_the_overlay_still_holds_the_popup(self):
        from managr import client as client_mod
        from managr import tuipopup

        busy = client_mod.HerdrError("ui_busy", "busy")
        client = self.Client([busy, busy])
        self.assertEqual(tuipopup.open_pane(client, "managr", "btop", "/w", delay=0), "")
        self.assertEqual(len(client.calls), 3)

    def test_any_other_refusal_is_final(self):
        from managr import client as client_mod
        from managr import tuipopup

        client = self.Client([client_mod.HerdrError("not_found", "no such pane")])
        error = tuipopup.open_pane(client, "managr", "btop", "/w", delay=0)
        self.assertIn("not_found", error)
        self.assertEqual(len(client.calls), 1)

    def _failing(self, errors, **kwargs):
        import shutil
        import tempfile
        from unittest import mock

        from managr import tuipopup

        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state, True)
        client = self.Client(errors)
        with mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": state}):
            opened = tuipopup.launch(client, "managr", "btop", "/w", delay=0, **kwargs)
        return opened, client, state

    def test_a_refusal_is_posted_as_a_notification_and_logged(self):
        from managr import client as client_mod

        opened, client, state = self._failing(
            [client_mod.HerdrError("not_found", "no pane tui-btop")]
        )
        self.assertFalse(opened)
        shown = [p for m, p in client.calls if m == "notification.show"]
        self.assertEqual(len(shown), 1)
        self.assertIn("could not open btop", shown[0]["title"])
        self.assertIn("not_found", shown[0]["title"])
        with open(os.path.join(state, "launch.log"), encoding="utf-8") as handle:
            self.assertIn("could not open btop", handle.read())

    def test_a_popup_that_never_frees_up_is_reported_too(self):
        from managr import client as client_mod

        busy = client_mod.HerdrError("ui_busy", "busy")
        opened, client, state = self._failing([busy] * 3, attempts=3)
        self.assertFalse(opened)
        self.assertEqual(
            [m for m, _ in client.calls], ["plugin.pane.open"] * 3 + ["notification.show"]
        )
        self.assertTrue(os.path.exists(os.path.join(state, "launch.log")))

    def test_a_crash_is_reported_not_swallowed(self):
        opened, client, _ = self._failing([ValueError("boom")])
        self.assertFalse(opened)
        shown = [p for m, p in client.calls if m == "notification.show"]
        self.assertIn("boom", shown[0]["title"])

    def test_a_success_posts_nothing(self):
        opened, client, state = self._failing([])
        self.assertTrue(opened)
        self.assertEqual([m for m, _ in client.calls], ["plugin.pane.open"])
        self.assertFalse(os.path.exists(os.path.join(state, "launch.log")))

    def test_the_log_keeps_the_last_hundred_lines(self):
        import shutil
        import tempfile
        from unittest import mock

        from managr import tuipopup

        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state, True)
        with mock.patch.dict(os.environ, {"HERDR_PLUGIN_STATE_DIR": state}):
            for n in range(120):
                tuipopup.log_failure("line %d" % n)
        with open(os.path.join(state, "launch.log"), encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        self.assertEqual(len(lines), 100)
        self.assertEqual(lines[-1], "line 119")


class TestThePluginId(unittest.TestCase):
    """The entry point asks Herdr for the plugin that exists.

    The id used to be `herdr-chord`, left over from a rename: with the
    variable unset, the `open` action asked Herdr for a plugin that does
    not exist. This plugin has been renamed more than once -- `herdr-layers`,
    `herdr-keybar`, `herdr-chord` -- and every one of those names would break
    it the same way, so every one of them is refused.
    """

    # Every earlier name this plugin has been published under.
    LEGACY_IDS = (
        "herdr-layers",
        "herdr-keybar",
        "herdr-chord",
    )

    def setUp(self):
        self.manifest = os.path.join(ROOT, "herdr-plugin.toml")
        with open(self.manifest, "r", encoding="utf-8") as handle:
            self.text = handle.read()

    def _manifest_id(self):
        for line in self.text.splitlines():
            if line.startswith("id = "):
                return line.split("=", 1)[1].strip().strip('"')
        return ""

    def test_the_default_plugin_id_is_the_manifest_id(self):
        previous = os.environ.pop("HERDR_PLUGIN_ID", None)
        try:
            module = load_entry_point()
        finally:
            if previous is not None:
                os.environ["HERDR_PLUGIN_ID"] = previous
        self.assertEqual(module.PLUGIN_ID, self._manifest_id())

    def test_the_entry_point_calls_itself_by_the_right_name(self):
        with open(ENTRY, "r", encoding="utf-8") as handle:
            text = handle.read()
        for legacy in self.LEGACY_IDS:
            self.assertNotIn(legacy, text)


class TestTheExplainCount(unittest.TestCase):
    """`make explain` counts the actions, not the runners.

    Three of the executors are not Herdr actions: they run a plugin's
    action, a shell command and a window command. Counting them as
    actions said the overlay could execute forty Herdr actions when it
    can execute thirty-seven.
    """

    def test_the_count_is_of_the_public_actions(self):
        from managr import actions as actions_mod

        result = subprocess.run(
            [sys.executable, ENTRY, "explain"],
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = len(actions_mod.public_executors())
        self.assertIn("executable actions (%d):" % expected, result.stdout)
        self.assertNotIn("executable actions (40):", result.stdout)

    def test_the_internal_runners_are_listed_apart(self):
        from managr import actions as actions_mod

        result = subprocess.run(
            [sys.executable, ENTRY, "explain"],
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        self.assertIn("internal runners", result.stdout)
        for name in actions_mod.INTERNAL_ACTIONS:
            self.assertIn(name, result.stdout)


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
