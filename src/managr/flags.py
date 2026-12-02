"""The config layer's flags: on/off settings the overlay toggles in place.

There is no editor. Each flag is one value in one file, and a toggle is a
minimal, targeted edit of that one line:

* **tools** -- one flag per `[[tui]]` entry the tree has. Off writes
  `enabled = false` on that entry in the user's `layers.toml` (the plugin
  config dir), and the root stops listing the entry and its split key.
* **herdr** -- four settings in Herdr's own `config.toml`, followed by a
  config reload, so the change is live at once.

**One line, and nothing else.** A user's config holds things the plugin
cannot know about, so a toggle edits exactly the line of its key: it
replaces that line, or adds one to the right table, or adds the table when
there is none. Every other line comes back byte for byte. The value is on
one line, like everything the plugin writes (AGENTS.md: "Every value
written to config stays on one line").

**Check before writing.** The result has to parse (`tomllib` where the
interpreter has it, and always `tomlite.check_strict`), it has to read back
the value the toggle meant, and it may differ from the original in that one
line only. A result that fails any of these is not written, and the file is
left as it was.
"""

import os
import re
from dataclasses import dataclass

from . import tomlite
from . import merge as merge_mod

# The actions of the flag rows. They are the overlay's own, not executors:
# a toggle edits a file, it does not call Herdr's keymap.
TOOL_FLAG = "flag:tool"
HERDR_FLAG = "flag:herdr"


@dataclass(frozen=True)
class HerdrFlag:
    """One Herdr setting the config layer toggles.

    `values` is (off, on): a toggle writes the other one. `default` is what
    Herdr uses when the key is absent, so the row shows the state the user
    actually has.
    """

    id: str
    key: str
    desc: str
    table: str
    name: str
    values: tuple
    default: object


# The four settings. The keys are the layer's own and uppercase, so the
# tools can keep their root keys (lowercase) here too.
#
# `sidebar_collapsed_mode` takes "hidden" and "compact" in Herdr 0.9.5 --
# the only two values its binary accepts -- so it is a flag between them.
HERDR_FLAGS = (
    HerdrFlag("sound", "S", "sound", "ui.sound", "enabled", (False, True), True),
    HerdrFlag(
        "auto_switch", "T", "theme follows the terminal", "theme", "auto_switch",
        (False, True), False,
    ),
    HerdrFlag(
        "sidebar", "B", "collapsed sidebar", "ui", "sidebar_collapsed_mode",
        ("hidden", "compact"), "compact",
    ),
    HerdrFlag("onboarding", "O", "onboarding", "", "onboarding", (False, True), True),
)


def herdr_flag(flag_id):
    for flag in HERDR_FLAGS:
        if flag.id == flag_id:
            return flag
    return None


def state_text(value):
    """What a row shows for a value: on/off, or the value itself."""
    if value is True:
        return "on"
    if value is False:
        return "off"
    if value is None:
        return "?"
    return str(value)


# -- the line editor --------------------------------------------------------

_TABLE_RE = re.compile(r"^\s*\[\s*([^\[\]]+?)\s*\]\s*(#.*)?$")
_ARRAY_RE = re.compile(r"^\s*\[\[\s*([^\[\]]+?)\s*\]\]\s*(#.*)?$")
_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_\-]+)\s*=")


class _Lines:
    """A file as lines, each with its own line ending.

    The edits work on the text of the lines; the endings come back as they
    were, and a new line takes the file's own (CRLF stays CRLF), so a
    toggle changes one line of the file's bytes and not every one.
    """

    def __init__(self, text):
        raw = text.splitlines(True)
        self.text = [line.rstrip("\r\n") for line in raw]
        self.ends = [line[len(body):] for line, body in zip(raw, self.text)]
        self.newline = "\r\n" if "\r\n" in text else "\n"
        # A last line with no ending gets one while it is edited, so a line
        # can follow it; it loses it again on the way out.
        self.unterminated = bool(raw) and not self.ends[-1]
        if self.unterminated:
            self.ends[-1] = self.newline

    def insert(self, at, new):
        self.text[at:at] = list(new)
        self.ends[at:at] = [self.newline] * len(new)

    def join(self):
        ends = list(self.ends)
        if self.unterminated and ends:
            ends[-1] = ""
        return "".join(t + e for t, e in zip(self.text, ends))


def _header(line):
    """(kind, name) for a table header line, or None. kind: "table"/"array"."""
    match = _ARRAY_RE.match(line)
    if match:
        return "array", match.group(1).replace(" ", "")
    match = _TABLE_RE.match(line)
    if match:
        return "table", match.group(1).replace(" ", "")
    return None


