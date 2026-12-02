# Managr for Herdr

A modal, layered keymap for [Herdr](https://herdr.dev). One key opens a popup
with a menu of layers. Each layer has its own single-key vocabulary, and the
actions run directly over Herdr's socket API. Every action also shows its real
Herdr chord, so you learn the keymap as you use it.

<img src="docs/screenshots/root.svg" alt="The root of the overlay: the layers, go to and tools" width="696">

Press `p` for the panes layer, then `v`, and the pane splits. Each item shows
the chord Herdr itself would take:

<img src="docs/screenshots/panes.svg" alt="The panes layer: each action with its Herdr chord" width="696">

## Install

### As a Herdr plugin

```sh
herdr plugin install lthiagol/managr
```

Then add the key that opens it to `~/.config/herdr/config.toml`, and reload:

```toml
[[keys.command]]
key = "prefix+space"
type = "plugin_action"
command = "managr.open"
description = "layered keymap"
```

```sh
herdr server reload-config
```

`herdr plugin update` keeps it current. To remove it, run `herdr plugin
uninstall managr` and delete the binding.

### From a clone

```sh
git clone https://github.com/lthiagol/managr && cd managr
make install
```

`make install` links the plugin, writes the binding above and reloads Herdr.
`make uninstall` removes both and leaves the rest of your config as it was. To
use a different key:

```sh
make install HERDR_MANAGR_KEY="prefix+/"
```

The binding opens the plugin's own action rather than a popup command, so the
window is titled "Managr". `prefix+space` leaves Herdr's help on `prefix+?`.
The prefix is read from your config: change it, and both the trigger and the
chords shown follow.

## Keys

| Key | Does |
| --- | --- |
| a layer key | open that layer |
| an item key | run the action |
| `j` / `a` (root) | open the places / agents navigatr |
| `l` `b` `y` (root) | lazygit, btop or yazi in a popup, in the pane's directory |
| `L` `B` `Y` (root) | the same, in a split to the right |
| `h` (root) | hunk (`hunk diff`) in a popup, in the pane's directory |
| `H` (root) | the same, in a split to the right |
| `d` (root) | lazydocker in a popup, in the pane's directory |
| `D` (root) | the same, in a split to the right |
| your `[[tui]]` key | your tool (e.g. gitui) in a popup titled "Tool", in the pane's directory |
| `?` (root) | every live Herdr binding |
| `/` | filter by description, key or chord |
| `↑` `↓`, `pgup` `pgdn`, `ctrl+d` `ctrl+u` | scroll |
| `esc` | clear the filter, else back one level, else close |
| `⌫` | back one level |
| `ctrl+c` | close |

Repeatable actions, like moving focus, keep the overlay open. One-shots (split,
close) close it. An action that needs a value, like a rename, asks for it
inline. The overlay also closes itself when the workspace or tab changes under
it, because a popup holds the keyboard where it was opened.

## Places: `j`

The spaces, tabs and panes of the session, as a tree. Each pane's row also
shows its agent and that agent's state.

<img src="docs/screenshots/places.svg" alt="The places navigatr: spaces, tabs and panes with their agents" width="696">

| Key | Does |
| --- | --- |
| `j` `k`, `↑` `↓` | move between panes. An open space or tab is a heading the cursor skips. A folded one is a stop. |
| `1`–`9` | go to a space (its first pane, or the space itself when it is folded) |
| `enter` | jump there |
| `space` | fold or open the space or tab the cursor is in |
| `x` | fold every space, or open everything when all are folded |
| `←` `h` / `→` `l` | fold what the cursor is in / open a folded row |
| `r` | rearrange: `enter` picks a tab or pane up, `enter` puts it down. While a pane is carried, `d` switches the split between right and below. |

- It opens fully expanded, with the cursor on the pane you are in. That pane's
  name is underlined in the accent colour.
- A space counts its agents by state, the urgent ones first (`◉1 ◐1` means one
  blocked and one working). A folded tab does the same.
- A tab that is its space's only tab is not drawn. A tab with one pane shares
  that pane's row (`tests · pytest -x`). Both are drawn again while
  rearranging.
- A tab can only be moved within its own space, because Herdr has no call to
  move one across spaces. A pane can go into any tab, or onto a space, where it
  gets a new tab.
- While a filter is on, every fold is open.

## Agents: `a`

Every agent in the session, the ones that need you first: blocked, working,
done, idle, unknown.

<img src="docs/screenshots/agents.svg" alt="The agents navigatr: every agent, the blocked ones first" width="696">

`1`–`9` aim at an agent and `enter` jumps to it. `/` searches the agent's name,
space, tab and title.

## Config: flags, your commands and other plugins

`c` opens the config layer. Its first two sections are on/off flags: press a
row's key and it flips at once, with the overlay left open.

- **tools**: one flag per program the root runs (lazygit, btop, yazi, hunk,
  lazydocker, and any `[[tui]]` of your own). Off hides its key and its split
  key from the root. It is saved as `enabled = false` on that `[[tui]]` entry
  in your `layers.toml` in the plugin config dir (`herdr plugin config-dir
  managr`); the file is created if missing, and nothing else in it changes.
- **herdr**: `S` sound (`ui.sound.enabled`), `T` theme follows the terminal
  (`theme.auto_switch`), `B` collapsed sidebar (`ui.sidebar_collapsed_mode`,
  hidden or compact), `O` onboarding. Each toggle edits that one line of
  Herdr's `config.toml` (or adds it, and its table) and reloads the config. If
  the reload fails, the overlay says so. A file that would not pass the TOML
  checks after the edit is left untouched.

The **custom** section holds the things that are yours rather than Managr's:

<img src="docs/screenshots/custom.svg" alt="The config layer's custom section: your own commands and other plugins' actions" width="696">

- **Every installed plugin's actions**, read from Herdr when the layer opens.
  A plugin you install shows up here with no setup. Pressing its key starts the
  action. If an action opens a popup of its own, Herdr refuses it while Managr's
  popup is open, and the refusal appears only in `herdr plugin log`. Actions of
  disabled plugins, or ones not for your platform, are left out, and the layer
  says why.
- **Your `[[keys.command]]` entries** from `config.toml`. A `shell` command
  runs in the background from the focused pane's directory. A `popup` or `pane`
  command cannot run from inside a popup, so its row tells you which Herdr key
  to press instead.

## What it cannot do

Some Herdr features have no socket method:

- `help`, `settings` and `goto`
- `toggle_sidebar` and `detach`
- `copy_mode` and `resize_mode`
- `open_notification_target`

Managr cannot run these. They appear as rows that name the Herdr chord to press
yourself. `make explain` prints the full mapping.

## Configure

Your files go in the plugin's config directory, and each one is merged over the
bundled copy, so a file only needs the settings you change:

```sh
herdr plugin config-dir managr
```

| File | Changes |
| --- | --- |
| `layers.toml` | layers and their items |
| `visuals.toml` | `accent`, `theme`, `icons` (Nerd Font glyphs), `frame` |
| `icons.toml` | the glyphs |

The bundled copies, with comments, are in `src/managr/data/`. An unknown
setting is reported on stderr rather than ignored.

A layer you add appears at the root. If you redefine a bundled layer, your
title, hint and key replace its own. Its items are replaced only if you give
items:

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
```

An item's `key` belongs to Managr's popup and is not a Herdr binding. The
Herdr chord shown beside it is read from your live keymap.

By default the colours come from your Herdr theme. Agent states use the
theme's red, yellow and green.

## Requirements

- Herdr 0.9.0 or later. Every API claim was measured against 0.9.5.
- `python3` 3.9 or later (stdlib only).
- Linux or macOS. Windows is not supported: the client speaks a Unix socket,
  and Herdr uses a named pipe there.

## Contributing

See [`AGENTS.md`](AGENTS.md), and [`docs/design.md`](docs/design.md) for the
reasons behind the design. `make help` lists every target. `make check`
also runs ruff and mypy when they are installed (optional; configured in
`pyproject.toml`).

The screenshots are the real overlay drawing a made-up session:
`make screenshots` redraws them.

## Licence

MIT.
