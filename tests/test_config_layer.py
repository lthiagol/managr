"""The config layer: on/off flags toggled in place, each one line of a file.

These edit files the user cares about -- their `layers.toml` and Herdr's own
`config.toml` -- so "touches only its own line" is a test, not a hope. Every
path is a temporary one: the real config and the real plugin config dir are
never written.

Run: python3 tests/test_config_layer.py
"""

import contextlib
import difflib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

from managr import actions as actions_mod  # noqa: E402
from managr import flags as flags_mod  # noqa: E402
from managr import keymap as keymap_mod  # noqa: E402
from managr import merge as merge_mod  # noqa: E402
from managr import overlay as overlay_mod  # noqa: E402
from managr import tomlite as tomlite_mod  # noqa: E402
from managr import tree as tree_mod  # noqa: E402
from support import make_overlay, run_in_pty, screen_of, visible  # noqa: E402

HERDR_CONFIG = """# my herdr config
# Missing also shows onboarding.
onboarding = false

[keys]
prefix = "ctrl+a"

[[keys.command]]
key = "prefix+alt+g"
type = "popup"
command = "lazygit"
description = "run lazygit"  # mine

[ui]
# how the sidebar folds
sidebar_collapsed_mode = "hidden"
status_indicators = "symbols"

[theme]
name = "nord"
auto_switch = false

[ui.toast]
enabled = true

[[keys.command]]
key = "prefix+alt+x"
type = "shell"
command = "echo hi"

[ui.sound]
enabled = false
"""

USER_LAYERS = """# my layers
navigatr_key = "j"

[[layer]]
id = "mine"
key = "m"
title = "my stuff"

[[item]]
layer = "mine"
key = "z"
action = "zoom"
desc = "zoom it"  # a comment

[[tui]]
name = "btop"
key = "B"
command = ["btop",
  "--utf-force"]
"""


def _diff(before, after):
    """The lines removed and added, as two lists."""
    removed, added = [], []
    for line in difflib.ndiff(before.splitlines(), after.splitlines()):
        if line.startswith("- "):
            removed.append(line[2:])
        elif line.startswith("+ "):
            added.append(line[2:])
    return removed, added


