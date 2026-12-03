# AGENTS.md

The contributor entry point. Read this before changing anything.

- [`README.md`](README.md): the user's view (install, keys, configuring).
- [`docs/design.md`](docs/design.md): what we decided, and why.
- [`docs/lessons.md`](docs/lessons.md): bugs that actually happened.
- [`TODO.md`](TODO.md): what is next. Only open items; when one is done, delete it here and record it in the changelog.
- [`CHANGELOG.md`](CHANGELOG.md): what is done, newest first. Add a line with every user-facing change; internal work (tooling, refactors) goes under **Internal**.

## What this is

`managr` is a **modal, layered keymap for Herdr**. One key opens a popup: a
menu of layers (navigation, panes, workspaces, tabs, session, config: on/off
flags, your own commands) plus two navigatrs (`j` the places of the session, `a` its agents).
Herdr's own keymap is flat (`prefix` plus one chord), so nothing can be
discovered without leaving the terminal; this is the tree under the prefix,
with the real chord shown beside every action.

---

## The one thing to understand first

**Herdr has no keybinding API.** Three independent walls, verified against a
live 0.9.5 install:

1. **A plugin cannot declare or claim a key.** The manifest schema has
   `[[build]]`, `[[startup]]`, `[[actions]]`, `[[events]]`, `[[panes]]`,
   `[[link_handlers]]`; there is no `[[keys]]`. The docs say: *"Runtime action
   registration and native non-terminal plugin UI are not part of plugin v1."*
2. **No key event exists.** `herdr api schema --json | grep -i key` returns
   only `pane.send_keys` and `agent.send_keys`, which write *into* a pane's PTY.
   Herdr's key layer sits upstream, so a plugin can neither observe a prefix
   press nor fake one.
3. **The keyspace is flat.** Every binding is `prefix` plus exactly one chord.

To re-verify after a Herdr upgrade:

```sh
herdr api schema --json | grep -oE '"[a-z_]+\.[a-z_]+"' | sort -u | grep -i key
```

If a `keys.*` method appears, much of the scraping in `keymap.py` becomes
unnecessary and this file should be updated.

**Consequence:** hold-a-prefix-to-reveal is not buildable. The plugin is
explicitly invoked, and a *popup* makes that work: it takes every keystroke, so
it owns a private keyspace.

### Constraints the design is built around

From Herdr's own docs, not from caution. If any change, re-read them:

| Constraint | Consequence |
|---|---|
| Commands run via `/bin/sh -lc`, **not** as plugin invocations | no `HERDR_PLUGIN_ROOT` in that process |
| A `type = "popup"` binding is likewise launched by the server | same reason, so the binding invokes the plugin's own action |
| A `[[keys.command]]` popup has **no title field** | a popup opened by a config binding is called "popup"; the plugin's own pane has a title |
| A popup is **session-modal** and takes every keystroke | the overlay owns a private keyspace and cannot shadow a Herdr binding |
| A popup is a **session singleton**, wherever it was opened | an action that moves the workspace or the tab must close the overlay, or it holds the keyboard on the old one |
| A second popup fails with `ui_busy` | the navigatrs are drawn in our own overlay, never in another plugin's popup |
| A popup has **no pane id** | no socket method can send it keystrokes; this is why there is a pty test |
| The popup's pty is sized to Herdr's **inner text area** (`outer - 3`) | `get_terminal_size` already reports the text width; there is no border to subtract |
| Herdr's **status area strips ANSI** and renders one line | no colour there; the popup is a real terminal, so it has colour |

---

## The structure

