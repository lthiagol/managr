# Lessons: bugs that actually happened

One entry per bug: what broke and how it was caught. The decision each one
shaped is in [design.md](design.md); a lesson with no link is about process.
Where a design was later reversed, the entry is written as history.

Contents: [terminal and rendering](#terminal-and-rendering) ·
[input](#input) · [the overlay and the session](#the-overlay-and-the-session) ·
[the navigatrs](#the-navigatrs) · [layers, custom and the API](#layers-custom-and-the-api) ·
[config, merge and visuals](#config-merge-and-visuals) ·
[tests and guards](#tests-and-guards) · [process](#process)

---

## Terminal and rendering

**Raw mode turns off ONLCR.** `cfmakeraw` clears `OPOST`, so a bare `"\n"`
no longer returns to column 0 and the overlay drew a diagonal staircase. The
fix is an explicit `"\r\n"` (`overlay.NL`), not `tty.setcbreak`, which works
only while Herdr's popup pty happens to leave OPOST on. The pty test asserts
there is no bare newline.

**A zero-sized terminal renders nothing.** The row budget came from the
terminal size; a pty with no window size reports zero rows, the budget went
negative and the popup came up blank. Found by the pty test, not by
inspection. The fallback to 80x24 is load-bearing. [rule](../AGENTS.md#rules-for-changing-this-repo)

**A line as wide as the terminal wraps the cursor.** A line of exactly `cols`
columns leaves the cursor in the last column and the next character wraps, so
every following line lands one column left. Lines are capped at `cols - 1`
columns (`table.visible_width`); tests measure width themselves, not with the
module under test. [design](design.md#the-look-and-the-palette)

**A character is not a column.** A unit guard counted `len()`; a CJK title is
one character and two columns, so the guard under-counted the row it
protected. Widths are counted in columns, as the pty test does.
[design](design.md#how-a-row-is-drawn)

**A frame that fills the screen scrolls by one row.** Every line ends in a
newline, so the last one leaves the cursor on the row after the frame, and
the top border (the breadcrumb) went off the screen. The row budget now counts
the cursor's row, and the test models the scroll: counting bytes would have
called the frame perfect. [design](design.md#scroll-and-filter)

**A colour that is opened has to be closed.** The cursor row of the tree was
drawn in the accent and bold without closing the run, so the markers, glyph and
name of that row all took the accent. Every cell that opens a colour closes it
(`overlay._paint`). [design](design.md#the-look-and-the-palette)

**A band is a background, and a reset closes a background.** The row under
the cursor is on a band of the accent; the reset that closed its first part
also ended the band, after two columns. A band row is one run, closed once at
the end. [design](design.md#in-the-navigatrs)

**The parts painted inside the row break the band.** The kind glyph and the
current-row marker closed their own colour, so the band ended after them, the
rest of the row was drawn on the terminal's background and the cursor row was
invisible: a short stripe of band with the row gone. The cut of a row that does
not fit must not close the run either. [design](design.md#in-the-navigatrs)

**A stray escape in user data swallows the rest of the line.** Cells hold text
from a hand-edited `layers.toml`. An escape that starts no sequence makes the
terminal wait for a final byte, and a vertical tab or form feed moves the
cursor. `table.one_line` removes both.

**A check that looks for text has to look at the text the user sees.** The
breadcrumb's last crumb is highlighted, so escape sequences sit inside the
words. `live_check.py` and `verify_claims.py` strip them before searching, or
a check for "managr › navigation" fails on a correct render.

**A badge that outlives its state lies.** The bottom border said `6/41` while
a value was being typed and no list was on screen: the counters were left over
from the layer before. The input state clears them.
[design](design.md#scroll-and-filter)

**Two halves of one line share one budget.** The input prompt and the buffer
were each truncated to the full width, so the line came out up to `2*width+1`
columns wide and the next line landed mid-row. The prompt gets at most half.

**The columns are measured, not typed in.** Rows put two spaces between the
description and the chord, so the chord started in a different column on every
row. `table.render` measures the columns and drops the optional ones (the note,
then the chord) before it truncates anything.

**A note that outlives its chord is worse than no note.** Between 51 and 57
columns the session layer rendered "Herdr's own keybind panel press this in
herdr" with no chord: an instruction with no key. The window includes the
default (an 80-column terminal gives a 53-column pty), so the note is a
dependent column and goes first. [design](design.md#the-navigatrs)

**A dependent element is dropped, not cut off.** The status was appended to the
composed row, so the truncation cut it first: an agent name of 33 characters
left a row ending in "..." with no status. The row is measured first.
[design](design.md#the-navigatrs)

## Input

**A read can hold several keys, or half of one.** `os.read` returns whatever
is available, so `b"pv"` arrived as one chunk, decoded as one unknown key, and
both keystrokes vanished. `overlay.KeyReader` keeps a pending buffer, decodes
one key at a time with an incremental UTF-8 decoder (a character split across
two reads survives) and waits briefly after a lone ESC.

**A control key interrupts a half-decoded character.** The decoder holds the
bytes of an unfinished character; a control key in the middle has to reset it,
or the next keystroke decodes to garbage and is dropped. An ESC found part-way
through the buffer is a key too.

**A CSI sequence ends on a final byte, not on any byte.** Accepting any byte in
0x40-0x7E ended ESC "[" "x" as one unknown sequence and swallowed the "x". The
final byte has to be one a terminal sends (`overlay.CSI_FINALS`); otherwise the
"[" was typed, and the Escape is given back.

**A signal handler must not block, and must not write.** `tcsetattr(TCSADRAIN)`
waits for output to drain and can block forever on a full pty, so the process
ignored SIGTERM. The handler uses `TCSANOW` and writes nothing (a `write` plus
`flush` blocks the same way); the screen is wiped on the normal exit path. The
pty test fills the queue, never reads, then sends SIGTERM.

**A restore that only writes escape codes is not a restore.** The pty test
asserted `\x1b[0m` in the output, which the `finally` writes whether or not
`tcsetattr` ran, so deleting the restore left every test green. The test now
keeps the *slave* fd open and checks the child's termios (on macOS the master's
does not reliably reflect it).

**A popup has no pane id, so the API cannot test it.** `pane.send_input`
cannot reach a popup, which is why `test_overlay_pty.py` exists.
`scripts/live_check.py` goes further and drives the overlay against the running
Herdr, which is how the `changed: false` gap below was found.

## The overlay and the session

**The overlay's context is a snapshot, and it has to be re-read.** The
workspace, tab and pane are read once, so "split right" after "focus right"
split the pane focused when the overlay opened. They are re-read after every
action, and the re-read is also what tells the overlay that the workspace or
tab moved. [design](design.md#the-overlay-and-its-keyspace)

**A popup is a singleton, and it holds the keyboard where it was opened.**
Switching workspace from the overlay left it open on the old one: the user was
in the new workspace, the keyboard was not, and the plugin could not be opened
again until the overlay was closed by hand. It now closes itself when the
workspace or tab changes. [design](design.md#the-overlay-and-its-keyspace)

**A second popup cannot be opened.** Herdr's popups are a session resource and
the second attempt fails with `ui_busy`; `plugin.pane.open` with the plugin's
own id works, which is how `open` works. Hence the navigatrs are drawn in our
overlay, not by opening herdr-navigator's. [design](design.md#the-overlay-and-its-keyspace)

**A config binding has nowhere to put a title.** `[[keys.command]]` has no
`title` field, so a popup opened by one is called "popup", and the title is the
one thing a plugin cannot set from outside. The only way to name the window is
to open the plugin's own pane. [design](design.md#the-binding-and-the-trigger)

**yazi opened in the plugin's own directory.** `chdir()` moved the process but
left `PWD` at the plugin root the pane runs from, and yazi starts in `$PWD`, not
in `getcwd()`. lazygit reads `getcwd()` and was right all along. The
`tui` entry now sets `PWD` with the directory; the entry test runs the tool
with `PWD` at the plugin root and reads the value the tool sees. [design](design.md#the-tui-entries)

**`prefix+?` collided with Herdr's native help.** An earlier version used
`prefix+?` and moved the native panel to `prefix+shift+?`; on a kitty-protocol
terminal the two bindings are ambiguous. The trigger is `prefix+space` now.
[design](design.md#the-binding-and-the-trigger)

**A socket connection goes stale while the overlay sits idle.** The server
drops it and the next write fails with EPIPE. That is a stale connection, not
a dead server: `HerdrClient.call` reconnects and retries once.

**Herdr says "nothing happened" with `changed: false` and a `reason`.** Methods
do not raise for "there is no pane that way"; they return success with
`reason: "no_neighbor"`. Ignoring it made a no-op look like a successful move.
`actions._describe` turns it into a message and keeps the overlay open; some
methods nest the outcome under `focus` or `swap` and `_result_of` finds it.

**A tab that says it moved and did not.** `move_tab_next` reported "moved" and
the tab stayed: `tab.move` puts the tab *before* the one at the index and counts
the moved tab as still in the list, so "next" needed one more. The old test
checked that the action *said* "moved"; the one that found it models a tab bar
like Herdr's and checks the tab's place. [design](design.md#rearranging)

## The navigatrs

**A row of its own was not a row of its own (history).** The agent was a row
under the pane that hosts it, so the tree said one thing twice and was four
levels deep. `agent.focus` and `pane.focus` land on the same pane, so the agent
was folded into the pane's row. [design](design.md#the-navigatrs)

**The counts come from the lists, not from the server's own counts.**
`tab_count` and `pane_count` are a snapshot of a session that can change
between two of the four list calls; rows drawn and counts must agree.
[design](design.md#what-a-row-says)

**The last child is decided over all the children.** The flag was decided over
the tabs alone, so the last tab and the last loose pane both claimed to end the
branch and the tree drew two "last" branches under one space.
[design](design.md#what-a-row-says)

**"Nothing is dropped" has to be true.** The docstring claimed it, and a tab
whose space closed between the two list calls was dropped.
[design](design.md#what-a-row-says)

**A marker is not decoration, and neither is the kind.** `icons = false` turned
off the glyphs and the arrow marking the current space, tab and pane went with
them; with the glyphs off, the rows were also indistinguishable. The marker now
survives and the kind has a word. [design](design.md#what-a-row-says)

**A tree's alignment is its indentation (history).** The rows were first drawn
by the table renderer: markers in a column, content in a flat wall of labels,
so the tree converged and the eye had to join them. Rows are composed one by
one now. [design](design.md#the-navigatrs)

**A tree's levels need something the eye can see (history).** Space, tab and
pane were three rows in one colour with one shape, and the structure had to be
worked out row by row. The tiers are coloured now.
[design](design.md#in-the-navigatrs)

**A number in front of the label pushes the label out of step (history).** The
number of a space sat at the front of the label, two columns right of the name
of the tab under it, and the names stopped marching with the depth. It has its
own column now. [design](design.md#numbers)

**The status moved twice (history).** It was first put next to the name, which
suited ragged text but left it forty columns from the thing it described at
the right edge; it is now a right-hand column on purpose, so a whole list's
statuses line up. [design](design.md#what-a-row-says)

**Escape has to mean one thing at a time.** In the navigatr `esc` left even
with a filter in force, while everywhere else it cleared the filter first.
[design](design.md#scroll-and-filter)

**A dataclass's fields are in order, and a positional argument is a field.**
`Navigatr([], "herdr unreachable")` set the *cursor* to the message and left
the error empty, so a failed list call looked like an empty session. The error
is a keyword argument and a test says the failure is reported.
[design](design.md#cursor-filter-and-data)

**Session data is not the user's own file, and the label is not the only
channel.** A terminal title can hold an escape sequence. Stripping the label
was not enough: the description, the detail region's path and directory and the
server's messages can all move the cursor, clear the screen or close the band's
colour run. All are stripped, and only they. [design](design.md#what-a-row-says)

**The scroll's budget and the render's budget have to be the same budget.** The
custom layer's own lines (the "left out" line, the error line) were counted by
the render and not by the scroll, so the scroll's clamp was k rows short and the
last k rows could never be shown while the badge said they were there.
[design](design.md#scroll-and-filter)

## Layers, custom and the API

**A parameter the schema does not define is accepted and ignored.** Request
objects allow extra fields, so `pane.close` with `pane` instead of `pane_id`
closes nothing while the overlay says "pane closed". The calls were written
from documentation, so the map is now data and `api_check.py` checks every
method and parameter. [design](design.md#the-action-map)

**A plugin id may hold dots and an action id may not.**
`example.worktree-bootstrap.bootstrap` split at the first dot is plugin
`example`, action `worktree-bootstrap.bootstrap`, and the server answers
`invalid_plugin_action_id`. The live server confirms both halves.
[design](design.md#the-custom-layer)

**An invoke starts the action; it does not run it.** `plugin.action.invoke`
returns `status: "running"` once the process starts, so a `ui_busy` from the
action's own `plugin.pane.open` is not in the answer. An overlay that said "ran"
claimed something it could not know. [design](design.md#the-custom-layer)

**A guard on the sample is not a guard on the pool.** The test that entry keys
avoid the navigation keys looked at the keys *assigned*: with one command the
key was "a", so a pool holding "/" passed, and entry 63 would have owned the
filter's key. The guard is on the pool. [design](design.md#the-custom-layer)

**A key that cannot be pressed is a promise the plugin cannot keep.** The root
listed the navigatr under whatever `navigatr_key` said; a two-character key was
an entry nobody could reach, and pressing "j" answered "no binding for 'j'". A
malformed key is now refused and not listed, like a shadowed one.
[design](design.md#the-overlay-and-its-keyspace)

**The CLI and the socket disagree on action ids.** `herdr plugin action
invoke` wants the *bare* id with `--plugin`; the socket accepts the qualified
`plugin.action` form, and the config binding uses it. Do not assume one
convention.

**`keep = true` in the tree is what keeps a repeatable verb open.** The
overlay closes unless `outcome.keep_open` or `item.keep` says otherwise. The
executors returned `keep_open=True` and the tree's `keep` was ignored, so the
navigation layer closed on the first focus move.

**Items that name a layer nobody declared are unreachable.** The root lists a
layer by its key, so items for an undeclared layer load into one nothing can
reach. The tree says so on stderr: silence looks like lost work.

## Config, merge and visuals

**Markers that wrap too much delete the user's data.** An early `configure.py`
put its marker block after `[ui]`, enclosing the user's own
`sidebar_collapsed_mode` and `status_indicators`, and uninstall deleted them.
The block now holds only lines we added, the mutator rewrites only the fields it
wrote, and old markers are still removed (`LEGACY_MARKERS`).

**Be suspicious of a heuristic that rejects valid input.**
`_looks_like_binding` required a known special key and silently dropped the
navigate-mode plain letters (`navigate_pane_up = "k"`).

**Blocks before the first table header have no header.** The mutator crashed
on `block["header"].strip()` for the preamble above the first `[table]`.
Flatten through a helper that skips `None`.

**A stripped line that is not written is not removed.** The first legacy-help
cleanup stripped the line in memory, took the "binding already correct" early
return, and never wrote the file, while the message said it had. An early
return has to account for every pending change.

**A setting of the wrong type is ignored with a word, not used.** `agents_key
= 5` killed the popup with a traceback: the key was measured with `len()` and
compared with a set, and neither takes an integer. The merge now says what it
expected and what it got, and the bundled value stands.

**A setting that is ignored must say so.** `icon = true` is not `icons = true`;
the misspelt key was merged and never read, so the user saw no change and no
word why. An unknown key is dropped with a stderr warning naming the key and
the file.

**A default that is written out twice is written out wrong eventually.** The
bundled `visuals.toml` duplicated `DEFAULT_SETTINGS`, so removing it from the
merge loop left every test green. Defaults are read from the file and a test
says every key survives the merge. [design](design.md#the-look-and-the-palette)

**A refused candidate does not end the chain.** The accent is a list of
candidates and an unreadable one was refused with a `break`, so a readable
candidate after it was never tried: a user with an unreadable
`theme.custom.accent` and dracula got the built-in cyan, not dracula's purple.
[design](design.md#the-look-and-the-palette)

**Verify claims against the machine, not the README.** The prior-art plugin's
README said 52 actions; `--default-config` on Herdr 0.7.5 gave 39, and our notes
34 of 52 executable. Neither was re-measured and they count different things,
so re-run before quoting either. Likewise the dracula accent: we had its *pink*,
Herdr's own rendering says *purple*. [design](design.md#the-look-and-the-palette)

## Tests and guards

**A grep-based check is a fake guard.** The audit script looked for a string in
the source; with the fix reverted and the old string left in a comment it still
printed PASS. Every guard is behavioural: break the code and confirm something
fails. `make verify-claims` does that. (The audit script is gone: it checked a
list of past review findings, which cannot notice a new bug.)

**A guard whose sample cannot fail is not a guard.** The chord-alignment test
compared every line holding a chord, but the test keymap bound one action, so
the assertion held for any layout and the ragged one it was written for passed.
A guard needs a sample big enough to mean something, checked by breaking the
code.

**A copied test tree still imports the original source.** A test computes
`ROOT` from its own `__file__`, so a copy run from a scratch directory still
exercises the original `src/`. A script that copies the tree to break something
must run the copy *from* the copy.

**A stale `.pyc` can hide a revert.** A copied tree keeps its compiled caches,
and Python reuses a `.pyc` whose recorded timestamp and size still match, so a
same-length revert applied and restored in one second is never compiled and
the suite passes for the wrong reason. The scratch copy leaves `__pycache__`
out.

## Process

**A short-lived process is not seen by polling `ps`.** A process that lives
about 40 ms was missed on every poll, and "the server never runs it" was wrong.
Verify with an observable side effect, or not at all.