def _regions(lines):
    """[(kind, name, start, end)]: each table's header line and its body.

    The top-level region (before any header) is ("top", "", 0, end) with no
    header line: its body starts at 0.
    """
    regions = []
    start, kind, name = 0, "top", ""
    for index, line in enumerate(lines):
        header = _header(line)
        if header is None:
            continue
        regions.append((kind, name, start, index))
        kind, name = header
        start = index
    regions.append((kind, name, start, len(lines)))
    return regions


def _body(region):
    kind, _, start, end = region
    return (start, end) if kind == "top" else (start + 1, end)


def _key_line(lines, region, key):
    start, end = _body(region)
    for index in range(start, end):
        match = _KEY_RE.match(lines[index])
        if match and match.group(2) == key:
            return index
    return None


def _last_value_line(lines, region):
    """The index after the region's last key line, or of its header."""
    start, end = _body(region)
    last = None
    for index in range(start, end):
        if _KEY_RE.match(lines[index]):
            last = index
    if last is not None:
        return _value_end(lines, last, end) + 1
    return start


def _region_end(lines, region):
    """Where a line after the region's whole body goes.

    Every line of the body stays above it, whatever form it has: a dotted
    or quoted key the editor does not recognise would otherwise fall under
    a table inserted after the last key it does, and change its meaning.
    Only the blank and comment lines at the end are passed back over.
    """
    start, end = _body(region)
    at = end
    while at > start and (not lines[at - 1].strip() or lines[at - 1].lstrip().startswith("#")):
        at -= 1
    return at


def _value_end(lines, index, end):
    """The last line of the value that starts on `index`.

    A multi-line array runs past its key's line, and a line inserted
    inside it would break the file.
    """
    depth = 0
    for at in range(index, end):
        text = tomlite.strip_comment(lines[at])
        if at == index:
            text = text.partition("=")[2]
        depth += tomlite.bracket_depth(text)
        if depth <= 0:
            return at
    return index


def _render(value):
    if value is True:
        return "true"
    if value is False:
        return "false"
    return '"%s"' % str(value).replace("\\", "\\\\").replace('"', '\\"')


def _set_line(lines, index, key, value):
    """Replace the value on `index`, keeping its indent and its comment."""
    line = lines[index]
    indent = _KEY_RE.match(line).group(1)
    value_end = len(tomlite.strip_comment(line).rstrip())
    # strip_comment drops leading space too; find where its text ends in
    # the line itself, so what follows (spacing and `# comment`) is kept.
    value_end += len(line) - len(line.lstrip())
    lines[index] = "%s%s = %s%s" % (indent, key, _render(value), line[value_end:])


def _key_path(line):
    """The dotted path of a key line's key, quotes removed, or None."""
    text = tomlite.strip_comment(line)
    if not text or text.startswith("[") or "=" not in text:
        return None
    parts, buf, quote = [], [], ""
    for ch in text:
        if quote:
            if ch == quote:
                quote = ""
            else:
                buf.append(ch)
        elif ch in "\"'":
            quote = ch
        elif ch == ".":
            parts.append("".join(buf).strip())
            buf = []
        elif ch == "=":
            break
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return parts


def _overlaps(a, b):
    return a[: len(b)] == b or b[: len(a)] == a


def foreign_form(text, table, key):
    """True when `table.key` is spelled in a form this editor does not own.

    It owns a bare `key = value` line in the `[table]` region. A dotted key
    (`ui.sound.enabled = false`, or `sound.enabled` under `[ui]`), an
    inline table (`sound = { enabled = false }`) or a quoted key reaches
    the same setting another way: an edit of its own would add a second
    definition, which is invalid TOML, so the toggle is refused instead.
    """
    lines = _Lines(text).text
    target = [p for p in table.split(".") if p]
    path = target + [key]
    for kind, name, start, end in _regions(lines):
        region = [p.strip("\"'") for p in name.split(".") if p]
        for index in range(*_body((kind, name, start, end))):
            keys = _key_path(lines[index])
            if keys is None:
                continue
            full = region + keys
            match = _KEY_RE.match(lines[index])
            owned = (
                kind != "array" and name == table and match is not None
                and keys == [key] and match.group(2) == key
            )
            if _overlaps(full, path) and not owned:
                return True
            # The table itself, defined by a dotted key or an inline table
            # from a table above it.
            if target and len(region) < len(target) and _overlaps(full, target):
                return True
    return False


