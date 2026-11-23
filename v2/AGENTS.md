# AGENTS.md: v2 (`managr`)

The plugin lives here. The contributor rules, the structure and the commands are
in the root [`AGENTS.md`](../AGENTS.md); the design is in
[`docs/design.md`](../docs/design.md), the bug log in
[`docs/lessons.md`](../docs/lessons.md).

Inside `v2/`:

- The suites are `tests/test_*.py`, each a standalone script (`tests/support.py`
  holds the shared pty driver); `make test` runs every one, so a new file is
  picked up. `make -C v2 check` is the gate.
- The same targets exist here as at the root, plus `link`, `unlink`,
  `enable`, `disable` and `print`, and `config-install`, `config-uninstall`
  and `config-status`, which touch only `config.toml`.
