# Managr for Herdr

A modal, layered keymap for Herdr. One key opens a tree of layers; each layer
has its own bare-key vocabulary; actions run directly over the socket API.

```
prefix+space  →  managr
                 layers
                   n  navigation  move focus between panes, spaces
                   p  panes       split, close, zoom, resize
                   w  workspaces  create, rename, close and switch
                   t  tabs        create, rename, close, switch
                   s  session     config, notifications
                   c  custom      your own commands
                 go to
                   j  places
                   a  agents
                 tools                              shift = in a split
                   l  lazygit    b  btop    y  yazi
               → press p
                  v  split right     s  split down
                  x  close pane      z  zoom
                  h  resize left     n  rename pane
               → press v  →  the pane splits
```

## Why a popup

Herdr has no keybinding API: a plugin cannot claim a key or see one, and its
keyspace is flat (`prefix` plus one chord). So the plugin is opened explicitly,
and the popup it opens takes every keystroke: the keys inside it are the
plugin's own and cannot shadow a Herdr binding. Actions run over the socket API
rather than by faking key presses.

## What it can and cannot do

Most of Herdr's actions are reachable. These are **not**, because they are
Herdr-owned UI surfaces with no socket method — the overlay shows them as hint
rows and tells you which chord to press yourself:

`help` · `settings` · `goto` (session navigator) · `toggle_sidebar` ·
`detach` · `copy_mode` · `resize_mode` · `open_notification_target`

`make explain` prints the full mapping.

## Install

```sh
make install
```

That links the plugin and adds this to `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+space"
type = "plugin_action"
command = "managr.open"
description = "layered keymap"
```

`make uninstall` restores your config exactly.

The binding goes through the plugin so the window is titled "Managr" instead
of "popup". `prefix+space` is used because it needs no shift and is the same on
every layout, which leaves Herdr's native help on `prefix+?`. To use a
different key:

```sh
make install HERDR_MANAGR_KEY="prefix+/"
```

### Doing it by hand

```sh
herdr plugin link /path/to/managr
herdr plugin action invoke open --plugin managr   # opens it now
```

## Using it

| Key | Does |
| --- | --- |
| a layer key | descend into that layer |
| an item key | run the action |
| `j` (at the root) | open the places navigatr |
| `a` (at the root) | open the agents navigatr |
| `l` `b` `y` (at the root) | run lazygit, btop, yazi in a popup titled with the tool's name, in the pane's directory; the popup closes when it quits |
| `L` `B` `Y` (at the root) | the same program, in a split to the right |
| `?` (at the root) | the reference view: every live Herdr binding |
| `h` `l` (in the places navigatr) | fold / unfold the space the cursor is in |
| `H` `L` (in the places navigatr) | fold / unfold every space |
| `r` (in the places navigatr) | start the rearranging: pick a tab or a pane up and put it down |
| `1`–`9` (in a navigatr) | aim at a space (places) or an agent (agents); `enter` selects |
| `enter` (in a navigatr) | jump to the row under the cursor; while rearranging, pick up or put down |
| `d` (carrying a pane) | toggle where it is put down: a split to the right or below |
| `esc` | clear the filter, else back one level, else close |
| `⌫` | back one level |
| `↑` `↓` | scroll a long layer |
| `pgup` `pgdn`, `ctrl+d` `ctrl+u` | scroll half a page |
| `/` | filter the layer by description, key or chord |
| `ctrl+c` | close |

Actions that are repeatable verbs (moving focus) leave the overlay open.
One-shots (split, close) close it. Renames and other actions that need a
value prompt for it inline.

A layer with more rows than the popup has lines scrolls, and the bottom border
says where you are (`12/44`). The filter only hides rows: the keys still do what
they did, and the scroll keys keep working while it is open. With a filter in
force `esc` clears it first and stays; the footer says which `esc` will do.

## The two navigatrs

Both are lists of places to go, so both are browsed the same way: a cursor on
a list, `enter` to jump, `/` to filter, `esc` to go back. Neither is a layer —
a layer maps keys to actions, and a navigatr is a list of destinations.

