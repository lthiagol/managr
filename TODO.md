# TODO

What is next, roughly in order of value. Open items only: when one is done,
delete it here and add it to [CHANGELOG.md](CHANGELOG.md), so this file stays
short. The reasons behind what exists are in [design.md](docs/design.md).

## Open now

- **Try `c` against the real Herdr.** `make live-check` passed (2026-12-03) but
  does not toggle flags; flip each Herdr flag once and confirm `config.toml`
  changes by one line and the reload succeeds. Backup:
  `~/.config/herdr/config.toml.bak`.
- **A test that fails if two Overlay mixins define the same method name**
  (`overlay.py` and its mixins); the last silent risk of the split.
- **Regenerate `docs/screenshots/root.svg`**: it predates hunk, lazydocker and
  the config layer.
- **Confirm the agents icon renders** (U+F0C0, the `agents` and `agent` glyphs
  in `src/managr/data/icons.toml`).
- **Confirm the marketplace lists the plugin**, about 30 minutes after the
  `herdr-plugin` topic was added.
- **Run `make check` on Python 3.9** (macOS `/usr/bin/python3`). It has never
  run here; this machine has 3.13 only.

## Ship

- **CI on Python 3.9 and 3.13, Linux and macOS.** 3.9 has no `tomllib`, so it
  is the interpreter that exercises the fallback parser.

## Finish the navigatrs

- **A tab cannot be moved into another space, and the plugin says so.**
  `tab.move` takes an `insert_index` and nothing else, counted inside the tab's
  own space. It *could* be emulated (`tab.create` in the target space,
  `pane.move` every pane into it, `tab.close` the old one, rename the new one),
  but the tab's identity changes, the panes get new ids, and it is three calls
  that can half-fail. Decide before offering it, not after.
- **The navigatrs could show more of the session**, for example a pane's
  scrollback.

## Make it better

- **A bottom split instead of a popup.** It keeps the layout visible while you
  pick; `placement` in the manifest is where it would go. It is the obvious
  next experiment, though opening and closing it reflows every pane in the tab
  twice.

## Upstream

- **File a Herdr feature request** for the two APIs the ecosystem needs: a
  keymap-introspection socket method and manifest key declaration. Until they
  exist, no which-key-style plugin can hold a prefix to reveal. Point at
  `cowboyvang/herdr-which-key`'s "Upstream" section, which already argues it.
  Do not wait on `command.invoke` or `client_shell.surface.set` instead: probed
  against 0.9.5, neither gives a plugin a native layer bar.
  `client_shell.surface.set` is refused with `connection_local_only` (client
  shell endpoints only). `command.invoke` is reachable, but its command ids come
  from the client-shell projection, which no plugin method lists; an unknown id
  is `command_not_found` and names the custom-command manifest, so it runs
  `[[keys.command]]` entries, it does not draw.

## Maintenance

- **Re-check the keymap gaps on every Herdr release.** `make verify-claims`
  and the `no label for` warning are the early signals.
- **Run `make api-check` after every Herdr upgrade.** It measures the action
  map against the running server (every method and parameter against the
  schema, and the safe actions for real) and would catch a changed parameter
  name.
- **Re-measure the theme palettes** in `visuals.py` when Herdr changes a theme
  (they are ours, Herdr's are compiled into its binary, and the dracula one
  was measured out of Herdr's rendering). Keep `[theme.custom]` winning over
  them.
- **Windows.** The socket client speaks a Unix domain socket; Herdr uses a
  named pipe there. A `WindowsPipeTransport` would slot in beside
  `SocketTransport` without touching callers.

## References

- [Herdr plugin docs](https://herdr.dev/docs/plugins/): manifest, panes, actions
- [Socket API](https://herdr.dev/docs/socket-api/): the method list that proves
  there is no `keys.*`
- [Configuration](https://herdr.dev/docs/configuration/): `[[keys.command]]`,
  `theme.custom.*`, `ui.*`
- [`cowboyvang/herdr-which-key`](https://github.com/CowboyVang/herdr-which-key):
  the interactive half for Herdr's *own* bindings
- [`thanhdat77/herdr-navigator`](https://github.com/thanhdat77/herdr-navigator):
  a fuzzy navigatr; we borrowed its glyph vocabulary, not its code