```
Makefile              every target runs here
AGENTS.md             this file
README.md             the user's view
TODO.md               what is next
CHANGELOG.md          what is done
docs/                 design.md, lessons.md
herdr-plugin.toml     2 actions, 1 popup pane (titled "Managr")
bin/managr            open | overlay | tree | explain
src/managr/
  tomlite.py        tolerant TOML subset (macOS python3 is 3.9, no tomllib)
  keymap.py         the keymap engine: the chords shown beside the actions
  client.py         the socket client
  actions.py        action -> socket call, and what is not reachable
  apicheck.py       the action map, measured against the live schema
  tree.py           the layer tree, merged from bundled + user files
  table.py          the layout engine: measured columns, anti-wrap
  overlay.py        the modal TUI: the Overlay class, its keys and run loop;
                    its methods are split across the mixins below
  keyread.py        raw bytes to keys: Key, decode, KeyReader
  screen.py         the frame and layout constants, small shared helpers
  render.py         the render path: layout, body, root sections, item rows
  rows.py           the row composers: _fit_row, _navigatr_line, _agent_line
  chrome.py         borders, breadcrumb, context lines, footers
  navview.py        the navigatrs in the overlay: folds, cursor, rearranging
  layerview.py      filter, scrolling, input, the custom and config layers
  navigatr.py       the two navigatrs: the places tree, the agents list,
                    the folds, and the moves
  custom.py         the user's commands and other plugins' actions
                    (the custom section of the config layer)
  flags.py          the config layer's flags: one-line edits of layers.toml
                    and Herdr's config.toml, checked before writing
  tuipopup.py       lazygit, btop, yazi, hunk and lazydocker each in a popup of their own
  visuals.py        the theme: the palette, the glyphs, the accent
  merge.py          one merge rule for every user-editable file
  data/             layers.toml, labels.toml, visuals.toml, icons.toml,
                    api-schema.json (the 0.9.5 schema, recorded)
scripts/            configure, live_check, live_workspace_check,
                    verify_claims, api_check
tests/              support.py (the shared pty driver and harness) and the
                    test_*.py suites, including a real-pty run
```

How a row is drawn (`_fit_row`, `_navigatr_line`, `_agent_line`, in `rows.py`) is in
[design](docs/design.md#how-a-row-is-drawn).

---

## How a change flows

1. **Write the guard first.** A test that fails without the change, and a
   `check_revert` in `scripts/verify_claims.py` that breaks the code on purpose
   and confirms the suite catches it. A guard that stays green when the bug is
   back proves nothing.
2. **Change the code**, then `make check`: every suite on `python3` and on
   `/usr/bin/python3` (on macOS that is 3.9, the interpreter with no `tomllib`,
   so the one that exercises the fallback parser).
3. **`make verify-claims`**: each guard breaks the code on purpose. It is a
   **background job** (about five minutes; see Commands).
4. **`make live-check`**: the real overlay, driven through a pty against the
   running server. A change only the unit tests see was not tested.
5. **A review that reads the diff and breaks the code itself**, not one that
   reads the tests. The findings in this repo's history were real bugs: a
   `keep = true` that was dead code, and a read that threw away every keystroke
   but the first.

---

## Commands

```sh
make help          # every target
make test          # the test suites (every tests/test_*.py)
make check         # lint + typecheck + test, on python3 and on /usr/bin/python3
make lint          # byte-compile everything, then ruff check
make typecheck     # mypy on src/managr
make install       # link, add the binding, reload
make uninstall     # remove the binding, then unlink
make status        # a one-screen summary
make tree          # print the layer tree
make explain       # the executable actions and the hint rows
make open          # open the overlay right now, without the keybinding
make live-check    # drive the real overlay against the running Herdr
make live-workspace-check  # the overlay closes itself when the workspace moves
make verify-claims # prove the regression guards are real, by breaking the code
make api-check     # measure the action map against the running Herdr
```

Also: `link`, `unlink`, `enable`, `disable`, and `config-install`,
`config-uninstall`, `config-status`, `print`, which touch only `config.toml`.
Each suite is a standalone `tests/test_*.py` script and `make test` runs every
one, so a new file is picked up.

**`make verify-claims` is a background job.** It runs every guard; each
copies the whole tree into a scratch directory, breaks the code there and runs a
suite, stopping at its first failure; the whole run takes about five minutes.
The guards run in parallel (one worker
per core but one), except the pty ones (a guard whose suite's file drives the pty driver,
`is_pty_suite`), which run one at a time in a lane of
their own: a guard passes when its suite fails, so a pty test timing out under
load would be a false pass. `VERIFY_JOBS=N` sets the workers; `VERIFY_JOBS=1`
runs everything serially. Before any guard, every suite the guards name runs
unbroken; a red one aborts the run, since every guard on it would pass for
nothing. A guard whose suite that run did not pass (a suite named some way
the scan for quoted `test_*.py` names misses) fails with "suite ... was not
preflighted". A guard called on its own (to re-run one:
`python3 -c 'import sys; sys.path[:0]=["scripts","tests"]; import verify_claims
as v; v.check_keep_guard_is_real()'`) runs its suite unbroken first, on demand.
Run it in the background:

```sh
make verify-claims > /tmp/guards.log 2>&1 &
```

Each guard's line is printed as it finishes; the summary after them is in a
fixed order. The last line must read `N passed, 0 failed`; `0 failed` is what
matters.

`make check` is quick enough for the foreground (about a minute, most of it the
pty suite); run it after every change, and `verify-claims` before a change is
called done.

The guards' revert strings are pinned to the source they break. A change to
`_navigatr_line`, `_agent_line` or `_fit_row` moves them, and a guard that
reports "could not find the code to revert" needs re-pointing: it is not a
broken guard.

To test a config change without touching the real one, write only that file
(`install` would also link the plugin into the real Herdr and reload its
server). `config-uninstall`, `config-status` and `print` take the same variable:

```sh
make config-install HERDR_CONFIG_PATH=/tmp/test.toml
```

---

## Rules for changing this repo

**Never hand-edit `~/.config/herdr/config.toml` for this plugin.** Use
`make install` / `make uninstall`; hand edits produce configs uninstall cannot
clean up (this already happened once).

**A rename has to carry the old id with it.** The plugin has been renamed three
times (`herdr-layers`, `herdr-keybar`, `herdr-chord`, now `managr`), and the id
is what a binding in `config.toml` names and what `bin/managr` asks Herdr for.
The old one has to be *recognised*: `configure.py` keeps the earlier qualified
ids in `LEGACY_ACTION_IDS` (`herdr-chord`, `herdr-keybar`, `herdr-layers`) so an
upgrade **replaces** the old binding instead of adding a second, and uninstall
removes both. The same list stops the plugin asking Herdr for a plugin that does
not exist (the `layers` to `chord` rename left `herdr-layers` in the default and
the plugin could not start), so `test_entrypoint.py` refuses each earlier name.

**A rename is not a find-and-replace.** "chord" is both the old name and the
domain word for a key combination: the overlay's column is `chord`,
`keymap.pretty_chord()` formats a binding, `palette.chord_rgb` is the dimmed
accent. Only the *identity* tokens (`herdr-chord`, `Herdr Chord`,
`herdrchord`) are renamed; `s/chord/managr/g` rewrites the core vocabulary.

**The footer is one line, and it is a ladder.** Its room is the popup's own
width (seventy percent of the terminal) minus the position badge: 49 columns
at an eighty-column terminal, 63 at a hundred. The hints are a ladder, widest
first, and the first rung that fits is shown: a hint cut in half says less than
a complete one. The keys that cannot be guessed come first, because nobody
finds them any other way: `space` folds a row, `x` folds them all, `r`
rearranges, `←→` walk the tree. At 49 columns the footer reads `esc back · space
fold · x all · r move · ←→ walk`. The numbers, `enter` and the movement keys are
already known. A footer that names a
key that does nothing is worse than none: the agents list has no folds and no
rearranging, so it does not offer them.