### `j` — the places navigatr

The spaces, tabs and panes of the running session, drawn as a tree. Every row
says what is inside it, and the agent of a pane is folded into that pane's
row rather than taking a row of its own: an agent's pane *is* the pane that
hosts it, so a separate row was a second name for the same destination.

```
╭─ places 4 spaces · 7 panes ─────────────────────────────────────────────────╮
│  the spaces, tabs and panes of this session                                 │
│  > 1 ▾  → tmp  2 tabs · 2 panes · 1 agent                                  │
│      ├─  → main  1 pane · 1 agent                                          │
│      │ └─  → OC | tmp  opencode                                           ●│
│      └─    logs  1 pane · 0 agents                                         │
│        └─    zsh                                                           │
│    2 ▸    next-key  1 tab · 1 pane · 1 agent                               │
│    3 ▸    master rewrite  2 tabs · 3 panes · 1 agent                       │
│    4 ▸    training-prod  1 tab · 1 pane · 1 agent                          │
│tmp                                                                          │
│                                                                             │
╰─ esc back · 1-9 space · h/l fold · r move · enter jump · ↑↓ j/k move ───────╯
```

(A real render at 80 columns, with the space under the cursor open and the
others folded.)

- A space says how many tabs, panes and agents it holds; a tab says how many
  panes and agents; a pane says which agent is in it.
- `→` marks the space, tab and pane that are current. A pane's status glyph is
  drawn at the right-hand end of its row.
- `1`–`9` move the cursor to a **space**, numbered in the order they are
  shown. The number does not jump: it aims, so you can see where you are
  pointing, and `enter` does the selecting — the same as it does for any
  other row. The number is drawn on the space, so the key always names a
  row you can see, and it follows the filter: a number never points at a
  space that is hidden. Digits typed while filtering are query text, not
  a move.
- The spaces are **folded**: `h` folds the space the cursor is in and `l`
  opens it, `H` folds every space and `L` opens every space. A folded
  space is one row with a `▸` on it, and the rows under it are hidden.
  The navigatr opens with every space folded except the one the session
  is in, so it is a list of spaces to jump between rather than a wall of
  panes to read past. A filter suspends the folds — a filter is an
  explicit request to see something, and a place the filter cannot reach
  is a place you cannot go to.
- `r` starts the **rearranging**: `enter` picks the tab or the pane under
  the cursor up, and `enter` again puts it down on the row the cursor is
  on. A tab is put down on another tab and takes its place; Herdr cannot
  move a tab into another space at all, so a tab stays in the space it is
  in. A pane is put down on a tab and becomes a split of it — `d` says
  which way — or on a space, where it gets a tab of its own. While the
  rearranging is on, the tab rows are targets: a tab is a heading and
  the cursor never stops on one, except when a tab is the thing to aim
  at.
- The hints at the bottom name the keys that cannot be guessed, as many as fit
  in the popup's width.

### `a` — the agents navigatr

Every agent in the session, in one flat list, **the ones that want attention
first**: blocked, then working, then done, then idle, then unknown.

```
╭─ agents 4 agents · 1 blocked ───────────────────────────────────────────────╮
│  every agent in this session, the urgent ones first                         │
│  >   1 ◉ blocked cursor                                 training-prod › main│
│      2 ◐ working opencode                                    next-key › main│
│      3 ✓ done    opencode                              master rewrite › main│
│      4 ● idle    opencode                                         tmp › main│
│                                                                             │
│                                                                             │
│training-prod / main / cursor                                                │
│/home/agent                                                                  │
╰─ esc back · 1-9 agent · enter jump · ↑↓ j/k move · /filter ─────────────────╯
```

- The list is flat: every row is an agent, so there is no tree to draw.
- The status is a glyph **and** a word. The glyph alone needs the vocabulary
  to be read, and the word alone needs the eye to read seven characters on
  every row. The word goes first when the row is narrow: it is eight
  columns and the glyph is one.
