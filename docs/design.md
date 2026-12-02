# Design: what we decided, and why

Each decision is stated once, with its reason. The bugs that shaped a decision
are in [lessons.md](lessons.md), the open questions in
[roadmap.md](roadmap.md), the contributor rules in [AGENTS.md](../AGENTS.md).

Contents: [the overlay and its keyspace](#the-overlay-and-its-keyspace) ·
[scroll and filter](#scroll-and-filter) ·
[the root's context line](#the-roots-context-line) · [the navigatrs](#the-navigatrs) ·
[folds](#folds) · [rearranging](#rearranging) ·
[the config layer](#the-config-layer) · [the custom section](#the-custom-layer) · [the action map](#the-action-map) ·
[the look and the palette](#the-look-and-the-palette) ·
[the binding and the trigger](#the-binding-and-the-trigger) ·
[the TUI entries](#the-tui-entries)

---

## The overlay and its keyspace

- **A popup, not a bottom split.** A popup is session-modal and simple; a
  split keeps the layout visible but reflows every pane in the tab twice, on
  open and on close. `placement` in the manifest is where a split would go.
- **The overlay owns a private keyspace.** A popup takes every keystroke, so
  keys inside it never reach Herdr's prefix handler and cannot shadow a
  binding. That is the difference from which-key.nvim, which intercepts the
  *real* keymap and must never shadow anything.
- **Actions are executed, not simulated.** `pane.send_keys` writes into a
  pane's PTY, downstream of Herdr's key handling, so a plugin cannot fake a
  prefix press; the plugin calls the socket API instead.
- **The tree is ours.** Herdr's keyspace is flat (`prefix` plus one chord);
  ours is shaped the way the work reads, with the Herdr chord shown beside
  each action so the user learns the real binding.
- **Beside Herdr's native help, and beside `cowboyvang/herdr-which-key`.** The
  native panel answers "what is bound", this answers "what do I want to do";
  which-key is the right drill-down of Herdr's *own* bindings, this is a task
  tree that executes over the socket. The plugin never touches the native
  keymap.
- **Colour works.** A popup is a real terminal (Herdr's status area strips
  ANSI, so a status-bar hint could never be coloured).
- **The overlay re-reads its context after every action, and closes when the
  workspace or the tab changed.** The workspace, tab and pane it was opened on
  are a snapshot, so an action must name the *current* ones. A popup is a
  session singleton that holds the keyboard *wherever it was opened*: an
  overlay left on the old workspace strands the keyboard there and the plugin
  cannot be opened again. Moving focus between panes does not close it (that
  is what the navigation layer is for), and neither does a failed action. The
  root's read is the same check, so a move that no action checked (an action
  that raised after it moved the workspace, a jump that errored after the
  server applied it) closes the overlay when the root is shown again.
- **The navigatrs are drawn in our own overlay, never in another plugin's
  popup.** A second popup fails with `ui_busy`. We borrow herdr-navigator's
  vocabulary (tree markers, agent status glyphs, in `icons.toml`), not its
  popup.
- **The root is three sections: `layers`, `go to`, `tools`.** A key that does
  something and is nowhere on the screen cannot be found, so the root lists
  the navigatrs (under `go to`, the places navigatr titled `places`, and the
  agents list) and the TUI entries (under `tools`). The navigatrs' keys
  (`navigatr_key`, `agents_key` in `layers.toml`, like `reference_key`) and
  the TUI entries' keys can be moved by the user. A section with nothing in
  it (after the filter, or with no TUI entries) is not drawn.
- **The reference view is not a row of the root.** Its key is named in the
  footer instead, and the body is what the user goes to or runs. The key is
  read at the root only, so the footer names it only there, and not while the
  filter is being typed (then `?` is a letter of the query).
- **The footer names only the keys that work on the screen it is drawn on.**
  A layer that binds `l` resizes with it, so the footer of a layer never
  names the tools' keys. A layer that binds `/` keeps it, so there the footer
  does not name `/filter` either. The input state says what Enter and Escape
  do, since the other keys are typed into the value.
- **A layer's hint is a column, shortened by whole phrases.** The hint is the
  second column of the root's rows, all starting in one column. A hint that
  does not fit is cut at a comma (or at ` and `), never mid-phrase and never
  with an ellipsis, and a hint whose first phrase does not fit is dropped.
  When a root row is too narrow, the hint goes first, then the glyph, and the
  label is cut last: the label is what the row is for.
- **A key that cannot be pressed is not listed.** The keyspace is single
  characters (`handle()` compares the typed character), so a two-character
  key is refused with a word on stderr, once (the tree is built once per
  popup, and the popup is opened over and over). So is a key a layer already
  took: the layer's own binding wins, like the filter's key, and the root
  does not list an entry that would promise it. The reference key follows
  the same rule.

## Scroll and filter

- **The window scrolls.** Arrows move one row; `pgup`/`pgdn` and
  `ctrl+d`/`ctrl+u` move half a page. `j` and `k` are *not* scroll keys: they
  are actions in the panes and navigation layers. `ctrl+u` is not in the
  decoder's control-key table, so the overlay recognises it instead of
  changing the decoding. The same keys scroll while the filter is open: a
  filter that matches thirty rows is still thirty rows.
- **Rows can be filtered.** `/` opens the filter; the query narrows rows as
  it is typed, against the description, the key, the chord and the hint. A
  tool's cell is shown when one of its keys or its name matches. `enter` keeps
  it, `esc` clears it. The filter only hides rows, the keys still run. A
  group heading goes when its group has nothing left, and is shown once per
  group, not once per row.
- **Escape undoes the filter first**, in the layers and in the navigatrs. A
  filter in force is the last thing the user asked for: `esc` clears it and
  stays, a second `esc` goes up a level, a third closes at the root. The
  footer says which one `esc` does now ("esc close" or "esc clear filter").
- **The row budget comes from the chrome**, not a magic constant: the
  frame's two borders, the hint, the filter line and the message. It counts
  the row the cursor ends on too (every line ends with a newline), so a frame
  that fills the screen does not scroll by one. The render and the scroll
  share one budget, including the custom layer's own lines.
- **The bottom border shows the position** (`12/44`) while the list is longer
  than the window, and nothing when everything fits or while a value is
  being typed (no list is on screen then).

## The root's context line

- **The root's first row says where the focus is.** `workspace › tab › pane`
  of the pane that has the focus when the root is read, so a user who opened
  the overlay in a pane they did not look at can see which one the root is
  about. It is the first row, above the sections, with a blank line under it.
- **The same row says what the agents are doing**, at its right-hand end: one
  glyph, count and word for each category that has an agent, in attention
  order (blocked, working, done, idle, unknown), only the non-zero ones. No
  agents means no counts at all, not a "0".
- **The row gives up parts whole, from the right, as it narrows**: the counts'
  words first (the glyph and the number stay), then the counts, then the pane,
  then the tab. A name is never cut to make a part fit. The counts stay
  right-aligned against the frame, one indent short of it. When even the
  workspace name alone does not fit the frame, the whole line goes, with the
  blank line under it: the root starts with its first section, as it does
  without a session. The frame never cuts the line.
- **The go-to rows carry their summaries**, in the column a hint would take:
  `places` says how many spaces, tabs and panes the tree holds (a zero is said),
  and `agents` the attention counts. They are the navigatrs' own numbers, so a
  row says what the navigatr shows when it is opened.
- **It is read once each time the root is shown**: when the overlay opens, and
  on every return to the root (`esc` out of a navigatr or a layer, or an action
  that leaves the overlay on the root). A render never reads it, for the reason
  the navigatrs give: a render is every keystroke. A read takes the focus (the
  `pane.current` call the overlay makes after an action) and the session, which
  is one `session.snapshot` call: the spaces, tabs, panes and agents at one
  moment, so the four lists within one view come from one moment. The root
  and the navigatr it opens each read again when shown, so the session can
  change between them. A server
  that predates the method gets the four list calls instead, and the same rows
  (`navigatr._read_lists`). The read is also the check an action makes: a
  workspace or tab that moved since the last check closes the overlay, and the
  root draws no line. A workspace or tab the open could not name is adopted by
  the first read instead, since there is nothing to compare it with.
- **The place is the focus at the last read.** The root is not re-read while it
  is open, so a focus move shows when the root is next shown. A move made in a
  navigation layer shows when `esc` returns to the root, because that read
  takes the focus again.
- **A session that cannot be read leaves the root as it was.** No context line,
  and go-to rows with no summary. No error text on the root: the root still
  works, and the navigatrs say what went wrong when they are opened.
- **The filter does not match the context line.** It is not a row, so it is
  not in the list the filter narrows, and it stays while the filter is typed.
- **Session data is not the user's own file**, so its labels are stripped of
  escape sequences the way the navigatrs strip theirs.

## The navigatrs

`j` at the root opens the **places navigatr** (spaces, tabs and panes as a
tree); `a` opens the **agents navigatr** (every agent in one flat list). `esc`
goes back to the root layer and the overlay stays open. There are two because
"where am I" and "what needs me" are different questions.

### Shape

- **A mode, not a layer.** A layer maps keys to actions; a navigatr is a list
  of destinations. So it has its own keys (`enter` jumps, `j`/`k` and the
  arrows move, `/` filters), its own footer and its own cursor. The two share
  all of it, and the footer says which keys move the cursor because the
  footer is the only place the user can read what keys do.
- **The panel is the window.** The frame is drawn to the popup's full
  height, so the keys are at the bottom of the *window*, where users look. The
  space between the list and the keys is the detail region: the path of the
  row under the cursor (space, tab and the row's own name, in full, because
  the row is cut to fit) and its directory. The header carries the count on
  the right (spaces and panes; agents and how many are blocked).
- **The shape follows Herdr's own navigation surface**: count in the header,
  status in a column, a band under the selection, path and directory under
  the list, the agent folded into the pane's row. It is the same answer to the
  same question.
- **The agent is folded into the pane that hosts it.** `agent.focus` and
  `pane.focus` land on the same pane, so an agent row was a second name for
  one destination. The tree is three levels deep and there are three kinds
  of row, not four; the pane row carries the agent's name as its description
  and its status as its status.
- **Only a place is a stop.** Every `enter` ends on a pane: a space or a tab
  goes to one of its panes, which has a row of its own. So `j`/`k` stop on
  the panes, and on a space or a tab only when it is folded (or empty): then
  it is the only way in, and `enter` focuses it. An open space or tab is a
  heading the cursor passes over; a number, a fold or the end of the
  rearranging that leaves the cursor on one moves it on to the first pane
  under it. While rearranging every row is a stop (a tab is picked up, a
  space is put down on). The cursor opens on the current pane.
- **The cursor is the band, and nothing else.** There is no `>` in front of
  the row: the band is the stronger signal, and the column was two of a
  narrow row's characters. The agents list is drawn the same way.
- **A lone tab is not drawn.** A tab that is its space's only child says
  nothing its space does not (it is usually named `1`), so its panes are
  drawn one level up. It is drawn while rearranging, where a tab is a drop
  target, and when it has no pane, because then it is the only row naming
  that place.
- **A tab with one pane is drawn as its pane.** Both rows went to the same
  place. The pane takes the tab's depth and both names (`logs · tail`). Like
  the lone tab, it is drawn while rearranging.
- **Rows are composed, not measured into columns.** In a tree the
  indentation *is* the alignment: two columns a level, the fold marker of a
  space or a tab in front of the name, two blanks in front of a pane's. The
  aligned table renderer stays for the layers, where the columns should line
  up.
- **No branch connectors.** `├─`/`└─` were a third of a narrow row and said
  what the indentation already says at three levels. There is no kind glyph
  either: the depth, the fold marker and the colour of the name say what a
  row is.
- **The two navigatrs have two row shapes.** The agents list has no markers
  and no indentation. They share the cursor marker, the number, the band, the
  anti-wrap rule and the truncation helper.
- **The state outlasts the tail of a title.** A row is measured first. A
  long title is cut down to 16 columns (`TREE_LABEL_FLOOR`) before anything
  on the right is given up, because the state is what the row is for. Past
  that the state word goes first, then the agent, then the glyph. The number
  is not one of them (it has its own column).

### How a row is drawn

- **`overlay._fit_row`** decides what fits. A row is a list of *parts*, each
  with a priority (what is given up first), a place (before the label, after
  it, or at the right-hand end) and a colour.
- **`overlay._navigatr_line`** composes a row of the places tree: "you are
  here", the cursor, the number, the indentation, the fold marker and the
  name, and on the right the tally of a space (or folded tab) or the agent
  and state of a pane, right-aligned one column short of the frame.
- **`overlay._agent_line`** composes a row of the agents list: the status
  word in a column, the location at the right.
- **`table.visible_width`** is the only way to measure anything. A CJK title
  is one character and two columns.

### What a row says

- **A row says what needs the user.** A space counts its agents by state,
  the urgent first (`◉1 ◐2`), so a folded space still says whether something
  in it is blocked. A folded tab does the same; an open one says nothing,
  because its panes do. A pane names its agent and its state. The counts of
  tabs, panes and agents are in the detail region, with the cursor on the
  space or the tab. They are computed from the four lists the plugin already
  has, not from Herdr's `tab_count` and `pane_count`: rows and counts must
  agree. The lists come from one `session.snapshot` read, so a session that
  changes between two reads cannot split them; on a server that predates the
  method they are four calls, and the session can change between those.
- **The two navigatrs can disagree about the number of agents.** The tree
  folds in the agent a *pane* reports when `agent.list` lacks it, so a space
  can say "1 agent" while the agents list shows none. Within one view the
  four lists come from one moment, so that gap is the server's own
  disagreement. Across views it can also be a change: each navigatr reads
  again when it is opened, so the session can change between `j` and `a`.
  On the fallback path the calls within one view are two round trips apart,
  so a change can land between them. That is the right way round: a place
  the user cannot go is worse than a count one too high.
- **A pane belongs to the tab it names**, wherever that tab lives. A pane
  whose space and tab disagree is drawn under the tab's space, once, and
  counted there.
- **Nothing is dropped.** A tab closed between two calls leaves a loose
  pane, shown under its space; a space closed between two calls leaves a tab
  with no space, shown at the top. A row that is not shown is a place the
  user cannot go. The children of a space are its tabs *and* its loose panes
  together, so exactly one is the last child.
- **"You are here" is a colour, not a glyph.** The current space, tab and
  pane are all current; the deepest one that is drawn (the pane when its
  space is open, the space when it is folded) has its name in the accent,
  bold and underlined. The underline is what sets a current space apart from
  the other spaces, which are in the accent already. On the band every name
  is in the band's text colour: there the band says it. The focused agent in
  the agents list is drawn the same way.
- **The state is a glyph and a word.** The glyph alone needs the vocabulary;
  the word alone needs the eye to read seven characters per row. The word is
  padded, so the glyphs and the words of a list are columns, and the agent's
  name is right-aligned against them. A row whose status has no glyph keeps
  its word.
- **A row with nothing under it has no fold marker.** A marker would promise
  rows that are not there.
- **Session data is not the user's own file.** Terminal titles are socket
  data and can hold escape sequences. They are stripped from every channel
  they reach the terminal by (the label, the description, the path in the
  detail region, the directory, the server's error and message), and only from
  those, because the overlay's own colours are applied after.

### The agents list

- **Sorted by attention**: blocked, working, done, idle, unknown (the order of
  `navigatr.STATUS_CATEGORIES`, not an accident of how they are written).
  Within a level: the space's label, the tab's label, the agent's name, so
  the list does not shuffle between renders.
- **It marks the focused agent**, the way the tree marks the row the session
  is on: its name underlined in the accent.
- **It has its own footer.** A flat list has no spaces to fold and nothing to
  rearrange, so it does not offer those keys.

### Numbers

`1`–`9` aim at the Nth space (agents, in the agents list).

- **A number moves the cursor; it does not jump.** The user sees where they
  point before `enter` commits, and it cannot land on the wrong space.
- **Only spaces are numbered** in the tree (a number on every row is noise).
  In the agents list every row is an agent, so every row is.
- **The number has a column of its own**, two columns wide, in front of the
  indentation and present whether or not the row has a number. The numbers
  line up and the names march with the depth. In the agents list the slot
  keeps the status column from shifting after the ninth agent. The number is
  never given up: it is the row's identity and the footer promises it.
- **Numbers follow the filter**: the visible spaces renumber from 1, so a
  number never points at a hidden space.
- **A digit typed while the filter is open is query text.** The filter has
  the keyboard first.
- **Past nine, only the first nine are numbered.** There is no tenth key.
- **The footer mentions numbers only when they fit.** It shares its room with
  the position badge and is told the room it really gets; a hint ending in
  "..." tells less than none.

### Cursor, filter and data

- **The cursor is clamped every time the rows are asked for.** A filter can
  shrink the list under it.
- **The filter keeps the structure.** A space or tab row is shown when a row
  under it survived: a tree without its headings is a list, and the agents
  navigatr is the list. The cursor goes to what *matched*.
- **The data is fetched when the navigatr is opened, not on every render**, so
  a keystroke costs no round trip. Re-entering fetches again. The fetch is one
  `session.snapshot` call; a server without it gets `workspace.list`,
  `tab.list`, `pane.list` and `agent.list`.
- **The jump is a socket call on the row under the cursor.** Parameter names
  were read off the live server: `workspace.focus` takes `workspace_id`,
  `tab.focus` `tab_id`, `pane.focus` `pane_id`, `agent.focus` `target` (the
  agent's pane). A wrong name is rejected with `missing field`.
- **A list call can fail** (socket gone, server busy). The navigatr says so
  and stays usable, because the user must still be able to leave.

## Folds

`space` folds or opens the space or tab under the cursor (on a pane, the one
it is in). `x` folds every space; when they are all folded it opens every
space and every tab. `←`/`h` folds what the row under the cursor is in (a
pane's tab or space, a folded tab's space) and the cursor goes to it; `→`/`l`
opens a folded row and the cursor goes to its first pane. A folded row has a
`▸`, an open one a `▾`.

- **The navigatr opens with everything open**, with the cursor on the current
  pane. Every space says what needs the user on its own row, so the whole
  tree is worth seeing at once; `x` turns it into a list of spaces.
- **`x` is one key, not two.** "Fold all" and "open all" are the same gesture
  from the two ends; which one it does is decided by whether anything is
  open, so pressing it twice always shows everything.
- **The fold state lives on the overlay, keyed by kind and id**, not in the
  rows: rows are rebuilt on every open and a fold kept in one would be
  forgotten. It outlives the navigatr, not the overlay (a new session wants a
  new view).
- **A fold is a lens, not a drop.** `build()` keeps "nothing is dropped"; the
  folded row stays, the numbers still reach it, its rows are one key away.
  The fold, and the hiding of a lone tab, belong in the view
  (`overlay._folded_rows`), not in `build()`.
- **A filter suspends the folds**, because a place the filter cannot reach is
  a place the user cannot go. Folding while a filter is in force is refused,
  not swallowed. The folds come back when the filter is cleared.
- **The cursor follows the fold.** It goes back to the row it was on, or to
  the nearest row above it that is still drawn: the space or tab that hid it.
- **The footer is a ladder** (see the rule in [AGENTS.md](../AGENTS.md)); the
  fold keys and `r` come first because nobody finds them any other way.

## Rearranging

`r` starts it; `enter` picks the tab or pane under the cursor up and `enter`
again puts it down on the row under the cursor; `esc` leaves.

- **Tab rows are targets**: a pane is dropped into a tab, and a tab takes
  another tab's place. A lone tab is drawn while rearranging for that reason.
- **A tab stays in its space.** `tab.move` takes an `insert_index` and
  nothing else, counted inside the tab's own space (the `tab.moved` event
  carries "the updated ordered `tabs` list for that workspace"). There is no
  call across spaces, so the plugin refuses and says why. Emulating it is an
  open question, see [roadmap.md](roadmap.md).
- **The index is not the target's index.** `tab.move` puts the tab *before*
  the tab at that index and counts the moved tab as still in the list, so the
  index is the target's own, or one more when the moved tab is in front of
  it. Measured on a live server: in a four-tab space `insert_index = 3`
  puts a tab third, and the number of tabs puts one last.
- **A pane goes anywhere.** `pane.move` takes an existing tab (with the split
  the user chose, `d` toggles it), a new tab in a space, or a new space. The
  process survives a workspace crossing (Herdr gives the pane a new public id).
  A pane dropped on a space gets a tab of its own; on a tab it becomes a
  split.
- **Herdr's refusals are shown.** A pane already in the target tab, or a zoomed
  tab, returns `changed: false` with a reason, and the overlay shows the
  reason: a silent no-op is a failure.
- **The tree is fetched again after a move, and the context is re-read**: a
  pane that moved is not where it was, and the overlay closes if its space or
  tab is gone, like after any action.

## The config layer

`c` at the root opens it (layer id `config`; it was `custom`, and a user's
`[[layer]]` or `[[item]]` naming `custom` is read as `config` with a warning,
so an override is not lost). Three sections: **tools**, **herdr**, **custom**.
No editor: every row in the first two is an on/off flag, toggled in place
(`keep` semantics; the row's chord column is its state).

- **tools** writes `enabled = false|true` on the tool's `[[tui]]` entry in the
  user's `layers.toml` (`$HERDR_PLUGIN_CONFIG_DIR`), found by `name` (or `key`
  for an unnamed entry), or appends `[[tui]] name = ... enabled = ...`, which
  the merge lays over the bundled entry. `enabled` is a known `[[tui]]` field
  (default true); off skips the entry before its keys are claimed, so neither
  key is listed. The tree is built again after the write, so the root changes
  at once.
- **herdr** writes one of four keys in Herdr's `config.toml`:
  `ui.sound.enabled`, `theme.auto_switch`, `ui.sidebar_collapsed_mode`
  (`hidden`/`compact`, the only two values 0.9.5 accepts) and top-level
  `onboarding`, then calls `server.reload_config`. A status other than
  `applied`, or a failed call, is shown with the diagnostics. Absent keys show
  the assumed Herdr defaults: sound on, auto_switch off, compact, onboarding on.
- **One line, checked.** `flags.py` edits only the key's line within its own
  table, adds it after the table's last key (after a multi-line value), or adds
  the table after its parent (or at the end). The result must pass
  `toml_problems` (tomllib where present, plus `tomlite.check_strict`; the
  installer shares it), read back the intended value, and differ from the
  original only by that line (or the few lines of a new table). Otherwise the
  file is left as it was. Why: these are files the user edits by hand, and a
  toggle that rewrote them would lose comments and ordering.
- **Keys:** Herdr's flags are fixed uppercase (`S T B O`); a tool keeps its
  root key when free, else takes the next free one; the custom entries take
  what is left.

## The custom layer

The custom section of the config layer. Its rows are not in `layers.toml`:
they are the user's `[[keys.command]]` entries and every installed plugin's
actions.

- **Rows are fetched when the layer is opened, not on every render**
  (`plugin.action.list`, `plugin.list` for which plugins are enabled).
  Re-entering fetches again.
- **The entries have a key space of their own**: one character each, never the
  filter's `/` or the reference view's `?`. Scroll, filter, frame and
  position badge are unchanged.
- **The pool of keys is finite, and the layer says so.** It is every
  printable character except space, apostrophe, `/` and `?`: 93. Entries past
  the end are listed (the filter finds them) but have no key, and the layer
  counts them: a row that looks runnable and is not is worse than no row.
- **A qualified plugin action id is split at the right dot.** A plugin id may
  hold dots (`normalize_identifier`) and an action id may not
  (`normalize_local_identifier`; the server answers `invalid_plugin_action_id`),
  so `example.worktree-bootstrap.bootstrap` is plugin
  `example.worktree-bootstrap`, action `bootstrap`. The whole id is matched
  against the installed plugins' qualified ids first, as Herdr's own keybind
  path does; the last dot is the fallback. Rows from `plugin.action.list`
  already carry the bare id and a plugin id.
- **A plugin action is started, not awaited.** `plugin.action.invoke`
  returns when the action's process starts (`status: "running"`; the outcome
  is in `plugin.log.list`), so the overlay says *started*. An action that
  opens a popup of its own gets `ui_busy` inside its own process while the
  invoke succeeds; there is no special case for it, because the invoke cannot
  answer it.
- **A `type = "shell"` command runs detached**, as Herdr runs it: through
  `/bin/sh -lc`, from the focused pane's directory. The overlay sets the six
  variables Herdr documents (`HERDR_SOCKET_PATH`, `HERDR_BIN_PATH`,
  `HERDR_ACTIVE_WORKSPACE_ID`, `HERDR_ACTIVE_TAB_ID`, `HERDR_ACTIVE_PANE_ID`,
  `HERDR_ACTIVE_PANE_CWD`) rather than inheriting them: the overlay is the
  server's child, not the user's shell.
- **`popup` and `pane` commands are not attempted.** The overlay *is* the
  popup (a second fails with `ui_busy`) and no socket method opens a pane and
  runs a command in it. The row names the key to press in Herdr instead.
- **Nothing is dropped in silence.** A disabled plugin's action, one for
  another platform, an empty layer and entries without a key are all said on
  screen.

## The action map

- **Some actions have no socket method, and the overlay says so.** `help`,
  `settings`, `goto`, `toggle_sidebar`, `detach`, `copy_mode`, `resize_mode`
  and `open_notification_target` are Herdr-owned UI surfaces. They are
  **hint rows** (the chord to press, in Herdr), in `actions.UNREACHABLE`;
  `make explain` prints the live mapping. When Herdr grows a method, remove the
  entry and add an executor in the same change.
- **The API moved under us: do not trust an action list that predates 0.9.**
  On 0.9.5 `pane.copy_motion`, `pane.copy_search`, `pane.selection.read`,
  `pane.edit_scrollback` and `pane.clear` exist. The copy ones are
  *primitives* (they move a cursor and read a selection; none enters the
  mode), so the `copy_mode` hint row stays, with the reasons beside it.
- **The action map is data.** Every action is a `Call` (a socket method and
  its parameters) and the executor is a thin wrapper, so a tool can ask "what
  would this do?" without doing it. Herdr does not forbid extra request
  fields, so a call with a wrong parameter name is accepted and ignored.
- **Two flags per action**: *destructive* (creates or closes something; the
  probe never runs one) and *safe* (only moves focus or reads; the probe runs
  these for real). Anything neither is left alone: if unsure, treat it as
  destructive.
- **`scripts/api_check.py` checks the map against the server's schema**,
  nested objects included (a bad field of `pane.move`'s destination is
  reported as one). It also searches the schema for each hint row, so "there
  is no socket method" is a measurement. It never closes, creates, splits or
  starts anything, and puts the focus back.
- **The 0.9.5 schema is recorded** in `src/managr/data/api-schema.json`, so
  `tests/test_api_check.py` runs the schema half with no server.

## The look and the palette

- **The accent is the user's own.** The chain is: the plugin's `accent`
  setting, Herdr's `theme.custom.accent`, `ui.accent`, the plugin's `theme`
  setting, Herdr's `theme.name`. The rest of the palette derives from it
  (chords a dimmed variant, hints a muted one), so the overlay reads as one
  hue.
- **A refused candidate does not end the chain.** An unreadable accent is
  skipped (reported once on stderr) because a readable one later is better
  than the built-in.
- **The background is unknown, so the accent is checked.** No plugin can ask
  what the popup is drawn over. An accent that fails 4.5:1 against *both* a
  dark and a light background is refused; one that works on either is used.
- **The palette is the theme's.** Herdr's `[theme.custom]` holds the accent,
  green, red, yellow, panel background and selection background, and the
  plugin reads all of them. The rest comes from the palette of the running
  theme, which the plugin ships because Herdr's themes are compiled into its
  binary. The copies can drift, so `[theme.custom]` wins over them and the
  plugin's `visuals.toml` wins over both. Dracula's accent is its **purple**
  `#bd93f8` (measured out of Herdr's own rendering), not its pink.
- **The settings are the user's.** `visuals.toml` (accent, icons, frame,
  theme) and `icons.toml` (glyphs) merge over the bundled copies by the merge
  rule. The defaults are read from the bundled `visuals.toml`, not written
  out again in code, so the two cannot drift.
- **The frame is drawn inside the anti-wrap budget.** The box, the
  breadcrumb in the top border and the hints in the bottom border are part of
  the line, so content gets two columns less and the right border is in one
  column on every row. The frame never pads a line that is too wide: that
  would hide the bug the anti-wrap guard exists to catch.
- **The top border names only the path below the root**: `panes`, or
  `custom › panes` for a deeper stack, the last crumb in the accent. The root's
  border is a plain rule. Herdr's popup frame already says "Managr", so saying
  it again is noise.
- **The glyphs are Nerd Font v3 icons**, one per layer and per reference
  group, one column wide (`table.char_width` counts the private use area as
  one: a terminal that cannot draw the glyph shows a box, also one column).
  `icons = false` turns them off.
- **Every colour the overlay opens is closed, in one place**
  (`overlay._paint`). The one exception is a band row (below).
- **The cursor is hidden while a list is drawn**, shown in the input state and
  the filter, and put at the end of what the user is typing. Otherwise it is
  parked on the row after the frame, where it reads as a leftover.

### In the navigatrs

The navigatrs are the one place with colour other than the accent hue.

- **Colour says urgency.** The status is coloured by severity in the theme's
  own colours: blocked in the error colour, working in the theme's yellow (as
  Herdr's sidebar draws a busy agent), done in the ok colour, the quiet ones
  muted. A space's tally is in the same colours. The rest of the row is quiet
  so the status stands out: the agent's name, the fold markers and the
  location muted (the location a step brighter: a place is worth more than a
  count), numbers in the dimmed accent.
- **The three tiers are told apart by colour.** Space in the accent (the
  section title), tab muted (the group heading), pane plain (the item the user
  jumps to). Markers and indentation alone made a wall of labels.
- **The selected row is on a band.** The row under the cursor is drawn on a
  band of the accent, the full panel width, with its text in the panel's
  background colour (light text on a light band cannot be read). A background
  is a stronger signal than a colour.
- **A band row is one run.** The reset that closes a colour closes the
  background too, so no part of a band row closes its colour: the band is
  closed once, at the end of the row. That includes the cut of a row that does
  not fit, and the parts painted inside the row (the fold marker, the state
  in front of an agent's name).

## The binding and the trigger

- **The binding invokes the plugin's own `open` action.** It is a
  `type = "plugin_action"` entry. A `[[keys.command]]` popup has no title field
  (Herdr calls it "popup"), and a `type = "popup"` binding is launched by the
  server with no `HERDR_PLUGIN_*` environment, so it cannot name a path in
  the plugin directory (a GitHub-installed plugin lives under a
  content-hashed path that moves on every update) and needs a generated
  launcher. A plugin action runs under the plugin runtime, in the plugin root,
  and opens the plugin's own pane, which has a title and needs no launcher.
- **The popup's title and size are in the manifest** (`title = "Managr"`,
  `width`/`height` of 70%), where Herdr reads them. A config binding cannot
  set a title.
- **The cost is accepted.** A popup binding once opened the popup in one
  process and a failure showed in the popup; going through the plugin puts a
  failure to open in the plugin log. It takes another modal to be open to fail,
  and the title is worth it. The `open` action is also the route for anyone who
  would rather have no custom-command binding at all (`make open`).
- **The trigger is `prefix+space`, a layout decision.** Herdr matches a binding
  against the *character*. On a "/?" layout `prefix+?` means shift+slash, and
  on a kitty-protocol terminal that keystroke also matches `prefix+shift+?`,
  so the two bindings are ambiguous (Herdr's `key_parts_match_combo` accepts
  the shifted codepoint against either modifier set). `prefix+space` needs no
  shift, is the same on every layout and leaves the native help on `prefix+?`.
- **One directory, one install, nothing shared.** The plugin was two
  plugins until the ambient status-bar hint was dropped; the popup holds
  everything the bar held. A Herdr plugin is a self-contained directory with
  its manifest at its root, and sharing code would make one plugin depend on
  another, which a manifest cannot express: so `keymap.py`, `tomlite.py` and
  `merge.py` are this plugin's own.

## The TUI entries

`l`, `b`, `y`, `h` and `d` at the root run lazygit, btop, yazi, hunk and
lazydocker; `L`, `B`, `Y`, `H` and `D` run the same program in a split.
They are `[[tui]]` entries in `layers.toml` (`key`, `name`, `command`, `icon`,
`split_key`), and one executor runs all of them.

- **Each bundled tool has a popup of its own.** `herdr-plugin.toml` has a
  `[[panes]]` entry per tool (`tui-lazygit`, `tui-btop`, `tui-yazi`, `tui-hunk`,
  `tui-lazydocker`, titled with the tool's name, `bin/managr tui <name>`),
  because a popup's border title is its pane's `title`. A second popup is
  refused with `ui_busy`, so the overlay cannot open the pane while it is open:
  it closes, and a detached `bin/managr launch <name> <dir>` opens it with
  `plugin.pane.open` (`placement = "popup"`), retrying on `ui_busy` for about
  five seconds until the overlay's popup is gone. The directory travels in
  `env` (`MANAGR_START_DIR`), not `cwd`: the pane's command runs from the
  plugin root and is a relative path. `tui` changes to that directory, sets `PWD` to it (yazi starts from `$PWD`, not `getcwd()`), and
  `execv`s the tool's bundled command (`tuipopup.COMMANDS`: `hunk diff`, not a
  bare `hunk`, which prints its usage); a missing tool or directory (or a failed exec) prints
  the message and waits for a key before exiting 1, because the popup closes
  with the process; a tool that quit closes it at once. A launch that cannot
  open the pane posts a `notification.show` and appends a line to
  `launch.log` in `HERDR_PLUGIN_STATE_DIR` (last 100 lines): the launcher has
  no terminal. Opening a popup live is not covered by the tests (it takes the
  keyboard): the manifest, the launcher's call and the overlay's hand-off are.
- **Every other entry has the generic popup.** An entry whose command is
  not the bundled one (`tuipopup.COMMANDS`; a user's `[[tui]]`, or a bundled
  one whose command was changed) cannot use a titled pane, whose command is fixed in
  the manifest, and the manifest cannot name a pane per user entry. It opens
  in `tui-custom` (titled "Tool", `bin/managr tui-custom`) the same way:
  `bin/managr launch <name> <dir> --argv <json>`, and the argv travels in
  `env` as `MANAGR_TUI_ARGV`, a JSON list of strings, because
  `plugin.pane.open` takes env, not args. `tui-custom` decodes it (anything
  but a non-empty list of strings is refused), changes to the directory,
  sets `PWD`, resets SIGPIPE/SIGXFSZ and `execvp`s it; failures wait for a
  key like `tui`.
- **The in-overlay hand-over is the fallback** when the launcher cannot
  start. The overlay then restores the terminal
  (cooked settings, default SIGINT, a clear screen, pending input flushed),
  changes to the pane's directory and `os.execvp`s the program: the same
  process, so the popup closes when the program quits. The executor only
  *asks* (an `Outcome` with a `Handover`); the overlay owns the terminal, so
  `run()` does it after its loop.
- **The directory is the pane's** (`ctx.cwd`), not the plugin's. A pane with
  no known directory, or one that no longer exists, is refused.
- **A missing program is checked first**, on `PATH`, before anything
  happens: the overlay says "`<name>` is not installed" and stays open, and
  the split makes no pane.
- **Signals are reset for the program.** CPython ignores SIGPIPE and SIGXFSZ
  and an ignored signal survives exec, so every path that execs a program (`_hand_over`,
  `tui` and `tui-custom`) puts both back to the default first.
- **The name is written as the terminal title** (OSC 2) just before the exec
  of the fallback,
  without control characters (C0 or C1).
  Herdr parses it (a regular pane reports it as `terminal_title`); that Herdr
  draws it on the *popup's* border is unverified, because a popup has no pane
  id to ask.
- **The shifted key splits to the right.** `pane.split` (direction `right`,
  focus, the pane's directory) makes the pane, then `pane.send_text` types the
  quoted command line into its shell. `pane.split` takes no command, so the
  pane stays at the shell prompt when the program quits. The overlay closes
  without waiting. The key is `key.upper()` unless the entry names a
  `split_key` (`""` for none).
- **A user entry overrides by `name`** when that is a bundled program's name
  (which is how an entry moves to another key, and how two swap keys), else
  by `key`; an entry that matches nothing is a new one and has to be whole.
  A root row stands for its entry's place in the list, not its name, so two
  entries with one name cannot run each other. The merge is the one rule of
  `merge.py`.
- **Every key follows the root's taken-key rule**, on its own: a key a layer
  or another root key already has, or the reference key, is not listed and
  the warning says so; one of the pair can be listed without the other.
- **The tools are cells, one line for all of them.** A tool is a key and a
  name, so the `tools` section wraps whole cells onto further lines. The split
  keys are explained once, in the heading (`shift = in a split`), when every
  split is its key in upper case. Otherwise each cell says its split
  (`L split`), and a split that does not fit beside its name is dropped from
  the cell rather than cut.
- **`lazygit_key` is gone**: `[[tui]] name = "lazygit"` with a `key` moves it.
  The old setting is reported as unknown, not ignored in silence.