class Client:
    """A socket client with a canned reload result, and a record of calls."""

    def __init__(self, reload=None, error=None):
        self.calls = []
        self.reload = {"type": "config_reload", "status": "applied", "diagnostics": []} \
            if reload is None else reload
        self.error = error

    def call(self, method, params=None):
        self.calls.append((method, params))
        if method == "server.reload_config":
            if self.error is not None:
                raise self.error
            return self.reload
        if method == "plugin.action.list":
            return {"actions": []}
        if method == "plugin.list":
            return {"plugins": []}
        return {}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.config = os.path.join(self.dir, "config.toml")
        self.plugin_dir = os.path.join(self.dir, "plugin")
        self.layers = os.path.join(self.plugin_dir, "layers.toml")
        patcher = mock.patch.dict(
            os.environ,
            {"HERDR_CONFIG_PATH": self.config, "HERDR_PLUGIN_CONFIG_DIR": self.plugin_dir},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def _read(self, path):
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def _overlay(self, client=None):
        km = keymap_mod.Keymap(prefix="C-a", bindings={})
        with contextlib.redirect_stderr(io.StringIO()):
            tree = tree_mod.build(keymap=km, labels={})
        client = client or Client()
        overlay = make_overlay(tree, client, rows=40, columns=100)
        overlay.handle(overlay_mod.Key("char", "c"))
        return overlay, client

    def _row(self, overlay, desc):
        for item in overlay.tree.layers["config"].items:
            if item.desc == desc:
                return item
        self.fail("no row %r" % desc)


class TestTheLayer(Base):
    def test_c_opens_the_config_layer_with_its_sections(self):
        overlay, _ = self._overlay()
        self.assertEqual(overlay.layer_id, "config")
        headings = [i.heading for i in overlay.tree.layers["config"].items if i.heading]
        self.assertEqual(headings[:2], ["tools", "herdr"])
        for name in ("lazygit", "btop", "yazi", "hunk", "lazydocker"):
            self.assertEqual(self._row(overlay, name).chord, "on")
        root = [i.desc for i in overlay.tree.root.items]
        self.assertIn("config", root)

    def test_a_herdr_flag_shows_its_state_and_the_default_when_absent(self):
        self._write(self.config, "[ui]\nsidebar_collapsed_mode = \"hidden\"\n")
        overlay, _ = self._overlay()
        self.assertEqual(self._row(overlay, "collapsed sidebar").chord, "hidden")
        self.assertEqual(self._row(overlay, "sound").chord, "on")
        self.assertEqual(self._row(overlay, "onboarding").chord, "on")


class TestTools(Base):
    def _root_keys(self, overlay):
        return [item.key for item in overlay.tree.root.items]

    def test_toggling_a_tool_off_writes_enabled_false_and_the_root_loses_both_keys(self):
        overlay, _ = self._overlay()
        self.assertIn("l", self._root_keys(overlay))
        self.assertIn("L", self._root_keys(overlay))
        overlay.handle(overlay_mod.Key("char", "l"))
        self.assertTrue(overlay.running, "a toggle closed the overlay")
        self.assertEqual(overlay.layer_id, "config")
        self.assertIn("enabled = false", self._read(self.layers))
        self.assertNotIn("l", self._root_keys(overlay))
        self.assertNotIn("L", self._root_keys(overlay))
        self.assertIsNone(overlay.tree.tui_entry("lazygit"))
        # The row shows the new state at once.
        self.assertEqual(self._row(overlay, "lazygit").chord, "off")
        self.assertIn("lazygit", screen_of(overlay))

    def test_toggling_back_restores_the_entry(self):
        overlay, _ = self._overlay()
        overlay.handle(overlay_mod.Key("char", "l"))
        overlay.handle(overlay_mod.Key("char", "l"))
        self.assertIn("enabled = true", self._read(self.layers))
        self.assertIn("l", self._root_keys(overlay))
        self.assertIn("L", self._root_keys(overlay))
        self.assertEqual(self._row(overlay, "lazygit").chord, "on")

    def test_the_users_other_lines_survive_byte_for_byte(self):
        self._write(self.layers, USER_LAYERS)
        overlay, _ = self._overlay()
        overlay.handle(overlay_mod.Key("char", "y"))  # yazi: not in the file
        after = self._read(self.layers)
        self.assertTrue(after.startswith(USER_LAYERS), after)
        removed, added = _diff(USER_LAYERS, after)
        self.assertEqual(removed, [])
        self.assertEqual([a for a in added if a.strip()], ["[[tui]]", 'name = "yazi"', "enabled = false"])
        # btop is in the file: one line is added to its own entry, after the
        # whole of its multi-line command.
        before = after
        # Its key "B" is the sidebar flag's here, so the row has another.
        overlay.handle(overlay_mod.Key("char", self._row(overlay, "btop").key))
        after = self._read(self.layers)
        removed, added = _diff(before, after)
        self.assertEqual((removed, added), ([], ["enabled = false"]))
        self.assertIn('  "--utf-force"]\nenabled = false\n', after)
        self.assertNotIn("B", self._root_keys(overlay))

    def test_a_tool_toggle_that_fails_the_check_leaves_the_file_untouched(self):
        broken = "[ui\n[[tui]]\nname = \"lazygit\"\n"
        self._write(self.layers, broken)
        error = flags_mod.set_tool_enabled(self.layers, "lazygit", "l", False)
        self.assertIn("refusing", error)
        self.assertEqual(self._read(self.layers), broken)

    def test_enabled_that_is_not_a_boolean_is_reported_and_left_on(self):
        self._write(self.layers, '[[tui]]\nname = "btop"\nenabled = "no"\n')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tree = tree_mod.build(keymap=keymap_mod.Keymap(prefix="C-a", bindings={}), labels={})
        self.assertIsNotNone(tree.tui_entry("btop"))


class TestLegacyLayerId(Base):
    def test_a_user_layer_named_custom_is_read_as_config(self):
        self._write(
            self.layers,
            '[[layer]]\nid = "custom"\ntitle = "mine"\n\n'
            '[[item]]\nlayer = "custom"\nkey = "Q"\naction = "zoom"\ndesc = "my own item"\n',
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            tree = tree_mod.build(keymap=keymap_mod.Keymap(prefix="C-a", bindings={}), labels={})
        self.assertNotIn("custom", tree.layers)
        self.assertEqual(tree.layers["config"].title, "mine")
        self.assertIn("my own item", [i.desc for i in tree.layers["config"].items])
        self.assertIn("now called 'config'", err.getvalue())


class TestHerdrFlags(Base):
    def test_each_flag_edits_only_its_own_line(self):
        expected = {
            "sound": ("enabled = false", "enabled = true"),
            "auto_switch": ("auto_switch = false", "auto_switch = true"),
            "sidebar": ('sidebar_collapsed_mode = "hidden"', 'sidebar_collapsed_mode = "compact"'),
            "onboarding": ("onboarding = false", "onboarding = true"),
        }
        for flag in flags_mod.HERDR_FLAGS:
            self._write(self.config, HERDR_CONFIG)
            value, error = flags_mod.toggle_herdr(self.config, flag)
            self.assertEqual(error, "", flag.id)
            removed, added = _diff(HERDR_CONFIG, self._read(self.config))
            self.assertEqual((removed, added), ([expected[flag.id][0]], [expected[flag.id][1]]), flag.id)

    def test_a_missing_key_is_added_to_its_table(self):
        text = "[ui]\nstatus_indicators = \"symbols\"\n\n[keys]\nprefix = \"ctrl+a\"\n"
        self._write(self.config, text)
        value, error = flags_mod.toggle_herdr(self.config, flags_mod.herdr_flag("sidebar"))
        self.assertEqual((value, error), ("hidden", ""))
        after = self._read(self.config)
        self.assertEqual(_diff(text, after), ([], ['sidebar_collapsed_mode = "hidden"']))
        self.assertIn('status_indicators = "symbols"\nsidebar_collapsed_mode = "hidden"\n', after)

    def test_a_missing_table_is_created(self):
        text = "[ui]\nstatus_indicators = \"symbols\"\n\n[keys]\nprefix = \"ctrl+a\"\n"
        self._write(self.config, text)
        value, error = flags_mod.toggle_herdr(self.config, flags_mod.herdr_flag("sound"))
        self.assertEqual((value, error), (False, ""))
        after = self._read(self.config)
        removed, added = _diff(text, after)
        self.assertEqual(removed, [])
        self.assertEqual([a for a in added if a.strip()], ["[ui.sound]", "enabled = false"])
        self.assertEqual(flags_mod.read_herdr(self.config)["sound"], False)
        value, error = flags_mod.toggle_herdr(self.config, flags_mod.herdr_flag("auto_switch"))
        self.assertEqual((value, error), (True, ""))
        self.assertIn("[theme]\nauto_switch = true\n", self._read(self.config))

    def test_a_top_level_key_goes_ahead_of_the_first_table(self):
        text = "# a comment\n[keys]\nprefix = \"ctrl+a\"\n"
        self._write(self.config, text)
        value, error = flags_mod.toggle_herdr(self.config, flags_mod.herdr_flag("onboarding"))
        self.assertEqual((value, error), (False, ""))
        self.assertEqual(self._read(self.config), "# a comment\nonboarding = false\n\n[keys]\nprefix = \"ctrl+a\"\n")

    def test_a_write_that_would_fail_the_check_leaves_the_file_untouched(self):
        broken = HERDR_CONFIG + "[ui\n"
        self._write(self.config, broken)
        value, error = flags_mod.toggle_herdr(self.config, flags_mod.herdr_flag("onboarding"))
        self.assertIsNone(value)
        self.assertIn("refusing", error)
        self.assertEqual(self._read(self.config), broken)

    def test_the_reload_is_called_after_a_write(self):
        self._write(self.config, HERDR_CONFIG)
        overlay, client = self._overlay()
        overlay.handle(overlay_mod.Key("char", "S"))
        self.assertTrue(overlay.running)
        self.assertIn(("server.reload_config", {}), client.calls)
        self.assertEqual(self._row(overlay, "sound").chord, "on")
        self.assertEqual(overlay.message_kind, "ok")
        self.assertIn("enabled = true", self._read(self.config))

    def test_a_failed_reload_is_shown(self):
        self._write(self.config, HERDR_CONFIG)
        client = Client(reload={"type": "config_reload", "status": "failed", "diagnostics": ["bad value"]})
        overlay, client = self._overlay(client)
        overlay.handle(overlay_mod.Key("char", "T"))
        self.assertEqual(overlay.message_kind, "err")
        self.assertIn("bad value", overlay.message)
        self.assertIn("bad value", visible(screen_of(overlay)))

    def test_an_unreachable_reload_is_shown(self):
        from managr.client import HerdrUnavailable

        self._write(self.config, HERDR_CONFIG)
        overlay, _ = self._overlay(Client(error=HerdrUnavailable("no socket")))
        overlay.handle(overlay_mod.Key("char", "O"))
        self.assertEqual(overlay.message_kind, "err")
        self.assertIn("unreachable", overlay.message)

    def test_a_refused_write_does_not_reload(self):
        self._write(self.config, HERDR_CONFIG + "[ui\n")
        overlay, client = self._overlay()
        overlay.handle(overlay_mod.Key("char", "O"))
        self.assertEqual(overlay.message_kind, "err")
        self.assertNotIn(("server.reload_config", {}), client.calls)


class TestEditForms(Base):
    """The forms a user's file may have, and the toggle's edit of each."""

    def _toggle(self, text, flag_id, newline=None):
        with open(self.config, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        result = flags_mod.toggle_herdr(self.config, flags_mod.herdr_flag(flag_id))
        with open(self.config, encoding="utf-8", newline="") as handle:
            return result, handle.read()

    def test_a_new_table_goes_after_every_line_of_its_parent(self):
        # A dotted or quoted key the editor does not recognise stays in
        # [ui]: a [ui.sound] put above it would take it in.
        for line in ('toast.delivery = "herdr"', '"status_indicators" = "symbols"',
                     "sidebar.agents.row_gap = 1"):
            text = '[ui]\naccent = "cyan"\n%s\n\n[keys]\nprefix = "ctrl+a"\n' % line
            result, after = self._toggle(text, "sound")
            self.assertEqual(result, (False, ""), line)
            self.assertEqual(
                after,
                '[ui]\naccent = "cyan"\n%s\n\n[ui.sound]\nenabled = false\n\n'
                '[keys]\nprefix = "ctrl+a"\n' % line,
            )

    def test_a_setting_in_a_form_it_does_not_own_is_refused(self):
        cases = [
            ('ui.sound.enabled = false\n\n[keys]\nprefix = "ctrl+a"\n', "sound", False),
            ("[ui]\nsound = { enabled = false }\n", "sound", False),
            ("[ui]\nsound.enabled = false\n", "sound", False),
            ('[ui.sound]\n"enabled" = false\n', "sound", False),
            ("theme.auto_switch = true\n[ui]\nx = 1\n", "auto_switch", True),
            ('"onboarding" = false\n', "onboarding", False),
        ]
        for blocked in (False, True):
            patch = {"tomllib": None} if blocked else {}
            with mock.patch.dict(sys.modules, patch):
                for text, flag_id, actual in cases:
                    (value, error), after = self._toggle(text, flag_id)
                    self.assertIsNone(value, text)
                    self.assertIn("form managr does not edit", error, text)
                    self.assertEqual(after, text)
                    # The row's state is never a wrong one: the real value
                    # where it can be read, else unknown.
                    try:
                        import tomllib  # noqa: F401
                        readable = True
                    except ImportError:
                        readable = False
                    state = flags_mod.read_herdr(self.config)[flag_id]
                    self.assertEqual(state, actual if readable else None, (text, blocked))

    def test_an_unknown_state_shows_as_unknown(self):
        self._write(self.config, "[ui]\nsound.enabled = false\n")
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            overlay, _ = self._overlay()
            self.assertEqual(self._row(overlay, "sound").chord, "?")
            overlay.handle(overlay_mod.Key("char", "S"))
        self.assertEqual(overlay.message_kind, "err")
        self.assertIn("by hand", overlay.message)

    def test_the_structural_check_sees_a_table_defined_twice(self):
        problems = tomlite_mod.check_strict("[ui.sound]\na = 1\n[ui]\n[ \"ui\" . sound ]\nb = 2\n")
        self.assertTrue(any("defined twice" in p for p in problems), problems)
        self.assertEqual(tomlite_mod.check_strict("[[tui]]\na = 1\n[[tui]]\na = 2\n"), [])

    def test_crlf_endings_are_kept(self):
        text = '[ui.sound]\r\nenabled = true\r\n[theme]\r\nname = "x"\r\n'
        result, after = self._toggle(text, "sound")
        self.assertEqual(result, (False, ""))
        self.assertEqual(after, text.replace("enabled = true", "enabled = false"))
        result, after = self._toggle(text, "auto_switch")
        self.assertEqual(after, text + "auto_switch = true\r\n")
        # The check counts a changed ending as a changed line.
        self.assertIsNone(flags_mod._changed_lines("a\r\nb\r\n", "a\nb\n"))

    def test_a_comment_on_the_edited_line_is_kept(self):
        result, after = self._toggle("[ui.sound]\nenabled = true   # muted at work\n", "sound")
        self.assertEqual(after, "[ui.sound]\nenabled = false   # muted at work\n")
        text = '[[tui]]\nname = "btop"\nkey = "b"\nenabled = true # c\n'
        self._write(self.layers, text)
        self.assertEqual(flags_mod.set_tool_enabled(self.layers, "btop", "b", False), "")
        self.assertEqual(self._read(self.layers), text.replace("true # c", "false # c"))

    def test_a_conventional_multi_line_array_passes_the_check(self):
        array = 'command = [\n  "foo",\n  "--x",\n]\n'
        self.assertEqual(tomlite_mod.check_strict("[ui]\n" + array), [])
        text = "[ui]\ntab_bar_right = [\n  \"a\",\n  \"b]\",\n]\n"
        result, after = self._toggle(text, "sidebar")
        self.assertEqual(result, ("hidden", ""))
        self.assertEqual(after, text + 'sidebar_collapsed_mode = "hidden"\n')
        layers = '[[tui]]\nname = "foo"\nkey = "f"\n' + array
        self._write(self.layers, layers)
        self.assertEqual(flags_mod.set_tool_enabled(self.layers, "foo", "f", False), "")
        self.assertEqual(self._read(self.layers), layers + "enabled = false\n")

    def test_the_writer_and_the_tree_read_one_config_dir(self):
        other = os.path.join(self.dir, "elsewhere")
        self._write(os.path.join(other, "layers.toml"), "")
        with mock.patch.object(merge_mod, "plugin_config_dir", return_value=other):
            self.assertEqual(flags_mod.user_layers_path(), os.path.join(other, "layers.toml"))
            self.assertEqual(tree_mod.default_definition_path(), os.path.join(other, "layers.toml"))
        with mock.patch.dict(os.environ, {"HERDR_PLUGIN_CONFIG_DIR": ""}):
            self.assertEqual(flags_mod.user_layers_path(), "")
            self.assertIn("not known", flags_mod.set_tool_enabled("", "btop", "b", False))

    def test_two_entries_with_one_name_toggle_the_one_with_the_key(self):
        text = ('[[tui]]\nname = "foo"\nkey = "f"\ncommand = ["foo"]\n\n'
                '[[tui]]\nname = "foo"\nkey = "F"\ncommand = ["foo"]\n')
        self._write(self.layers, text)
        self.assertEqual(flags_mod.set_tool_enabled(self.layers, "foo", "f", False), "")
        self.assertEqual(
            self._read(self.layers),
            text.replace('command = ["foo"]\n\n', 'command = ["foo"]\nenabled = false\n\n', 1),
        )


DRIVER = r'''
import os, sys
sys.path.insert(0, "__SRCPATH__")
from managr import keymap as keymap_mod, overlay as overlay_mod, tree as tree_mod, actions

class FakeClient:
    def call(self, method, params=None):
        if method == "server.reload_config":
            return {"type": "config_reload", "status": "applied", "diagnostics": []}
        return {}

km = keymap_mod.Keymap(prefix="C-a", bindings={})
tree = tree_mod.build(keymap=km, labels={})
overlay_mod.Overlay(tree, actions.Context(FakeClient())).run()
'''.replace("__SRCPATH__", os.path.join(ROOT, "src"))


class TestConfigLayerPty(Base):
    def test_c_opens_the_layer_and_a_toggle_redraws_in_place(self):
        self._write(self.config, HERDR_CONFIG)
        out, err, _d, _a = run_in_pty(
            [sys.executable, "-c", DRIVER], [b"c", b"l", b"\x03"], rows=30, columns=100,
        )
        screen = visible(out)
        self.assertIn("config", screen, err)
        self.assertIn("lazygit off", screen, err)
        self.assertIn("enabled = false", self._read(self.layers))


if __name__ == "__main__":
    unittest.main()