- `→` marks the agent that is focused.
- `1`–`9` move the cursor to an agent, the same way the spaces are numbered:
  it aims, `enter` selects.
- `/` filters against the agent's name, its space, its tab and its title.

### The colours

The status is what the eye should go to, so it is coloured by severity in your
Herdr theme's own colours: blocked in red, working in yellow, done in green, the
quiet ones muted. The row under the cursor is on a band of the accent. The
colours come from your `[theme.custom]` and from the theme you run; the plugin's
own `visuals.toml` overrides any of it.

### The overlay closes itself when the workspace moves

A popup is a session singleton and holds the keyboard where it was opened, so
the overlay closes when an action changes the workspace or the tab. Moving the
focus between panes leaves it open.

## The custom layer

`c` at the root opens the **custom layer**: the things that are yours rather
than the plugin's.

```
╭─ custom ────────────────────────────────────────────────────────────────────╮
│  your own commands, and the actions of every plugin                         │
│  a  layered keymap                C-a space     press this in herdr         │
│  b  say hi                        C-a l                                       │
│  c  Open the layered keymap       managr                                │
╰─ esc back · ⌫ up · /filter ─────────────────────────────────────────────────╯
```

- **Your own commands** are the `[[keys.command]]` entries in your
  `config.toml`. The row shows the description, or the command when there is
  none.
- **The plugins' actions** are every action of every installed plugin, from
  `plugin.action.list`. The row shows the title and the plugin it belongs to.

The rows are not in `layers.toml`: they are fetched when the layer is opened —
not on every keystroke — and they are given a key space of their own, one
character each. `/` is still the filter's and the arrows still scroll, so the
layer behaves like every other layer: it scrolls, it filters, and the bottom
border says where you are.

What happens when you press a key:

- a **plugin action** is started with `plugin.action.invoke`. The overlay says
  *started*, not *ran*: the action runs in its own process, and the invoke
  returns as soon as that process starts. An action that opens a popup of its
  own is refused with `ui_busy` while the overlay is up, and that refusal shows
  only in the plugin log.
- a **`type = "shell"` command** runs detached, the way Herdr runs it: in the
  background, through `/bin/sh -lc`, from the focused pane's directory. The
  overlay does not wait for it.
- a **`type = "popup"` or `"pane"` command** cannot be run from inside the
  overlay: it *is* a popup, and there is no socket method that opens a pane
  and runs a command in it. The row says which key to press in Herdr instead,
  and the key does it there.

An action of a plugin that is disabled, or one that is not for this platform,
is left out — and the reason is on the screen, because a row that is not
shown is a thing you cannot find.

## Configure

Copy `src/managr/data/layers.toml` into the plugin config dir and edit
it:

```sh
cp src/managr/data/layers.toml "$(herdr plugin config-dir managr)/layers.toml"
```

It is **merged** over the bundled file:

- a layer you define is added to the root;
- a layer you redefine takes your title, hint and key;
- if you give it items, they replace the built-in ones; if you give it none,
  it keeps them;
- layers you do not mention are inherited untouched.

```toml
[[layer]]
id = "git"
key = "g"
title = "git"
hint = "worktrees and branches"

[[item]]
layer = "git"
key = "w"
action = "new_worktree"
desc = "new worktree"

[[item]]
layer = "git"
key = "z"
action = "zoom"
desc = "zoom pane"
```

`key` is the overlay's own keyspace, not a Herdr binding. The Herdr chord is
looked up from your live keymap and shown for reference.

## Commands

```sh
make help          # every target
make install       # link + binding + reload
make uninstall     # restores config.toml exactly
make status        # a one-screen summary of the install
make tree          # print the layer tree
make explain       # executable actions vs hint rows
make open          # open the overlay right now
```

Contributors: see [`AGENTS.md`](AGENTS.md).

## Requirements

Herdr 0.9.0+. Every API claim here was measured against 0.9.5; older servers
have not been tested. `python3` (3.9+, stdlib only), Linux or macOS. Windows is out
of scope: the socket client speaks a Unix domain socket, and Herdr uses a
named pipe there.

## Licence

MIT.