def set_table_value(text, table, key, value):
    """`text` with `table.key = value`, editing only that line.

    The key's line is replaced when the table has it; otherwise a line is
    added after the table's last key; otherwise the table is added, after
    its parent table's whole body when there is one and at the end when
    not. A top-level key (`table == ""`) goes after the last top-level key,
    ahead of the first table.
    """
    doc = _Lines(text)
    lines = doc.text
    regions = _regions(lines)
    line = "%s = %s" % (key, _render(value))
    if table == "":
        top = regions[0]
        index = _key_line(lines, top, key)
        if index is not None:
            _set_line(lines, index, key, value)
        else:
            at = _last_value_line(lines, top)
            if at == 0 and len(regions) > 1:
                # Nothing but comments above the first table: the key goes
                # right before it, with a blank line to keep them apart.
                at = regions[1][2]
                doc.insert(at, [line, ""])
            else:
                doc.insert(at, [line])
        return doc.join()

    for region in regions:
        if region[0] == "table" and region[1] == table:
            index = _key_line(lines, region, key)
            if index is not None:
                _set_line(lines, index, key, value)
            else:
                doc.insert(_last_value_line(lines, region), [line])
            return doc.join()

    # No such table. It goes after its parent's region (`[ui.sound]` after
    # `[ui]`), where a reader looks for it, or at the end.
    parent = table.rsplit(".", 1)[0] if "." in table else None
    at = len(lines)
    if parent:
        for region in regions:
            if region[0] == "table" and region[1] == parent:
                at = _region_end(lines, region)
    block = ["[%s]" % table, line]
    if at == len(lines):
        if lines and lines[-1].strip():
            block = [""] + block
    else:
        block = [""] + block
    doc.insert(at, block)
    return doc.join()


def set_tool_enabled_text(text, name, key, enabled):
    """`text` with `enabled = ...` on the `[[tui]]` entry for this tool.

    The entry is found by its `name` (how the tree matches a bundled
    program), else, for an entry with no name, by its `key`. Two entries
    that share a name are two rows, so the one with this `key` is the one
    toggled; when that does not pick one, None (nothing is guessed). When
    the file has no entry for it, one is added at the end: `name` and
    `enabled`, which the merge lays over the bundled entry of that name.
    """
    doc = _Lines(text)
    lines = doc.text
    regions = _regions(lines)
    found = []
    for region in regions:
        if region[0] != "array" or region[1] != "tui":
            continue
        fields = _fields(lines, region)
        if fields.get("name") == name or ("name" not in fields and fields.get("key") == key):
            found.append((region, fields))
    if len(found) > 1:
        found = [f for f in found if f[1].get("key") == key]
        if len(found) != 1:
            return None
    value = "enabled = %s" % _render(bool(enabled))
    if found:
        region = found[0][0]
        index = _key_line(lines, region, "enabled")
        if index is not None:
            _set_line(lines, index, "enabled", bool(enabled))
        else:
            doc.insert(_last_value_line(lines, region), [value])
        return doc.join()
    block = ["[[tui]]", "name = %s" % _render(name), value]
    if lines and lines[-1].strip():
        block = [""] + block
    doc.insert(len(lines), block)
    return doc.join()


def _fields(lines, region):
    start, end = _body(region)
    try:
        return tomlite.loads("\n".join(lines[start:end]))
    except Exception:  # noqa: BLE001 - a block we cannot read is no match
        return {}


# -- check before writing ---------------------------------------------------


def toml_problems(text):
    """Why `text` is not safe to write, or [] when it passes.

    Two independent checks, because they fail in different ways:
    `tomlite` is lenient on purpose (it reads whatever the user wrote), so
    the structural check catches what it lets through on 3.9, where there
    is no `tomllib`; and `tomllib`, where there is one, is a real parse.
    """
    problems = list(tomlite.check_strict(text))
    try:
        import tomllib

        parser = tomllib.loads
    except ImportError:
        parser = tomlite.loads
    try:
        parser(text)
    except Exception as exc:  # noqa: BLE001
        problems.append(str(exc))
    return problems


def _changed_lines(before, after):
    """How many lines differ: the edit may change one and add at most a few."""
    # The lines keep their endings: a CRLF line rewritten as LF is a
    # changed line, and the check has to see it.
    old, new = before.splitlines(True), after.splitlines(True)
    import difflib

    changed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new).get_opcodes():
        if tag == "equal":
            continue
        if i2 - i1 > 1:
            # A line of the original removed or rewritten beyond the one.
            return None
        changed += max(i2 - i1, j2 - j1)
    return changed


def _lookup(data, table, key):
    node = data
    for part in [p for p in table.split(".") if p]:
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    if not isinstance(node, dict):
        return None
    return node.get(key)


def _parse(text):
    """The file as Herdr reads it: `tomllib` where there is one."""
    try:
        import tomllib
    except ImportError:
        return tomlite.loads(text)
    return tomllib.loads(text)


