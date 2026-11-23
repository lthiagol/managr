# Roadmap

Open items, roughly in order of value. The reasons behind what exists are in
[design.md](design.md).

## Ship

- **A public GitHub repo with the `herdr-plugin` topic.** That lists it in
  Herdr's marketplace (indexed automatically, about 30 minutes). First check
  that Herdr's GitHub install and the index accept a manifest in `v2/`; if they
  do not, the plugin moves to the repo root.
- **CI on Python 3.9 and 3.13, Linux and macOS.** 3.9 has no `tomllib`, so it
  is the interpreter that exercises the fallback parser.

## Finish the navigatrs

- **The places tree's description is ragged.** The status is a column, but the
  counts ("2 tabs · 3 panes") follow the name, so they do not line up.
  Right-aligning them would give the tree a second column.
- **A tab cannot be moved into another space, and the plugin says so.**
  `tab.move` takes an `insert_index` and nothing else, counted inside the tab's
  own space. It *could* be emulated (`tab.create` in the target space,
  `pane.move` every pane into it, `tab.close` the old one, rename the new one),
  but the tab's identity changes, the panes get new ids, and it is three calls
  that can half-fail. Decide before offering it, not after.
- **The navigatrs could show more of the session**, for example a pane's
  scrollback.

## Make it better

- **A copy-mode layer**, using `pane.copy_motion`, `pane.copy_search` and
  `pane.selection.read` (all in 0.9.5; `api_check` has measured each). Copy mode
  is currently a hint row.
- **Probe `command.invoke` and `client_shell.surface.set`.** Both are in the
  0.9.5 schema and not on the website. `command.invoke` takes "an opaque
  endpoint-issued command identifier from the client-shell projection";
  `client_shell.surface.set` "updates whether the requesting client shell
  receives and controls pane presentation". If a plugin can drive them, a
  *native* layer bar becomes conceivable. Probe before designing around them.
- **A bottom split instead of a popup.** It keeps the layout visible while you
  pick; `placement` in the manifest is where it would go. It is the obvious
  next experiment, though opening and closing it reflows every pane in the tab
  twice.
- **A cheaper navigatr fetch.** It makes four list calls on open; a session with
  many panes makes a big payload, and summary-then-detail would be cheaper.

## Upstream

- **File a Herdr feature request** for the two APIs the ecosystem needs: a
  keymap-introspection socket method and manifest key declaration. Until they
  exist, no which-key-style plugin can hold a prefix to reveal. Point at
  `cowboyvang/herdr-which-key`'s "Upstream" section, which already argues it.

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