**The config mutators touch only what they own.** Two things may write
Herdr's `config.toml`. The installer owns its binding: a `[[keys.command]]`
entry found by its `command` value, not by position, so the user's own
commands survive and their order does not matter; it rewrites only the fields
it owns (`key`, `type`, `command`, `description`). The config layer's flags
(`flags.py`) own four named settings (`ui.sound.enabled`, `theme.auto_switch`,
`ui.sidebar_collapsed_mode`, `onboarding`), and write one only when the user
toggles it in the overlay: that one line is replaced, or added to its table
(the table is created when missing), and the result is refused unless it
differs from the original by exactly that. The same rule holds for the
`enabled` line a tool flag writes in the user's `layers.toml`. Neither ever
rewrites a line the user wrote for anything else: these files are hand-edited,
and a toggle that reflowed them would lose comments and order. A binding from an earlier version
(the `type = "popup"` one) is recognised and replaced, so an upgrade does not
leave two bindings for one key.

**Every value written to config stays on one line.** A multi-line array is
unrecoverable: its continuation lines are not `key = value` lines, so a second
install cannot find it and a later uninstall strands the rest.

**Check before writing.** The mutator checks the result and leaves the original
untouched when it fails: a real TOML parse when the interpreter has `tomllib`
(3.11+), and a structural check on every Python. It runs on whatever `python3`
is on PATH (3.9 on macOS), so the guarantee is "the result passes the checks
this interpreter can make", not "the result is valid TOML".

**One merge rule for every user-editable file.** `layers.toml`, `visuals.toml`
and `icons.toml` are merged over the bundled copies by `merge.py`: the user's
value wins for a setting the plugin knows, a named entry the user names has its
fields merged over the bundled entry's, a list the user names replaces the
bundled list, and a name the plugin does not know is dropped with a warning on
stderr naming it and its file. A *name* is free (a layer the user writes gets a
glyph in `icons.toml`) but a *setting* is not: `icon = true` instead of `icons =
true` is reported. A setting ignored in silence looks exactly like one that did
not work. Each warning prints once per key, because the overlay renders on
every keystroke.

**A binding names an action, never a path.** Never point a binding at a path
inside the plugin directory; the binding is a `type = "plugin_action"` entry
that invokes the plugin's own `open` action
([why](docs/design.md#the-binding-and-the-trigger)).

**Items are a flat `[[item]]` table with a `layer =` reference.** TOML's
`[[layer.item]]` nested inside `[[layer]]` is ambiguous once there is more than
one layer.

**`key` in the tree is the overlay's own keyspace, not a Herdr binding.** The
Herdr chord beside it is looked up from the live keymap for reference.
`keep = true` leaves the overlay open after the action; the default closes,
which is right for one-shots and wrong for repeatable verbs.

**An action with no executor is a hint row, not a bug.** Do not add a fake
executor for something Herdr owns. When Herdr grows a method, see
[the action map](docs/design.md#the-action-map).

**Never trust a zero-sized terminal.** `os.get_terminal_size` reports zero rows
on a pty with no window size, and a negative row budget renders an empty
overlay. The fallback in `render._size` (the overlay's size) is load-bearing.

**Every guard must be behavioural.** Break the code and confirm something
fails; do not grep the source for a string.

**No new dependencies.** Stdlib only, Python 3.9+. macOS ships a `python3` with
no `tomllib`, which is why `tomlite.py` exists.

---

## Conventions

- Python 3.9-compatible, stdlib only.
- Comment *why*, not *what*. The constraints above are the "why" that matters;
  cite them by name so the next reader can check them.
- Tests for anything that edits user files, guesses at formats, or claims a
  terminal is a terminal.
- Diagnostics to stderr; the overlay is the only thing that writes to stdout.
- ruff and mypy are optional dev tools, configured in `pyproject.toml` (tool
  config only; the plugin is not a package). `make lint` and `make typecheck`
  skip each one that is not installed. mypy targets 3.10 (it cannot target
  3.9); `make check` on `/usr/bin/python3` is what enforces 3.9. `ruff format`
  is not used: it would rewrite most of the tree and move the revert strings.
