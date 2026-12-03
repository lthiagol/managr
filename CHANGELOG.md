# Changelog

What is done, newest first; what is next is in [TODO.md](TODO.md). There are
no releases yet, so entries are grouped by date. User-facing changes come
first; notable contributor work is under **Internal**, one line each. `git log`
has the rest.

## 2026-12-02

### Added
- `c` opens the **config** layer: on/off flags toggled in place, the overlay
  staying open. **tools** turns each root program (lazygit, btop, yazi, hunk,
  lazydocker, and your own `[[tui]]` entries) on or off; off hides its key and
  its split key, saved as `enabled = false` in your `layers.toml`. **herdr**
  toggles sound, the theme following the terminal, the collapsed sidebar
  (hidden/compact) and onboarding in Herdr's `config.toml`, one line each, and
  reloads the config; a failed reload is shown. An edit keeps the line's
  comment and the file's line endings; a setting written as a dotted key, an
  inline table or a quoted key is left alone, with a word to change it by hand.
- lazydocker as a TUI entry: `d` at the root opens `lazydocker` in a popup
  titled "lazydocker", in the focused pane's directory; `D` opens it in a split.

### Changed
- The custom layer is now the **custom** section of the config layer. A layer
  or item in your `layers.toml` that names `custom` is read as `config`, with a
  warning.
- The navigatrs and the root read the session in one call, so the lists and
  counts within one view come from one moment; an older Herdr gets the four
  list calls.

### Internal
- `make verify-claims` runs guards in parallel (pty guards one at a time,
  after every named suite passes unbroken): about 30 min to about 5.
- ruff and mypy as optional dev tools (`make lint`, `make typecheck`), config
  in `pyproject.toml`.
- pty tests wait for the screen instead of fixed sleeps (74 s to about 22 s).
- `overlay.py` split into `keyread`, `screen`, `render`, `rows`, `chrome`,
  `navview` and `layerview`.
- `docs/roadmap.md` became `TODO.md`.

## 2026-12-01

### Added
- hunk as a TUI entry: `h` at the root opens `hunk diff` in a popup titled
  "hunk", in the focused pane's directory; `H` opens it in a split.

## 2026-11-30

### Added
- A `[[tui]]` entry of your own (or a bundled tool whose command you changed)
  opens in a popup of its own, titled "Tool", in the focused pane's directory.

### Fixed
- yazi opens in the focused pane's directory, not the plugin's folder.
- lazygit, btop, yazi and your own TUIs no longer inherit Python's ignored
  SIGPIPE and SIGXFSZ.

## 2026-11-24

### Changed
- The places navigatr stops only on places, and the overlay closes when it is
  idle elsewhere. New README.

## 2026-11-23

### Added
- lazygit, btop and yazi as TUI entries, each in a popup titled with its
  name; an uppercase key opens it in a split instead.
- The root menu is grouped into layers, go to and tools, says where you are,
  and shows what the agents are doing.
- The places tree shows each row's description in a right-aligned column.
- The overlay's border names the path below the root.

### Fixed
- A user layer keeps its bundled hint.
- The navigatr's cursor row is always drawn, and the input cursor sits on the
  text.
- Every root row has a glyph; the agents glyphs exist in the Nerd Font.

## 2026-11-22

### Fixed
- The installer writes the config file Herdr actually reads.

## 2026-11-07

- First version: a modal, layered keymap for Herdr.