def _only_changes(before, after, table, key, value):
    """True when `after` reads as `before` with `table.key = value`, and
    nothing else: a line of the user's moved under a new table header
    changes its meaning while every line still reads back."""
    import copy

    try:
        old, new = _parse(before), _parse(after)
    except Exception:  # noqa: BLE001 - toml_problems reports a bad parse
        return True
    expected = copy.deepcopy(old)
    node = expected
    for part in [p for p in table.split(".") if p]:
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            return False
    node[key] = value
    return new == expected


def _write_checked(path, before, after, readback, added_lines, same=None):
    """Write `after` to `path` when it passes every check; else an error."""
    if after is None:
        return "refusing to write %s: more than one entry matches" % path
    problems = toml_problems(after)
    if not problems:
        try:
            data = tomlite.loads(after)
        except Exception as exc:  # noqa: BLE001
            problems.append(str(exc))
        else:
            if not readback(data):
                problems.append("the value does not read back")
            elif same is not None and not same():
                problems.append("the edit would change another setting")
    if not problems:
        changed = _changed_lines(before, after)
        if before and not before.endswith(("\n", "\r")):
            # The last line gains the ending it lacked when a line follows.
            added_lines += 1
        if changed is None or changed > added_lines:
            problems.append("the edit would touch more than its own line")
    if problems:
        return "refusing to write %s: %s" % (path, "; ".join(problems[:3]))
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(after)
    except OSError as exc:
        return "cannot write %s: %s" % (path, exc)
    return ""


def _read(path):
    if not os.path.exists(path):
        return ""
    # newline="": the endings are the file's, and they go back as they came.
    with open(path, "r", encoding="utf-8", newline="") as handle:
        return handle.read()


# -- Herdr's config.toml ----------------------------------------------------


def read_herdr(path):
    """{flag id: current value} from Herdr's config, the default when absent.

    A file that cannot be read gives the defaults: the rows still show,
    and the toggle reports the problem when it is pressed. A setting
    spelled in a form `tomlite` cannot read (a dotted key, an inline table)
    is None, "unknown", where there is no `tomllib` to read it: a default
    shown in its place would be a wrong state.
    """
    try:
        text = _read(path)
    except OSError:
        text = ""
    try:
        import tomllib  # noqa: F401

        real = True
    except ImportError:
        real = False
    try:
        data = _parse(text)
    except Exception:  # noqa: BLE001
        real = False
        try:
            data = tomlite.loads(text)
        except Exception:  # noqa: BLE001
            data = {}
    out = {}
    for flag in HERDR_FLAGS:
        if not real and foreign_form(text, flag.table, flag.name):
            out[flag.id] = None
            continue
        value = _lookup(data, flag.table, flag.name)
        out[flag.id] = value if value in flag.values else flag.default
    return out


def toggle_herdr(path, flag):
    """Write the other value of `flag` into `path`. Returns (value, error)."""
    try:
        before = _read(path)
    except OSError as exc:
        return None, "cannot read %s: %s" % (path, exc)
    if foreign_form(before, flag.table, flag.name):
        return None, (
            "%s is set in a form managr does not edit; change it by hand in %s"
            % (flag.desc, path)
        )
    current = read_herdr(path)[flag.id]
    value = flag.values[0] if current == flag.values[1] else flag.values[1]
    after = set_table_value(before, flag.table, flag.name, value)
    # One line replaced, or one added, or a table of two lines (and the
    # blank before it) added.
    error = _write_checked(
        path, before, after,
        lambda data: _lookup(data, flag.table, flag.name) == value,
        added_lines=3,
        same=lambda: _only_changes(before, after, flag.table, flag.name, value),
    )
    return (None, error) if error else (value, "")


# -- the plugin's layers.toml -----------------------------------------------


def user_layers_path():
    """The user's layers.toml: the one the tree reads, so a toggle is seen.

    One resolver for both (`merge.plugin_config_dir`): a writer that asked
    Herdr and a reader that did not wrote a file the tree never read.
    """
    directory = merge_mod.plugin_config_dir()
    return os.path.join(directory, "layers.toml") if directory else ""


def set_tool_enabled(path, name, key, enabled):
    """Write `enabled` on the tool's `[[tui]]` entry in `path`. "" or an error."""
    if not path:
        return "the plugin config dir is not known, so the setting cannot be saved"
    try:
        before = _read(path)
    except OSError as exc:
        return "cannot read %s: %s" % (path, exc)
    after = set_tool_enabled_text(before, name, key, enabled)

    def readback(data):
        matches = [
            entry for entry in data.get("tui") or []
            if isinstance(entry, dict) and (
                entry.get("name") == name
                or ("name" not in entry and entry.get("key") == key)
            )
        ]
        if len(matches) > 1:
            matches = [entry for entry in matches if entry.get("key") == key]
        return any(entry.get("enabled") is bool(enabled) for entry in matches)

    return _write_checked(path, before, after, readback, added_lines=4)
