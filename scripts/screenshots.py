"""Draw the README's screenshots: the real overlay, a made-up session, as SVG.

The overlay renders each screen exactly as it would in Herdr, against a fake
client that answers with invented spaces, panes and agents, so no real
session data ends up in the README. Its ANSI output is turned into an SVG
(one text run per colour run, a rect per background run), which GitHub shows
inline.

Run: python3 scripts/screenshots.py [out_dir]   (default docs/screenshots)
"""

import os
import re
import sys
import unicodedata
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from managr import actions as actions_mod  # noqa: E402
from managr import keymap as keymap_mod  # noqa: E402
from managr import overlay as overlay_mod  # noqa: E402
from managr import tree as tree_mod  # noqa: E402
from managr import visuals as visuals_mod  # noqa: E402

COLUMNS = 80
THEME = "tokyo-night"


# -- the made-up session -------------------------------------------------------


def _pane(pane_id, space, tab, title, focused=False, cwd="~/src"):
    return {
        "pane_id": pane_id,
        "workspace_id": space,
        "tab_id": tab,
        "terminal_title_stripped": title,
        "focused": focused,
        "cwd": cwd,
    }


def _agent(name, status, pane_id, space, tab):
    return {
        "agent": name,
        "agent_status": status,
        "pane_id": pane_id,
        "workspace_id": space,
        "tab_id": tab,
    }


SESSION = {
    "pane.current": {
        "pane": {
            "pane_id": "p1",
            "tab_id": "t1",
            "workspace_id": "w1",
            "cwd": "~/src/api",
        }
    },
    "workspace.list": {
        "workspaces": [
            {"workspace_id": "w1", "label": "api", "focused": True},
            {"workspace_id": "w2", "label": "web"},
            {"workspace_id": "w3", "label": "infra"},
            {"workspace_id": "w4", "label": "notes"},
        ]
    },
    "tab.list": {
        "tabs": [
            {"tab_id": "t1", "label": "server", "workspace_id": "w1", "focused": True},
            {"tab_id": "t2", "label": "tests", "workspace_id": "w1"},
            {"tab_id": "t3", "label": "main", "workspace_id": "w2"},
            {"tab_id": "t4", "label": "deploy", "workspace_id": "w3"},
            {"tab_id": "t5", "label": "logs", "workspace_id": "w3"},
            {"tab_id": "t6", "label": "1", "workspace_id": "w4"},
        ]
    },
    "pane.list": {
        "panes": [
            _pane("p1", "w1", "t1", "nvim", focused=True, cwd="~/src/api"),
            _pane("p2", "w1", "t1", "zsh", cwd="~/src/api"),
            _pane("p3", "w1", "t2", "pytest -x", cwd="~/src/api"),
            _pane("p4", "w2", "t3", "vite", cwd="~/src/web"),
            _pane("p5", "w3", "t4", "terraform plan", cwd="~/src/infra"),
            _pane("p6", "w3", "t5", "tail", cwd="~/src/infra"),
            _pane("p7", "w4", "t6", "zsh", cwd="~/notes"),
        ]
    },
    "agent.list": {
        "agents": [
            _agent("claude", "working", "p1", "w1", "t1"),
            _agent("codex", "blocked", "p3", "w1", "t2"),
            _agent("claude", "done", "p4", "w2", "t3"),
            _agent("opencode", "blocked", "p5", "w3", "t4"),
            _agent("pi", "idle", "p6", "w3", "t5"),
        ]
    },
    "plugin.action.list": {
        "actions": [
            {"plugin_id": "managr", "action_id": "open", "title": "Open the layered keymap", "enabled": True},
            {"plugin_id": "notes", "action_id": "today", "title": "Open today's note", "enabled": True},
            {"plugin_id": "notes", "action_id": "search", "title": "Search the notes", "enabled": True},
            {"plugin_id": "pr-review", "action_id": "next", "title": "Review the next PR", "enabled": True},
        ]
    },
}


class FakeClient:
    """Answers the overlay's reads from SESSION; every write is a no-op."""

    def call(self, method, params=None):
        if method == "session.snapshot":
            # The four lists in one reply, the way Herdr answers the read.
            return {"snapshot": {
                key: SESSION.get(list_method, {}).get(key, [])
                for key, list_method in (
                    ("workspaces", "workspace.list"),
                    ("tabs", "tab.list"),
                    ("panes", "pane.list"),
                    ("agents", "agent.list"),
                )
            }}
        return SESSION.get(method, {})


def _keymap():
    """A keymap with Herdr's default chords, under a `C-a` prefix."""
    bindings = {}
    for action, spec in keymap_mod.DEFAULT_BINDINGS.items():
        if action == "prefix":
            continue
        chord, direct = keymap_mod.split_binding(spec, ["prefix"])
        if chord:
            bindings[action] = keymap_mod.Binding(
                action=action, label=action.replace("_", " "), chord=chord, direct=direct
            )
    # Two made-up commands of the user's own, as `[[keys.command]]` entries.
    custom = [
        keymap_mod.CustomCommand(
            key="prefix+m", type="shell", command="make test",
            description="run the tests", chord="m", direct=False,
        ),
        keymap_mod.CustomCommand(
            key="prefix+g", type="popup", command="lazygit",
            description="git in a popup", chord="g", direct=False,
        ),
    ]
    return keymap_mod.Keymap(prefix="C-a", bindings=bindings, custom=custom)


def _visuals():
    """The bundled settings with a fixed theme, and no Nerd Font glyphs.

    The glyphs need a Nerd Font the reader may not have; the status glyphs
    are plain Unicode and stay.
    """
    settings = {"theme": THEME, "accent": "", "icons": False, "frame": True}
    return visuals_mod.load(settings=settings)


def _overlay(rows):
    tree = tree_mod.build(keymap=_keymap(), labels={})
    overlay = overlay_mod.Overlay(
        tree,
        actions_mod.Context(FakeClient(), workspace_id="w1", tab_id="t1", pane_id="p1"),
        visuals=_visuals(),
    )
    overlay._size = lambda: (COLUMNS, rows)
    return overlay


def _frame(overlay):
    import io

    out = io.StringIO()
    overlay.out = out
    overlay.render()
    return out.getvalue()


# -- the screens -----------------------------------------------------------------


def screen_root():
    overlay = _overlay(19)
    overlay._read_root()
    return _frame(overlay)


def screen_places():
    overlay = _overlay(17)
    overlay._read_root()
    overlay.handle(overlay_mod.Key("char", "j"))
    return _frame(overlay)


def screen_agents():
    overlay = _overlay(12)
    overlay._read_root()
    overlay.handle(overlay_mod.Key("char", "a"))
    return _frame(overlay)


def screen_custom():
    overlay = _overlay(10)
    # (rows: two commands, four plugin actions)
    overlay._read_root()
    overlay.handle(overlay_mod.Key("char", "c"))
    return _frame(overlay)


def screen_panes():
    overlay = _overlay(15)
    overlay._read_root()
    overlay.handle(overlay_mod.Key("char", "p"))
    return _frame(overlay)


SCREENS = {
    "root": screen_root,
    "panes": screen_panes,
    "places": screen_places,
    "agents": screen_agents,
    "custom": screen_custom,
}


# -- ANSI to SVG -------------------------------------------------------------------

CSI = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z])")


def _width(char):
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def parse(ansi):
    """The screen as lines of runs: (text, fg, bg, bold, underline)."""
    ansi = ansi.split("\x1b[2J")[-1]
    lines = []
    style = {"fg": None, "bg": None, "bold": False, "underline": False}
    for raw in ansi.split("\r\n"):
        runs = []
        position = 0
        for match in list(CSI.finditer(raw)) + [None]:
            end = match.start() if match else len(raw)
            text = raw[position:end]
            if text:
                runs.append((text, style["fg"], style["bg"], style["bold"], style["underline"]))
            if match is None:
                break
            position = match.end()
            if match.group(2) == "m":
                _apply_sgr(style, match.group(1))
        lines.append(runs)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _apply_sgr(style, params):
    codes = [int(code) if code else 0 for code in params.split(";")] if params else [0]
    index = 0
    while index < len(codes):
        code = codes[index]
        if code == 0:
            style.update(fg=None, bg=None, bold=False, underline=False)
        elif code == 1:
            style["bold"] = True
        elif code == 22:
            style["bold"] = False
        elif code == 4:
            style["underline"] = True
        elif code == 24:
            style["underline"] = False
        elif code == 39:
            style["fg"] = None
        elif code == 49:
            style["bg"] = None
        elif code in (38, 48) and index + 4 < len(codes) and codes[index + 1] == 2:
            colour = "#%02x%02x%02x" % tuple(codes[index + 2:index + 5])
            style["fg" if code == 38 else "bg"] = colour
            index += 4
        index += 1


def to_svg(lines, background, foreground):
    font = 14
    cell = font * 0.6
    height = round(font * 1.25)
    pad = 16
    columns = max((sum(_width(c) for run in line for c in run[0]) for line in lines), default=0)
    width = round(columns * cell + 2 * pad)
    total = round(len(lines) * height + 2 * pad)
    out = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d">'
        % (width, total, width, total),
        '<rect width="100%%" height="100%%" rx="8" fill="%s"/>' % background,
        '<g font-family="\'JetBrains Mono\', \'DejaVu Sans Mono\', Menlo, Consolas, monospace" '
        'font-size="%d" xml:space="preserve">' % font,
    ]
    for row, line in enumerate(lines):
        y = pad + row * height
        column = 0
        for text, fg, bg, bold, underline in line:
            cells = sum(_width(c) for c in text)
            x = pad + column * cell
            if bg:
                out.append(
                    '<rect x="%.1f" y="%.1f" width="%.1f" height="%d" fill="%s"/>'
                    % (x, y, cells * cell, height, bg)
                )
            if text.strip():
                attrs = ['x="%.1f"' % x, 'y="%.1f"' % (y + height * 0.78), 'fill="%s"' % (fg or foreground)]
                attrs.append('textLength="%.1f" lengthAdjust="spacingAndGlyphs"' % (cells * cell))
                if bold:
                    attrs.append('font-weight="bold"')
                if underline:
                    attrs.append('text-decoration="underline"')
                out.append("<text %s>%s</text>" % (" ".join(attrs), escape(text)))
            column += cells
    out.append("</g></svg>")
    return "\n".join(out) + "\n"


def main(argv):
    out_dir = argv[1] if len(argv) > 1 else os.path.join(ROOT, "docs", "screenshots")
    os.makedirs(out_dir, exist_ok=True)
    palette = visuals_mod.THEME_PALETTES[THEME]
    background = palette["background"]
    foreground = palette["foreground"]
    for name, screen in SCREENS.items():
        path = os.path.join(out_dir, name + ".svg")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(to_svg(parse(screen()), background, foreground))
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
